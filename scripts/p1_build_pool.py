# scripts/p1_build_pool.py
"""P1 候选池构建（TREC Pooling）：多配置召回取并集，等价组折叠。

关键约定：池配置必须覆盖后续调参的候选点，否则调参会偏向已判定项。
前置：uvicorn app.main:app --port 8000 已启动。
用法:
  python scripts/p1_build_pool.py --limit 3 --top-k 20
  python scripts/p1_build_pool.py --top-k 50 --pool-cap 120
"""
from __future__ import annotations

import sys
import os
import json
import base64
import argparse
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import httpx
from sqlalchemy import select

from app.infra.db import SessionLocal
from app.infra.models import Asset, AssetTag, Tag

BASE = "http://127.0.0.1:8000"
OUT = Path("data/eval/p1")

W_ALL = {"visual": 1, "semantic": 1, "filter": 1, "face": 1}
W_V = {"visual": 1, "semantic": 0, "filter": 0, "face": 0}
W_T = {"visual": 0, "semantic": 1, "filter": 0, "face": 0}
W_S = {"visual": 0, "semantic": 0, "filter": 1, "face": 0}
W_F = {"visual": 0, "semantic": 0, "filter": 0, "face": 1}
W_VT = {"visual": 1, "semantic": 1, "filter": 0, "face": 0}

CONFIGS = {
    # 基线四通道 + 单通道消融
    "all":      {"weights": W_ALL, "keep": {"text", "image", "face", "filters"}, "requires_any": ["text", "image", "face", "filters"]},
    "v":        {"weights": W_V, "keep": {"image", "filters"}, "requires_any": ["image"]},
    "tc":       {"weights": W_T, "keep": {"text", "filters"}, "requires_any": ["text"]},
    "ts":       {"weights": W_S, "keep": {"filters"}, "requires_any": ["filters"]},
    "f":        {"weights": W_F, "keep": {"face", "filters"}, "requires_any": ["face"]},
    # 融合候选点（提前纳入池，避免调参偏向未判定项）
    "v_tc":     {"weights": W_VT, "keep": {"text", "image", "filters"}, "requires_all": ["text", "image"], "requires_any": ["text", "image"]},
    "v_tc_k20": {"weights": W_VT, "rrf_k": 20, "keep": {"text", "image", "filters"}, "requires_all": ["text", "image"], "requires_any": ["text", "image"]},
    "v_tc_v2":  {"weights": {"visual": 2, "semantic": 1, "filter": 0, "face": 0}, "keep": {"text", "image", "filters"}, "requires_all": ["text", "image"], "requires_any": ["text", "image"]},
    "v_tc_t2":  {"weights": {"visual": 1, "semantic": 2, "filter": 0, "face": 0}, "keep": {"text", "image", "filters"}, "requires_all": ["text", "image"], "requires_any": ["text", "image"]},
    # 不限片段：让视频多片段进入池，扩大覆盖
    "all_nolim": {"weights": W_ALL, "per_asset_limit": 0, "keep": {"text", "image", "face", "filters"}, "requires_any": ["text", "image", "face", "filters"]},
}
DEFAULT_CONFIGS = "all,v,tc,ts,f,v_tc,v_tc_k20,v_tc_v2,v_tc_t2,all_nolim"


class DSU:
    def __init__(self):
        self.p = {}

    def find(self, x):
        self.p.setdefault(x, x)
        while self.p[x] != x:
            self.p[x] = self.p[self.p[x]]
            x = self.p[x]
        return x

    def union(self, a, b):
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            self.p[rb] = ra


