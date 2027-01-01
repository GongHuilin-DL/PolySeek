# -*- coding: utf-8 -*-
"""阶段 0 基准：真实 Lance 原路径（Ground Truth） vs CPU 批量 GEMM。

这是《PolySeek 相似度计算加速：最终技术方案与实施建议》阶段 0 的可执行交付物。
在目标 Windows + Conda + RTX 4070 环境的项目根目录运行：

    python tools/verification/stage0_lance_baseline.py --out stage0_baseline.json
    python tools/verification/stage0_lance_baseline.py --out stage0_full.json --full

无真实数据时先自检（自动建临时 Lance 表，不碰 MS_DATA_DIR）：

    python tools/verification/stage0_lance_baseline.py --self-test --out /tmp/stage0.json

设计口径（全部复用项目现有代码，不另造一套过滤/相似度/结果协议）：
  * 过滤表达式：SearchRequest + compile_query(req).base_where，与线上逐字相同
  * 候选集合：现有 LanceVectorIndex.scan 同款 `tbl.search().where(..., prefilter=True)`
  * Ground Truth：现有 LanceVectorIndex.search（score = 1 - _distance）
  * 相似度定义：归一化后 S = Q @ V.T，即 cosine = 1 - cosine_distance
  * 结果结构：重建 VectorHit（折叠/RRF/水合都依赖它，裸 (id, score) 不够）
  * 表版本：tbl.version（int），直接可用于 SimilarityIndexSnapshot.table_version
  * 快照：tbl.to_arrow()，FixedSizeListArray.values 直接 reshape 成 C-contiguous FP32

输出 JSON 可直接作为阶段 1 的正确性基线与不同机器/版本的对比依据。
"""
from __future__ import annotations

import argparse
import json
import os
import platform
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

# --self-test 必须在项目模块（settings）导入前切走数据目录
_PRE = sys.argv
if "--self-test" in _PRE:
    os.environ["MS_DATA_DIR"] = tempfile.mkdtemp(prefix="polyseek-stage0-")

import numpy as np  # noqa: E402

from app.core import graceful_exit as graceful  # noqa: E402
from app.core.config import settings  # noqa: E402
from app.infra.lancedb_client import (  # noqa: E402
    LanceVectorIndex, connect, ensure_media_table, media_schema, upsert_rows,
)
from app.modules.search.compiler import compile_query  # noqa: E402
from app.modules.search.dsl import Filters, SearchRequest  # noqa: E402
from app.modules.search.fusion import rrf_fuse_folded  # noqa: E402
from app.modules.search.ports import ChannelResult, VectorHit  # noqa: E402
from app.modules.search.postprocess import fold_channel  # noqa: E402

META_COLS = ("asset_id", "node_id", "media_type", "timestamp", "scene_id",
             "frame_index", "tags", "duration", "has_mosaic", "bbox")


def log(*a):
    print(*a, flush=True)


def norm(v: np.ndarray) -> np.ndarray:
    v = np.ascontiguousarray(v, dtype=np.float32)
    n = np.linalg.norm(v, axis=1, keepdims=True)
    n[n == 0] = 1.0
    return np.ascontiguousarray(v / n, dtype=np.float32)


