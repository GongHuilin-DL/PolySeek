# -*- coding: utf-8 -*-
"""验证：整理后性能评估的正确性护栏分级（边界同分 vs 真失败）+ 报告口径修复。

背景（用户实测日志）：整理后 stage0_after.json 出现 15 组
`recall@k < 1.0`，旧版 compare_compact.py 一刀切判 `✗ 15 组`，
直接触发「第 4 节三条护栏全部通过」的立项门禁 → 误阻断阶段 1。
实际证据：Δscore ~3.5e-7、top-1 不变、RRF=1.0、位次差 0、
每组恰好换 1 个 ID 且与 B 无关 —— 是近似同分候选的 tie-break 差异，
不是数据损坏或后端计算错误（方案 7.4 / 10.2 节已知点）。

硬约束：本轮只改两个只读验证脚本，不碰产品代码、不碰整理脚本。
"""
from __future__ import annotations

import importlib.util
import itertools
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace as NS

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
OK, FAIL = [], []


def check(name, cond, detail=""):
    (OK if cond else FAIL).append(name)
    print(f"  {'OK ' if cond else 'FAIL'} {name}" + (f" -- {detail}" if detail and not cond else ""))


def src(rel):
    return (ROOT / rel).read_text(encoding="utf-8")


def run(args, *, env=None):
    e = dict(os.environ, PYTHONIOENCODING="utf-8")
    if env:
        e.update(env)
    try:
        p = subprocess.run(args, cwd=str(ROOT), env=e, timeout=180,
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                           encoding="utf-8", errors="replace")
        return p.returncode, (p.stdout or "") + (p.stderr or "")
    except Exception as ex:
        return 99, f"{type(ex).__name__}: {ex}"


print("=== 1. 静态契约：护栏分级与报告口径 ===")
cc = src("tools/verification/compare_compact.py")
st = src("tools/verification/stage0_lance_baseline.py")
check("不再一刀切把 recall@k<1.0 判失败",
      "def _hard_failure(c):" in cc and "(hard if _hard_failure(c) else suspect)" in cc)
check("真失败判据含 Δscore / top-1 / RRF / 位次差",
      'c.get("score_max_abs_diff", 9) >= 1e-5' in cc
      and 'c.get("top1_change_rate", 1) > 0' in cc
      and 'c.get("rrf_set_agreement", 0) < 1.0' in cc
      and 'c.get("rank_shift_p95", 99) > 1.0' in cc)
check("退化组仍被排除在护栏之外",
      'if c.get("degenerate_k_ge_candidates"):' in cc)
check("旧版 JSON 无 boundary_tie_suspect 时保守兜底",
      'c.get("boundary_tie_suspect", True)' in cc)
check("旧版 JSON 无换位数时按 recall 反推",
      "def _swaps(c):" in cc and "def _slots(c):" in cc
      and 'round(max(0.0, 1.0 - float(c.get("recall@k", 1)))' in cc)
check("边界换位明细与合计口径存在",
      "### 4.1 边界换位明细" in cc and "边界换位合计" in cc)
check("立项门禁改为「无真失败」",
      "且第 4 节**无真失败**（边界换位可接受）" in cc)
check("说明 speedup 下降是正常的（避免误判整理无效）",
      "整理后**下降是正常的**" in cc)
check("说明阶段 1 仍需边界复核与 global_id 稳定键",
      "fp32 统一精度复核 → global_id 稳定次级键" in cc)
check("缺字段不再显示裸 ?", "旧版 JSON 无此字段" in cc and "不可用" in cc)
check("报告章节不再因未传 compact-report 跳号",
      'lines += ["## 5. 磁盘与空间", ""]' in cc
      and "未传 `--compact-report`" in cc)
check("_mean 名实相符", "def _mean(" in cc and "_median" not in cc)
check("stage0 metrics 新增边界判据字段",
      'out["boundary_tie_suspect"]' in st
      and 'out["boundary_swap_ids"]' in st and 'out["topk_slots"]' in st)
check("边界判据在 RRF 之后计算（纳入融合集合一致性）",
      st.index('out["rrf_set_agreement"]') < st.index('out["boundary_tie_suspect"]'))
check("GEMM 侧确定性排序未被改动",
      "np.lexsort((ids[b], -sc[b]))" in st)
check("硬约束：整理脚本与产品代码未被本轮改动",
      "def _frag(" in src("scripts/compact_lancedb.py")
      and "def _prepare_image(" in src("app/core/embeddings.py")
      and "intra_dup" in src("app/core/ingest.py"))