def load_assets():
    with SessionLocal() as s:
        assets = list(s.execute(select(Asset)).scalars().all())
        rows = s.execute(select(AssetTag.asset_id, Tag.name)
                         .join(Tag, Tag.tag_id == AssetTag.tag_id)).all()
    tags = {}
    for aid, name in rows:
        tags.setdefault(aid, []).append(name)

    dsu, snap = DSU(), {}
    for a in assets:
        dsu.find(a.asset_id)
        try:
            p = os.path.normcase(str(Path(a.file_path).resolve()))
        except Exception:
            p = os.path.normcase(a.file_path or "")
        if p:
            dsu.union(a.asset_id, "path:" + p)
        if a.file_hash:
            dsu.union(a.asset_id, "hash:" + a.file_hash)
        snap[a.asset_id] = {
            "asset_id": a.asset_id, "media_type": a.media_type,
            "file_path": a.file_path, "title": a.title,
            "tags": sorted(tags.get(a.asset_id, [])),
            "resolution": a.resolution, "duration": a.duration,
        }
    groups = {aid: dsu.find(aid) for aid in snap}
    for aid in snap:
        snap[aid]["group_id"] = groups[aid]
    return snap, groups


def b64_of(path):
    return base64.b64encode(Path(path).read_bytes()).decode()


def resolve_path(q, key_id, key_path, snap):
    if q.get(key_path):
        return q[key_path]
    aid = q.get(key_id)
    if aid and aid in snap:
        return snap[aid]["file_path"]
    return None


def have_inputs(q, snap):
    have = set()
    if q.get("text"):
        have.add("text")
    if resolve_path(q, "image_asset_id", "image", snap):
        have.add("image")
    if resolve_path(q, "face_image_asset_id", "face_image", snap):
        have.add("face")
    if q.get("filters"):
        have.add("filters")
    return have


def applicable(have, cfg):
    need_all = set(cfg.get("requires_all", []))
    if need_all and not need_all <= have:
        return False
    return bool(have & set(cfg["requires_any"]))


