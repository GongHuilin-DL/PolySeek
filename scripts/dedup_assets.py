# scripts/dedup_assets.py
"""合并重复资产：resolve 后指向同一真实文件的记录只保留一条。
保留优先级：有向量 > 有 file_hash > 创建最早。
删除其余资产及其标签/人脸/建议/LanceDB 向量行。**不动磁盘文件**。
用法:
  python scripts/dedup_assets.py
  python scripts/dedup_assets.py --apply
"""
import sys
import os
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import argparse
from collections import defaultdict
from sqlalchemy import select

from app.infra.db import SessionLocal
from app.infra.lancedb_client import connect, ensure_media_table, sql_lit
from app.infra.models import AnnotationSuggestion, Asset, AssetTag, Face


def norm(p: str) -> str:
    try:
        return os.path.normcase(str(Path(p).resolve()))
    except Exception:
        return os.path.normcase(p or "")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args()

    tbl = ensure_media_table(connect())
    vec = tbl.to_pandas().groupby("asset_id").size().to_dict()

    with SessionLocal() as s:
        assets = list(s.execute(select(Asset)).scalars().all())
        groups = defaultdict(list)
        for a in assets:
            groups[norm(a.file_path)].append(a)

        dups = {k: v for k, v in groups.items() if len(v) > 1}
        print(f"资产总数 {len(assets)} | 唯一文件 {len(groups)} | 重复组 {len(dups)}")

        to_delete = []
        for k, group in dups.items():
            group.sort(key=lambda a: (vec.get(a.asset_id, 0) > 0,
                                      bool(a.file_hash),
                                      a.created_at or ""), reverse=True)
            keep, rest = group[0], group[1:]
            print(f"\n{Path(k).name}")
            print(f"  保留 {keep.asset_id[:8]} vec={vec.get(keep.asset_id, 0):3d} "
                  f"hash={'Y' if keep.file_hash else 'N'} {keep.file_path}")
            for a in rest:
                print(f"  删除 {a.asset_id[:8]} vec={vec.get(a.asset_id, 0):3d} "
                      f"hash={'Y' if a.file_hash else 'N'} {a.file_path}")
                to_delete.append(a.asset_id)

        no_vec = [a for a in assets if vec.get(a.asset_id, 0) == 0]
        print(f"\n无向量资产 {len(no_vec)}（交给 probe_media.py 体检）")

        if not args.apply:
            print(f"\n（预览）将删除 {len(to_delete)} 条重复资产，加 --apply 执行")
            return

        for aid in to_delete:
            s.query(AssetTag).filter(AssetTag.asset_id == aid).delete()
            s.query(Face).filter(Face.asset_id == aid).delete()
            s.query(AnnotationSuggestion).filter(AnnotationSuggestion.asset_id == aid).delete()
            a = s.get(Asset, aid)
            if a is not None:
                s.delete(a)
            try:
                tbl.delete(f"asset_id = {sql_lit(aid)}")
            except Exception:
                pass
        s.commit()
        try:
            tbl.optimize()
        except Exception:
            pass
        print(f"\n✓ 已删除 {len(to_delete)} 条重复资产 | LanceDB 剩余 {tbl.count_rows()} 行")


if __name__ == "__main__":
    main()