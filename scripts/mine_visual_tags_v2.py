# scripts/mine_visual_tags.py
r"""数据驱动挖掘「可视觉检索标签」词表 —— 替代手写 VISUAL / META_TAGS。

原理：
  对每个标签 t，用当前 SigLIP 文本塔编码 t → 检索 Top-K → 按资产折叠 →
  看 Top-N 资产里有多少真的带 t（以 SQLite 为权威）→ 算 P@N / lift / AP@N。
  高 P 且高 lift → 可视觉检索（VISUAL）
  覆盖率极高、lift≈1 → 元标签（META_TAGS）
  其余 → 抽象词，不适合做视觉查询

用法:
    set MS_NODE_ID=node-A
    set MS_DATA_DIR=data-a
    python scripts/mine_visual_tags.py
    python scripts/mine_visual_tags.py --top-n 10 --min-precision 0.6 --min-lift 1.5
    python scripts/mine_visual_tags.py --with-margin --template "{tag}" --template "a photo of {tag}"

    # 合并多节点结果，产出保守的共享词表
    python scripts/mine_visual_tags.py --merge data-a/eval/visual_tags.json data-b/eval/visual_tags.json

产物（默认写到 <MS_DATA_DIR>/eval/）:
    visual_tags.json          完整指标，供后续程序消费
    visual_tags.md            人工复核报告
    visual_tags_snippet.py    可直接粘贴的 VISUAL / META_TAGS

egg:
---------------------------------- Node A -----------------------------------
conda activate animatediff
cd /d H:\project\media-search

set MS_NODE_ID=node-A
set MS_DATA_DIR=data-a
set MS_EMBED_DEVICE=cpu

python scripts/mine_visual_tags.py --top-n 10 --with-margin

---------------------------------- Node B -----------------------------------
set MS_NODE_ID=node-B
set MS_DATA_DIR=data-b
set MS_EMBED_DEVICE=cpu

python scripts/mine_visual_tags.py --top-n 10 --with-margin

--------------------------------- 合并成共享词表（保守策略） -------------------------
python scripts/mine_visual_tags.py --merge data-a\eval\visual_tags.json data-b\eval\visual_tags.json --out data\eval-shared

"""
from __future__ import annotations

import argparse
import json
import sys
import time
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import numpy as np
from sqlalchemy import select

from app.core.config import settings
from app.core.embeddings import SigLIP2Embedder
from app.infra.db import SessionLocal
from app.infra.lancedb_client import (
    LanceVectorIndex, connect, ensure_media_table,
)
from app.infra.models import Asset, AssetTag, Tag


# ==================== 工具 ====================
def resolve_text_encoder(embedder):
    """兼容不同命名的文本编码端口。"""
    for name in ("embed_text", "embed_query_text", "encode_text"):
        fn = getattr(embedder, name, None)
        if callable(fn):
            return fn, name
    avail = [m for m in dir(embedder) if not m.startswith("_")]
    raise SystemExit(f"✗ embedder 无文本编码方法（embed_text 等）。可用方法: {avail}")


def load_ground_truth(source: str) -> tuple[dict[str, set[str]], dict[str, int]]:
    """SQLite 权威：asset_id -> 标签集合；tag -> 覆盖资产数。"""
    with SessionLocal() as s:
        q = (select(AssetTag.asset_id, Tag.name)
             .join(Tag, Tag.tag_id == AssetTag.tag_id))
        if source != "all":
            q = q.where(AssetTag.source == source)
        pairs = s.execute(q).all()
        n_assets = s.execute(select(Asset.asset_id)).scalars().all()
    amap: dict[str, set[str]] = defaultdict(set)
    for aid, name in pairs:
        if name:
            amap[aid].add(name)
    freq: dict[str, int] = defaultdict(int)
    for tags in amap.values():
        for t in tags:
            freq[t] += 1
    return dict(amap), dict(freq), len(n_assets)


