"""G12 基线评估：基于 queries.jsonl 计算 recall@k 和 MRR。
用法：python scripts/eval_recall.py [--top_k 10]
"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import asyncio
import base64
import json
import time

import httpx

from app.core.config import settings


def compute_metrics(results: list[dict], queries: list[dict]) -> dict:
    """计算 recall@k 和 MRR。"""
    recalls = []
    mrr_sum = 0.0
    mrr_count = 0
    
    for q, r in zip(queries, results):
        relevant = set(q["relevant"])
        if not relevant:
            continue  # 跳过负例
        
        retrieved = [item["asset_id"] for item in r["items"]]
        hits = len(set(retrieved) & relevant)
        recall = hits / len(relevant)
        recalls.append(recall)
        
        # MRR: 第一个相关结果的排名倒数
        for rank, aid in enumerate(retrieved, 1):
            if aid in relevant:
                mrr_sum += 1.0 / rank
                mrr_count += 1
                break
    
    avg_recall = sum(recalls) / len(recalls) if recalls else 0.0
    mrr = mrr_sum / mrr_count if mrr_count > 0 else 0.0
    
    return {
        "avg_recall": round(avg_recall, 4),
        "mrr": round(mrr, 4),
        "n_queries": len(recalls),
        "n_mrr": mrr_count
    }


async def run_query(client: httpx.AsyncClient, query: dict, top_k: int) -> dict:
    """执行单条查询。"""
    if query["query_type"] == "visual":
        payload = {"visual_image": query["query"], "top_k": top_k}
    elif query["query_type"] == "text":
        payload = {"semantic_text": query["query"], "top_k": top_k}
    elif query["query_type"] == "tag":
        payload = {"filters": {"tags_any": [query["query"]]}, "top_k": top_k}
    else:
        raise ValueError(f"未知查询类型: {query['query_type']}")
    
    r = await client.post(f"{settings.api_base_url}/api/search", json=payload)
    r.raise_for_status()
    return r.json()


async def main():
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--top_k", type=int, default=10)
    ap.add_argument("--queries", type=Path, default=Path("data/eval/queries.jsonl"))
    args = ap.parse_args()
    
    if not args.queries.exists():
        print(f"评估集不存在: {args.queries}")
        print("请先运行: python scripts/generate_eval_set.py")
        sys.exit(1)
    
    queries = [json.loads(line) for line in args.queries.read_text(encoding="utf-8").splitlines() if line.strip()]
    
    print(f"加载 {len(queries)} 条查询")
    print(f"评估参数: top_k={args.top_k}")
    print()
    
    results = []
    async with httpx.AsyncClient(timeout=120) as client:
        for i, q in enumerate(queries, 1):
            t0 = time.perf_counter()
            r = await run_query(client, q, args.top_k)
            elapsed = (time.perf_counter() - t0) * 1000
            
            relevant = set(q["relevant"])
            retrieved = [item["asset_id"] for item in r["items"]]
            hits = len(set(retrieved) & relevant)
            
            print(f"[{i}/{len(queries)}] {q['query_type']:6s} | "
                  f"hits={hits}/{len(relevant)} | "
                  f"recall={hits/max(len(relevant),1):.2f} | "
                  f"{elapsed:.0f}ms")
            
            results.append(r)
    
    metrics = compute_metrics(results, queries)
    
    print()
    print("=" * 60)
    print(f"平均 recall@{args.top_k}: {metrics['avg_recall']:.4f}")
    print(f"MRR: {metrics['mrr']:.4f}")
    print(f"有效查询数: {metrics['n_queries']}")
    print("=" * 60)
    
    # 保存结果
    outdir = Path("data/eval")
    outdir.mkdir(parents=True, exist_ok=True)
    (outdir / "metrics.json").write_text(json.dumps(metrics, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n指标已保存 → {outdir / 'metrics.json'}")


if __name__ == "__main__":
    asyncio.run(main())