class Snapshot:
    """阶段 1 CpuVectorStore 的最小可执行原型：与 Lance 表版本绑定的只读快照。"""

    def __init__(self, tbl, table_label: str):
        import pyarrow as pa  # noqa: F401
        arrow = tbl.to_arrow()
        col = arrow.column("vector").combine_chunks()
        d = col.type.list_size
        n = arrow.num_rows
        # 显式复制一份再原地归一化：Arrow buffer 的 zero-copy 视图通常只读。
        # ★ 必须与 Lance cosine 口径对齐：Lance 算 xy/(|x||y|)，归一化后
        #   dot(q_unit, v_unit) 才等价；否则分数被 |v| 缩放，边界名次会漂移。
        self.V = np.array(col.values.to_numpy(), dtype=np.float32, copy=True).reshape(n, d)
        raw_norms = np.linalg.norm(self.V, axis=1)
        self.norm_stats = {
            "raw_min": round(float(raw_norms.min()), 8) if n else 0.0,
            "raw_max": round(float(raw_norms.max()), 8) if n else 0.0,
            "raw_mean": round(float(raw_norms.mean()), 8) if n else 0.0,
            "raw_max_dev_from_1": round(float(np.max(np.abs(raw_norms - 1.0))), 8) if n else 0.0,
        }
        safe = np.where(raw_norms == 0, 1.0, raw_norms).astype(np.float32)
        self.V /= safe[:, None]
        self.V = np.ascontiguousarray(self.V)
        self.ids = arrow.column("vector_id").to_pylist()
        self.id_to_row = {v: i for i, v in enumerate(self.ids)}
        self.meta = {c: arrow.column(c).to_pylist() if c in arrow.schema.names
                     else [None] * n for c in META_COLS}
        self.table_version = int(getattr(tbl, "version", 0) or 0)
        self.dimension, self.n, self.label = d, n, table_label
        self.mib = self.V.nbytes / 2**20
        self.mb = self.V.nbytes / 1e6
        self.tbl = tbl

    def hit(self, row: int, score: float) -> VectorHit:
        g = lambda c: self.meta[c][row]
        return VectorHit(vector_id=self.ids[row], asset_id=g("asset_id"),
                         node_id=g("node_id"), media_type=g("media_type"),
                         score=float(score), timestamp=g("timestamp"),
                         scene_id=g("scene_id"), frame_index=g("frame_index"),
                         tags=tuple(g("tags") or ()), duration=g("duration"),
                         has_mosaic=bool(g("has_mosaic")), bbox=g("bbox"))


SCALAR_COLS = ("is_searchable", "media_type", "has_mosaic", "duration", "tags")


def fragment_diagnostics(tbl) -> dict:
    """记录 Lance 表碎片状态：高频小批 upsert 会让 version 远大于行数，
    此时 Lance 暴力扫描的耗时主要来自 fragment/deletion 文件调度，而非 cosine 计算。"""
    out = {"table_version": int(getattr(tbl, "version", 0) or 0)}
    try:
        vs = tbl.list_versions()
        out["version_count"] = len(vs)
        if vs:
            md = vs[-1].get("metadata") or {}
            for k in ("total_fragments", "total_data_files", "total_deletion_files",
                      "total_files_size", "total_rows"):
                if k in md:
                    out[k] = md[k]
    except Exception as e:
        out["version_probe_error"] = f"{type(e).__name__}: {str(e)[:120]}"
    return out


def candidate_mask(snap: Snapshot, where: str, *, measure_full: bool = False):
    """复用现有 scan 语义取候选 ID，再映射成矩阵行掩码。

    ★ 列裁剪修正：旧实现用 `to_list()` 拉全表**所有列**（含 768 维 vector），
    在 15 万行上等于把 458 MB 向量再反序列化成 Python list，耗出 10~46 秒，
    这是基准脚本自造的成本，不是阶段 1 CandidateProvider 的真实位图构建成本。
    现在分别测：
      ids_only_ms   : select(["vector_id"])                   —— 位图最低成本
      scalar_ms     : select(vector_id + 5 个标量列).to_arrow() —— ScalarColumnCache 真实成本
      full_ms       : 旧 to_list() 全列（仅 --measure-full 时做，作对照）
    返回 (mask, scalar_ms, n, detail)；scalar_ms 作为端到端口径的候选成本。
    """
    t0 = time.perf_counter()
    if not where:
        return (np.ones(snap.n, dtype=bool), 0.0, snap.n,
                {"ids_only_ms": 0.0, "scalar_ms": 0.0, "full_ms": None,
                 "mode": "no_where"})
    q = snap.tbl.search().where(where, prefilter=True).limit(snap.n)

    c0 = time.perf_counter()
    ids = snap.tbl.search().select(["vector_id"]).where(
        where, prefilter=True).limit(snap.n).to_arrow().column("vector_id").to_pylist()
    ids_only_ms = (time.perf_counter() - c0) * 1000

    c0 = time.perf_counter()
    cols = ["vector_id"] + [c for c in SCALAR_COLS if c in snap.tbl.schema.names]
    arrow = snap.tbl.search().select(cols).where(
        where, prefilter=True).limit(snap.n).to_arrow()
    scalar_ms = (time.perf_counter() - c0) * 1000

    full_ms = None
    if measure_full:
        c0 = time.perf_counter()
        _ = q.to_list()
        full_ms = (time.perf_counter() - c0) * 1000

    mask = np.zeros(snap.n, dtype=bool)
    for v in ids:
        i = snap.id_to_row.get(v)
        if i is not None:
            mask[i] = True
    detail = {"ids_only_ms": ids_only_ms, "scalar_ms": scalar_ms,
              "full_ms": full_ms, "scalar_cols": cols,
              "total_ms": (time.perf_counter() - t0) * 1000}
    return mask, scalar_ms, int(mask.sum()), detail


