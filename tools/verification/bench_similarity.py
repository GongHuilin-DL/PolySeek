# -*- coding: utf-8 -*-
"""相似度计算「仅 CPU / 仅 GPU / CPU+GPU 混合」三策略基准原型（只读，不接生产检索）。

目的：为「检索时特征匹配是否应该/如何搬到 GPU」的讨论提供可复现的量化依据，
并验证批量 GEMM、行分片、确定性归并、GPU 回退这些核心机制。

用法：
  python tools/verification/bench_similarity.py --quick                # 快速冒烟
  python tools/verification/bench_similarity.py --backend all --n 240000 --queries 64
  python tools/verification/bench_similarity.py --backend hybrid --gpu-ratio 0.7 --batchsize 16

重要口径：
  * 本脚本的「逐行基线」用 NumPy 逐行 np.dot 模拟「一对多逐向量」的**内核形状**，
    不是 LanceDB Rust SIMD 实现的等价物；真实 ground truth 必须在目标机用
    LanceVectorIndex.search 实测（见 docs 中《检索相似度加速方案》阶段 0）。
  * 所有分数一律定义为 cosine_similarity = dot(q,v)/(|q||v|)，与项目
    `score = 1 - _distance` 完全同口径（Lance cosine distance = 1 - cosine）。
  * 默认不写任何文件；--json 可落盘结果供多机对比。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))


def log(*a):
    print(*a, flush=True)


def normalized(v: np.ndarray, dtype=None) -> np.ndarray:
    v = np.ascontiguousarray(v, dtype=dtype or np.float32)
    n = np.linalg.norm(v, axis=1, keepdims=True)
    n[n == 0] = 1.0
    return (v / n).astype(dtype or np.float32, copy=False)


def make_data(n: int, d: int, queries: int, seed: int = 7):
    rng = np.random.default_rng(seed)
    # 聚类分布 + 近重复，更接近真实 embedding 而非纯均匀噪声
    centers = rng.normal(size=(64, d)).astype(np.float32)
    lab = rng.integers(0, len(centers), size=n)
    V = (centers[lab] * 0.35 + rng.normal(size=(n, d)).astype(np.float32) * 0.08)
    Q = (centers[rng.integers(0, len(centers), size=queries)] * 0.35
         + rng.normal(size=(queries, d)).astype(np.float32) * 0.08)
    V[: min(200, n)] = V[0] + rng.normal(size=(min(200, n), d)).astype(np.float32) * 1e-6
    return normalized(V), normalized(Q)


def eligible_mask(n: int, ratio: float, seed: int = 11) -> np.ndarray:
    """prefilter 语义：True=允许参与相似度计算（必须在打分前生效）。"""
    if ratio >= 1.0:
        return np.ones(n, dtype=bool)
    rng = np.random.default_rng(seed)
    return rng.random(n) < ratio


def topk_from_scores(S: np.ndarray, k: int, mask: np.ndarray | None = None,
                     row_offset: int = 0):
    """每查询取本地 top-k，返回 (ids, scores)，id 为全局行号；prefilter 前已生效。"""
    if mask is not None:
        S = np.where(mask[None, :], S, -np.inf)
    k = min(k, S.shape[1])
    idx = np.argpartition(-S, kth=k - 1, axis=1)[:, :k]
    vals = np.take_along_axis(S, idx, axis=1)
    order = np.argsort(-vals, axis=1, kind="stable")
    idx = np.take_along_axis(idx, order, axis=1)
    vals = np.take_along_axis(vals, order, axis=1)
    return idx + row_offset, vals


def merge_topk(parts, k: int):
    """确定性归并：(-score, global_id) 稳定排序，不依赖分片完成顺序。"""
    ids = np.concatenate([p[0] for p in parts], axis=1)
    sc = np.concatenate([p[1] for p in parts], axis=1)
    B = ids.shape[0]
    out_i, out_s = np.empty((B, k), np.int64), np.empty((B, k), np.float32)
    for b in range(B):
        o = np.lexsort((ids[b], -sc[b]))[:k]
        out_i[b], out_s[b] = ids[b][o], sc[b][o]
    return out_i, out_s


def bench(fn, *a, repeat=1, **kw):
    ts = []
    out = None
    for _ in range(repeat):
        t0 = time.perf_counter()
        out = fn(*a, **kw)
        ts.append((time.perf_counter() - t0) * 1000)
    return np.percentile(ts, 50), np.percentile(ts, 95), out


# ---------------- 策略 1：仅 CPU ----------------
def cpu_rowwise_baseline(V, Q, k, mask, batchsize):
    """形状对照：逐向量一对一（模拟 Lance cosine_batch 的迭代器形状，非等价实现）。"""
    ids, sc = [], []
    for q in Q:
        dots = V @ q                      # 单次 BLAS gemv，仍是一次「一对多」
        if mask is not None:
            dots = np.where(mask, dots, -np.inf)
        ix = np.argpartition(-dots, kth=k - 1)[:k]
        o = np.argsort(-dots[ix], kind="stable")
        ids.append(ix[o]); sc.append(dots[ix[o]])
    return np.array(ids), np.array(sc)


def cpu_gemm(V, Q, k, mask, batchsize, chunk_rows=0, workers=1):
    """批量 GEMM：Q 按 batchsize 组成矩阵，一次 BLAS 调用吃满多核；可选行分片。"""
    n = V.shape[0]
    chunks = list(range(0, n, chunk_rows)) if chunk_rows > 0 else [0]
    all_ids, all_sc = [], []
    for qs in range(0, len(Q), batchsize):
        qb = Q[qs:qs + batchsize]
        parts = []
        def one(off):
            v = V[off: min(off + chunk_rows, n)] if chunk_rows > 0 else V
            m = mask[off: min(off + chunk_rows, n)] if (mask is not None and chunk_rows > 0) else mask
            S = qb @ v.T                     # 核心：批量 GEMM
            return topk_from_scores(S, k, m, off)
        if workers > 1 and len(chunks) > 1:
            with ThreadPoolExecutor(max_workers=workers) as ex:
                parts = list(ex.map(one, chunks))
        else:
            parts = [one(o) for o in chunks]
        i, s = merge_topk(parts, k)
        all_ids.append(i); all_sc.append(s)
    return np.concatenate(all_ids), np.concatenate(all_sc)


# ---------------- 策略 2：仅 GPU ----------------
class GpuContext:
    def __init__(self, V, dtype="fp32", device=0):
        import torch
        self.torch = torch
        if not torch.cuda.is_available():
            raise RuntimeError("CUDA 不可用")
        self.dev = torch.device(f"cuda:{device}")
        self.dt = torch.float16 if dtype == "fp16" else torch.float32
        self.V = torch.as_tensor(V, dtype=self.dt, device=self.dev).contiguous()
        self.Vt = self.V.t().contiguous()
        torch.cuda.synchronize(self.dev)
        self.mem_mb = torch.cuda.memory_allocated(self.dev) / 2**20

    def search(self, Q, k, mask, batchsize, chunk_rows=65536):
        torch = self.torch
        n = self.V.shape[0]
        all_i, all_s = [], []
        for qs in range(0, len(Q), batchsize):
            qb = torch.as_tensor(Q[qs:qs + batchsize], dtype=self.dt, device=self.dev)
            parts = []
            for off in range(0, n, chunk_rows):
                end = min(off + chunk_rows, n)
                S = qb @ self.Vt[:, off:end]
                if mask is not None:
                    m = torch.as_tensor(mask[off:end], device=self.dev)
                    S = S.masked_fill(~m[None, :], float("-inf"))
                kk = min(k, S.shape[1])
                v, i = torch.topk(S, kk, dim=1, largest=True, sorted=True)
                parts.append((i.cpu().numpy().astype(np.int64) + off,
                              v.to(torch.float32).cpu().numpy()))
            ii, ss = merge_topk(parts, k)
            all_i.append(ii); all_s.append(ss)
        torch.cuda.synchronize(self.dev)
        return np.concatenate(all_i), np.concatenate(all_s)


def gpu_search(ctx, V, Q, k, mask, batchsize, chunk_rows=65536):
    return ctx.search(Q, k, mask, batchsize, chunk_rows)


# ---------------- 策略 3：CPU + GPU 混合 ----------------
def hybrid_search(V, Q, k, mask, batchsize, gpu_ratio, ctx=None,
                  chunk_rows=16384, workers=2):
    """数据并行：GPU 持前 gpu_ratio 连续行，CPU 线程池持其余行；统一分片协议归并。"""
    n = V.shape[0]
    g = 0 if ctx is None else int(n * max(0.0, min(1.0, gpu_ratio)))
    # 无 GPU 时退化为「CPU 双分片」，用于验证混合归并协议本身
    parts_cpu = []
    offs = list(range(g, n, chunk_rows))
    def cpu_one(off):
        end = min(off + chunk_rows, n)
        p = []
        for qs in range(0, len(Q), batchsize):
            qb = Q[qs:qs + batchsize]
            S = qb @ V[off:end].T
            m = mask[off:end] if mask is not None else None
            p.append(topk_from_scores(S, k, m, off))
        # 查询批次按 axis=0 拼接（同一行分片的完整 Q 结果）；行分片归并交给外层
        return (np.concatenate([x[0] for x in p], axis=0),
                np.concatenate([x[1] for x in p], axis=0))
    with ThreadPoolExecutor(max_workers=workers) as ex:
        fut = [ex.submit(cpu_one, o) for o in offs]
        cpu_parts = [f.result() for f in fut]
    if ctx is not None and g > 0:
        # GPU 只在前 g 行上计算：用独立 chunk（ctx 已常驻全库，这里按行范围切片）
        torch = ctx.torch
        gi, gs = [], []
        for qs in range(0, len(Q), batchsize):
            qb = torch.as_tensor(Q[qs:qs + batchsize], dtype=ctx.dt, device=ctx.dev)
            p = []
            for off in range(0, g, 65536):
                end = min(off + 65536, g)
                S = qb @ ctx.Vt[:, off:end]
                if mask is not None:
                    m = torch.as_tensor(mask[off:end], device=ctx.dev)
                    S = S.masked_fill(~m[None, :], float("-inf"))
                kk = min(k, S.shape[1])
                v, i = torch.topk(S, kk, dim=1, largest=True, sorted=True)
                p.append((i.cpu().numpy().astype(np.int64) + off,
                          v.to(torch.float32).cpu().numpy()))
            a, b = merge_topk(p, k)   # 同一查询批次内按行分片归并
            gi.append(a); gs.append(b)
        ctx.torch.cuda.synchronize(ctx.dev)
        cpu_parts.append((np.concatenate(gi, axis=0), np.concatenate(gs, axis=0)))
    return merge_topk(cpu_parts, k)


def recall(a, b):
    """top-k 集合交集 / k（同一 ground truth 口径）。"""
    k = a.shape[1]
    return float(np.mean([len(set(x) & set(y)) / k for x, y in zip(a, b)]))


def exact_ground_truth(V, Q, k, mask, batchsize):
    return cpu_gemm(V, Q, k, mask, batchsize, chunk_rows=0)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--backend", default="all", choices=["cpu", "gpu", "hybrid", "all"])
    ap.add_argument("--n", type=int, default=240000)
    ap.add_argument("--d", type=int, default=768)
    ap.add_argument("--queries", type=int, default=64)
    ap.add_argument("--topk", type=int, default=100)
    ap.add_argument("--batchsize", type=int, default=8)
    ap.add_argument("--chunk-rows", type=int, default=16384)
    ap.add_argument("--gpu-ratio", type=float, default=0.7)
    ap.add_argument("--gpu-dtype", default="fp32", choices=["fp32", "fp16"])
    ap.add_argument("--prefilter-ratio", type=float, default=1.0)
    ap.add_argument("--workers", type=int, default=2)
    ap.add_argument("--repeat", type=int, default=2)
    ap.add_argument("--quick", action="store_true")
    ap.add_argument("--json", default="")
    args = ap.parse_args()
    if args.quick:
        args.n, args.queries, args.chunk_rows, args.batchsize = 30000, 16, 8192, 8
        args.topk, args.repeat = 50, 1

    log("=" * 78)
    log(f"相似度三策略基准 | N={args.n} D={args.d} Q={args.queries} top_k={args.topk}")
    log(f"batchsize={args.batchsize} chunk_rows={args.chunk_rows} "
        f"prefilter={args.prefilter_ratio} workers={args.workers}")
    try:
        import numpy.__config__ as nc  # noqa
        log("numpy", np.__version__, "| BLAS:", str(nc.show(mode="dicts")).get("Build Dependencies", {}))
    except Exception:
        log("numpy", np.__version__)
    log("=" * 78)

    V, Q = make_data(args.n, args.d, args.queries)
    mask = eligible_mask(args.n, args.prefilter_ratio)
    log(f"库向量常驻: {V.nbytes/2**20:.1f} MiB | 候选行 {int(mask.sum())} / {args.n}")

    t0 = time.perf_counter()
    gt_i, _ = exact_ground_truth(V, Q, args.topk, mask, args.batchsize)
    log(f"[真值] 精确批量 GEMM 建立 ground truth ({time.perf_counter()-t0:.2f}s)")

    results = {}
    def record(name, fn, *a, **kw):
        p50, p95, out = bench(fn, *a, repeat=args.repeat, **kw)
        r = recall(out[0], gt_i)
        qps = 1000.0 * args.queries / p50 if p50 else 0
        results[name] = {"p50_ms": round(p50, 2), "p95_ms": round(p95, 2),
                         "queries_per_s": round(qps, 1), "recall@k": round(r, 6)}
        log(f"  {name:34s} p50={p50:8.2f}ms p95={p95:8.2f}ms "
            f"QPS={qps:8.1f} Recall@{args.topk}={r:.5f}")

    if args.backend in ("cpu", "all"):
        log("\n--- 仅 CPU ---")
        if args.quick or args.n <= 60000:
            record("逐行一对一（形状对照）", cpu_rowwise_baseline, V, Q, args.topk, mask, args.batchsize)
        for bs in sorted({args.batchsize, 1, 8, 16}):
            record(f"批量 GEMM bs={bs}", cpu_gemm, V, Q, args.topk, mask, bs, 0, 1)
        record(f"分片 GEMM chunk={args.chunk_rows} workers={args.workers}",
               cpu_gemm, V, Q, args.topk, mask, args.batchsize, args.chunk_rows, args.workers)

    ctx = None
    if args.backend in ("gpu", "hybrid", "all"):
        log("\n--- GPU 探测 ---")
        try:
            ctx = GpuContext(V, args.gpu_dtype)
            log(f"  CUDA 可用，常驻 {ctx.mem_mb:.1f} MiB ({args.gpu_dtype})")
        except Exception as e:
            log(f"  [回退] GPU 不可用 → {type(e).__name__}: {str(e)[:160]}")
            ctx = None

    if args.backend in ("gpu", "all") and ctx is not None:
        log("\n--- 仅 GPU ---")
        for bs in sorted({args.batchsize, 8}):
            record(f"GPU GEMM bs={bs}", gpu_search, ctx, V, Q, args.topk, mask, bs)

    if args.backend in ("hybrid", "all"):
        log("\n--- CPU + GPU 混合（无 GPU 时退化为 CPU 双分片，验证归并协议）---")
        record(f"hybrid ratio={args.gpu_ratio}", hybrid_search, V, Q, args.topk, mask,
               args.batchsize, args.gpu_ratio, ctx, args.chunk_rows, args.workers)

    log("\n" + "=" * 78)
    log("说明：逐行基线是 Python 侧形状对照，不等于 LanceDB Rust SIMD；")
    log("Lance 原路径的真实 ground truth 需在目标机按阶段 0 基准补齐。")
    if ctx is None:
        log("本轮无 CUDA：GPU / 混合收益需在用户 Conda GPU 环境用同脚本复测。")
    if args.json:
        Path(args.json).write_text(json.dumps({"args": vars(args), "results": results},
                                              ensure_ascii=False, indent=2), encoding="utf-8")
        log(f"结果已写入 {args.json}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
