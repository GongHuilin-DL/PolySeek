# scripts/repair_searchable.py
"""修复被误置为不可检索的资产，并同步 LanceDB 标量投影。
只处理文件真实存在的资产；孤立向量交给 cleanup_orphan_frames.py。
"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import argparse
from sqlalchemy import select

from app.core import graceful_exit as graceful
from app.infra.db import SessionLocal
from app.infra.lancedb_client import (
    connect, ensure_face_table, ensure_media_table, sync_projection_all,
)
from app.infra.models import Asset, AssetTag, Tag


def main():
    with graceful.script_guard():
        _run()


def _run():
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true", help="实际执行（默认只预览）")
    args = ap.parse_args()

    db = connect()
    tbl = ensure_media_table(db)
    ftbl = ensure_face_table(db)
    fixed = 0

    with SessionLocal() as s:
        candidates = s.execute(
            select(Asset).where(Asset.is_searchable == False)
        ).scalars().all()

        print(f"is_searchable=False 的资产: {len(candidates)}")
        for a in candidates:
            if not Path(a.file_path).is_file():
                print(f"  跳过（文件不存在）{Path(a.file_path).name}")
                continue

            tags = list(s.execute(
                select(Tag.name).join(AssetTag, AssetTag.tag_id == Tag.tag_id)
                .where(AssetTag.asset_id == a.asset_id)
            ).scalars().all())

            print(f"  {'修复' if args.apply else '待修复'} {a.asset_id[:8]} "
                  f"{Path(a.file_path).name} tags={tags}")

            if args.apply:
                a.is_searchable = True
                s.flush()
                s.refresh(a)          # 读回触发器结果
                s.commit()
                sync_projection_all(tbl, ftbl, a.asset_id, tags=tags, duration=a.duration,
                                    has_mosaic=bool(a.has_mosaic),
                                    is_searchable=bool(a.is_searchable))
                if a.is_searchable:
                    fixed += 1
                else:
                    print(f"    ⚠ 触发器仍置为 False，需检查 tags 规则")

    if args.apply:
        try:
            tbl.optimize()
        except Exception:
            pass
        print(f"\n✓ 修复 {fixed} 个资产，LanceDB 总计 {tbl.count_rows()} 行")
    else:
        print("\n（预览模式，加 --apply 实际执行）")


if __name__ == "__main__":
    main()