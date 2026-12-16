# scripts/p1_refresh_tags.py
"""标注批准后刷新 tag 类查询：只替换 tag 类，保留其他查询与已填文本。"""
import sys
import json
import random
import argparse
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from collections import Counter
from sqlalchemy import select

from app.infra.db import SessionLocal
from app.infra.models import Asset, AssetTag, Tag


def match_count(sp, assets, tags):
    n = 0
    for a in assets:
        if sp.get("media_type") and a.media_type != sp["media_type"]:
            continue
        if sp.get("duration_gte") is not None and (a.duration or 0) < sp["duration_gte"]:
            continue
        if sp.get("duration_lte") is not None and (a.duration or 0) > sp["duration_lte"]:
            continue
        tg = set(tags.get(a.asset_id, []))
        if sp.get("tags_any") and not (tg & set(sp["tags_any"])):
            continue
        if sp.get("tags_all") and not set(sp["tags_all"]) <= tg:
            continue
        n += 1
    return n


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--queries", type=Path, default=Path("data/eval/p1/queries.jsonl"))
    ap.add_argument("--target", type=int, default=10)
    ap.add_argument("--seed", type=int, default=20261213)
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args()

    with SessionLocal() as s:
        assets = list(s.execute(select(Asset)).scalars().all())
        rows = s.execute(select(AssetTag.asset_id, Tag.name)
                         .join(Tag, Tag.tag_id == AssetTag.tag_id)).all()
    tags = {}
    for aid, name in rows:
        tags.setdefault(aid, []).append(name)
    counts = Counter(n for _, n in rows)
    print(f"标签种类 {len(counts)} | 分布(前20): {counts.most_common(20)}")

    cands = [{"tags_any": [t]} for t, c in counts.items() if 3 <= c <= 200]
    cands += [{"media_type": "video"}]
    for lo, hi in [(0, 8), (8, 15), (15, 30), (30, 999)]:
        cands.append({"media_type": "video", "duration_gte": lo, "duration_lte": hi})
    specs = [(sp, match_count(sp, assets, tags)) for sp in cands]
    specs = [(sp, c) for sp, c in specs if 3 <= c <= 200]
    random.Random(args.seed).shuffle(specs)
    specs = specs[:args.target]
    print(f"区分度合格规格 {len(specs)} 个（目标 {args.target}）")
    for sp, c in specs:
        print(f"  {sp} → 命中 {c}")

    queries = [json.loads(l) for l in args.queries.read_text(encoding="utf-8").splitlines() if l.strip()]
    keep = [q for q in queries if q.get("kind") != "tag"]
    maxn = max(int(q["id"][1:]) for q in queries)
    cut = max(1, int(round(len(specs) * 0.6)))
    new = []
    for i, (sp, c) in enumerate(specs):
        maxn += 1
        new.append({"id": f"q{maxn:03d}", "kind": "tag", "expect": "some",
                    "split": "dev" if i < cut else "test",
                    "filters": {**sp, "mode": "both"},
                    "notes": f"结构化查询，命中 {c} 个资产"})
    out = keep + new
    print(f"\n保留非 tag 查询 {len(keep)} | 新 tag 查询 {len(new)} | 合计 {len(out)}")
    if not args.apply:
        print("（预览模式，加 --apply 写入）")
        return
    args.queries.write_text("\n".join(json.dumps(q, ensure_ascii=False) for q in out) + "\n",
                            encoding="utf-8")
    print(f"✓ 已写入 {args.queries}")


if __name__ == "__main__":
    main()