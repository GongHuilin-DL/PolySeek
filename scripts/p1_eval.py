# scripts/p1_eval.py
"""P1 检索质量基线评估：计算指标、四通道消融、负例统计、显著性检验。
用法:
  python scripts/p1_eval.py
  python scripts/p1_eval.py --split test
"""
import sys
import json
import argparse
from pathlib import Path
from collections import defaultdict
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.eval.metrics import (recall_at_k, rr_at_k, ndcg_at_k, bpref,
                               judged_coverage, mean, paired_bootstrap)

P1 = Path("data/eval/p1")
CONFIGS = ["all", "v", "tc", "ts", "f"]
CONFIG_NAMES = {"all": "全通道融合", "v": "V(视觉)", "tc": "T-c(语义)", "ts": "T-s(标签)", "f": "F(人脸)"}

def load_jsonl(p: Path):
    if not p.exists(): return []
    return [json.loads(l) for l in p.read_text(encoding="utf-8").splitlines() if l.strip()]

def get_ranked_groups(run_file: Path, a2g: dict) -> list:
    if not run_file.exists(): return []
    try:
        data = json.loads(run_file.read_text(encoding="utf-8"))
        items = data.get("response", {}).get("items", [])
        seen, ranked = set(), []
        for it in items:
            gid = a2g.get(it["asset_id"])
            if gid and gid not in seen:
                seen.add(gid)
                ranked.append(gid)
        return ranked
    except Exception:
        return []

def eval_query(qid: str, ranked: list, qrels: dict, q_info: dict) -> dict:
    rels = qrels.get(qid, {})
    rel_set = {gid for gid, g in rels.items() if g >= 2}
    judged = set(rels.keys())
    ideal_rels = list(rels.values())
    
    if q_info.get("expect") == "none":
        top5 = ranked[:5]
        fp = sum(1 for gid in top5 if rels.get(gid, 0) >= 1)
        return {"is_neg": True, "fp_top5": fp}
    
    return {
        "is_neg": False,
        "recall@10": recall_at_k(ranked, rel_set, 10),
        "mrr": rr_at_k(ranked, rel_set, 10),
        "ndcg@10": ndcg_at_k([rels.get(g, 0) for g in ranked], ideal_rels, 10),
        "bpref": bpref([g for g in ranked if g in judged], rel_set, {g for g in judged if rels[g] < 2}),
        "judged_cov@10": judged_coverage(ranked, judged, 10),
    }

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--split", choices=["all", "dev", "test"], default="all")
    args = ap.parse_args()

    queries = {q["id"]: q for q in load_jsonl(P1 / "queries.jsonl")}
    qrels_raw = load_jsonl(P1 / "qrels.jsonl")
    qrels = defaultdict(dict)
    for r in qrels_raw: qrels[r["query_id"]][r["group_id"]] = r["grade"]
    
    assets = json.loads((P1 / "assets.json").read_text(encoding="utf-8"))
    a2g = {aid: a["group_id"] for aid, a in assets.items()}

    target_qs = {qid: q for qid, q in queries.items() if args.split == "all" or q.get("split") == args.split}
    if not target_qs:
        print(f"✗ 未找到 split={args.split} 的查询"); return

    print(f"=== P1 检索质量评估 (split={args.split}, 查询数={len(target_qs)}) ===\n")
    
    results = {cfg: {"pos": [], "neg": []} for cfg in CONFIGS}
    
    for qid, q in target_qs.items():
        for cfg in CONFIGS:
            run_file = P1 / "runs" / f"{qid}__{cfg}.json"
            ranked = get_ranked_groups(run_file, a2g)
            metrics = eval_query(qid, ranked, qrels, q)
            if metrics["is_neg"]:
                results[cfg]["neg"].append(metrics)
            else:
                results[cfg]["pos"].append(metrics)

    # 打印表格
    print(f"{'配置':<12} | {'查询数':<6} | {'Recall@10':<10} | {'MRR':<8} | {'nDCG@10':<8} | {'bpref':<8} | {'Coverage':<8}")
    print("-" * 80)
    
    all_ndcg = []
    best_single_ndcg = []
    
    for cfg in CONFIGS:
        pos = results[cfg]["pos"]
        if not pos:
            print(f"{CONFIG_NAMES[cfg]:<12} | {'0':<6} | {'N/A':<10} | {'N/A':<8} | {'N/A':<8} | {'N/A':<8} | {'N/A':<8}")
            continue
            
        r10 = mean([m["recall@10"] for m in pos])
        mrr = mean([m["mrr"] for m in pos])
        ndcg = mean([m["ndcg@10"] for m in pos])
        bp = mean([m["bpref"] for m in pos])
        cov = mean([m["judged_cov@10"] for m in pos])
        
        print(f"{CONFIG_NAMES[cfg]:<12} | {len(pos):<6} | {r10 or 0:.4f}     | {mrr or 0:.4f}  | {ndcg or 0:.4f}  | {bp or 0:.4f}  | {cov or 0:.4f} ")
        
        if cfg == "all":
            all_ndcg = [m["ndcg@10"] for m in pos if m["ndcg@10"] is not None]
        elif cfg in ["v", "tc", "ts", "f"]:
            best_single_ndcg.append([m["ndcg@10"] for m in pos if m["ndcg@10"] is not None])

    # 负例统计
    print("\n=== 负例 (Negative) 误召统计 (Top5) ===")
    for cfg in CONFIGS:
        negs = results[cfg]["neg"]
        if not negs: continue
        total_fp = sum(m["fp_top5"] for m in negs)
        print(f"{CONFIG_NAMES[cfg]:<12}: {len(negs)} 个负例查询, Top5 中共出现 {total_fp} 个误召 (平均 {total_fp/len(negs):.2f} 个/查询)")

    # 显著性检验 (G2 门禁)
    if all_ndcg and best_single_ndcg:
        # 找出表现最好的单通道
        best_single_idx = max(range(len(best_single_ndcg)), key=lambda i: mean(best_single_ndcg[i]) or 0)
        best_single_vals = best_single_ndcg[best_single_idx]
        best_cfg_name = CONFIG_NAMES[["v", "tc", "ts", "f"][best_single_idx]]
        
        # 对齐长度计算差值
        min_len = min(len(all_ndcg), len(best_single_vals))
        deltas = [all_ndcg[i] - best_single_vals[i] for i in range(min_len)]
        
        bs = paired_bootstrap(deltas)
        if bs:
            print(f"\n=== 融合增益显著性检验 (G2 门禁) ===")
            print(f"对比: [全通道融合] vs [最佳单通道: {best_cfg_name}]")
            print(f"nDCG@10 平均提升: {bs['mean']:.4f}")
            print(f"95% CI: [{bs['ci95_low']:.4f}, {bs['ci95_high']:.4f}]")
            print(f"近似 p-value: {bs['p_approx']:.4f}")
            if bs['ci95_low'] > 0 and bs['p_approx'] < 0.05:
                print("✅ 结论: 融合增益显著！(CI 下界 > 0 且 p < 0.05)")
            else:
                print("⚠️ 结论: 融合增益不显著 (可能样本量不足或单通道已足够强)")

    # 保存报告
    report_dir = P1 / "reports"
    report_dir.mkdir(exist_ok=True)
    report_file = report_dir / f"eval_{args.split}.json"
    report_file.write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n✓ 详细报告已保存至 {report_file}")

if __name__ == "__main__":
    main()