def lance_search(index, q, where, k):
    """Ground Truth：现有检索路径，一次查询一条。"""
    t0 = time.perf_counter()
    hits = index.search(q, where=where, limit=k)
    return hits, (time.perf_counter() - t0) * 1000


def gemm_search(snap: Snapshot, Q: np.ndarray, mask: np.ndarray, k: int,
                chunk_rows: int = 0):
    """CPU 批量 GEMM + 分块 Top-K；返回 (hits_per_query, timings)。"""
    t0 = time.perf_counter()
    n = snap.n
    chunks = list(range(0, n, chunk_rows)) if chunk_rows > 0 else [0]
    parts = []
    compute = topk = 0.0
    for off in chunks:
        end = min(off + chunk_rows, n) if chunk_rows > 0 else n
        c0 = time.perf_counter()
        S = Q @ snap.V[off:end].T
        compute += (time.perf_counter() - c0) * 1000
        c0 = time.perf_counter()
        S = np.where(mask[off:end][None, :], S, -np.inf)
        kk = min(k, int(mask[off:end].sum()), S.shape[1]) or 1
        S = np.where(np.isfinite(S), S, -np.inf)
        ix = np.argpartition(-S, kth=kk - 1, axis=1)[:, :kk]
        val = np.take_along_axis(S, ix, axis=1)
        o = np.argsort(-val, axis=1, kind="stable")
        ix = np.take_along_axis(ix, o, axis=1) + off
        val = np.take_along_axis(val, o, axis=1)
        parts.append((ix, val))
        topk += (time.perf_counter() - c0) * 1000
    ids = np.concatenate([p[0] for p in parts], axis=1)
    sc = np.concatenate([p[1] for p in parts], axis=1)
    B = ids.shape[0]
    k = min(k, ids.shape[1])
    out_i = np.empty((B, k), np.int64)
    out_s = np.empty((B, k), np.float32)
    for b in range(B):
        o = np.lexsort((ids[b], -sc[b]))[:k]   # 确定性：score 降序 + global_id 升序
        out_i[b], out_s[b] = ids[b][o], sc[b][o]
    c0 = time.perf_counter()
    hits = [[snap.hit(int(r), float(s)) for r, s in zip(out_i[b], out_s[b])
             if s > -np.inf] for b in range(B)]
    hydrate = (time.perf_counter() - c0) * 1000
    return hits, {"compute_ms": compute, "topk_ms": topk, "hit_ms": hydrate,
                  "total_ms": (time.perf_counter() - t0) * 1000}


