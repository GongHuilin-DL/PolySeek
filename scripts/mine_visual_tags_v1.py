# scripts/mine_visual_tags.py
"""视觉可验证标签挖掘（数据驱动）。

原理：对每个候选标签，用其文本嵌入在 media_vectors 中做真实检索，
若召回资产中有足够高比例真的带该标签（precision），则该标签"视觉可验证"。

产出：
  1. {data_dir}/eval/visual_tags.json —— 白名单 / 黑名单 / 全量明细
  2. 控制台排行榜 + 可直接粘贴进 annotate_vlm.py 的 VISUAL 元组

用法（跟随 MS_DATA_DIR 隔离）:
  set MS_DATA_DIR=data-a
  python scripts/mine_visual_tags.py
  python scripts/mine_visual_tags.py --min-freq 3 --top-k 20 --precision-threshold 0.3

调参示例（数据少时放宽频次、看更多结果）：
  python scripts/mine_visual_tags.py --min-freq 1 --top-k 15 --precision-threshold 0.25 --top-n-preview 50

输出解读
控制台会打印一张排行榜，核心是 precision 列：
  标签           频次   召回   命中   precision
  室内            12     15     11     0.733  ✓   ← 检索"室内"，73% 召回真的在室内
  长发             8     14      7     0.500  ✓
  亲密            13     16      1     0.063  ✗   ← 抽象词，召回的全不相关

✓ 白名单：视觉可验证，适合做检索词 / 评测查询。
✗ 黑名单：大概率是抽象概念（亲密、氛围、情感），SigLIP 无法用它定位图片。
脚本末尾会直接打印一段可粘贴的 VISUAL 元组，替换 annotate_vlm.py 里那个手写的 VISUAL 即可。
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import select

from app.core.config import settings
from app.core.embeddings import SigLIP2Embedder
from app.infra.db import SessionLocal
from app.infra.lancedb_client import connect, ensure_media_table
from app.infra.models import AssetTag, Tag


def get_text_embed_fn(embedder):
    """兼容不同命名的文本嵌入入口。"""
    for name in ("embed_text", "embed_query", "encode_text", "embed_caption"):
        fn = getattr(embedder, name, None)
        if callable(fn):
            return fn
    raise AttributeError(
        "SigLIP2Embedder 未找到文本嵌入方法"
        "（已尝试 embed_text / embed_query / encode_text / embed_caption）")


def load_asset_tags():
    """返回 (asset_id -> set(tags), tag -> 关联资产数)。"""
    asset_tags = defaultdict(set)
    tag_assets = defaultdict(set)
    with SessionLocal() as s:
        rows = s.execute(
            select(AssetTag.asset_id, Tag.name)
            .join(Tag, Tag.tag_id == AssetTag.tag_id)
        ).all()
    for aid, name in rows:
        asset_tags[aid].add(name)
        tag_assets[name].add(aid)
    tag_freq = {t: len(aids) for t, aids in tag_assets.items()}
    return asset_tags, tag_freq


def search_tag(tag, embed_fn, tbl, top_k, use_filter):
    """用标签文本做一次真实语义检索，返回召回行。"""
    vec = embed_fn(tag)
    q = tbl.search(list(vec), vector_column_name="vector").distance_type("cosine")
    if use_filter:
        q = q.where("is_searchable = true", prefilter=True)
    return q.limit(top_k).to_list()


def mine(args):
    print("=" * 64)
    print(f"  node_id   = {settings.node_id}")
    print(f"  meta.db   = {settings.sqlite_path}")
    print(f"  lancedb   = {settings.lancedb_dir}")
    print(f"  top_k={args.top_k}  min_freq={args.min_freq}  "
          f"threshold={args.precision_threshold}  filter={not args.no_filter}")
    print("=" * 64)

    asset_tags, tag_freq = load_asset_tags()
    if not tag_freq:
        print("✗ 库中没有任何标签，请先入库并标注（--tags 或 VLM 批准）。")
        sys.exit(1)

    candidates = sorted(
        (t for t, f in tag_freq.items() if f >= args.min_freq),
        key=lambda t: -tag_freq[t])
    if args.max_tags:
        candidates = candidates[: args.max_tags]
    print(f"候选标签 {len(candidates)} 个（频次 >= {args.min_freq}，总标签 {len(tag_freq)}）")
    if not candidates:
        print("✗ 没有满足频次要求的标签，可降低 --min-freq。")
        sys.exit(1)

    db = connect()
    tbl = ensure_media_table(db)
    embedder = SigLIP2Embedder(settings.siglip_model_id, settings.embed_device)
    embed_fn = get_text_embed_fn(embedder)

    use_filter = not args.no_filter
    details = []
    t0 = time.perf_counter()
    for i, tag in enumerate(candidates, 1):
        try:
            results = search_tag(tag, embed_fn, tbl, args.top_k, use_filter)
        except Exception as e:
            print(f"  [ERR] {tag}: {type(e).__name__}: {e}")
            continue
        # 按资产去重（视频多帧只算一个资产）
        asset_ids = list(dict.fromkeys(r["asset_id"] for r in results))
        hits = sum(1 for aid in asset_ids if tag in asset_tags.get(aid, set()))
        precision = hits / len(asset_ids) if asset_ids else 0.0
        details.append({
            "tag": tag,
            "freq": tag_freq[tag],
            "recalled_assets": len(asset_ids),
            "hit_assets": hits,
            "precision": round(precision, 4),
        })
        if i % 10 == 0 or i == len(candidates):
            el = time.perf_counter() - t0
            print(f"  {i}/{len(candidates)} | {el:.1f}s | {i / max(el, 1e-9):.1f} 标签/秒")

    whitelist = [d["tag"] for d in details if d["precision"] >= args.precision_threshold]
    blacklist = [d["tag"] for d in details if d["precision"] < args.precision_threshold]
    details.sort(key=lambda d: -d["precision"])   # 报告按精度排

    out = Path(args.output) if args.output else settings.data_dir / "eval" / "visual_tags.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    report = {
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "node_id": settings.node_id,
        "params": {
            "top_k": args.top_k, "min_freq": args.min_freq,
            "precision_threshold": args.precision_threshold,
            "filter_searchable": use_filter,
        },
        "total_tags": len(tag_freq),
        "evaluated": len(details),
        "whitelist": whitelist,
        "blacklist": blacklist,
        "details": details,
    }
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    print(f"\n{'=' * 64}")
    print(f"  结果：白名单 {len(whitelist)} | 黑名单 {len(blacklist)}")
    print(f"{'=' * 64}")
    print(f"\n  {'标签':14s} {'频次':>4s} {'召回':>4s} {'命中':>4s} {'precision':>9s}")
    for d in details[: args.top_n_preview]:
        mark = "✓" if d["precision"] >= args.precision_threshold else "✗"
        print(f"  {d['tag']:14s} {d['freq']:4d} {d['recalled_assets']:4d} "
              f"{d['hit_assets']:4d} {d['precision']:9.3f} {mark}")

    if whitelist:
        print(f"\n# 可直接粘贴到 annotate_vlm.py 的 VISUAL（{len(whitelist)} 个，按频次排序）：")
        print("VISUAL = (")
        for i in range(0, len(whitelist), 8):
            chunk = whitelist[i:i + 8]
            print("    " + ", ".join(f'"{t}"' for t in chunk) + ",")
        print(")")

    print(f"\n✓ 报告 → {out}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--top-k", type=int, default=20, help="每标签检索召回数")
    ap.add_argument("--min-freq", type=int, default=2, help="标签最低资产频次")
    ap.add_argument("--precision-threshold", type=float, default=0.3,
                    help="precision 白名单阈值")
    ap.add_argument("--max-tags", type=int, default=0, help="最多处理标签数（0=全部）")
    ap.add_argument("--no-filter", action="store_true", help="不加 is_searchable 过滤")
    ap.add_argument("--output", type=Path, default=None, help="输出 JSON 路径")
    ap.add_argument("--top-n-preview", type=int, default=30, help="控制台打印前 N 个")
    args = ap.parse_args()
    mine(args)


if __name__ == "__main__":
    main()