def load_retrievable(index, tbl, where: str) -> dict[str, set[str]]:
    """LanceDB 实际可召回的资产 + 其投影标签（用于漂移检测）。"""
    n = max(1, tbl.count_rows())
    hits = index.scan(where=where, limit=n)
    proj: dict[str, set[str]] = defaultdict(set)
    for h in hits:
        proj[h.asset_id].update(h.tags or ())
    return dict(proj)


def ap_at_k(rel: list[int], n_pos: int, k: int) -> float:
    """AP@K，分母 min(n_pos, K)（标准 AP@K 归一化）。"""
    denom = min(n_pos, k)
    if denom <= 0:
        return 0.0
    got, acc = 0, 0.0
    for i, r in enumerate(rel, 1):
        if r:
            got += 1
            acc += got / i
    return acc / denom


def classify(coverage, base_rate, precision, lift, ap, args) -> str:
    if coverage < args.min_assets:
        return "skip"
    if base_rate >= args.meta_coverage:
        return "meta"
    if precision >= args.min_precision and lift >= args.min_lift:
        return "visual"
    if precision >= args.min_precision * 0.6 and lift >= args.min_lift * 0.7:
        return "weak"
    return "abstract"


def collapse_assets(hits) -> list[str]:
    """行级命中 → 资产级排序（同资产取最高分）。"""
    best: dict[str, float] = {}
    for h in hits:
        if h.asset_id not in best or h.score > best[h.asset_id]:
            best[h.asset_id] = h.score
    return [aid for aid, _ in sorted(best.items(), key=lambda kv: -kv[1])]


