# scripts/build_indexes.py
"""构建 LanceDB 向量索引和标量索引。"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import argparse
import time

from app.infra.lancedb_client import connect, ensure_media_table


def build_vector_index(tbl, nlist: int = 256, m: int = 16):
    """构建 IVF_PQ 向量索引（使用新 API）。"""
    print(f"构建 IVF_PQ 向量索引 (nlist={nlist}, m={m})...")
    t0 = time.perf_counter()
    
    try:
        # 新 API（LanceDB 0.25.0+）
        from lance.index import IvfPq
        config = IvfPq(distance_type="cosine", num_partitions=nlist, num_sub_vectors=m)
        tbl.create_index("vector", config=config)
    except (ImportError, AttributeError):
        # 旧 API 回退
        tbl.create_index(
            metric="cosine",
            num_partitions=nlist,
            num_sub_vectors=m,
            index_type="IVF_PQ",
        )
    
    elapsed = time.perf_counter() - t0
    print(f"✓ 向量索引构建完成 ({elapsed:.2f}s)")


def build_scalar_indexes(tbl):
    """构建标量索引（使用新 API）。"""
    print("构建标量索引...")
    
    indexes = [
        ("asset_id", "BTREE"),
        ("node_id", "BTREE"),
        ("media_type", "BITMAP"),
        ("is_searchable", "BITMAP"),
        ("has_mosaic", "BITMAP"),
        ("tags", "LABEL_LIST"),
    ]
    
    for col, idx_type in indexes:
        print(f"  - {col} ({idx_type})...")
        try:
            # 新 API（LanceDB 0.25.0+）
            from lance.index import BTree, Bitmap, LabelList
            config_map = {
                "BTREE": BTree(),
                "BITMAP": Bitmap(),
                "LABEL_LIST": LabelList(),
            }
            tbl.create_index(col, config=config_map[idx_type])
            print("    ✓ 完成")
        except (ImportError, AttributeError):
            # 旧 API 回退
            try:
                tbl.create_scalar_index(col, index_type=idx_type)
                print("    ✓ 完成")
            except Exception as e:
                print(f"    ⚠ 跳过: {e}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--vector", action="store_true", help="只构建向量索引")
    ap.add_argument("--scalar", action="store_true", help="只构建标量索引")
    ap.add_argument("--nlist", type=int, default=256, help="IVF 聚类中心数")
    ap.add_argument("--m", type=int, default=16, help="PQ 子空间数")
    args = ap.parse_args()
    
    db = connect()
    tbl = ensure_media_table(db)
    
    row_count = tbl.count_rows()
    print(f"media_vectors 行数: {row_count}")
    
    if row_count == 0:
        print("表为空，跳过索引构建")
        return
    
    if not args.vector and not args.scalar:
        args.vector = True
        args.scalar = True
    
    if args.vector:
        if row_count < args.nlist:
            print(f"⚠ 数据量不足 ({row_count} < {args.nlist})，调整 nlist={row_count // 2}")
            args.nlist = max(16, row_count // 2)
        build_vector_index(tbl, nlist=args.nlist, m=args.m)
    
    if args.scalar:
        build_scalar_indexes(tbl)
    
    print("\n✓ 索引构建完成")


if __name__ == "__main__":
    main()