# scripts/cleanup_orphan_frames.py
"""清理 LanceDB 中属于【已不在 SQLite】的资产向量行（默认交互确认，先预览）。

★ 本脚本只按 asset_id 差集处理向量行，**不 stat 本地原文件、不删任何 SQLite 资产/标签/
  建议，也不动磁盘文件**。本地原文件缺失（删除/移动/重命名）的数据默认保留。

用法:
  python scripts/cleanup_orphan_frames.py          # 预览 + 交互确认（输入 yes 才删）
"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from collections import Counter
from sqlalchemy import select

from app.core import graceful_exit as graceful
from app.infra.db import SessionLocal
from app.infra.models import Asset
from app.infra.lancedb_client import (
    connect, delete_where_in, ensure_media_table, sql_lit,
)


def main():
    with graceful.script_guard():
        _run()


def _run():
    with SessionLocal() as s:
        db_asset_ids = set(s.execute(select(Asset.asset_id)).scalars().all())

    print(f"DB 中资产数: {len(db_asset_ids)}")

    db = connect()
    tbl = ensure_media_table(db)
    # 只读 1 列计数，不再把 768 维向量整表读进 pandas，也不再对每个孤儿全表扫一次
    counts = Counter(r["asset_id"] for r in
                     tbl.to_lance().to_table(columns=["asset_id"]).to_pylist())

    print(f"LanceDB 中资产数: {len(counts)}")
    orphan_ids = sorted(set(counts) - db_asset_ids)

    if not orphan_ids:
        print("✓ 无孤立数据")
        return

    print(f"\n发现 {len(orphan_ids)} 个孤立资产:")
    for aid in orphan_ids:
        print(f"  {aid[:8]}... : {counts[aid]} 帧")

    try:
        confirm = input(f"\n确认删除这 {len(orphan_ids)} 个孤立资产的帧数据？(输入 yes 继续): ")
    except (EOFError, KeyboardInterrupt):
        print("\n已取消（原数据保持保留）")
        return
    if confirm.lower() != "yes":
        print("已取消")
        return

    graceful.checkpoint("cleanup_orphan_frames:before-delete")
    try:
        # 目标行集合与逐条 delete 完全一致，但不再为每个孤儿资产各提交一个 version
        delete_where_in(tbl, "asset_id", orphan_ids)
    except Exception:
        for aid in orphan_ids:
            tbl.delete(f"asset_id = {sql_lit(aid)}")
            graceful.checkpoint("cleanup_orphan_frames:asset")
    graceful.checkpoint("cleanup_orphan_frames:after-delete")
    print(f"✓ 已删除 {len(orphan_ids)} 个孤立资产的帧数据")

    print(f"\n✓ 清理完成，LanceDB 剩余 {tbl.count_rows()} 行")


if __name__ == "__main__":
    main()
