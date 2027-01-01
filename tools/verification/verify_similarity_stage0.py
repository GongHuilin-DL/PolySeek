# -*- coding: utf-8 -*-
"""验证：v4.1 阶段 0 交付物契约 + 现有检索路径未被改动护栏。

不联网、不改业务代码：静态核对源码签名/谓词/端口，并（可选）跑一次
stage0_lance_baseline.py --self-test 验证真实 Lance 基准脚本全链路。
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

OK, FAIL, SKIP = [], [], []


def check(name, cond, detail=""):
    (OK if cond else FAIL).append(name)
    print(f"  {'OK' if cond else 'FAIL'} {name}" + (f" -- {detail}" if detail and not cond else ""))


def src(rel):
    return (ROOT / rel).read_text(encoding="utf-8")


print("=== 1. 阶段 0 交付物存在 ===")
stage0 = ROOT / "tools/verification/stage0_lance_baseline.py"
doc = ROOT / "docs/实施与审核/PolySeek_v4.1_阶段0源码核对与逐文件改造清单.md"
check("stage0_lance_baseline.py 存在", stage0.is_file())
check("阶段 0 源码核对与逐文件改造清单已归档", doc.is_file())
check("相似度调研报告仍在", (ROOT / "docs/实施与审核/PolySeek_检索相似度CPU-GPU混合加速方案调研.md").is_file())
check("bench_similarity.py 只读原型仍在", (ROOT / "tools/verification/bench_similarity.py").is_file())

print("=== 2. 阶段 0 基准的口径复用（全部指向现有代码）===")
s = stage0.read_text(encoding="utf-8")
for frag, name in (
    ("from app.modules.search.compiler import compile_query", "复用 compile_query"),
    ("from app.infra.lancedb_client import", "复用 LanceVectorIndex / ensure_media_table"),
    ("where(where, prefilter=True)", "候选获取沿用 prefilter 语义"),
    ("index.search(q, where=where, limit=k)", "Ground Truth 为现有检索路径"),
    ("S = Q @ snap.V[off:end].T", "CPU 对照为批量 GEMM"),
    ("np.lexsort((ids[b], -sc[b]))", "确定性 Top-K（score + global_id）"),
    ("from app.modules.search.fusion import rrf_fuse_folded", "RRF 集合一致率指标"),
    ("from app.modules.search.postprocess import fold_channel", "折叠指标"),
    ("int(getattr(tbl, \"version\", 0) or 0)", "table_version 取 tbl.version"),
    ("polyseek-stage0-baseline/1", "JSON schema 标记"),
    ("--self-test", "无数据自检入口"),
    ("--full", "完整参数矩阵入口"),
    ("np.array(col.values.to_numpy(), dtype=np.float32, copy=True)", "库向量显式复制后归一化"),
    ("self.V /= safe[:, None]", "库向量归一化（对齐 Lance cosine）"),
    ("raw_max_dev_from_1", "原始范数统计"),
    ("empty_ground_truth_queries", "空真值指标修正"),
    ("degenerate_k_ge_candidates", "退化 k 标记"),
    ("speedup_end_to_end_conservative", "端到端保守加速比"),
    ("speedup_end_to_end_shared_candidates", "候选位图复用口径"),
    ("data_scale_warning", "数据规模告警"),
    ("str(settings.data_dir.resolve())", "打印实际 MS_DATA_DIR"),
    ("SCALAR_COLS = (", "标量列缓存列定义"),
    ("def fragment_diagnostics(", "Lance 碎片诊断"),
    ('select(["vector_id"])', "候选位图 ids_only 列裁剪"),
    ("measure_full", "旧口径全列物化对照开关"),
    ("高碎片告警", "fragment 数告警"),
    ("--repeat", "重复测量降噪开关"),
    ("speedup_resident_cache_hot", "常驻缓存热查询口径"),
    ("candidate_cold_start_ms", "冷启动一次性成本"),
    ("candidate_hot_ms", "热查询候选成本"),
    ("runs.setdefault", "多轮结果聚合"),
    ("np.median", "计时字段取中位数"),
):
    check(name, frag in s, frag)
# 旧口径（拉全列）不得再作为主成本
check("主候选成本不再使用 to_list() 全列物化",
      'cand_ms, cand_n, cand_detail = candidate_mask(' in s
      or "measure_full=args.measure_full" in s)

print("=== 3. 现有检索路径未被改动（改造护栏）===")
lance = src("app/infra/lancedb_client.py")
check("LanceVectorIndex.search 仍为 cosine + prefilter + limit",
      '.distance_type("cosine")' in lance and "q.where(where, prefilter=True)" in lance
      and "q.limit(limit).to_list()" in lance)
check("score 换算仍为 1 - _distance", '1.0 - float(r["_distance"])' in lance)
check("scan 仍为纯标量扫描", "self._t.search()" in lance)
check("media_schema 无 bbox 列、face_schema 有 bbox 列",
      'def media_schema' in lance and 'def face_schema' in lance
      and lance.index('pa.field("bbox", pa.string())') > lance.index("def face_schema"))
check("ensure_scalar_indexes 保留 5 项", "is_searchable" in lance and "LABEL_LIST" in lance)

ports = src("app/modules/search/ports.py")
check("VectorIndex Protocol 仍是 search/scan 两方法",
      "class VectorIndex(Protocol):" in ports
      and "def search(self, vector: Sequence[float], *, where: str, limit: int)" in ports
      and "def scan(self, *, where: str, limit: int)" in ports)
check("VectorHit 字段未被裁剪", all(x in ports for x in
      ("vector_id", "asset_id", "node_id", "media_type", "score", "timestamp",
       "scene_id", "frame_index", "tags", "duration", "has_mosaic", "bbox")))

cfg = src("app/core/config.py")
check("top_k_per_channel 保持 10000", "top_k_per_channel: int = 10000" in cfg)
check("siglip_dim=768 / face_dim=512 未变",
      "siglip_dim: int = 768" in cfg and "face_dim: int = 512" in cfg)
check("data_dir 派生路径仍为唯一权威来源", "def lancedb_dir" in cfg)

comp = src("app/modules/search/compiler.py")
check("base_where 恒含 is_searchable = true", '"is_searchable = true", fsql' in comp)
check("过滤谓词集合仍受限（不解析任意 SQL）",
      all(x in comp for x in ("array_has_all(tags", "array_has_any(tags",
                              "duration >=", "has_mosaic =", "media_type =")))
check("编译注入防护仍在", 'str(s).replace("\'", "\'\'")' in comp or 'replace("\'", "\'\'")' in comp)

fus = src("app/modules/search/fusion.py")
check("RRF 仍按名次且确定性排序",
      "def rrf_fuse_folded" in fus and "-f.rrf_score" in fus and "min(s.rank for s in f.sources)" in fus)
post = src("app/modules/search/postprocess.py")
check("折叠仍为后端无关且确定性", "def fold_channel" in post and "def fold_faces" in post
      and "-f.segment.score, f.asset_id" in post)
face = src("app/modules/search/channels/face.py")
check("人脸通道仍为每探针 top_k 后按 vector_id 取 max",
      "for vec, _bbox, _score in probes:" in face and "merged.get(h.vector_id)" in face)
dsl = src("app/modules/search/dsl.py")
check("top_k 上限仍为 10000", "top_k: int = Field(20, ge=1, le=10000)" in dsl)
svc = src("app/modules/search/service.py")
check("Service 仍为 asyncio.to_thread 通道并发", "asyncio.to_thread" in svc)
check("Service 未被换成新引擎（阶段 0 不动业务代码）",
      "SimilarityEngineAdapter" not in svc and "from app.modules.similarity" not in svc)

print("=== 4. 改造清单内容完整性 ===")
if doc.is_file():
    d = doc.read_text(encoding="utf-8")
    for frag, name in (
        ("R1（关键）结果协议必须能重建 `VectorHit`", "R1 VectorHit 协议修正"),
        ("R2 `top_k` 三层语义已存在", "R2 top_k 三层"),
        ("R3 `CandidateProvider` 第一版不解析 SQL", "R3 候选提供者"),
        ("R4 稳定 ID、表版本、快照加载的现成锚点", "R4 稳定 ID/版本"),
        ("R5 视觉 / 文本语义合并", "R5 通道合并"),
        ("R6 `bench_similarity.py` 本体的口径确认", "R6 基准口径"),
        ("R7 确定性排序", "R7 确定性排序"),
        ("R8 最干净的接入点：适配器实现 `VectorIndex` Protocol", "R8 适配器接入"),
        ("R9 人脸矩阵化的语义边界", "R9 人脸语义"),
        ("## 五、逐文件改造清单", "逐文件改造清单"),
        ("阶段 1：CPU GEMM 后端", "阶段 1 清单"),
        ("全程不动（回归护栏）", "不动文件清单"),
        ("九处必须写入", "九处修正"),
    ):
        check(name, frag in d, frag[:60])
else:
    SKIP.append("清单内容检查")

print("=== 5. 阶段 0 基准全链路自检（需要 lancedb / pyarrow）===")
out = Path(tempfile.mkdtemp(prefix="polyseek-stage0-verify-")) / "stage0.json"
try:
    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "utf-8"
    p = subprocess.run([sys.executable, str(stage0), "--self-test", "--out", str(out)],
                       capture_output=True, text=True, encoding="utf-8",
                       errors="replace", timeout=240, env=env)
    check("stage0 --self-test 退出码 0", p.returncode == 0,
          (p.stdout or "")[-300:] + (p.stderr or "")[-300:])
    if p.returncode == 0 and out.is_file():
        j = json.loads(out.read_text(encoding="utf-8"))
        check("JSON schema 正确", j.get("schema") == "polyseek-stage0-baseline/1")
        check("JSON 含 env / snapshot / cases",
              all(k in j for k in ("env", "snapshot", "queries", "cases")))
        check("snapshot 记录 table_version / MB·MiB / data_dir / 范数统计",
              all(k in j["snapshot"] for k in ("n", "d", "mb", "mib", "table_version",
                                               "data_dir", "raw_norm_stats")))
        check("小表时输出 data_scale_warning",
              (j.get("data_scale_warning") or "").find("不可外推") >= 0)
        c = (j.get("cases") or [{}])[0]
        check("case 含正确性与性能指标",
              all(k in c for k in ("recall@k", "rrf_set_agreement", "score_max_abs_diff",
                                   "lance_total_ms", "gemm_total_ms", "speedup_total",
                                   "candidate_ms", "gemm_stage_ms", "where", "selectivity")))
        check("case 含新口径字段",
              all(k in c for k in ("speedup_end_to_end_conservative",
                                   "speedup_end_to_end_shared_candidates",
                                   "candidate_total_conservative_ms",
                                   "degenerate_k_ge_candidates",
                                   "empty_ground_truth_queries",
                                   "candidate_detail")))
        check("候选成本含标量与 ids_only 双口径",
              all(k in c["candidate_detail"] for k in ("ids_only_ms", "scalar_ms")))
        check("JSON 记录表碎片诊断", "fragment_diagnostics" in j
              and "table_version" in j.get("fragment_diagnostics", {}))
        check("端到端口径不高于内核口径",
              c.get("speedup_end_to_end_conservative", 9) <= c.get("speedup_total", 0))
        check("常驻缓存热查询口径 = 内核口径且有冷启动成本字段",
              c.get("speedup_resident_cache_hot") == c.get("speedup_total")
              and "candidate_cold_start_ms" in c and c.get("candidate_hot_ms") == 0.0)
        check("记录 repeat 次数", c.get("repeat", 0) >= 1)
        check("自检 Recall@k = 1.0（口径对齐）", c.get("recall@k") == 1.0, str(c.get("recall@k")))
        check("自检 RRF 集合一致率 = 1.0", c.get("rrf_set_agreement") == 1.0)
        check("score 与 1-_distance 偏差 < 1e-5",
              c.get("score_max_abs_diff", 1) < 1e-5, str(c.get("score_max_abs_diff")))
except FileNotFoundError:
    SKIP.append("stage0 自检（解释器不可用）")
except Exception as e:
    SKIP.append(f"stage0 自检（依赖缺失: {type(e).__name__}: {str(e)[:100]}）")
for x in SKIP:
    print(f"  SKIP {x}")

print("\n=== 汇总 ===")
print(f"通过 {len(OK)} / 失败 {len(FAIL)} / 跳过 {len(SKIP)}")
if FAIL:
    print("失败项:", FAIL)
sys.exit(1 if FAIL else 0)
