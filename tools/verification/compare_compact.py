# tools/verification/compare_compact.py
"""对比 LanceDB 原地整理前后的 stage0 基准 JSON，输出可读报告。

用法:
    python tools/verification/compare_compact.py \
        --before stage0_full.json --after stage0_after.json \
        --compact-report data-a/compact_reports/verify_report.json \
        --out compact_perf_report.md
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))


def _load(p: str) -> dict:
    f = Path(p)
    if not f.is_file():
        raise SystemExit(f"✗ 文件不存在: {f}")
    return json.loads(f.read_text(encoding="utf-8"))


def _mean(cases, field, *, filt=None, k=None, bs=None):
    """全配置算术平均（报告标题写「均值」，函数名与实现保持一致）。"""
    vals = []
    for c in cases:
        if filt and c.get("filter") != filt:
            continue
        if k is not None and c.get("top_k") != k:
            continue
        if bs is not None and c.get("query_batch_size") != bs:
            continue
        if "." in field:
            part, sub = field.split(".", 1)
            v = (c.get(part) or {}).get(sub)
        else:
            v = c.get(field)
        if isinstance(v, dict):
            v = v.get("p50")
        if isinstance(v, (int, float)):
            vals.append(float(v))
    return (sum(vals) / len(vals), len(vals)) if vals else (None, 0)


def _frag(d):
    return d.get("fragment_diagnostics", {})


def main() -> int:
    ap = argparse.ArgumentParser(description="整理前后性能对比")
    ap.add_argument("--before", required=True, help="整理前 stage0 --full 的 JSON")
    ap.add_argument("--after", required=True, help="整理后 stage0 --full --repeat 2 的 JSON")
    ap.add_argument("--compact-report", default="", help="可选：verify_report.json（磁盘/碎片数据）")
    ap.add_argument("--out", default="", help="可选：Markdown 报告输出路径")
    args = ap.parse_args()

    b, a = _load(args.before), _load(args.after)
    bc, ac = b.get("cases", []), a.get("cases", [])
    if not bc or not ac:
        raise SystemExit("✗ 基准 JSON 无 cases")

    lines = ["# PolySeek LanceDB 原地整理：性能评估对比", "",
             f"- 整理前: `{args.before}`（{len(bc)} 组配置）",
             f"- 整理后: `{args.after}`（{len(ac)} 组配置）", ""]

    fb, fa = _frag(b), _frag(a)
    lines += ["## 1. 碎片与规模", "",
              "| 指标 | 整理前 | 整理后 |", "|---|---:|---:|",
              f"| table_version | {fb.get('table_version','?')} | {fa.get('table_version','?')} |",
              f"| version_count | {fb.get('version_count','?')} | {fa.get('version_count','?')} |",
              f"| total_fragments | {fb.get('total_fragments','?')} | {fa.get('total_fragments','?')} |",
              f"| total_data_files | {fb.get('total_data_files','?')} | {fa.get('total_data_files','?')} |",
              f"| total_deletion_files | {fb.get('total_deletion_files','?')} | {fa.get('total_deletion_files','?')} |",
              f"| 快照行数 | {b.get('snapshot',{}).get('n','?')} | {a.get('snapshot',{}).get('n','?')} |", ""]

    # 同表/同快照校验：行数不同时加速比会被数据规模差异放大，
    # 不能直接归因于 compact。只警告不阻断，避免破坏既有只读报告流程。
    sb, sa = b.get("snapshot", {}), a.get("snapshot", {})
    bn, an = sb.get("n"), sa.get("n")
    # stage0_lance_baseline.py 的 snapshot 用 "d" 表示维度；兼容旧 JSON 的 "dim"
    bd, ad = sb.get("d", sb.get("dim")), sa.get("d", sa.get("dim"))
    bt, at = sb.get("table"), sa.get("table")
    comparable = (isinstance(bn, int) and isinstance(an, int) and bn == an
                  and (bd is None or ad is None or bd == ad)
                  and (bt is None or at is None or bt == at))
    if comparable:
        lines += [f"> ✓ 快照可比：整理前后同为 {bn} 行"
                  + (f" / {bd} 维" if bd is not None else "")
                  + (f" / 表 {bt}" if bt is not None else "")
                  + "，加速比可直接归因于整理。", ""]
    else:
        lines += [f"> ⚠ **快照不可比**：整理前 {bn} 行 / 整理后 {an} 行"
                  + (f"（维度 {bd} → {ad}）" if bd is not None and ad is not None and bd != ad else "")
                  + (f"（表 {bt} → {at}）" if bt is not None and at is not None and bt != at else "")
                  + "。中间发生过入库/删改，加速比会被数据规模差异放大，"
                    "**不能直接归因于 compact**；正式结论应在同一数据快照上重跑 "
                    "`stage0_lance_baseline.py --full` 生成 before/after。", ""]

    fields = [
        ("lance_ms.p50（Lance 原路径单次查询）", "lance_ms"),
        ("gemm_ms.p50（GEMM 每查询摊薄）", "gemm_ms"),
        ("candidate_ms（标量列候选成本）", "candidate_ms"),
        ("candidate_detail.ids_only_ms", "candidate_detail.ids_only_ms"),
        ("speedup_total（内核口径）", "speedup_total"),
        ("speedup_end_to_end_conservative", "speedup_end_to_end_conservative"),
        ("speedup_end_to_end_shared_candidates", "speedup_end_to_end_shared_candidates"),
        ("speedup_resident_cache_hot", "speedup_resident_cache_hot"),
        ("recall@k", "recall@k"),
        ("rrf_set_agreement", "rrf_set_agreement"),
        ("score_max_abs_diff", "score_max_abs_diff"),
    ]
    lines += ["## 2. 全配置均值对比", "",
              "| 指标 | 整理前 | 整理后 | 变化 |", "|---|---:|---:|---:|"]
    for label, key in fields:
        bv, bn = _mean(bc, key)
        av, an = _mean(ac, key)
        if bv is None and av is None:
            lines.append(f"| {label} | 不可用 | 不可用 | — |")
            continue
        if bv is None:
            # 整理前的 JSON 由旧版基准脚本生成，没有该字段（如
            # speedup_resident_cache_hot）；不是异常，只是无法做前后对比。
            lines.append(f"| {label} | 旧版 JSON 无此字段 | {av:.6g} | — |")
            continue
        if av is None:
            lines.append(f"| {label} | {bv:.6g} | 新版 JSON 无此字段 | — |")
            continue
        if bv:
            chg = f"{av / bv:.3f}×"
        else:
            chg = "—"
        lines.append(f"| {label} | {bv:.6g} | {av:.6g} | {chg} |")
    lines.append("")

    # 代表性配置：k=100, B=8，按过滤组
    lines += ["## 3. 代表性配置（k=100, B=8）", "",
              "| 过滤组 | lance p50 前→后 | gemm/query 前→后 | 端到端保守 前→后 | 位图复用 前→后 |",
              "|---|---:|---:|---:|---:|"]
    for name in ["none", "media_image", "mosaic_false", "duration_gte"]:
        def get(cases, fld):
            return next((c.get(fld) for c in cases
                         if c.get("filter") == name and c.get("top_k") == 100
                         and c.get("query_batch_size") == 8), None)
        bl, al = get(bc, "lance_ms"), get(ac, "lance_ms")
        bg, ag = get(bc, "gemm_ms"), get(ac, "gemm_ms")
        be, ae = get(bc, "speedup_end_to_end_conservative"), get(ac, "speedup_end_to_end_conservative")
        bs_, as_ = get(bc, "speedup_end_to_end_shared_candidates"), get(ac, "speedup_end_to_end_shared_candidates")
        f = lambda x: (f"{x['p50']:.2f}" if isinstance(x, dict) and "p50" in x
                       else (f"{x:.4g}" if isinstance(x, (int, float)) else "?"))
        lines.append(f"| {name} | {f(bl)} → {f(al)} | {f(bg)} → {f(ag)} | "
                     f"{f(be)} → {f(ae)} | {f(bs_)} → {f(as_)} |")
    lines.append("")

    # 正确性护栏：区分「真正确性失败」与「边界同分 tie-break 换位」
    lines += ["## 4. 正确性护栏（整理后必须全部满足）", ""]
    bad = [c for c in ac if c.get("score_max_abs_diff", 9) >= 1e-5]
    bad3 = [c for c in ac if c.get("rrf_set_agreement", 0) < 1.0]

    # Recall<1 不再一刀切判失败。Lance Rust 暴力扫描与 GEMM 的
    # np.lexsort(score 降序 + global_id 升序) 对近似同分候选的 tie-break
    # 不同，会只在 top-k 边界换 1 个 ID；此时两边对同一 ID 的 cosine
    # 分数一致（Δscore ~1e-7）、top-1 不变、RRF 集合不变、位次差 ≤1，
    # 属于方案 7.4/10.2 的已知点，需边界复核而非判定后端错误。
    def _hard_failure(c):
        return (c.get("score_max_abs_diff", 9) >= 1e-5
                or c.get("top1_change_rate", 1) > 0
                or c.get("rrf_set_agreement", 0) < 1.0
                or c.get("rank_shift_p95", 99) > 1.0
                or c.get("degenerate_k_ge_candidates") is True)

    suspect, hard = [], []
    for c in ac:
        if c.get("degenerate_k_ge_candidates"):
            continue                       # 退化组 Recall=1 无正确性含义
        if c.get("recall@k", 0) >= 1.0:
            continue
        (hard if _hard_failure(c) else suspect).append(c)
    # 旧版基准 JSON 无 boundary_tie_suspect 时，用上面四项判据兜底，语义一致
    tie_confirmed = [c for c in suspect if c.get("boundary_tie_suspect", True)]

    lines += [f"- `score_max_abs_diff < 1e-5`: {'✓' if not bad else f'✗ {len(bad)} 组'}",
              f"- `rrf_set_agreement = 1.0`: {'✓' if not bad3 else f'✗ {len(bad3)} 组'}",
              f"- 非退化配置召回：**{'✓ 无真失败' if not hard else f'✗ {len(hard)} 组真失败'}**"
              f"；{len(tie_confirmed)} 组为边界同分换位（可接受，需 global_id tie-break 复核）", ""]
    if tie_confirmed:
        # 旧版基准 JSON 没有 boundary_swap_ids / topk_slots，用 recall 反推，
        # 保证对已有 stage0_after.json 重跑也能得到完整明细。
        nq = int(a.get("queries") or b.get("queries") or 0)
        def _swaps(c):
            v = c.get("boundary_swap_ids")
            if isinstance(v, (int, float)) and v > 0:
                return int(v)
            return round(max(0.0, 1.0 - float(c.get("recall@k", 1)))
                         * nq * int(c.get("top_k", 0))) if nq else 0
        def _slots(c):
            v = c.get("topk_slots")
            if isinstance(v, (int, float)) and v > 0:
                return int(v)
            return nq * int(c.get("top_k", 0)) if nq else 0
        swaps = sum(_swaps(c) for c in tie_confirmed)
        slots = sum(_slots(c) for c in tie_confirmed)
        mx = max(float(c.get("score_max_abs_diff", 0)) for c in tie_confirmed)
        lines += [f"边界换位合计 **{swaps} 个 ID / {slots} 个 top-k 位置**"
                  + (f"（{swaps / max(1, slots):.2e}）" if slots else "")
                  + f"，最大 Δscore={mx:.3g}，top-1 与 RRF 融合集合均未变。", "",
                  "### 4.1 边界换位明细", "",
                  "| 过滤组 | k | B | Recall | Δscore | rank_shift_p95 | 换位 ID |",
                  "|---|---:|---:|---:|---:|---:|---:|"]
        for c in tie_confirmed:
            lines.append(f"| {c.get('filter','?')} | {c.get('top_k','?')} "
                         f"| {c.get('query_batch_size','?')} | {c.get('recall@k',0):.5f} "
                         f"| {c.get('score_max_abs_diff',0):.3g} "
                         f"| {c.get('rank_shift_p95',0):.3f} | {_swaps(c)} |")
        lines.append("")

    lines += ["## 5. 磁盘与空间", ""]
    if args.compact_report:
        r = _load(args.compact_report)
        af = r.get("after", {})
        lines += [f"- 整理后 `lancedb` 占用: {af.get('lancedb_gb','?')} GB",
                  f"- 整理后磁盘空闲: {af.get('disk',{}).get('free_gb','?')} GB "
                  f"({af.get('disk',{}).get('free_pct','?')}%)",
                  f"- 等价性检查: {r.get('passed','?')} 通过 / {r.get('failed','?')} 失败"]
    else:
        lines.append("- 未传 `--compact-report`；整理前后磁盘与 `verify` 结果请参看 "
                     "`data-a/compact_reports/` 下各步报告。")
    lines.append("")

    lines += ["## 6. 判读要点", "",
              "1. 以 `speedup_end_to_end_*`（含候选获取）而非 `speedup_total`（纯内核）定结论；",
              "2. `speedup_resident_cache_hot` 只在缓存未失效期间成立，库持续写入时会反复付冷启动成本；",
              "3. 若整理后 `lance_ms.p50` 未数量级下降，先复查 `total_fragments` 是否真的骤降；",
              "4. `speedup_total` / `speedup_end_to_end_shared_candidates` 整理后**下降是正常的**：",
              "   Lance 原路径从碎片拖死恢复到正常水平，GEMM 的相对优势自然收窄；",
              "5. 边界同分换位不算正确性失败，但阶段 1 实现时仍须做「先定 top-k 边界 →",
              "   fp32 统一精度复核 → global_id 稳定次级键」，并在验收里保留 top-1 / RRF 护栏；",
              "6. 阶段 1（CPU GEMM 后端）立项要求：整理后端到端 P95 相对 Lance 原路径有稳定收益，",
              "   且第 4 节**无真失败**（边界换位可接受）；否则继续推迟；",
              "7. 先看第 1 节的「快照可比」结论：⚠ 时两份基准不是同一数据快照，"
              "第 2/3 节所有加速比只作趋势参考，不得作为 compact 收益的正式结论。", ""]

    text = "\n".join(lines)
    print(text)
    if args.out:
        p = Path(args.out)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
        print(f"\n✓ 报告已写入 {p.resolve()}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
