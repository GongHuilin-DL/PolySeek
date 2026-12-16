# tests/test_eval_metrics.py
"""指标内核离线单测：python tests/test_eval_metrics.py"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.eval import metrics as M


def test_collapse():
    assert M.collapse(["a", "b", "a", "c", "b"]) == ["a", "b", "c"]


def test_recall_precision():
    ranked, rel = ["a", "b", "c"], {"a", "c"}
    assert M.recall_at_k(ranked, rel, 2) == 0.5
    assert M.recall_at_k(ranked, rel, 3) == 1.0
    assert M.precision_at_k(ranked, rel, 2) == 0.5


def test_rr_and_ap():
    ranked, rel = ["a", "b", "c"], {"a", "c"}
    assert M.rr_at_k(ranked, rel, 10) == 1.0
    # AP: i=1 命中 → 1/1；i=3 命中 → 2/3；除以 min(R=2, k=3)=2
    assert abs(M.ap_at_k(ranked, rel, 3) - (1 + 2 / 3) / 2) < 1e-12
    assert M.rr_at_k(["x", "a"], rel, 10) == 0.5


def test_ndcg():
    # 命中且分级一致 → 1.0
    assert abs(M.ndcg_at_k([2, 0], [2], 2) - 1.0) < 1e-12
    # 次序颠倒 → < 1
    v = M.ndcg_at_k([1, 3], [3, 1], 2)
    assert v is not None and v < 1.0
    # 无相关 → None
    assert M.ndcg_at_k([0, 0], [0], 2) is None


def test_negative_returns_none():
    assert M.recall_at_k(["a"], set(), 10) is None
    assert M.ap_at_k(["a"], set(), 10) is None
    assert M.rr_at_k(["a"], set(), 10) is None


def test_bpref():
    # 相关项排在不相关项之前 → 1.0
    assert M.bpref(["a", "x"], {"a"}, {"x"}) == 1.0
    # 一个不相关项排在相关项之前 → 0.0（R=1,N=1,denom=1）
    assert M.bpref(["x", "a"], {"a"}, {"x"}) == 0.0


def test_coverage_and_stats():
    assert M.judged_coverage(["a", "b", "c", "d"], {"a", "b"}, 2) == 1.0
    assert M.judged_coverage(["a", "b", "c", "d"], {"a"}, 2) == 0.5
    assert M.mean([1.0, None, 3.0]) == 2.0
    assert M.percentile([1, 2, 3, 4, 100], 95) == 100


def test_bootstrap_significant():
    r = M.paired_bootstrap([0.1] * 30, iters=2000)
    assert r["ci95_low"] > 0 and r["p_approx"] < 0.05
    r2 = M.paired_bootstrap([0.1, -0.1] * 20, iters=2000)
    assert r2["ci95_low"] <= 0 <= r2["ci95_high"]


if __name__ == "__main__":
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    failed = 0
    for fn in fns:
        try:
            fn()
            print(f"PASS {fn.__name__}")
        except AssertionError as e:
            failed += 1
            print(f"FAIL {fn.__name__}: {e}")
    print(f"\n{len(fns) - failed}/{len(fns)} passed")
    sys.exit(1 if failed else 0)