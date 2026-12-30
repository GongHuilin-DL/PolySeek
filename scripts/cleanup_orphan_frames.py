# scripts/cleanup_orphan_frames.py
"""清理 LanceDB 中属于已删除 asset 的孤立帧数据。"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import select
from app.infra.db import SessionLocal
from app.infra.models import Asset
from app.infra.lancedb_client import connect, ensure_media_table, sql_lit


def main():
    # 1. 获取 DB 中所有 asset_id
    with SessionLocal() as s:
        db_asset_ids = set(s.execute(select(Asset.asset_id)).scalars().all())
    
    print(f"DB 中资产数: {len(db_asset_ids)}")
    
    # 2. 获取 LanceDB 中所有 asset_id
    db = connect()
    tbl = ensure_media_table(db)
    df = tbl.to_pandas()
    lancedb_asset_ids = set(df["asset_id"].unique())
    
    print(f"LanceDB 中资产数: {len(lancedb_asset_ids)}")
    
    # 3. 找出孤立数据（LanceDB 有但 DB 没有）
    orphan_ids = lancedb_asset_ids - db_asset_ids
    
    if not orphan_ids:
        print("✓ 无孤立数据")
        return
    
    print(f"\n发现 {len(orphan_ids)} 个孤立资产:")
    for aid in orphan_ids:
        n_frames = len(df[df["asset_id"] == aid])
        print(f"  {aid[:8]}... : {n_frames} 帧")
    
    # 4. 确认删除
    confirm = input(f"\n确认删除这 {len(orphan_ids)} 个孤立资产的帧数据？(输入 yes 继续): ")
    if confirm.lower() != "yes":
        print("已取消")
        return
    
    # 5. 删除孤立数据
    for aid in orphan_ids:
        tbl.delete(f"asset_id = {sql_lit(aid)}")
        print(f"✓ 已删除 {aid[:8]}...")
    
    print(f"\n✓ 清理完成，LanceDB 剩余 {tbl.count_rows()} 行")


if __name__ == "__main__":
    main()