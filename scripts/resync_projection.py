# scripts/resync_projection.py
"""全量重同步 LanceDB 标量投影：以 SQLite 为权威源。

修复 SQLite.is_searchable=True 但 LanceDB=False 的单向漂移。
只改标量列（tags/duration/has_mosaic/is_searchable），向量原样回写，不重算嵌入；
media_vectors 与 face_vectors 两张表都同步（人脸通道同样受 base_where 约束）。
**不 stat 本地原文件、不删除任何行** —— 原文件缺失/移动/重命名的资产一律保留。

用法:
  python scripts/resync_projection.py            # 预览
  python scripts/resync_projection.py --apply    # 执行
"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import argparse
from collections import defaultdict
from sqlalchemy import select

from app.core import graceful_exit as graceful
from app.infra.db import SessionLocal
from app.infra.lancedb_client import (
    _sql_str_list, connect, ensure_face_table, ensure_media_table,
    maybe_optimize as maybe_optimize_tbl, maybe_reclaim, upsert_rows,
)
from app.infra.models import Asset, AssetTag, Tag


def main():
    with graceful.script_guard():
        _run()


def _resync_table(tbl, label: str, assets: dict, tags: dict, args) -> int:
    """对单张向量表做全量标量投影对账；返回回写行数。

    只读 6 个标量列（不拉 768/512 维向量），漂移检测严格比较含 tags 顺序，
    fixed_ids 分块读回全行（向量原样回写）后 upsert。与改造前 media 侧逐字段等价。
    """
    rows = tbl.to_lance().to_table(columns=[
        "vector_id", "asset_id", "tags", "duration", "has_mosaic",
        "is_searchable"]).to_pylist()
    print(f"{label} 行数: {len(rows)} | SQLite 资产数: {len(assets)}")

    drift, orphan_ids, fixed_ids, want_map = [], set(), [], {}
    for r in rows:
        a = assets.get(r["asset_id"])
        if a is None:
            orphan_ids.add(r["asset_id"])
            continue
        want = {
            "tags": sorted(tags.get(a.asset_id, [])),
            "duration": a.duration,
            "has_mosaic": bool(a.has_mosaic),
            "is_searchable": bool(a.is_searchable),
        }
        cur = {
            "tags": sorted(r.get("tags") or []),
            "duration": r.get("duration"),
            "has_mosaic": bool(r.get("has_mosaic")),
            "is_searchable": bool(r.get("is_searchable")),
        }
        if want != cur:
            drift.append((r["asset_id"], cur["is_searchable"], want["is_searchable"]))
            fixed_ids.append(r["vector_id"])
            want_map[r["vector_id"]] = want

    print(f"\n[{label}] 投影漂移行数: {len(drift)}")
    agg = defaultdict(int)
    for aid, c, w in drift:
        agg[(aid, c, w)] += 1
    for (aid, c, w), n in sorted(agg.items(), key=lambda x: -x[1])[:30]:
        print(f"  {aid[:8]} {n:3d} 行 | searchable {c} → {w} | {Path(assets[aid].file_path).name}")

    if orphan_ids:
        print(f"\n[{label}] 孤立向量资产: {len(orphan_ids)}（交给 cleanup_orphan_frames.py；本脚本不删）")

    lance_ids = {r["asset_id"] for r in rows}
    missing = [a for aid, a in assets.items() if aid not in lance_ids]
    print(f"[{label}] SQLite 有记录但无向量: {len(missing)}")
    for a in missing[:20]:
        print(f"  {a.asset_id[:8]} {a.media_type:5s} {Path(a.file_path).name}")

    if not args.apply:
        return 0

    n = 0
    if fixed_ids:
        for i in range(0, len(fixed_ids), args.batch):
            graceful.checkpoint("resync_projection:chunk")
            part = fixed_ids[i:i + args.batch]
            full = tbl.to_lance().to_table(
                filter=f"vector_id IN ({_sql_str_list(part)})").to_pylist()
            for r in full:
                want = want_map.get(r["vector_id"])
                if want is not None:
                    r.update(want)      # 与改造前同一份 want（向量原样回写）
            if full:
                upsert_rows(tbl, full)
                n += len(full)
        print(f"\n✓ [{label}] 已回写 {n} 行")
    return n


def _run():
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--batch", type=int, default=500)
    # A：巡检链路可显式跳过本脚本的 optimize，由收尾点统一整理（默认 False=现状）
    ap.add_argument("--no-optimize", action="store_true")
    ap.add_argument("--optimize-min-interval", type=float, default=0,
                    help="Q5-B 跨进程 optimize 时间窗秒数，0=现状")
    ap.add_argument("--final-reclaim", action="store_true",
                    help="末尾额外回收旧 data files（0=关闭，默认行为不变）")
    args = ap.parse_args()
    if args.no_optimize and args.optimize_min_interval:
        print(f"⚠ --no-optimize 已跳过末尾 optimize，"
              f"--optimize-min-interval {args.optimize_min_interval} 本次不生效（可省略该参数）")

    db = connect()
    tbl = ensure_media_table(db)
    ftbl = ensure_face_table(db)

    with SessionLocal() as s:
        assets = {a.asset_id: a for a in s.execute(select(Asset)).scalars().all()}
        tagrows = s.execute(select(AssetTag.asset_id, Tag.name)
                            .join(Tag, Tag.tag_id == AssetTag.tag_id)).all()
    tags = defaultdict(list)
    for aid, name in tagrows:
        tags[aid].append(name)

    _resync_table(tbl, "media_vectors", assets, tags, args)
    _resync_table(ftbl, "face_vectors", assets, tags, args)

    if not args.apply:
        print("\n（预览模式，加 --apply 执行修复）")
        return

    if not args.no_optimize:
        for t in (tbl, ftbl):
            if t is None:
                continue
            try:
                maybe_optimize_tbl(t, min_interval=args.optimize_min_interval)
            except Exception:
                pass
    if args.final_reclaim:
        for t in (tbl, ftbl):
            if t is None:
                continue
            r = maybe_reclaim(t, min_interval=0, print_skip=False)
            if r:
                print(f"  [FINAL-RECLAIM] {r.get('key')}: "
                      f"{'OK' if r.get('ok') else 'SKIP'} {r.get('detail', '')[:160]}")

    # Q3：分布统计只读 2 列，输出口径与 groupby 结果不变
    import pandas as pd
    dist = tbl.to_lance().to_table(columns=["media_type", "is_searchable"]).to_pylist()
    df = pd.DataFrame(dist, columns=["media_type", "is_searchable"])
    print("\n=== 修复后分布（media_vectors） ===")
    print(df.groupby(["media_type", "is_searchable"]).size().to_string())


if __name__ == "__main__":
    main()