# ==================== 主流程：挖掘 ====================
def do_mine(args):
    print("=" * 72)
    print(f"  node_id   = {settings.node_id}")
    print(f"  meta.db   = {settings.sqlite_path}")
    print(f"  lancedb   = {settings.lancedb_dir}")
    print(f"  model     = {settings.siglip_model_id}  device={settings.embed_device}")
    print(f"  top_k={args.top_k}  top_n={args.top_n}  "
          f"min_P={args.min_precision}  min_lift={args.min_lift}")
    print("=" * 72)

    amap, freq, n_db_assets = load_ground_truth(args.source)
    if not freq:
        print("✗ SQLite 中没有任何标签。先跑 ingest_all --tags 或 annotate_vlm + approve_all_ai")
        return

    db = connect()
    tbl = ensure_media_table(db)
    if tbl.count_rows() == 0:
        print("✗ media_vectors 为空，先跑 scripts/ingest_all.py")
        return
    index = LanceVectorIndex(tbl)

    where = "is_searchable = true"
    if args.media_type != "all":
        where += f" AND media_type = '{args.media_type}'"
    proj = load_retrievable(index, tbl, where)
    if not proj:
        print(f"✗ 没有可召回资产（where={where}）。检查 is_searchable 投影 / resync_projection")
        return

    retrievable = set(proj)
    n_ret = len(retrievable)
    print(f"DB 资产 {n_db_assets} | 可召回资产 {n_ret} | 标签词表 {len(freq)}")

    # ---- 投影漂移检测（顺带的运维价值）----
    drift = []
    for aid in retrievable:
        a, b = amap.get(aid, set()), proj.get(aid, set())
        if a != b:
            drift.append({"asset_id": aid,
                          "only_db": sorted(a - b), "only_lance": sorted(b - a)})
    if drift:
        print(f"⚠ 检测到 {len(drift)} 个资产标签投影漂移 → 建议 "
              f"python scripts/resync_projection.py --apply")
        for d in drift[:3]:
            print(f"    {d['asset_id'][:8]} DB独有={d['only_db']} Lance独有={d['only_lance']}")

    # ---- 候选标签（只评估在可召回集合里有正样本的）----
    pos_sets = {t: {aid for aid in retrievable if t in amap.get(aid, set())}
                for t in freq}
    cands = sorted((t for t, s in pos_sets.items() if len(s) >= args.min_assets),
                   key=lambda t: (-len(pos_sets[t]), t))
    if args.tags:
        want = set(args.tags)
        cands = [t for t in cands if t in want]
    if args.limit:
        cands = cands[: args.limit]
    if not cands:
        print(f"✗ 没有覆盖 ≥{args.min_assets} 个可召回资产的标签，放宽 --min-assets")
        return
    print(f"待评估标签 {len(cands)} | 模板 {args.template}\n")

    embedder = SigLIP2Embedder(settings.siglip_model_id, settings.embed_device)
    encode, enc_name = resolve_text_encoder(embedder)
    print(f"文本编码端口: {enc_name}\n")

    # 可选：正负样本相似度差（需要原始向量）
    V, aids_order = None, None
    if args.with_margin:
        try:
            raw = tbl.to_lance().to_table(columns=["asset_id", "vector"],
                                          filter=where).to_pylist()
            seen, vecs, order = set(), [], []
            for r in raw:
                if r["asset_id"] in seen:
                    continue
                seen.add(r["asset_id"])
                vecs.append(r["vector"])
                order.append(r["asset_id"])
            V = np.asarray(vecs, dtype=np.float32)
            V /= (np.linalg.norm(V, axis=1, keepdims=True) + 1e-12)
            aids_order = order
            print(f"margin 模式: 载入 {V.shape[0]} 个资产向量\n")
        except Exception as e:
            print(f"[WARN] margin 载入失败，跳过该指标: {type(e).__name__}: {e}\n")
            V = None

    results, t0 = [], time.perf_counter()
    for i, tag in enumerate(cands, 1):
        pos = pos_sets[tag]
        n_pos = len(pos)
        base_rate = n_pos / n_ret
        best = None
        for tmpl in args.template:
            text = tmpl.format(tag=tag)
            try:
                vec = encode(text)
                hits = index.search(vec, where=where, limit=args.top_k)
            except Exception as e:
                print(f"  [ERR] {tag} / {tmpl}: {type(e).__name__}: {e}")
                continue
            ranked = collapse_assets(hits)[: args.top_n]
            rel = [1 if tag in amap.get(aid, set()) else 0 for aid in ranked]
            p = (sum(rel) / len(ranked)) if ranked else 0.0
            ap = ap_at_k(rel, n_pos, args.top_n)
            rec = sum(rel) / n_pos if n_pos else 0.0
            lift = p / base_rate if base_rate > 0 else 0.0
            cand = {"template": tmpl, "precision": p, "ap": ap,
                    "recall": rec, "lift": lift,
                    "n_ranked": len(ranked), "n_rows": len(hits)}
            if best is None or (cand["ap"], cand["precision"]) > (best["ap"], best["precision"]):
                best = cand
        if best is None:
            continue

        margin = None
        if V is not None:
            try:
                tv = np.asarray(encode(best["template"].format(tag=tag)), dtype=np.float32)
                tv /= (np.linalg.norm(tv) + 1e-12)
                sims = V @ tv
                mask = np.array([a in pos for a in aids_order], dtype=bool)
                if mask.any() and (~mask).any():
                    margin = float(sims[mask].mean() - sims[~mask].mean())
            except Exception:
                pass

        verdict = classify(n_pos, base_rate, best["precision"], best["lift"], best["ap"], args)
        results.append({
            "tag": tag, "coverage": n_pos, "base_rate": round(base_rate, 4),
            "precision": round(best["precision"], 4), "ap": round(best["ap"], 4),
            "recall": round(best["recall"], 4), "lift": round(best["lift"], 3),
            "margin": None if margin is None else round(margin, 4),
            "best_template": best["template"], "verdict": verdict,
        })
        if i % 20 == 0 or i == len(cands):
            el = time.perf_counter() - t0
            print(f"  {i}/{len(cands)} | {el:.1f}s | {i/max(el,1e-9):.1f} 标签/秒")

    results.sort(key=lambda r: (-r["ap"], -r["precision"], r["tag"]))
    emit(results, args, meta={
        "node_id": settings.node_id, "data_dir": str(settings.data_dir),
        "model": settings.siglip_model_id, "n_retrievable": n_ret,
        "n_db_assets": n_db_assets, "where": where,
        "top_k": args.top_k, "top_n": args.top_n,
        "min_precision": args.min_precision, "min_lift": args.min_lift,
        "meta_coverage": args.meta_coverage, "source": args.source,
        "drift_assets": len(drift),
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
    })