def build_payload(q, cfg, snap, top_k, rrf_k, per_asset_limit):
    keep = cfg["keep"]
    p = {"top_k": top_k,
         "per_asset_limit": cfg.get("per_asset_limit", per_asset_limit),
         "fusion": {"weights": cfg["weights"], "rrf_k": cfg.get("rrf_k", rrf_k)}}
    if "text" in keep and q.get("text"):
        p["semantic_text"] = q["text"]
    if "image" in keep:
        ip = resolve_path(q, "image_asset_id", "image", snap)
        if ip:
            p["visual_image"] = b64_of(ip)
    if "face" in keep:
        fp = resolve_path(q, "face_image_asset_id", "face_image", snap)
        if fp:
            p["face_image"] = b64_of(fp)
    if "filters" in keep and q.get("filters"):
        p["filters"] = q["filters"]
    return p


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--queries", type=Path, default=OUT / "queries.jsonl")
    ap.add_argument("--top-k", type=int, default=50)
    ap.add_argument("--rrf-k", type=int, default=60)
    ap.add_argument("--per-asset-limit", type=int, default=1)
    ap.add_argument("--pool-cap", type=int, default=120, help="每查询池上限，按池频次优先")
    ap.add_argument("--configs", default=DEFAULT_CONFIGS)
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--no-save-runs", dest="save_runs", action="store_false", default=True)
    args = ap.parse_args()

    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "runs").mkdir(exist_ok=True)

    queries = [json.loads(l) for l in args.queries.read_text(encoding="utf-8").splitlines() if l.strip()]
    todo = [q["id"] for q in queries if q.get("todo")]
    if todo:
        print(f"⚠ {len(todo)} 条查询含 todo 未填写，将跳过: {todo[:10]}")
        queries = [q for q in queries if not q.get("todo")]
    if args.limit:
        queries = queries[:args.limit]
    names = [c.strip() for c in args.configs.split(",") if c.strip()]

    snap, groups = load_assets()
    (OUT / "assets.json").write_text(json.dumps(snap, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"资产 {len(snap)} → 等价组 {len(set(groups.values()))} | 查询 {len(queries)} | 配置 {names}\n")

    pool, errors = [], []
    with httpx.Client(timeout=180.0) as client:
        for qi, q in enumerate(queries, 1):
            qid, have = q["id"], have_inputs(q, snap)
            cand, used, sigs = {}, [], {}
            for name in names:
                cfg = CONFIGS[name]
                if not applicable(have, cfg):
                    continue
                payload = build_payload(q, cfg, snap, args.top_k, args.rrf_k, args.per_asset_limit)
                try:
                    r = client.post(f"{BASE}/api/search", json=payload)
                    if r.status_code != 200:
                        errors.append({"qid": qid, "cfg": name, "status": r.status_code, "detail": r.text[:300]})
                        print(f"  [{qid}/{name}] HTTP {r.status_code}")
                        continue
                    data = r.json()
                except Exception as e:
                    errors.append({"qid": qid, "cfg": name, "error": str(e)})
                    continue

                if args.save_runs:
                    meta = {k: ("<b64>" if k in ("visual_image", "face_image") else v) for k, v in payload.items()}
                    (OUT / "runs" / f"{qid}__{name}.json").write_text(
                        json.dumps({"payload_meta": meta, "response": data}, ensure_ascii=False), encoding="utf-8")

                ch_errs = [c for c in data.get("channels", []) if c.get("error")]
                if ch_errs:
                    errors.append({"qid": qid, "cfg": name, "channel_errors": ch_errs})
                    print(f"  [{qid}/{name}] ⚠ 通道故障，该配置作废: "
                          + "; ".join(f"{c['channel']}={str(c['error'])[:80]}" for c in ch_errs))
                    continue

                used.append(name)
                top10 = []
                for it in data.get("items", []):
                    aid = it["asset_id"]
                    gid = groups.get(aid, aid)
                    if len(top10) < 10 and gid not in top10:
                        top10.append(gid)
                    c = cand.setdefault(gid, {
                        "group_id": gid, "asset_ids": [], "pooled_by": {}, "best_rank": 10 ** 9,
                        "media_type": it["media_type"], "file_path": it.get("file_path"),
                        "title": it.get("title"), "tags": it.get("tags", []),
                    })
                    if aid not in c["asset_ids"]:
                        c["asset_ids"].append(aid)
                    c["pooled_by"][name] = min(c["pooled_by"].get(name, 10 ** 9), it["rank"])
                    c["best_rank"] = min(c["best_rank"], it["rank"])
                sigs[name] = tuple(top10)

            items = sorted(cand.values(), key=lambda c: (-len(c["pooled_by"]), c["best_rank"], c["group_id"]))
            truncated = len(items) > args.pool_cap
            items = items[:args.pool_cap]
            n_distinct = len(set(sigs.values()))
            pool.append({"id": qid, "kind": q.get("kind", "text"), "expect": q.get("expect", "some"),
                         "split": q.get("split", "dev"), "configs_used": used,
                         "n_distinct_top10": n_distinct, "degenerate": n_distinct <= 1,
                         "pool_truncated": truncated, "candidates": items})
            flag = " ⚠退化" if n_distinct <= 1 else ""
            print(f"[{qi}/{len(queries)}] {qid} kind={q.get('kind')} 池={len(items)} "
                  f"配置={len(used)} 异序={n_distinct}{flag}")

    (OUT / "pool.jsonl").write_text("\n".join(json.dumps(p, ensure_ascii=False) for p in pool) + "\n", encoding="utf-8")
    if errors:
        (OUT / "pool_errors.json").write_text(json.dumps(errors, ensure_ascii=False, indent=2), encoding="utf-8")

    sizes = [len(p["candidates"]) for p in pool]
    degen = [p["id"] for p in pool if p["degenerate"]]
    print(f"\n✓ 池 → {OUT / 'pool.jsonl'}")
    print(f"  查询 {len(pool)} | 候选总量 {sum(sizes)} | min/median/max = "
          f"{min(sizes)}/{sorted(sizes)[len(sizes)//2]}/{max(sizes)}")
    print(f"  退化查询 {len(degen)} 条（单通道，无法测融合增益）: {degen[:12]}")
    if errors:
        print(f"  ⚠ {len(errors)} 次失败 → {OUT / 'pool_errors.json'}")


if __name__ == "__main__":
    main()