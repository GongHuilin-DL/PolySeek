# scripts/cleanup_orphan_assets.py
"""列出【本地原文件缺失】的僵尸资产；仅在显式 --apply 时才清理。

★ 硬约束：整理/巡检时对于本地原文件缺失（删除、移动、重命名、外置盘掉线等）
  的数据**默认保留** —— 本脚本不带 --apply 时只做只读预览，不删任何数据。
  确需清理必须显式 --apply，并会同步删除 media_vectors / face_vectors 两表向量行，
  避免留下 F 通道仍可召回的幽灵人脸向量。磁盘文件永远不动。

用法:
  python scripts/cleanup_orphan_assets.py            # 只读预览（默认保留）
  python scripts/cleanup_orphan_assets.py --apply   # 显式清理
"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import argparse
from sqlalchemy import select

from app.core import graceful_exit as graceful
from app.infra.db import SessionLocal
from app.infra.lancedb_client import (
    connect, ensure_face_table, ensure_media_table,
    purge_vectors_for_assets, restore_purged_vectors,
)
from app.infra.models import Asset, AssetTag, Face, AnnotationSuggestion


def main():
    with graceful.script_guard():
        _run()


def _run():
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true",
                    help="显式确认清理；不带则只预览，原文件缺失数据一律保留")
    args = ap.parse_args()

    with SessionLocal() as s:
        assets = s.execute(select(Asset)).scalars().all()
        orphans = [a for a in assets if not Path(a.file_path).is_file()]

        print(f"找到 {len(orphans)} 个本地原文件缺失的资产（DB/标签/建议/向量均未改动）")
        if not orphans:
            print("无需清理")
            return

        print("\n前 10 个:")
        for a in orphans[:10]:
            print(f"  - {a.asset_id[:8]}... {a.file_path}")
        if len(orphans) > 10:
            print(f"  ... 还有 {len(orphans) - 10} 个")

        if not args.apply:
            print(f"\n★ 默认保留这 {len(orphans)} 个资产（可能只是删除/移动/重命名/外置盘临时掉线）。")
            print("  确需清理请显式运行: python scripts/cleanup_orphan_assets.py --apply")
            return

        ids = [a.asset_id for a in orphans]
        db = connect()
        tbl, ftbl = ensure_media_table(db), ensure_face_table(db)
        # 一致性协议：备份 → 删两张表向量 → SQLite 级联删除并 commit → 失败补偿写回。
        # 改造前是「先 commit 再删向量且吞掉失败」，一旦向量删除失败就留下
        # F 通道仍可召回的幽灵人脸向量，且 SQLite 记录已删、重跑无法自愈。
        backup = purge_vectors_for_assets((tbl, ftbl), ids)
        for aid in ids:
            s.query(AssetTag).filter(AssetTag.asset_id == aid).delete()
            s.query(Face).filter(Face.asset_id == aid).delete()
            s.query(AnnotationSuggestion).filter(AnnotationSuggestion.asset_id == aid).delete()
            a = s.get(Asset, aid)
            if a is not None:
                s.delete(a)
        try:
            s.commit()
        except Exception:
            restore_purged_vectors(backup)
            raise
    print(f"\n✓ 已删除 {len(ids)} 个资产及其关联数据（含两张向量表），磁盘文件未动")


if __name__ == "__main__":
    main()