print("=== 2. 真函数：metrics 边界同分 vs 真失败 ===")
d = Path(tempfile.mkdtemp(prefix="polyseek-metric-"))
code = r'''
import importlib.util
from types import SimpleNamespace as NS
spec = importlib.util.spec_from_file_location(
    "st", "tools/verification/stage0_lance_baseline.py")
m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
def H(vid, s, aid=None):
    return NS(vector_id=vid, score=s, asset_id=aid or vid, node_id="n",
              media_type="image", timestamp=None, scene_id=None, frame_index=None,
              tags=(), duration=None, has_mosaic=False, bbox=None)
def report(tag, gt, got, k=10):
    r = m.metrics(gt, got, k)
    print(tag, {x: r[x] for x in ("recall@k", "score_max_abs_diff",
        "top1_change_rate", "rank_shift_p95", "rrf_set_agreement",
        "boundary_tie_suspect", "boundary_swap_ids", "topk_slots")})
    return r
# A 完全一致
gt = [[H(f"a{i}", 1 - i * 0.01) for i in range(10)]]
a = report("A_IDENTICAL", gt, [[H(h.vector_id, h.score + 3e-7) for h in gt[0]]])
assert a["recall@k"] == 1.0 and not a["boundary_tie_suspect"]
# B 边界同分换位：两个向量同属 asset a9（真实库典型：同视频不同帧 / 同图多人脸）
gt = [[H(f"a{i}", 1 - i * 0.01, "a9" if i == 9 else None) for i in range(10)]]
gt[0][-1] = H("a9_frame1", gt[0][-1].score, "a9")
got = [[H(h.vector_id, h.score + 3e-7,
          "a9" if h.vector_id.startswith("a9") else h.vector_id) for h in gt[0][:-1]]
       + [H("a9_frame2", gt[0][-1].score + 3e-7, "a9")]]
b = report("B_BOUNDARY_TIE", gt, got)
assert b["boundary_tie_suspect"] is True and b["rrf_set_agreement"] == 1.0
assert b["boundary_swap_ids"] == 1 and b["score_max_abs_diff"] < 1e-5
# C 真失败：top-1 被替换
c = report("C_HARD_FAILURE", [[H(f"a{i}", 1 - i * 0.01) for i in range(10)]],
           [[H("z", 9.0)] + [H(f"a{i}", 1 - i * 0.01) for i in range(1, 10)]])
assert c["boundary_tie_suspect"] is False and c["top1_change_rate"] > 0
print("METRICS_PASS")
'''
rc, out = run([sys.executable, "-c", code], env={"MS_DATA_DIR": str(d)})
check("metrics 子进程退出码 0", rc == 0, out[-600:])
check("完全一致 → 无 boundary 标志", "A_IDENTICAL" in out and "METRICS_PASS" in out, out[-600:])
check("边界同分 → suspect=True / RRF=1.0 / 换 1 个 ID",
      "'boundary_tie_suspect': True" in out and "'rrf_set_agreement': 1.0" in out
      and "'boundary_swap_ids': 1" in out, out[-600:])
check("真失败 → suspect=False 且 top-1 变化",
      "C_HARD_FAILURE" in out and "'top1_change_rate': 1.0" in out, out[-600:])

print("=== 3. 端到端：用户日志同构 JSON 的护栏输出 ===")
d = Path(tempfile.mkdtemp(prefix="polyseek-cmp-"))
groups = ["none", "media_image", "mosaic_false", "duration_gte", "tags_all", "tags_any"]
ks, bss = [10, 100, 1000, 10000], [1, 4, 8]
lt = {("none", 10): 0.98750, ("none", 100): 0.99875,
      ("mosaic_false", 10): 0.98750, ("mosaic_false", 100): 0.99875,
      ("duration_gte", 10000): 0.99999}


def cases(before):
    out = []
    for g, k, bs in itertools.product(groups, ks, bss):
        out.append(dict(filter=g, top_k=k, query_batch_size=bs,
                        lance_ms={"p50": 23131.7 if before else 406.425, "p95": 1200},
                        gemm_ms={"p50": 83.46 if before else 71.09, "p95": 350},
                        candidate_ms=20391 if before else 75.84,
                        candidate_detail={"ids_only_ms": 30500.3 if before else 365.131},
                        speedup_total=561.289 if before else 9.23821,
                        speedup_end_to_end_conservative=1.13826 if before else 2.61238,
                        speedup_end_to_end_shared_candidates=8.85212 if before else 6.15721,
                        **({"speedup_resident_cache_hot": 9.23821} if not before else {}),
                        **{"recall@k": lt.get((g, k), 1.0), "rrf_set_agreement": 1.0,
                           "score_max_abs_diff": 3.79583e-07 if before else 3.54167e-07,
                           "top1_change_rate": 0.0, "top10_set_change_rate": 0.0,
                           "rank_shift_p95": 0.0,
                           "degenerate_k_ge_candidates": g in ("tags_all", "tags_any")}))
    return out


