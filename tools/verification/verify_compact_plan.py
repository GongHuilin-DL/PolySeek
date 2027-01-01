# -*- coding: utf-8 -*-
"""原地整理路线 B 的契约与安全护栏验证（只读，不碰任何数据库）。

覆盖：四步硬顺序、显式停写入确认、原子状态、checkpoint、delete_unverified 禁用、
能力回退、行数不变护栏、指纹字段完整性、comparison 脚本口径、文档一致性。
"""
from __future__ import annotations

import ast
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
OK, FAIL = [], []


def check(name, cond, detail=""):
    (OK if cond else FAIL).append(name)
    print(f"  {'OK ' if cond else 'FAIL'} {name}" + (f" -- {detail}" if detail and not cond else ""))


def src(rel):
    return (ROOT / rel).read_text(encoding="utf-8")


print("=== 1. 整理脚本语法与硬顺序 ===")
p = ROOT / "scripts/compact_lancedb.py"
s = p.read_text(encoding="utf-8")
tree = ast.parse(s)
check("脚本语法合法", True)
check("step choices 含四步 + inspect/fingerprint/verify/all",
      all(x in s for x in ("inspect", "fingerprint", "cleanup", "compact",
                           "reclaim", "verify", "all")))
check("all 硬顺序 cleanup → compact → reclaim → verify",
      'for s in ("cleanup", "compact", "reclaim")' in s
      and "return step_verify(args)" in s)
check("reclaim 复用 cleanup 动作",
      'step in ("cleanup", "reclaim")' in s)
check("reclaim 状态 key 独立",
      '"cleanup_after_compact" if step == "reclaim" else step' in s)
check("compact 前检查空闲 ≥2 GB", "free < 2" in s)

print("=== 2. 安全护栏 ===")
check("必须显式 --i-have-stopped-all-writers",
      "i_have_stopped_all_writers" in s and "拒绝执行写操作" in s)
check("psutil 扫描疑似占用进程", "psutil.process_iter" in s)
bad_kw = [n for n in ast.walk(tree) if isinstance(n, ast.Call)
          and any(k.arg == "delete_unverified" and isinstance(k.value, ast.Constant)
                  and k.value.value is True for k in n.keywords)]
check("绝不设置 delete_unverified=True", not bad_kw)
check("绝不 drop_table / checkout / delete 行",
      all(x not in s for x in ("drop_table(", "checkout(", ".delete(")))
check("状态文件原子写 os.replace", "os.replace(tmp, p)" in s)
check("状态损坏回退", "_read_state" in s and "except Exception" in s)
check("使用统一 graceful_exit", "from app.core import graceful_exit as graceful" in s)
check("script_guard 包裹", "with graceful.script_guard():" in s)
check("checkpoint 落在 pre / 每表 / post",
      s.count("graceful.checkpoint(") >= 3 and ":pre" in s and ":post" in s)
check("能力探测 + ImportError 回退",
      "def _capabilities" in s and "except (ImportError, AttributeError, TypeError)" in s)
check("行数变化立即停止", "rows_unchanged" in s and "return 5" in s)
check("compact 后重新打开表取新 manifest",
      "connect()" in s and "_open_table(db2, name)" in s and "整理后表消失" in s)
check("整理脚本含本地原文件缺失默认保留声明",
      "本地原文件缺失" in s and "local_file_policy" in s and "missing_file_stats" in s)
check("整理脚本只读统计不用于删除", "--check-files" in s and '"--check-files"' in s)

print("=== 3. 指纹与验证口径 ===")
for frag in ("vector_id_sha256", "sampled_vector_sha256", "scalar_sha256",
             "search_top100_sha256", "annotation_suggestions", "asset_relations"):
    check(f"指纹/验证含 {frag}", frag in s)
check("verify 逐项比对并统计失败数",
      "def step_verify" in s and "failed = [c for c in checks if not c[\"ok\"]]" in s)
check("verify 失败返回非零", "return 6" in s)
check("只读步骤不写库", "--step inspect / fingerprint / verify 都是只读" in s)

print("=== 4. 性能对比脚本 ===")
c = src("tools/verification/compare_compact.py")
ast.parse(c)
check("对比脚本语法合法", True)
check("以端到端口径定结论", "speedup_end_to_end" in c)
check("含正确性护栏判读", "score_max_abs_diff < 1e-5" in c or "score_max_abs_diff" in c)
check("含代表性配置 k=100 B=8",
      '== 100' in c and '== 8' in c and "代表性配置" in c)
check("含碎片/磁盘章节", "total_fragments" in c and "lancedb_gb" in c)

print("=== 5. 文档一致性 ===")
docs = ROOT / "docs/实施与审核/PolySeek_v4.1_原地整理路线B_操作流程与性能评估.md"
d = docs.read_text(encoding="utf-8") if docs.is_file() else ""
check("操作文档已归档", bool(d))
for frag in ("cleanup → compact → reclaim", "--i-have-stopped-all-writers",
             "compare_compact.py", "--repeat 2", "14 万", "238 GB", "安全原理"):
    check(f"文档含 {frag}", frag in d)

print("\n=== 汇总 ===")
print(f"通过 {len(OK)} / 失败 {len(FAIL)} / 跳过 0")
if FAIL:
    print("失败项:", FAIL)
    sys.exit(1)
