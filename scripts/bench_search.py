# scripts/bench_search.py
"""对比索引前后的检索性能。
用法：
  python scripts/bench_search.py              # 运行基准测试
  python scripts/bench_search.py --queries 100  # 测试 100 次查询
"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import argparse
import random
import time

import numpy as np
from sqlalchemy import select

from app.core.embeddings import SigLIP2Embedder
from app.infra.db import SessionLocal
from app.infra.lancedb_client import LanceVectorIndex, connect, ensure_media_table
from app.infra.models import Asset


def get_random_vectors(n: int, dim: int = 768) -> list:
    """生成随机查询向量。"""
    return [np.random.randn(dim).astype(np.float32) for _ in range(n)]


def bench_vector_search(index: LanceVectorIndex, queries: list, top_k: int = 10) -> dict:
    """测试向量搜索性能。"""
    times = []
    for vec in queries:
        t0 = time.perf_counter()
        results = index.search(vec, where="", limit=top_k)
        elapsed = (time.perf_counter() - t0) * 1000
        times.append(elapsed)
    
    return {
        "avg_ms": sum(times) / len(times),
        "p50_ms": sorted(times)[len(times) // 2],
        "p95_ms": sorted(times)[int(len(times) * 0.95)],
        "p99_ms": sorted(times)[int(len(times) * 0.99)],
        "total_ms": sum(times),
    }


def bench_filtered_search(index: LanceVectorIndex, queries: list, top_k: int = 10) -> dict:
    """测试带过滤条件的搜索性能。"""
    times = []
    for vec in queries:
        t0 = time.perf_counter()
        results = index.search(vec, where="is_searchable = true", limit=top_k)
        elapsed = (time.perf_counter() - t0) * 1000
        times.append(elapsed)
    
    return {
        "avg_ms": sum(times) / len(times),
        "p50_ms": sorted(times)[len(times) // 2],
        "p95_ms": sorted(times)[int(len(times) * 0.95)],
        "p99_ms": sorted(times)[int(len(times) * 0.99)],
        "total_ms": sum(times),
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--queries", type=int, default=50, help="查询次数")
    ap.add_argument("--top_k", type=int, default=10, help="返回数量")
    args = ap.parse_args()
    
    print(f"基准测试参数: queries={args.queries}, top_k={args.top_k}")
    print()
    
    # 生成随机查询向量
    print("生成随机查询向量...")
    queries = get_random_vectors(args.queries)
    
    # 连接 LanceDB
    db = connect()
    tbl = ensure_media_table(db)
    index = LanceVectorIndex(tbl)
    
    row_count = tbl.count_rows()
    print(f"media_vectors 行数: {row_count}")
    print()
    
    # 测试向量搜索
    print("测试向量搜索（无过滤）...")
    vec_stats = bench_vector_search(index, queries, args.top_k)
    print(f"  平均延迟: {vec_stats['avg_ms']:.2f} ms")
    print(f"  P50 延迟: {vec_stats['p50_ms']:.2f} ms")
    print(f"  P95 延迟: {vec_stats['p95_ms']:.2f} ms")
    print(f"  P99 延迟: {vec_stats['p99_ms']:.2f} ms")
    print()
    
    # 测试带过滤的搜索
    print("测试向量搜索（is_searchable=true）...")
    filter_stats = bench_filtered_search(index, queries, args.top_k)
    print(f"  平均延迟: {filter_stats['avg_ms']:.2f} ms")
    print(f"  P50 延迟: {filter_stats['p50_ms']:.2f} ms")
    print(f"  P95 延迟: {filter_stats['p95_ms']:.2f} ms")
    print(f"  P99 延迟: {filter_stats['p99_ms']:.2f} ms")
    print()
    
    # 保存结果
    import json
    results = {
        "vector_search": vec_stats,
        "filtered_search": filter_stats,
        "row_count": row_count,
        "queries": args.queries,
        "top_k": args.top_k,
    }
    
    outpath = Path("data/eval/bench_results.json")
    outpath.parent.mkdir(parents=True, exist_ok=True)
    outpath.write_text(json.dumps(results, indent=2), encoding="utf-8")
    print(f"结果已保存 → {outpath}")


if __name__ == "__main__":
    main()