before = dict(cases=cases(True), queries=8,
              fragment_diagnostics=dict(table_version=223726, version_count=223726,
                                        total_fragments=64637, total_data_files=64637,
                                        total_deletion_files=2), snapshot=dict(n=149176))
after = dict(cases=cases(False), queries=8,
             fragment_diagnostics=dict(table_version=224151, version_count=48,
                                       total_fragments=31, total_data_files=31,
                                       total_deletion_files=0), snapshot=dict(n=162761))
(d / "before.json").write_text(json.dumps(before), encoding="utf-8")
(d / "after.json").write_text(json.dumps(after), encoding="utf-8")
rc, out = run([sys.executable, "tools/verification/compare_compact.py",
               "--before", str(d / "before.json"), "--after", str(d / "after.json"),
               "--out", str(d / "report.md")])
check("compare_compact 退出码 0", rc == 0, out[-500:])
check("护栏判定为「✓ 无真失败」", "✓ 无真失败" in out, out[-500:])
check("15 组边界同分换位（与用户日志 ✗ 15 组一一对应）",
      "15 组为边界同分换位" in out, out[-500:])
check("合计 15 个换位 ID（每组恰好 1 个，与 B 无关）",
      "**15 个 ID / 245280 个 top-k 位置**" in out, out[-500:])
check("最大 Δscore 数量级正确", "最大 Δscore=3.54e-07" in out, out[-500:])
check("旧版 JSON 缺字段被明确标注而非裸 ?",
      "| speedup_resident_cache_hot | 旧版 JSON 无此字段 | 9.23821 | — |" in out, out[-500:])
check("明细表 15 行且 B=1/4/8 各 5 组",
      out.count("| 0.98") + out.count("| 0.99") >= 15, out[-500:])
check("第 5 节存在（未传 compact-report 也不跳号）",
      "## 5. 磁盘与空间" in out and "未传 `--compact-report`" in out, out[-500:])
check("立项门禁文案已更新", "且第 4 节**无真失败**" in out, out[-500:])
check("Markdown 报告已落盘且内容一致", (d / "report.md").is_file()
      and "✓ 无真失败" in (d / "report.md").read_text(encoding="utf-8"))

print("=== 3b. 快照可比性校验（不同行数不得冒称 compact 收益） ===")
check("行数不同明确警告不可比",
      "⚠ **快照不可比**" in out and "149176" in out and "162761" in out
      and "**不能直接归因于 compact**" in out, out[-500:])
check("判读要点含快照可比前提", "先看第 1 节的「快照可比」结论" in out, out[-500:])
same = dict(before)
same["fragment_diagnostics"] = dict(after["fragment_diagnostics"])
(d / "same.json").write_text(json.dumps(same), encoding="utf-8")
rc, out2 = run([sys.executable, "tools/verification/compare_compact.py",
                "--before", str(d / "before.json"), "--after", str(d / "same.json")])
check("同快照对比退出码 0", rc == 0, out2[-400:])
check("同快照标记为可比", "✓ 快照可比" in out2 and "149176 行" in out2, out2[-400:])
check("同快照不出现不可比警告", "⚠ **快照不可比**" not in out2, out2[-400:])

print("=== 4. 反例：真失败仍会被拦截（分级不放水） ===")
bad = dict(after)
bad["cases"] = [dict(c, score_max_abs_diff=0.02, top1_change_rate=1.0)
                if (c["filter"] == "none" and c["top_k"] == 10
                    and c["query_batch_size"] == 1) else c
                for c in after["cases"]]
(d / "bad.json").write_text(json.dumps(bad), encoding="utf-8")
rc, out = run([sys.executable, "tools/verification/compare_compact.py",
               "--before", str(d / "before.json"), "--after", str(d / "bad.json")])
check("真失败场景退出码 0（报告仍生成）", rc == 0, out[-400:])
check("真失败被明确标 ✗（不因分级而漏报）", "✗ 1 组真失败" in out, out[-400:])
check("边界换位组数相应降为 14", "14 组为边界同分换位" in out, out[-400:])

print("\n=== 汇总 ===")
print(f"通过 {len(OK)} / 失败 {len(FAIL)} / 跳过 0")
if FAIL:
    print("失败项:", FAIL)
    sys.exit(1)