# ==================== 合并多节点 ====================
def do_merge(args):
    payloads = []
    for p in args.merge:
        pp = Path(p)
        if not pp.exists():
            print(f"✗ 不存在: {pp}")
            return
        payloads.append(json.loads(pp.read_text(encoding="utf-8")))
    print(f"合并 {len(payloads)} 份结果: {[p['meta']['node_id'] for p in payloads]}")

    by_tag: dict[str, list[dict]] = defaultdict(list)
    for pl in payloads:
        for r in pl["results"]:
            by_tag[r["tag"]].append(r)

    merged = []
    for tag, rows in sorted(by_tag.items()):
        judged = [r for r in rows if r["verdict"] != "skip"]
        if not judged:
            verdict = "skip"
        elif any(r["verdict"] == "meta" for r in judged):
            verdict = "meta"          # 任一节点视为元标签 → 全局元标签
        elif all(r["verdict"] == "visual" for r in judged):
            verdict = "visual"        # 所有节点都可检索 → 保守通过
        elif any(r["verdict"] == "visual" for r in judged):
            verdict = "weak"          # 部分节点可检索 → 待人工复核
        else:
            verdict = "abstract"
        merged.append({
            "tag": tag,
            "coverage": sum(r["coverage"] for r in rows),
            "base_rate": round(max(r["base_rate"] for r in rows), 4),
            "precision": round(min(r["precision"] for r in rows), 4),
            "ap": round(min(r["ap"] for r in rows), 4),
            "recall": round(min(r["recall"] for r in rows), 4),
            "lift": round(min(r["lift"] for r in rows), 3),
            "margin": None,
            "best_template": judged[0]["best_template"] if judged else "{tag}",
            "verdict": verdict,
            "n_nodes": len(rows),
        })
    merged.sort(key=lambda r: (-r["ap"], -r["precision"], r["tag"]))
    emit(merged, args, meta={
        "node_id": "merged", "merged_from": [p["meta"]["node_id"] for p in payloads],
        "strategy": "visual=全节点通过 / meta=任一节点判定 / 其余降级",
        "min_precision": args.min_precision, "min_lift": args.min_lift,
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
    })


