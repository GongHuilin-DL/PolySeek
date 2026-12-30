# scripts/purge_assets_by_path.py
"""按路径片段批量下架资产（默认 dry-run，必须显式 --apply）。

用法:
    python scripts/purge_assets_by_path.py --contains cache            # 预览
    python scripts/purge_assets_by_path.py --contains cache --apply    # 执行
    python scripts/purge_assets_by_path.py --contains cache --policy index_file  # 连文件删(危险)

policy:
    index_only （默认）删向量+人脸+DB行，保留磁盘文件 —— 推荐
    soft       只置 is_searchable=False，全部保留，可恢复
    index_file 连磁盘文件一起删 —— 会破坏原始爬虫数据，慎用
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import select

from app.core.config import settings
from app.infra.db import SessionLocal
from app.infra.lancedb_client import connect, ensure_face_table, ensure_media_table
from app.infra.models import Asset
from app.modules.admin.service import delete_asset


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--contains", action="append", required=True,
                    help="路径片段（大小写不敏感），可重复，任一命中即选中")
    ap.add_argument("--policy", choices=["soft", "index_only", "index_file"],
                    default="index_only")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args()

    needles = [n.lower().replace("\\", "/") for n in args.contains]
    with SessionLocal() as s:
        rows = s.execute(select(Asset.asset_id, Asset.file_path, Asset.media_type)).all()

    hits = [(aid, fp, mt) for aid, fp, mt in rows
            if any(n in fp.replace("\\", "/").lower() for n in needles)]
    if args.limit:
        hits = hits[: args.limit]

    print("=" * 72)
    print(f"  node_id={settings.node_id}  data_dir={settings.data_dir}")
    print(f"  匹配片段={needles}  policy={args.policy}")
    print(f"  DB 总资产 {len(rows)} → 命中 {len(hits)}")
    print("=" * 72)
    for aid, fp, mt in hits[:15]:
        print(f"  {aid[:8]}  [{mt}]  {fp}")
    if len(hits) > 15:
        print(f"  ... 还有 {len(hits) - 15} 条")

    if not hits:
        return
    if not args.apply:
        print("\n（预览模式，加 --apply 实际执行）")
        return
    if args.policy == "index_file":
        print("\n⚠ index_file 会删除磁盘原始文件，不可恢复！")
        if input("输入 DELETE 确认: ").strip() != "DELETE":
            print("已取消")
            return

    db = connect()
    media_tbl = ensure_media_table(db)
    face_tbl = ensure_face_table(db, settings.face_dim)
    ok = err = 0
    for i, (aid, fp, _mt) in enumerate(hits, 1):
        try:
            delete_asset(SessionLocal, media_tbl, aid, args.policy,
                         "purge_script", face_tbl)
            ok += 1
        except Exception as e:
            err += 1
            print(f"  [ERR] {aid[:8]}: {type(e).__name__}: {e}")
        if i % 200 == 0:
            print(f"  {i}/{len(hits)}  ok={ok} err={err}")
    print(f"\n完成: 成功 {ok}, 失败 {err}")
    print("下一步: python scripts/rebuild_indexes.py && python scripts/doctor.py")


if __name__ == "__main__":
    main()