def metrics(gt, got, k, weights=None):
    """正确性指标：不能只看 cosine MSE。"""
    out = {}
    rec, shifts, diffs, top1, top10, empty_gt = [], [], [], 0, 0, 0
    for a, b in zip(gt, got):
        A = [h.vector_id for h in a][:k]
        B = [h.vector_id for h in b][:k]
        # 空候选集：两边都空 = 完全一致(1.0)，不是"召回 0"；单侧非空才是真失败
        if not A and not B:
            rec.append(1.0); empty_gt += 1
        else:
            rec.append(len(set(A) & set(B)) / max(1, len(A)))
        pos = {x: i for i, x in enumerate(B)}
        shifts += [abs(pos[x] - i) for i, x in enumerate(A) if x in pos]
        m = {h.vector_id: h.score for h in b}
        diffs += [abs(h.score - m[h.vector_id]) for h in a if h.vector_id in m]
        top1 += int(bool(A) and bool(B) and A[0] != B[0])
        top10 += int(set(A[:10]) != set(B[:10]))
    nq = max(1, len(gt))
    out["empty_ground_truth_queries"] = empty_gt
    out["recall@k"] = round(float(np.mean(rec)), 6)
    out["top1_change_rate"] = round(top1 / nq, 6)
    out["top10_set_change_rate"] = round(top10 / nq, 6)
    out["rank_shift_p95"] = round(float(np.percentile(shifts, 95)), 3) if shifts else 0.0
    out["score_max_abs_diff"] = round(float(max(diffs)), 8) if diffs else 0.0
    # ---- 边界同分换位判据（区分「真正确性失败」与「同分 tie-break 差异」）----
    # Lance 的 Rust 暴力扫描与 GEMM 的 np.lexsort 对**近似同分**候选可能给出
    # 不同的先后顺序；此时两边对同一 ID 的 cosine 分数完全一致（Δscore ~1e-7），
    # top-1 不变、RRF 融合集合不变、位次差极小，仅 top-k 边界处 1 个 ID 换位。
    # 这与方案 7.4 / 10.2 节「边界复核 + global_id 次级键」是同一已知点，
    # 不是数据损坏或后端计算错误。记录判据供 compare_compact.py 分级判定。
    swapped = sum(len(set(A) - set(B)) for A, B in
                  [([h.vector_id for h in a][:k], [h.vector_id for h in b][:k])
                   for a, b in zip(gt, got)])
    out["boundary_swap_ids"] = int(swapped)
    out["topk_slots"] = int(nq * max(1, k))
    numerically_identical = (out["score_max_abs_diff"] < 1e-5
                             and out["top1_change_rate"] == 0
                             and out["rank_shift_p95"] <= 1.0)
    # RRF 输出集合一致率（多通道融合口径的单通道代表）
    fa = fold_channel(ChannelResult("visual", list(gt[0]))) if gt else []
    fb = fold_channel(ChannelResult("visual", list(got[0]))) if got else []
    ka = [(f.node_id, f.asset_id, str(f.segment.segment_key))
          for f in rrf_fuse_folded([("visual", fa)], weights or {"visual": 1.0}, 60)]
    kb = [(f.node_id, f.asset_id, str(f.segment.segment_key))
          for f in rrf_fuse_folded([("visual", fb)], weights or {"visual": 1.0}, 60)]
    union = set(ka) | set(kb)
    out["rrf_set_agreement"] = round(
        1.0 if not union else len(set(ka) & set(kb)) / len(union), 6)
    out["boundary_tie_suspect"] = bool(
        numerically_identical and out["rrf_set_agreement"] >= 1.0
        and swapped > 0 and out["recall@k"] < 1.0)
    return out


def pct(ts):
    return {"p50": round(float(np.percentile(ts, 50)), 3),
            "p95": round(float(np.percentile(ts, 95)), 3)} if ts else {}


def filter_cases(full=False):
    """真实 DSL 条件（经 compile_query 生成 Lance 谓词），覆盖不同选择率形态。"""
    cases = [("none", Filters()), ("media_image", Filters(media_type="image")),
             ("mosaic_false", Filters(has_mosaic=False))]
    if full:
        cases += [("duration_gte", Filters(duration_gte=1.0)),
                  ("tags_all", Filters(tags_all=["cat"])),
                  ("tags_any", Filters(tags_any=["cat", "dog"]))]
    return cases


def where_of(f: Filters) -> str:
    return compile_query(SearchRequest(semantic_text="stage0-probe", filters=f)).base_where