# ==================== 产物 ====================
def emit(results, args, meta):
    buckets = defaultdict(list)
    for r in results:
        buckets[r["verdict"]].append(r)
    visual = [r["tag"] for r in results if r["verdict"] == "visual"]
    meta_tags = sorted(r["tag"] for r in results if r["verdict"] == "meta")
    weak = [r["tag"] for r in results if r["verdict"] == "weak"]

    print("\n" + "=" * 72)
    print(f"VISUAL(可检索) {len(visual)} | META(元标签) {len(meta_tags)} | "
          f"WEAK(待复核) {len(weak)} | ABSTRACT {len(buckets['abstract'])} | "
          f"SKIP {len(buckets['skip'])}")
    print("=" * 72)
    print(f"{'标签':16s} {'覆盖':>5s} {'占比':>7s} {'P@N':>7s} {'lift':>7s} {'AP':>7s}  判定")
    for r in results[:30]:
        print(f"{r['tag']:16s} {r['coverage']:5d} {r['base_rate']:7.3f} "
              f"{r['precision']:7.3f} {r['lift']:7.2f} {r['ap']:7.3f}  {r['verdict']}")

    if args.dry_run:
        print("\n(dry-run，未写文件)")
        return

    out = args.out or (settings.data_dir / "eval")
    out.mkdir(parents=True, exist_ok=True)

    (out / "visual_tags.json").write_text(
        json.dumps({"meta": meta, "results": results}, ensure_ascii=False, indent=2),
        encoding="utf-8")

    lines = ["# 可视觉检索标签挖掘报告", "",
             "```json", json.dumps(meta, ensure_ascii=False, indent=2), "```", "",
            "| 标签 | 覆盖 | 占比 | P@N | lift | AP | margin | 最佳模板 | 判定 |",
            "|---|---:|---:|---:|---:|---:|---:|---|---|"]
    for r in results:
        mg = "-" if r["margin"] is None else f"{r['margin']:.3f}"
        lines.append(f"| {r['tag']} | {r['coverage']} | {r['base_rate']:.3f} | "
                     f"{r['precision']:.3f} | {r['lift']:.2f} | {r['ap']:.3f} | "
                     f"{mg} | `{r['best_template']}` | **{r['verdict']}** |")
    lines += ["", "## 判定说明", "",
              "- **visual**：高精确率 + 高 lift，适合做视觉查询 → 进 `VISUAL`",
              "- **meta**：覆盖近乎全库、lift≈1，无区分度 → 进 `META_TAGS`",
              "- **weak**： borderline，建议人工看图复核后决定",
              "- **abstract**：语义抽象，SigLIP 检索不到，不要用作查询词",
              "- **skip**：正样本太少，指标不可信", ""]
    if meta.get("drift_assets"):
        lines += [f"> ⚠ 本次检测到 {meta['drift_assets']} 个资产标签投影漂移，"
                  f"建议先 `python scripts/resync_projection.py --apply` 再重跑。", ""]
    (out / "visual_tags.md").write_text("\n".join(lines), encoding="utf-8")

    snip = [
        "# 由 scripts/mine_visual_tags.py 自动生成，可直接粘贴到 annotate_vlm*.py",
        f"# node={meta.get('node_id')}  model={meta.get('model', 'merged')}",
        f"# generated_at={meta.get('generated_at')}",
        f"# 阈值: min_precision={args.min_precision} min_lift={args.min_lift} "
        f"meta_coverage={args.meta_coverage}",
        "",
        "META_TAGS = {",
    ]
    for t in meta_tags:
        snip.append(f'    "{t}",')
    snip += ["}", "", "VISUAL = ("]
    for t in visual:
        snip.append(f'    "{t}",')
    snip += [")", ""]
    if weak:
        snip += ["# ↓ 待人工复核（borderline），确认后再加入 VISUAL", "# WEAK_CANDIDATES = ("]
        for t in weak:
            snip.append(f'#     "{t}",')
        snip += ["# )", ""]
    (out / "visual_tags_snippet.py").write_text("\n".join(snip), encoding="utf-8")

    print(f"\n✓ 产物 → {out}")
    print("    visual_tags.json         完整指标")
    print("    visual_tags.md           人工复核报告")
    print("    visual_tags_snippet.py   可粘贴的 VISUAL / META_TAGS")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--top-k", type=int, default=50, help="ANN 行级召回深度")
    ap.add_argument("--top-n", type=int, default=10, help="资产级评估截断 N")
    ap.add_argument("--min-assets", type=int, default=2, help="标签最少覆盖资产数")
    ap.add_argument("--min-precision", type=float, default=0.6)
    ap.add_argument("--min-lift", type=float, default=1.5)
    ap.add_argument("--meta-coverage", type=float, default=0.8,
                    help="占比超过此值判为元标签")
    ap.add_argument("--source", choices=["all", "manual", "ai"], default="all")
    ap.add_argument("--media-type", choices=["image", "video", "all"], default="all")
    ap.add_argument("--template", action="append", default=[],
                    help='查询模板，可重复，如 "{tag}" / "a photo of {tag}"')
    ap.add_argument("--tags", nargs="+", default=[], help="只评估指定标签")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--with-margin", action="store_true",
                    help="额外算正负样本相似度差（需载入向量）")
    ap.add_argument("--out", type=Path, default=None)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--merge", nargs="+", default=[],
                    help="合并多份 visual_tags.json，产出保守共享词表")
    args = ap.parse_args()
    if not args.template:
        args.template = ["{tag}", "a photo of {tag}"]

    if args.merge:
        do_merge(args)
    else:
        do_mine(args)


if __name__ == "__main__":
    main()