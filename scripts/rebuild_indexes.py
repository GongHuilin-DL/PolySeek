# scripts/rebuild_indexes.py
"""删除过期向量索引，重建标量索引。
数据 < 5 万行时不建 IVF_PQ（暴力检索更快更准）；超过后再重建。
每次大批量入库后建议运行一次。"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.infra.lancedb_client import connect, ensure_media_table, ensure_scalar_indexes


def main():
    tbl = ensure_media_table(connect())
    print(f"media_vectors 行数: {tbl.count_rows()}")

    try:
        indices = tbl.list_indices()
    except Exception:
        indices = []

    for idx in indices:
        name = idx.get("name") if isinstance(idx, dict) else getattr(idx, "name", None)
        if not name:
            continue
        try:
            tbl.drop_index(name)
            print(f"✓ 已删除索引: {name}")
        except Exception as e:
            print(f"⚠ 删除 {name} 失败: {e}")

    ensure_scalar_indexes(tbl)
    print("✓ 标量索引已重建")

    try:
        tbl.optimize()
        print("✓ 表已 optimize（合并碎片）")
    except Exception as e:
        print(f"⚠ optimize 跳过: {e}")

    print("\n完成。当前规模走向量暴力检索 + 标量 prefilter，排序恢复精确。")


if __name__ == "__main__":
    main()