def self_test():
    """在临时目录按真实 schema 造一张小表，验证脚本全链路（不碰 MS_DATA_DIR）。"""
    import pyarrow as pa  # noqa: F401
    db = connect()
    tbl = ensure_media_table(db)
    rng = np.random.default_rng(3)
    n, d = 600, settings.siglip_dim
    V = norm(rng.normal(size=(n, d)).astype(np.float32))
    rows = []
    for i in range(n):
        rows.append(dict(
            vector_id=f"a{i}", asset_id=f"a{i}", node_id="node-01",
            media_type="image" if i % 4 else "video",
            vector=V[i].tolist(), model_version=settings.model_version,
            timestamp=None if i % 2 else float(i), scene_id=None, frame_index=None,
            tags=["cat"] if i % 5 == 0 else [], duration=float(i % 30),
            has_mosaic=bool(i % 7 == 0), is_searchable=True))
    upsert_rows(tbl, rows)
    log(f"  [self-test] 临时表 {tbl.count_rows()} 行 / {d} 维 / version={tbl.version}")
    return db


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="stage0_baseline.json")
    ap.add_argument("--self-test", action="store_true")
    ap.add_argument("--full", action="store_true", help="展开完整参数矩阵")
    ap.add_argument("--queries", type=int, default=8)
    ap.add_argument("--topk", type=int, default=100)
    ap.add_argument("--chunk-rows", type=int, default=0,
                    help="CPU 分块行数；0=不分块")
    ap.add_argument("--table", default="media", choices=["media", "face"])
    ap.add_argument("--measure-full", action="store_true",
                    help="额外测一次旧口径 to_list() 全列物化（很慢，仅作对照）")
    ap.add_argument("--repeat", type=int, default=1,
                    help="每个 (过滤组,k,B) 配置重复测量次数，计时字段取中位数（1=现状，不增耗时）")
    args = ap.parse_args()
    repeat = max(1, int(args.repeat))

    log("=" * 78)
    log("PolySeek 阶段 0 基准：真实 Lance 原路径 vs CPU 批量 GEMM")
    log("=" * 78)
    if args.self_test:
        self_test()
    db = connect()
    try:
        tbl = ensure_media_table(db)
    except Exception as e:
        log(f"✗ 无法打开 media_vectors：{type(e).__name__}: {str(e)[:200]}")
        log("  请先完成入库，或用 --self-test 做全链路自检（临时表，不碰 MS_DATA_DIR）")
        return 2
    if not tbl.count_rows():
        log("✗ media_vectors 为空：请先入库，或用 --self-test 做链路自检")
        return 2

    snap = Snapshot(tbl, "media_vectors")
    index = LanceVectorIndex(tbl)
    data_dir = str(settings.data_dir.resolve())
    log(f"快照: N={snap.n} D={snap.dimension} | {snap.mb:.2f} MB / {snap.mib:.2f} MiB"
        f" | table_version={snap.table_version}")
    log(f"数据目录: MS_DATA_DIR → {data_dir}")
    log(f"库向量原始范数: min={snap.norm_stats['raw_min']:.6f} "
        f"max={snap.norm_stats['raw_max']:.6f} "
        f"max|dev-1|={snap.norm_stats['raw_max_dev_from_1']:.6f}  (快照已归一化)")
    log(f"环境: Python {platform.python_version()} | numpy {np.__version__} "
        f"| {platform.system()} {platform.machine()}")
    frag = fragment_diagnostics(tbl)
    log(f"表碎片: table_version={frag['table_version']} "
        f"version_count={frag.get('version_count', '?')} "
        f"fragments={frag.get('total_fragments', '?')} "
        f"data_files={frag.get('total_data_files', '?')} "
        f"deletion_files={frag.get('total_deletion_files', '?')}")
    if frag.get("total_fragments") and int(frag["total_fragments"]) > 100:
        log("⚠️  高碎片告警：fragment 数 > 100，Lance 暴力扫描耗时主要来自"
            " fragment/deletion 调度而非 cosine 计算；建议先 optimize() 再取 Ground Truth。")
    scale_warn = None
    if snap.n < 10000:
        scale_warn = (f"当前快照仅 {snap.n} 行，远小于 24 万级正式库；"
                      f"所有延迟/加速比均为内核形状对照，不可外推，也不构成阶段 1 立项的性能依据。"
                      f"请检查 MS_DATA_DIR（当前 {data_dir}）是否指向正式数据目录。")
        log("")
        log("⚠️  数据规模告警 " + "=" * 56)
        log("  " + scale_warn)
        log("  Windows CMD 切换示例: set MS_DATA_DIR=H:\\project\\media-search\\data-a")
        log("  " + "=" * 64)

    # 查询取自真实向量库（真实 embedding 分布，且能验证 top-1 自命中）
    rng = np.random.default_rng(17)
    pick = rng.choice(snap.n, size=min(args.queries, snap.n), replace=False)
    Q = norm(snap.V[pick])

    ks = [10, 100, 1000, min(10000, snap.n)] if args.full else [args.topk]
    bss = [1, 4, 8, 16, 32, 64] if args.full else [1, min(8, len(Q)), min(16, len(Q))]
    bss = sorted(set(b for b in bss if 1 <= b <= len(Q))) or [1]

    env = {"python": platform.python_version(), "numpy": np.__version__,
           "system": f"{platform.system()} {platform.release()}",
           "machine": platform.machine(),
           "lancedb": __import__("lancedb").__version__,
           "pyarrow": __import__("pyarrow").__version__,
           "thread_env": {k: os.getenv(k) for k in
                          ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS",
                           "MS_DATA_DIR") if os.getenv(k)}}
    result = {"schema": "polyseek-stage0-baseline/1",
              "env": env,
              "snapshot": {"table": snap.label, "n": snap.n, "d": snap.dimension,
                           "mb": round(snap.mb, 3), "mib": round(snap.mib, 3),
                           "table_version": snap.table_version,
                           "data_dir": data_dir, "raw_norm_stats": snap.norm_stats},
              "data_scale_warning": scale_warn,
              "fragment_diagnostics": frag,
              "queries": len(Q), "cases": []}

    for name, f in filter_cases(args.full):
        where = where_of(f)
        mask, cand_ms, cand_n, cand_detail = candidate_mask(
            snap, where, measure_full=args.measure_full)
        sel = cand_n / snap.n
        fm = (f" full={cand_detail['full_ms']:.1f}"
              if cand_detail.get("full_ms") is not None else "")
        log(f"\n--- 过滤组 {name} | where={where or '(无)'} "
            f"| 候选 {cand_n}/{snap.n} ({sel:.1%}) "
            f"| candidate_ms(scalar)={cand_ms:.1f} "
            f"ids_only={cand_detail['ids_only_ms']:.1f}{fm}")
        runs = {}
        for rep in range(repeat):
            for k in ks:
                # Ground Truth：现有路径，逐查询调用（与线上「一次请求一通道一条查询」一致）
                gt, t_lance = [], []
                for q in Q:
                    h, ms = lance_search(index, q, where, k)
                    gt.append(h); t_lance.append(ms)
                for bs in bss:
                    got, t_gemm, tim = [], [], []
                    for st in range(0, len(Q), bs):
                        h, tm = gemm_search(snap, Q[st:st + bs], mask, k, args.chunk_rows)
                        got.extend(h); tim.append(tm)
                        # 摊到每条查询的等效延迟，才能与「Lance 逐查询」的 p50 直接比较
                        t_gemm.append(tm["total_ms"] / max(1, len(h)))
                    lance_total = float(np.sum(t_lance))
                    gemm_total = float(sum(t["total_ms"] for t in tim))
                    m = metrics(gt, got, k)
                    rec = {"filter": name, "where": where, "selectivity": round(sel, 6),
                           "candidate_count": cand_n, "top_k": k, "query_batch_size": bs,
                           "chunk_rows": args.chunk_rows,
                           "lance_ms": pct(t_lance), "gemm_ms": pct(t_gemm),
                           "gemm_stage_ms": {kk: round(float(np.mean([t[kk] for t in tim])), 3)
                                             for kk in ("compute_ms", "topk_ms", "hit_ms")},
                           "candidate_ms": round(cand_ms, 3),
                           "candidate_detail": {k: (round(v, 3) if isinstance(v, float) else v)
                                                for k, v in cand_detail.items()},
                           "candidate_total_conservative_ms": round(cand_ms * len(Q), 3),
                           "lance_total_ms": round(lance_total, 3),
                           "gemm_total_ms": round(gemm_total, 3),
                           # k 超过实际候选数时 Top-K 退化为全量返回，Recall=1 无正确性含义
                           "degenerate_k_ge_candidates": bool(k >= cand_n),
                           "speedup_p50": round(pct(t_lance)["p50"] / max(1e-6, pct(t_gemm)["p50"]), 3),
                           # 内核口径：不含候选获取
                           "speedup_total": round(lance_total / max(1e-6, gemm_total), 3),
                           # 常驻缓存热查询口径：标量列与位图常驻内存、版本未失效时，
                           # 每次查询不再付 candidate_ms；数值等于内核口径，但语义明确。
                           # 冷启动需一次性支付 candidate_cold_start_ms。
                           "candidate_cold_start_ms": round(cand_ms, 3),
                           "candidate_hot_ms": 0.0,
                           "speedup_resident_cache_hot": round(lance_total / max(1e-6, gemm_total), 3),
                           # 端到端口径：GEMM 侧补上候选获取（保守：每条查询各取一次）
                           "speedup_end_to_end_conservative": round(
                               lance_total / max(1e-6, gemm_total + cand_ms * len(Q)), 3),
                           # 端到端口径（同一过滤条件下候选位图复用）
                           "speedup_end_to_end_shared_candidates": round(
                               lance_total / max(1e-6, gemm_total + cand_ms), 3),
                           **m}
                    runs.setdefault((k, bs), []).append(rec)
    
        # 计时类字段取中位数降噪；正确性字段取首轮（各轮输入相同）
        TIMING = ("candidate_ms", "candidate_total_conservative_ms", "lance_total_ms",
                  "gemm_total_ms", "speedup_p50", "speedup_total",
                  "speedup_end_to_end_conservative", "speedup_end_to_end_shared_candidates",
                  "speedup_resident_cache_hot")
        for key, rr in runs.items():
            rec = dict(rr[0])
            for fld in TIMING:
                rec[fld] = round(float(np.median([r[fld] for r in rr])), 3)
            rec["repeat"] = len(rr)
            result["cases"].append(rec)
            k, bs = key
            m = rec
            log(f"  k={k:<5} B={bs:<3} lance={rec['lance_ms']['p50']:8.2f}ms "
                f"gemm/query={rec['gemm_ms']['p50']:8.2f}ms "
                f"×内核{rec['speedup_total']:<7} ×端到端{rec['speedup_end_to_end_conservative']:<7} "
                f"Recall={m['recall@k']:.5f} RRF={m['rrf_set_agreement']:.4f} "
                f"Δscore={m['score_max_abs_diff']:.2e}"
                + (f"  [重复{len(rr)}次]" if len(rr) > 1 else "")
                + ("  [k≥候选数,退化]" if rec["degenerate_k_ge_candidates"] else ""))

    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    log("\n" + "=" * 78)
    log(f"✓ 结果已写入 {out.resolve()}")
    log("说明：Lance 原路径为 Ground Truth；CPU GEMM 为阶段 1 后端的等价性对照。")
    log("口径：speedup_total 为内核对比（不含候选获取）；")
    log("      candidate_ms 采用列裁剪后的 scalar_ms（真实 ScalarColumnCache 成本），")
    log("      不再是 to_list() 全列物化；--measure-full 可额外测旧口径对照。")
    log("      speedup_end_to_end_conservative 已在 GEMM 侧补上 candidate_ms×查询数。")
    log("      speedup_resident_cache_hot 为常驻缓存热查询口径（candidate_ms 摊为 0），")
    log("      冷启动需一次性支付 candidate_cold_start_ms；库高频写入时缓存会失效。")
    log("      degenerate_k_ge_candidates=true 时 Recall=1 属退化结果，无正确性含义。")
    log("GPU / Hybrid 结论需在阶段 2/3 用同一套指标补齐，不得跨机外推。")
    return 0


if __name__ == "__main__":
    with graceful.script_guard():
        sys.exit(main())
