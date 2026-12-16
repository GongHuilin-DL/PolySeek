# app/eval/metrics.py
"""P1 检索质量指标（纯函数，仅依赖标准库，可离线单测）。

约定：
- 所有指标在 **等价组 group_id** 粒度计算，ranked 列表须已保序去重。
- 相关性分级 0..3；recall/MRR/AP 用 min_rel 二值化（默认 2），nDCG 用分级增益。
- 无相关资产的查询（负例）返回 None，由上层剔除出均值，单独统计。
"""
from __future__ import annotations

import math
import random
from typing import Sequence


def gain(rel: int) -> float:
    """nDCG 指数增益 2^rel - 1。"""
    return float(2 ** int(rel) - 1)


def dcg(gains: Sequence[float]) -> float:
    return sum(g / math.log2(i + 2) for i, g in enumerate(gains))


def collapse(seq):
    """保序去重（等价组折叠后仍可能重复）。"""
    seen, out = set(), []
    for x in seq:
        if x not in seen:
            seen.add(x)
            out.append(x)
    return out


def recall_at_k(ranked: Sequence[str], rel: set, k: int):
    if not rel:
        return None
    return len(set(ranked[:k]) & rel) / len(rel)


def precision_at_k(ranked: Sequence[str], rel: set, k: int):
    if k <= 0:
        return None
    return len(set(ranked[:k]) & rel) / k


def rr_at_k(ranked: Sequence[str], rel: set, k: int):
    if not rel:
        return None
    for i, g in enumerate(ranked[:k], 1):
        if g in rel:
            return 1.0 / i
    return 0.0


def ap_at_k(ranked: Sequence[str], rel: set, k: int):
    if not rel:
        return None
    hits, acc = 0, 0.0
    for i, g in enumerate(ranked[:k], 1):
        if g in rel:
            hits += 1
            acc += hits / i
    return acc / min(len(rel), k)


def ndcg_at_k(ranked_rels: Sequence[int], ideal_rels: Sequence[int], k: int):
    """ranked_rels: top-k 各位的判定分（未判定按 0）；ideal_rels: 该查询全部判定分。"""
    ideal = sorted(ideal_rels, reverse=True)[:k]
    idcg = dcg([gain(r) for r in ideal])
    if idcg <= 0:
        return None
    return dcg([gain(r) for r in ranked_rels[:k]]) / idcg


def bpref(ranked_judged: Sequence[str], rel: set, nonrel: set):
    """池不完备时的鲁棒指标：只看已判定项的相对顺序。"""
    R, N = len(rel), len(nonrel)
    if R == 0:
        return None
    if N == 0:
        return 1.0 if any(g in rel for g in ranked_judged) else 0.0
    denom = min(R, N)
    n_above, acc = 0, 0.0
    for g in ranked_judged:
        if g in nonrel:
            n_above += 1
        elif g in rel:
            acc += 1.0 - min(n_above, R) / denom
    return acc / R


def judged_coverage(ranked: Sequence[str], judged: set, k: int) -> float:
    top = ranked[:k]
    if not top:
        return 0.0
    return sum(1 for g in top if g in judged) / len(top)


def mean(vals) -> float | None:
    xs = [v for v in vals if v is not None]
    return sum(xs) / len(xs) if xs else None


def percentile(vals, p: float) -> float | None:
    xs = sorted(v for v in vals if v is not None)
    if not xs:
        return None
    idx = min(len(xs) - 1, max(0, int(math.ceil(p / 100.0 * len(xs))) - 1))
    return xs[idx]


def paired_bootstrap(deltas: Sequence[float], iters: int = 10000, seed: int = 20261213) -> dict | None:
    """配对 bootstrap：同一批查询上 A/B 的逐查询差值，给出均值与 95% CI。"""
    xs = [d for d in deltas if d is not None]
    if not xs:
        return None
    n = len(xs)
    rnd = random.Random(seed)
    means = sorted(sum(xs[rnd.randrange(n)] for _ in range(n)) / n for _ in range(iters))
    lo = means[int(0.025 * iters)]
    hi = means[min(iters - 1, int(0.975 * iters))]
    neg = sum(1 for m in means if m <= 0)
    pos = sum(1 for m in means if m >= 0)
    return {
        "mean": sum(xs) / n,
        "ci95_low": lo,
        "ci95_high": hi,
        "p_approx": min(1.0, 2 * min(neg, pos) / iters),
        "n_queries": n,
    }