# scripts/drop_indexes.py
"""删除 LanceDB 索引（用于性能对比测试）。"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.infra.lancedb_client import connect, ensure_media_table


def main():
    db = connect()
    tbl = ensure_media_table(db)
    
    print("删除所有索引...")
    
    # LanceDB 没有直接的 drop_index API，需要重建表
    # 这里提供手动方案：导出数据 → 删除表 → 重建表 → 导入数据
    
    print("⚠ LanceDB 不支持直接删除索引")
    print("建议方案：")
    print("  1. 导出数据: python -c \"import pandas as pd; from app.infra.lancedb_client import connect, ensure_media_table; df = ensure_media_table(connect()).to_pandas(); df.to_parquet('data/eval/media_vectors_backup.parquet')\"")
    print("  2. 删除 LanceDB 目录: Remove-Item -Recurse data/lancedb")
    print("  3. 重新运行 ingest: python scripts/ingest.py data/samples --tags 测试")
    print("  4. 测试无索引性能: python scripts/bench_search.py")
    print("  5. 重建索引: python scripts/build_indexes.py")
    print("  6. 测试有索引性能: python scripts/bench_search.py")


if __name__ == "__main__":
    main()