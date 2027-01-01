# PolySeek v4.1 阶段 0：源码核对结论与逐文件改造清单

> 针对《PolySeek 相似度计算加速：最终技术方案与实施建议》的落地前复核。
> 该方案末尾指出："我目前审查的是两份附件中记录的项目调用链、基准实验及设计，并没有取得 PolySeek 完整源代码和 bench_similarity.py 本体……实际改造前仍需对照源码确认函数签名、索引数据结构和过滤表达式。"
> **本清单即为这一步的产物**：已对照完整源码逐项核实，确认方案主体成立，同时给出 9 处必须写入技术设计文档的修正/锚定，以及可直接分配给开发的逐文件清单。

复核范围：`PolySeek完整项目.zip` 全量源码（234 个文件）、`tools/verification/bench_similarity.py` 本体、`PolySeek_检索相似度CPU-GPU混合加速方案调研.md`、`PolySeek_v4_发版Feature说明.md`。
本轮同时交付可执行基线 `tools/verification/stage0_lance_baseline.py`，即方案"阶段 0：真实数据基准与诊断"的第 1 项工作。

---

## 一、结论摘要

**方案整体成立，且比预想更容易落地。** 有三条源码层面的好消息：

1. **过滤系统无需重写。** `compile_query()` 已经把 DSL 编译成 Lance/DataFusion 谓词，而 `LanceVectorIndex.scan()` 已经能用该谓词直接取候选行。方案里的 `CandidateProvider` 第一版可以只做"复用 + 选择率判定"，不必解析 SQL，也不必自建一套与 Lance 不一致的过滤实现——这正是方案 6.2 节要求的。
2. **稳定 ID 与表版本已现成。** `vector_id` 就是稳定业务键（图片=`asset_id`，视频帧=`{asset_id}_f{idx}`，人脸=`face_id`），`upsert_rows` 按它做 `merge_insert`；`tbl.version` 是现成的 int 版本号，可直接填 `SimilarityIndexSnapshot.table_version`。方案 6.4 节的三层映射有天然锚点。
3. **视觉与文本语义通道确实可以合并。** 二者共用同一个 `SigLIP2Embedder`（`embed_image_bytes` / `embed_text`）、同一个 `settings.siglip_dim=768`、同一张 `media_vectors` 表。方案 3.7 节担心的"不同模型产生的 768 维向量"在当前代码里不存在。

**但有一处必须纠正的架构约束**：方案第八节的统一返回格式只有 `ids / scores / meta`，**不足以支撑现有检索链路**。折叠、RRF、水合消费的都是 `VectorHit` 对象（含 `tags / bbox / timestamp / scene_id / frame_index / has_mosaic / duration`），不是裸 ID。新后端必须能按行号重建 `VectorHit`，见第三节 R1。

---

## 二、方案假设逐项核对

| # | 方案中的表述 | 源码事实 | 判定 |
|---|---|---|---|
| 1 | `LanceVectorIndex.search()` → `distance_type("cosine").where(prefilter=True).limit()`，`score=1-_distance` | `app/infra/lancedb_client.py:226` 完全一致 | ✅ |
| 2 | 通道并发由 `asyncio.to_thread` | `app/modules/search/service.py`，4 个 `_run(task)` 并发 | ✅ |
| 3 | 人脸多探针逐一 `search()`，按 `vector_id` 取 max | `app/modules/search/channels/face.py`，且再 `sorted(-score)[:top_k]` | ✅ |
| 4 | RRF 按名次、不跨通道比 cosine | `app/modules/search/fusion.py::_fuse` 用 `Σ w/(k+rank)`，代表片段按 `(贡献度,名次,原始分)` 选 | ✅ |
| 5 | 每通道最多 10000，`top_k` 上限 10000 | `config.py::top_k_per_channel=10000`；`dsl.py::top_k=Field(20, ge=1, le=10000)`。**两者是不同字段**：前者是每通道召回上限，后者是最终返回数 | ⚠ 见 R2 |
| 6 | 过滤条件由 DSL → SQL | `compiler.py::compile_filters` 输出 DataFusion 谓词；`base_where` 恒含 `is_searchable = true` | ✅ 见 R3 |
| 7 | 需要 `table_version` / `cache_generation` | `tbl.version`（int）、`tbl.list_versions()` 现成；`tbl.to_arrow()` 可拿全量快照，无需 pylance | ✅ 见 R4 |
| 8 | "不要把 GPU Cache 的物理行号当成永久 ID" | `vector_id` 已是稳定键，`upsert_rows` 按它 merge | ✅ 见 R4 |
| 9 | "视觉/文本合并前必须检查向量空间" | 共用 `SigLIP2Embedder`，同模型同维度同表 | ✅ 可合并，见 R5 |
| 10 | 单位：737.28 MB ≈ 703.13 MiB，FP16 368.64 MB ≈ 351.56 MiB | 核算一致：`240000×768×4 = 737,280,000 B = 737.28 MB = 703.125 MiB` | ✅ 已统一 |
| 11 | 24 万×512 = 468.75 MiB（并注明需用 N_face×512） | 一致（491.52 MB）；`face_dim=512` 在 `config.py` | ✅ |
| 12 | 3.1× 是 GEMM 原型内部比较，不是生产加速证明 | `bench_similarity.py` 的 `cpu_rowwise_baseline` 是 NumPy 逐行形状对照；脚本头部已标注"不等于 LanceDB Rust SIMD" | ✅ 见 R6 |
| 13 | "候选集、数据版本、Top-K、排序规则必须共用" | 现有 `fold_channel` / `fold_faces` / `_fuse` 已是后端无关实现，可直接复用 | ✅ 见 R7 |
| 14 | 新增引擎不应改动各通道业务实现 | 可行：`VectorIndex` 是 Protocol，只需给 `SearchService` 注入一个适配器 | ✅ 见 R8 |

---

## 三、九处必须写入技术设计文档的修正 / 锚定

### R1（关键）结果协议必须能重建 `VectorHit`

`app/modules/search/ports.py::VectorHit` 是 frozen dataclass，字段为：

```
vector_id, asset_id, node_id, media_type, score,
timestamp, scene_id, frame_index, tags(tuple), duration, has_mosaic, bbox
```

`fold_channel` / `fold_faces` 取 `rep`（VectorHit）构造 `Segment`；`_fuse` 把 `rep` 存入 `FusedHit.best`；`hydrate_hits` 消费 `segment_key` / `face_catalog`（含 `bbox`）。**只返回 `(id, score)` 会让这三层全部失效。**

因此统一结果协议应为：

```
SimilarityResult:
    hits: list[VectorHit]          # 必须重建，顺序按 (score 降序, global_id 升序)
    meta: {backend, device, batch_size, candidate_count,
           table_version, fallback_reason, timing{...}}
```

实现上由 `VectorStore` 持有各元数据列的数组（与 `V` 同一快照、同一行号），`hit(row, score)` 按行号取列回填；`ids/scores` 只是内部紧凑中间量，不作为对外协议。`stage0_lance_baseline.py::Snapshot.hit()` 已给出可运行原型。

### R2 `top_k` 三层语义已存在，不必新建三个字段

方案第 12 节第 1 条建议拆分 `per_channel_candidate_k / final_fusion_k / final_display_k`，并警告不要降低每通道 10000。警告完全正确，而源码里这三层其实已经存在，只是命名不同：

| 层级 | 现有实现 | 值 |
|---|---|---|
| 每通道召回上限 | `settings.top_k_per_channel` → 传给各 `Channel` 的 `limit` | 10000 |
| 融合候选全集 | `rrf_fuse_folded(entries, ...)` 返回全部 `FusedHit` | 不定 |
| 最终返回数 | `service.py` 的 `fused[: req.top_k]` | 默认 20，上限 10000 |

阶段 1 应**保持 `top_k_per_channel` 不变**，只在诊断里把三层候选量分别上报，不要另造字段造成双源真相。

### R3 `CandidateProvider` 第一版不解析 SQL，直接复用两个现成入口

`compiler.py::compile_filters` 生成的谓词形态（真实、可验证的受限集合）：

```
array_has_all(tags, ['cat','dog'])
array_has_any(tags, ['cat'])
duration >= 1.0 / duration <= 9.0
has_mosaic = true / false
media_type = 'image'
```

且 `compile_query()` 的 `base_where = _and("is_searchable = true", fsql if hard else "")`；`mode` ∈ `prefilter | channel | both` 决定 `hard` 与 `as_channel`。

因此候选获取可直接用**项目已有的** `LanceVectorIndex.scan()` 同款调用：

```
tbl.search().where(where, prefilter=True).limit(N).to_list()   # 取 vector_id 集合
→ id_to_row 映射成位图 / 行号列表 → 计算选择率 s
```

等价性由 Lance 自己保证，完全满足方案 6.2 节"不能重新开发一套与 LanceDB 不一致的过滤系统"和"不要在第一版解析任意 SQL 表达式"。对**无法映射的复杂 where**，直接回退 `LanceVectorIndex.search()` 原路径。

`stage0_lance_baseline.py::candidate_mask()` 已实现并实测这条路径，同时把 `candidate_ms` 计入基准——这是方案 10.3 要求的 `Candidate Time`。

### R4 稳定 ID、表版本、快照加载的现成锚点

| 方案概念 | 源码锚点 |
|---|---|
| `vector_row_ids` / `business_ids` | `vector_id` 列：`ingest.py` 图片取 `a.asset_id`，视频帧取 `f"{asset_id}_f{idx}"`，人脸取 `face_id`；`face_schema` 的 `vector_id` 注释即 `= face_id` |
| `id_to_row` | 由 `to_arrow()` 的 `vector_id` 列顺序构建；`upsert_rows` 用 `merge_insert("vector_id")`，故键稳定 |
| `table_version` | `tbl.version`（int，实测 lancedb 0.42.1 返回 2）；另有 `tbl.list_versions()` 可取元数据 |
| `vectors` | `to_arrow()` 的 `vector` 是 `FixedSizeListArray`，`col.values.to_numpy().reshape(N, D)` 直接得 C-contiguous FP32（实测 600×768 通过） |
| `valid_mask` | `is_searchable` 列 + 候选位图；`base_where` 恒含 `is_searchable = true` |
| 增量 append | `app/core/ingest.py` 的 `upsert_rows` 调用点（`_ingest_chunk_fast` / 批量路径）、`sync_projections` 只改标量列不重算嵌入；`maybe_optimize` 会做物理碎片合并 |

`Snapshot` 的字段可直接定为：`table_version / cache_generation / ids / id_to_row / V / meta_cols / valid_mask / dimension`。**注意 `media_schema` 没有 `bbox` 列**（`face_schema` 才有），`LanceVectorIndex._to_hit` 用 `r.get("bbox")` 兼容；构造 `VectorHit` 时 media 快照的 bbox 一律为 `None`。

### R5 视觉 / 文本语义合并：条件已满足，但必须在引擎内做，不动通道

`SearchService.__init__` 里 `VisualChannel` 与 `SemanticChannel` 注入的是**同一个** `index`、`embedder`、`top_k_per_channel`；`SigLIP2Embedder` 同时提供 `embed_image_bytes` 与 `embed_text`，`settings.siglip_dim=768`。合并条件（同表 / 同维度 / 同归一化约定 / 同 where / 同快照版本）在现状下成立。

但不要在 `service.py` 里合并两个 `_run(task)`：那会改变 `ChannelResult.channel` 的语义与 `fusion.weights` 的通道名。正确位置是**引擎的调度器**：两次 `search()` 落到同一兼容组，合并成 `Q[2,D]` 一次 GEMM，再按各自行拆回两个 `list[VectorHit]`，通道名、RRF 权重、折叠逻辑全不变。

### R6 `bench_similarity.py` 本体的口径确认

- `cpu_rowwise_baseline`：`for q in Q: dots = V @ q` —— NumPy gemv 逐行形状对照，**不是** Lance Rust SIMD，脚本头部已注明；
- `cpu_gemm`：`qb @ v.T` + 可选 `ThreadPoolExecutor` 行分片 + `merge_topk`；
- `GpuContext`：`torch` 可选，`torch.cuda.is_available()` 失败即抛 `RuntimeError`，`main` 捕获后打印 `[回退]` 并继续；
- `hybrid_search`：无 CUDA 时 `ctx=None`、`g=0`，退化为 CPU 双分片，**用于验证确定性归并协议本身**（自检 Recall@50=1.0）；
- 输出 `--json` 结果；`exact_ground_truth` 取 `cpu_gemm(bs=8)`。

方案的判断（3.1× 是立项依据而非生产加速证明）与源码完全一致。真实 Ground Truth 由新增的 `stage0_lance_baseline.py` 补齐。

### R7 确定性排序：融合层已有，通道内需补

`fusion.py::_fuse` 末尾已按 `(-rrf_score, min(rank), asset_id, segment_key)` 做 None 安全确定性排序；`postprocess.py::fold_channel` 按 `(-score, asset_id, segment_key)`。缺的是**通道内 Top-K 边界**：新后端必须按 `(-score, global_id)` 稳定排序（方案 7.4 节），且不能用 `abs(a-b)<eps` 做模糊相等（不具传递性）。`stage0_lance_baseline.py::gemm_search` 用 `np.lexsort((ids, -sc))` 实现，边界复核留待阶段 1。

### R8 最干净的接入点：适配器实现 `VectorIndex` Protocol

`ports.py::VectorIndex` 是 `Protocol`，只要求：

```
search(self, vector: Sequence[float], *, where: str, limit: int) -> list[VectorHit]
scan(self, *, where: str, limit: int) -> list[VectorHit]
```

因此阶段 1 **不需要修改 `service.py` 的编排逻辑、`channels/*`、`fusion.py`、`postprocess.py`、`dsl.py`、`compiler.py`**：在 `app/main.py` 装配处把 `LanceVectorIndex(media_tbl)` / `LanceVectorIndex(face_tbl)` 换成 `SimilarityEngineAdapter(...)` 即可。适配器实现上述两个方法，`search` 内部把单查询提交给 `SimilarityScheduler`（可凑微批后返回属于本查询的结果），`scan` 直接委托原 `LanceVectorIndex.scan()`（T-s 通道本来就无向量计算）。

这比"让各通道原先调用的入口在内部委托"更具体，且 `FaceChannel` 的多探针调用会自然落到引擎、可在调度器里矩阵化，无需改 `face.py`。

### R9 人脸矩阵化的语义边界

`FaceChannel.run` 现状：

```
probes = embedder.embed_query_faces(payload, pick=self.pick)
for vec, _bbox, _score in probes:
    for h in self.index.search(vec, where=where, limit=self.top_k):
        merged[h.vector_id] = max(score)
hits = sorted(merged.values(), key=-score)[:self.top_k]
```

方案 3.6 节"不要改为先跨探针取 max 再选 Top-K"的判断准确。矩阵化后必须保持：**每个探针独立取 `top_k` → 按 `vector_id` 取 max → 全局截断 `top_k`**。`face_schema` 的 `vector_id` 即 `face_id`，`bbox` 是字符串列，重建 `VectorHit` 时按 face 快照取。

---

## 四、阶段 0 交付与实测

### 4.1 新增 `tools/verification/stage0_lance_baseline.py`

方案阶段 0 第 1 项"检查并运行 bench_similarity.py / 获取真实 Lance 原路径性能数据"的可执行交付。全部口径复用项目现有代码：

| 环节 | 实现 |
|---|---|
| 过滤表达式 | `compile_query(SearchRequest(semantic_text=..., filters=Filters(...))).base_where` |
| 候选集合 | `tbl.search().where(where, prefilter=True).limit(N).to_list()` → `candidate_mask()` |
| Ground Truth | `LanceVectorIndex.search()`（逐查询，与线上一通道一查询一致） |
| CPU 对照 | `Q @ V.T` + 掩码 + `argpartition` + `lexsort` 确定性 Top-K + 重建 `VectorHit` |
| 正确性指标 | `Recall@k` / `top1_change_rate` / `top10_set_change_rate` / `rank_shift_p95` / `score_max_abs_diff` / `rrf_set_agreement`（走 `fold_channel` + `rrf_fuse_folded`） |
| 性能指标 | `lance_ms` / `gemm_ms`（摊到每查询）/ `lance_total_ms` / `gemm_total_ms` / `speedup_total` / `candidate_ms` / `gemm_stage_ms{compute,topk,hit}` |
| 环境与快照 | Python / numpy / lancedb / pyarrow / 线程环境变量 / OS；`N, D, MB, MiB, table_version` |
| 输出 | `--out xxx.json`，schema `polyseek-stage0-baseline/1` |

运行：

```bash
# 目标机（Windows + Conda + RTX 4070），项目根目录
python tools/verification/stage0_lance_baseline.py --out stage0_baseline.json
python tools/verification/stage0_lance_baseline.py --out stage0_full.json --full

# 无真实数据时的全链路自检（临时 Lance 表，不碰 MS_DATA_DIR）
python tools/verification/stage0_lance_baseline.py --self-test --out /tmp/stage0.json
```

`--full` 展开方案 10.4 的参数矩阵：`Query Batch {1,4,8,16,32,64}`、`Top-K {10,100,1000,10000}`、过滤组 `{none, media_image, mosaic_false, duration_gte, tags_all, tags_any}`；`--chunk-rows` 测 CPU 分块与线程参数影响。

### 4.2 本轮自检结果（**仅验证链路，不是性能结论**）

临时表 600 行 / 768 维 / `table_version=2`，Python 3.12.12 / numpy 2.5.5 / lancedb 0.42.1 / Linux x86_64，8 条真实表内向量作查询，`top_k=100`：

| 过滤组 | 选择率 | B | Lance p50 | GEMM/查询 p50 | Recall@100 | RRF 一致率 | Δscore |
|---|---:|---:|---:|---:|---:|---:|---:|
| none | 100% | 1 | 5.36 ms | 0.45 ms | 1.00000 | 1.0000 | 1.2e-07 |
| none | 100% | 8 | 5.36 ms | 0.48 ms | 1.00000 | 1.0000 | 2.4e-07 |
| media_image | 75% | 8 | 4.73 ms | 0.22 ms | 1.00000 | 1.0000 | 2.4e-07 |
| mosaic_false | 85.7% | 8 | 3.96 ms | 0.27 ms | 1.00000 | 1.0000 | 2.4e-07 |

**这条自检最重要的价值是口径证明**：归一化 GEMM 的 `dot(q,v)` 与 Lance 的 `1 - _distance` 最大偏差仅 `2.4e-07`，Recall 与 RRF 集合一致率均为 1.0，说明方案第六节要求的"相似度定义、Top-K 和结果协议共用"在真实 Lance 表上成立。600 行小表的加速比**不得外推**到 24 万行目标机；`candidate_ms`（16~49 ms）在小表上主要是 Lance 首次查询开销，恰是阶段 0 要在真实数据上分解清楚的项。

### 4.3 阶段 0 剩余验收项（需在目标机完成）

按方案阶段 0 验收"能够确定当前瓶颈究竟在相似度计算、过滤还是结果处理"：

1. 运行 `--full`，导出 JSON，记录 `candidate_ms` 与 `gemm_stage_ms` 占比；
2. 用真实 `MS_DATA_DIR`（24 万图片 + 800 视频 + 人脸表）跑一遍，得到 `N_face×512` 的真实人脸表规模（方案 4.2 已提醒不能拿图片数代替）；
3. 用 `SearchService` 的真实请求日志分解各通道 `elapsed_ms`（响应里已有 `channels[].elapsed_ms` 字段），定位人脸探针重复扫描与 `top_k` 物化成本；
4. 记录 `OMP_NUM_THREADS` / `OPENBLAS_NUM_THREADS` / `MKL_NUM_THREADS` 与物理核数，作为阶段 1 线程预算校准输入；
5. 报告统一使用 **MB（十进制）与 MiB（二进制）双标**，不混用。

---

## 五、逐文件改造清单

按方案第十一节四阶段编排，标注【新增】【修改】【不动】与依赖的真实签名。

### 阶段 0（本轮已交付，不改业务代码）

| 文件 | 动作 | 内容 |
|---|---|---|
| `tools/verification/stage0_lance_baseline.py` | 【新增】 | 真实 Lance Ground Truth vs CPU GEMM 基准；`--self-test` / `--full` / `--out` |
| `docs/实施与审核/PolySeek_v4.1_阶段0源码核对与逐文件改造清单.md` | 【新增】 | 本文档 |
| `docs/实施与审核/PolySeek_相似度加速调研附件/stage0_selftest.json` | 【新增】 | 自检基线 JSON |

### 阶段 1：CPU GEMM 后端（首要交付）

| 文件 | 动作 | 具体改动与约束 |
|---|---|---|
| `app/core/similarity_config.py` | 【新增】 | `MS_DATA_DIR/similarity_config.json` 原子读写；字段照方案 9.2；默认 `query_batch_size=8`、`cpu.chunk_rows=16384`、`accuracy.fp16_storage=false`、`fallback.enabled=true`；`gpu_ratio="auto"` |
| `app/modules/similarity/__init__.py` | 【新增】 | 导出 `SimilarityEngine` / `SimilarityEngineAdapter` |
| `app/modules/similarity/base.py` | 【新增】 | `SimilarityBackend` 接口：`warmup / search_batch / append / invalidate / stats / close`；`SimilarityResult(hits: list[VectorHit], meta: dict)`（见 R1） |
| `app/modules/similarity/vector_store.py` | 【新增】 | `VectorStore`：`load_snapshot(tbl)` / `append(rows)` / `invalidate(table_version)` / `hit(row, score)`；`tbl.to_arrow()` 建 C-contiguous FP32 `V` + `ids/id_to_row/meta_cols/valid_mask/dimension`；绑定 `tbl.version`（R4）；media 表无 bbox 列 |
| `app/modules/similarity/candidate_provider.py` | 【新增】 | 输入 `where: str`（来自 `compiler.compile_query`），复用 `tbl.search().where(prefilter=True).limit(N)` 拿候选；输出位图 / 行号表 / 选择率 `s`；不可判定谓词 → 返回 `unsupported` 触发 Lance 回退（R3） |
| `app/modules/similarity/topk.py` | 【新增】 | 分块 `Top-K`：`argpartition` + `lexsort((global_id, -score))`；禁止模糊 eps 相等（R7）；`cpu_chunk_rows` 默认 16384 |
| `app/modules/similarity/merger.py` | 【新增】 | 跨分片确定性归并；`(global_id, score, shard_id, shard_rank)` → `(-score, global_id)`；边界候选交 `diagnostics` 做 fp32 复核 |
| `app/modules/similarity/scheduler.py` | 【新增】 | `SimilarityScheduler`：兼容组（同表/同维度/同归一化/同快照/同 where 或独立掩码）、微批队列、`batch_wait_ms=0` 默认不等待、统一线程预算（`cpu_blas_threads` / `cpu_query_threads` / `cpu_channel_threads`，防超订阅）；负责视觉+文本同组 GEMM 拆分回各通道（R5）、人脸多探针矩阵化但保持"每探针 top_k 再按 vector_id 取 max"（R9） |
| `app/modules/similarity/engine.py` | 【新增】 | 总入口；`auto/cpu/gpu/hybrid` 选择、单次请求回退、连续失败降级、恢复探测；产出 `meta` |
| `app/modules/similarity/backends/lance_backend.py` | 【新增】 | 薄封装现有 `LanceVectorIndex`，作为真值与最终兜底 |
| `app/modules/similarity/backends/cpu_backend.py` | 【新增】 | NumPy/BLAS `Q @ V.T` + 分块 Top-K + 重建 `VectorHit`；FP32 精确路径 |
| `app/modules/similarity/adapter.py` | 【新增】 | **关键接入点**：实现 `ports.VectorIndex` 的 `search(vector, *, where, limit)` 与 `scan(*, where, limit)`（R8） |
| `app/modules/similarity/diagnostics.py` | 【新增】 | 性能/缓存/回退/显存诊断数据，供 `/status` 与 `scripts/doctor.py` 消费 |
| `app/main.py` | 【修改】 | 仅改 `SearchService(...)` 装配处（现第 64-70 行）：`LanceVectorIndex(media_tbl)` / `LanceVectorIndex(face_tbl)` → `SimilarityEngineAdapter(...)`；`feature flag` 关闭时保持原样；lifespan 关闭时 `engine.close()` |
| `app/modules/admin/` 新增 `similarity_router.py` | 【新增】 | `GET/PUT /api/admin/similarity/config`、`GET /api/admin/similarity/status`；状态区分 Requested / Active Backend、Configured / Actual batch size（方案 9.3） |
| `app/main.py`（路由注册） | 【修改】 | `include_router(similarity_router)` |
| `static/admin.html` / `static/llm-config.js` | 【修改】 | 搜索页折叠面板「⚡ 相似度计算」：后端四选 + `query_batch_size` 滑块 1~64（默认 8）；高级参数折叠；状态栏显示 Active Backend 与降级原因 |
| `scripts/doctor.py` | 【修改】 | 增加「相似度后端」诊断段（复用 `ort_runtime.py` 的 GPU 优先/CPU 兜底/可读原因模式） |
| `app/infra/lancedb_client.py` | 【不动】 | **`LanceVectorIndex.search` 签名与实现逐字保持**；快照逻辑放 `vector_store.py` |
| `app/modules/search/{service,compiler,dsl,fusion,postprocess,ports,broker,local_node}.py`、`channels/*` | 【不动】 | 通过适配器注入（R8） |
| `app/core/config.py` | 【不动】 | `top_k_per_channel=10000` 保持（R2）；相似度专属配置走独立文件 |

### 阶段 2：Torch GPU 后端

| 文件 | 动作 |
|---|---|
| `app/modules/similarity/backends/gpu_backend.py` | 【新增】PyTorch CUDA：`V` 常驻显存（FP32）、增量 append、`Q @ V.T` 分块 `torch.topk`、设备侧筛选、`memory_allocated/reserved` 监控、`memory_reserve_ratio=0.15`、CUDA 异常与 NaN/Inf 回退 |
| `app/modules/similarity/vector_store.py` | 【修改】增加 GPU 镜像快照与 `cache_generation`，与 CPU 快照绑定同一 `table_version`（方案 6.4） |
| `app/modules/similarity/engine.py` / `scheduler.py` | 【修改】加入 GPU 能力探测、健康探测、两次失败分层回退（单次请求 → `DegradedCPU`） |
| `app/modules/similarity/diagnostics.py` / `similarity_router.py` | 【修改】上报 GPU 状态、显存、Vector Cache、Table Version |
| `app/core/similarity_config.py` | 【修改】启用 `gpu` 配置块（`dtype=float32`、`chunk_rows=65536`、`device=auto`） |

### 阶段 3：Hybrid + UI + Auto

| 文件 | 动作 |
|---|---|
| `app/modules/similarity/backends/hybrid_backend.py` | 【新增】Query / Channel / Row 三种分片（**优先级按方案 7.4：Query → Channel → Row**），双端并行、统一分片协议、`merger.py` 确定性归并；`gpu_ratio="auto"` 由 `P_g/(P_g+P_c)` 校准，不写死 0.7 |
| `app/modules/similarity/scheduler.py` / `engine.py` | 【修改】任务分配、`auto` 15% P95 启用门槛、恢复探测、影子对照 |
| `static/admin.html` / `static/llm-config.js` | 【修改】开放 hybrid、运行状态与降级诊断 |
| `app/modules/similarity/diagnostics.py` | 【修改】`timing{candidate,compute,topk,merge}`、Fallback Reason、Batch Size 实际值 |

### 全程不动（回归护栏）

`app/modules/search/fusion.py`（RRF）、`postprocess.py`（折叠）、`compiler.py`（谓词）、`dsl.py`（请求模型）、`ports.py`（协议）、`app/modules/assets/repository.py`（水合）、`broker.py` / `local_node.py` / `remote_node.py`（联邦）、`app/core/ingest.py`（入库主链路，仅在 append 挂钩点增量调用）、`app/core/vlm_backends.py` / `llm_manager.py` / `proxy_support.py`（LLM 与代理体系）。

---

## 六、方案"五个细节"对照源码的结论

| # | 方案主张 | 源码核对结论 |
|---|---|---|
| 1 | 不要默认降低每通道 Top-K=10000；拆分三层 k | **警告成立，且三层已存在**（`top_k_per_channel` / `rrf_fuse_folded` 全集 / `req.top_k`），保持现值即可，见 R2 |
| 2 | 不要把物理行号当永久 ID | **成立且有现成方案**：`vector_id` 稳定键 + `merge_insert("vector_id")` + `tbl.version`，见 R4 |
| 3 | batchsize=8 不等于每次检索有 8 条查询，需真微批队列 | **成立**：`SearchService` 一次请求最多产生 1 visual + 1 semantic + N face probes；`scheduler.py` 必须做兼容组与 `batch_wait_ms=0` 立即执行，见 R5/R9 |
| 4 | 第一版不同时引入 FP16/TF32/自定义 Kernel/ANN | **成立**：`rebuild_indexes.py` 目前主动删除向量索引、只留标量索引并声明"暴力检索 + prefilter"，与方案一致 |
| 5 | 不要让三套后端各自实现过滤/排序/合并 | **成立且更易做到**：`CandidateProvider` 复用 `compile_query` + `scan`，`fold_channel`/`_fuse` 已是后端无关，见 R3/R7 |

---

## 七、修正后的统一接口（锚定真实类型）

```python
# app/modules/similarity/base.py
class SimilarityBackend:
    def warmup(self) -> None: ...
    def search_batch(self, queries: np.ndarray, *, where: str,
                     top_k: int) -> list[SimilarityResult]: ...
    def append(self, rows: list[dict]) -> None: ...
    def invalidate(self, table_version: int) -> None: ...
    def stats(self) -> dict: ...
    def close(self) -> None: ...

@dataclass
class SimilarityResult:
    hits: list[VectorHit]     # 必须重建（R1），顺序 (-score, global_id)
    meta: dict                # backend / device / batch_size / candidate_count /
                              # table_version / fallback_reason / timing{...}

# app/modules/similarity/adapter.py —— 实现 ports.VectorIndex（R8）
class SimilarityEngineAdapter:
    def search(self, vector: Sequence[float], *, where: str,
               limit: int) -> list[VectorHit]: ...
    def scan(self, *, where: str, limit: int) -> list[VectorHit]: ...
```

与方案第八节原接口的差异：`candidate_plan` 收敛为 `where: str`（由现有 `compile_query` 生成，避免另造 DSL）；返回 `list[VectorHit]` 而非 `ids/scores`；`meta` 作为旁路统计不进入业务结果字段。这样 `service.py` 的响应结构、`channels[].elapsed_ms`、`items` 与 RRF 算法逐字不变。

---

## 八、下一步

1. 在目标 Windows + Conda + RTX 4070 环境运行 `stage0_lance_baseline.py --full`，产出真实 `stage0_full.json`；
2. 按第 4.3 节完成瓶颈归因与线程环境记录，据此校准 `cpu.chunk_rows` / 线程预算；
3. 若 `candidate_ms` 占比显著，先优化 `CandidateProvider` 的候选获取（可评估利用现有标量索引 `is_searchable / has_mosaic / media_type / duration / tags`），再进入阶段 1；
4. 阶段 1 起，每个阶段的验收都必须以 `stage0` 的 Lance Ground Truth 为对照，运行方案 10.2 / 10.3 的指标集，结果以 JSON 存档备查。

> 本文档只做源码核对与改造规划，**未修改任何业务代码**。v4 既定发版边界不变，相似度引擎为 v4.1 工作。

---

# 十二、目标机实测后的修订：候选获取的性能路径

> 依据《PolySeek_v4.1_阶段0目标机结果诊断与脚本修正.md》。本节**修订**第三章 R3 与第五章阶段 1 清单中
> `CandidateProvider` 的设计，是阶段 0 归因带来的实质性变更。

## 12.1 修订内容

R3 的结论"**语义层面**复用 `compile_query` + `scan` 谓词、`CandidateProvider` 首版不解析 SQL"**仍然成立**；但"第一版只做复用 + 选择率判定、每次查 Lance 取候选"在**性能层面不成立**。

目标机实测 `candidate_ms = 3.9 ~ 41.5 ms`，而 GEMM 内核仅 `0.06 ~ 4.45 ms`；把候选获取计入后，收益从内核口径的 `×8~×55` 降到端到端 `×1.4~×4`（位图可复用）或 `×0.2~×0.65`（每条查询重新取候选）。**候选获取会吞掉 GEMM 的全部收益。**

因此阶段 1 的 `vector_store.py` 与 `candidate_provider.py` 调整为：

| 组件 | 修订后职责 |
|---|---|
| `VectorStore` 快照 | 从"向量矩阵 + 元数据列"升级为"**向量矩阵 + 标量列 + 位图缓存 + 版本绑定**"：把 `is_searchable / media_type / has_mosaic / duration / tags` 常驻为 numpy 数组，与 `V` 同一行号、同一 `table_version` |
| `ScalarColumnCache`（`candidate_provider.py` 内） | 由**受限谓词集合**在进程内直接求值位图，不触发 Lance 查询；位图按 `(table_version, where)` 缓存 |
| 失效 | 写库成功后随 `cache_generation` 失效；`invalidate(table_version)` 原子替换快照，搜索过程中不修改在用矩阵 |
| 无法映射的 where | 回退 `LanceVectorIndex.search()` 原路径不变，并在 `/status` 上报 `fallback_reason` 与回退率 |
| 验收门禁 | `candidate_ms` 从诊断指标升为**门禁指标**：端到端 P95 必须优于 Lance 原路径，否则不切换后端 |

`Snapshot` 已有的 `meta` 字典与 `valid_mask` 概念是这套缓存的雏形，阶段 1 直接扩展，不新增模块。

## 12.2 阶段 1 逐文件清单增补

| 文件 | 原条目 | 增补 |
|---|---|---|
| `app/modules/similarity/vector_store.py` | 快照含 `meta_cols / valid_mask` | 常驻 5 个标量列为 numpy 数组；快照字符串扩展为"向量+标量列+位图缓存+版本绑定" |
| `app/modules/similarity/candidate_provider.py` | 复用 `scan` 取候选、选择率判定 | 首版即实现 `ScalarColumnCache`：受限谓词进程内求值 + `(table_version, where)` 位图缓存 + 失效；Lance 取候选仅作为回退路径 |
| `app/modules/similarity/diagnostics.py` | 性能/缓存/回退诊断 | `candidate_ms` 与 `fallback_rate` 参与门禁判定 |
| `stage0_lance_baseline.py` | 阶段 0 基准 | 报告 `speedup_end_to_end_conservative` / `speedup_end_to_end_shared_candidates`，以端到端口径定结论 |

## 12.3 基准脚本口径修正（已落地）

1. `Snapshot` 加载时**归一化 `V`**（记录 `raw_norm_stats`）——修复 `Δscore=3.76e-04`、`Recall@100=0.99875`；实证：旧行为 `3.19e-04` → 修复后 `4.8e-07`。**阶段 1 `VectorStore.load_snapshot()` 必须照此实现。**
2. 空候选集两边都空 → `recall=1.0`，新增 `empty_ground_truth_queries`；`k ≥ 候选数` 新增 `degenerate_k_ge_candidates` 标记，避免把退化的 `Recall=1.0` 当作正确性证明。
3. 三种加速比口径并列，日志与 JSON 以 `speedup_end_to_end_*` 为准。
4. 打印实际 `MS_DATA_DIR` 绝对路径，`N < 10000` 输出 `data_scale_warning`。

## 12.4 阶段 0 门禁（覆盖第 4.3 节）

在 `N` 达到正式库规模、`data_scale_warning=null`、`score_max_abs_diff < 1e-5`、非空候选组 `Recall@k=1.0` 且 `rrf_set_agreement=1.0`、并以端到端口径报告收益之前，**不进入阶段 1 实现**。`table_version=392` 而仅 459 行也提示：阶段 2 GPU 缓存须应对高频小批 upsert，`invalidate()` 与原子快照替换是硬要求。

---

# 十三、149176 行真机实测后的开发决策修订

> 依据《PolySeek_v4.1_阶段0_15万级实测分析与开发决策.md》。本节修订第五章阶段 1 清单与第十一节的四阶段路线。

## 13.1 阶段 1 立项成立，但首发必须捆绑三项

真机实测（Windows / numpy 1.26.4 / 149176×768）给出**口径无关**的证据：同一过滤组同一 k 内，`B=8` 相对 `B=1` 在 `k≤1000` 稳定 **1.75~2.81×**；`rrf_set_agreement` 60 个组合中 59 个为 1.0。CPU 批量 GEMM **批准立项**，`query_batch_size=8` 默认值首次获得真机支撑。

但**不允许只交付 GEMM**。第十二章已确立 `ScalarColumnCache` 为阻塞项，本轮新增两项同为 P1 阻塞：

| 组件 | 真机证据 | 清单位置（第五章） |
|---|---|---|
| `ScalarColumnCache` + `(table_version, where)` 位图缓存 | 位图复用端到端 **3.8~5.9×**；每查询重取候选 **0.48~0.73×（负收益）** | `candidate_provider.py` / `vector_store.py` |
| 选择率分流（s=0 短路 / 低 s gather / 高 s bitmap） | `tags_*` 候选为 0 仍跑全表 GEMM，`gemm/query` 4~59 ms | `candidate_provider.py` / `scheduler.py` |
| 结果延迟物化（紧凑 `(row,score)` → 只对最终条目建 `VectorHit`） | `k=10000` 时 B 收益塌到 **1.05×**（对比 k=100 的 2.63×），瓶颈在构造 10000 个 `VectorHit` | `topk.py` / `merger.py` / `cpu_backend.py` |

**验收门禁改为端到端 P95**（优于 Lance 原路径 + `Recall@k=1.0`），内核加速比仅作诊断。

## 13.2 阶段 2（GPU）推迟，阶段 3 同步后置

修订第十一章四阶段路线：

- `table_version=223726` 对 149176 有效行、库仍在建设中且高频 upsert → GPU 常驻缓存的 `cache_generation` / `table_version` 频繁失效，方案 6.4 节"缓存与候选集同一有效快照"难以稳定成立；
- CPU GEMM 已把小 k 计算压到 5~50 ms，GPU 相对 CPU GEMM 的 15% P95 启用门槛未必达成；
- cuVS / Faiss 的 Windows+Conda 部署 spike 在库未稳定前做，结论会被 IO 噪声污染。

**阶段 1 稳定运行、入库完成、版本变化频率下降后**，用同一套 `stage0` 指标 + `bench_similarity.py --backend all` 重评 GPU；达标才启动阶段 2，Hybrid 顺延。不提前采购 Faiss/cuVS、不写 CUDA Kernel。

## 13.3 P0 必做（取可信 Ground Truth）

1. 换用新版脚本重跑（本轮再修了第 4 处口径：候选获取列裁剪）；
2. **先 `tbl.optimize()` 再取 Ground Truth**，optimize 前后各测一次。`table_version=223726` 与 `lance=6.8~24 秒/查询`、且与 k 无单调关系，说明耗时主导项是 fragment/deletion 调度而非 cosine（0.229 GFLOP）；脚本已加 `fragment_diagnostics()` 与 `total_fragments>100` 告警；
3. 加 `--repeat` / warmup 降噪，再谈 `cpu.chunk_rows` 与线程预算校准；
4. 在建库阶段 Q5 的 `maybe_optimize(1800s)` 节流可能让碎片累积，**入库完成后显式跑一次无条件整理**再做性能评估。

## 13.4 明确不做

不用 ×900~×4800 汇报；不因 `Δscore=4.22e-04`（归一化口径 bug）引入 fp16/TF32/精度复核；不降低 `top_k_per_channel=10000`；不提前引入 IVF_PQ/ANN。

---

# 十四、外置盘 + 64637 碎片环境归因后的决策修订

> 依据《PolySeek_v4.1_阶段0_外置盘碎片环境归因与最优决策.md》。本节**优先于**第十二、十三章的执行顺序。

## 14.1 根因钉死

新版脚本实测 `fragments=64637 / data_files=64637 / deletion_files=2 / version_count=223726`，对 149176 行即 **2.31 行/fragment、7.09 KB/文件**。`lance=22.0~26.1 秒` 与 `candidate_ms(scalar)=19.8~21.1 秒` 比值 0.85~0.96 且与 k、过滤选择率无关 → 瓶颈是**扫描 64637 个小文件的元数据 IO**（约 0.34 ms/fragment），叠加 USB–SATA 易驱线随机小 IO 与 5% 剩余空间的写入放大。GEMM 内核 20~72 ms 仅占端到端约 0.1%，故 `×内核 250~1200` 为幻觉，**`×端到端 1.049~1.247` 为真实**。

成因核对：`upsert_rows` 每次 `merge_insert` 提交产生一个新 version + fragment；`_ingest_chunk_fast` 每批（默认 16）一次提交（24 万/16≈15000 次），逐行路径 `ingest.py:241`、`scripts/ingest.py:132` 更碎；`ingest_all.py` 仅在脚本末尾 optimize，而 `tbl.optimize()` 默认 `cleanup_older_than=7 天`，近期写入的 223726 个版本基本不会被 prune。

## 14.2 执行顺序（覆盖第十三章 P1 的前置条件）

**P0（运维，零代码风险）优先于一切编码**：停服停写入 → 查剩余空间绝对值并备份 → 推荐把库复制到内置盘/剩余 ≥20% 的盘（换盘本身即数量级收益）；原地整理则 `cleanup_old_versions(older_than=timedelta(0))` 释放旧版本 → `tbl.optimize()` compaction → 验证行数与检索结果 → `--full --repeat 2` 重测。

**P0.5 根因治理（仅建议，待审核，不动默认值）**：写入批次与推理批次解耦（`--write-batch` 256/512）、长跑入库每 N 批 `compact_files()`、在建库期显式周期 `cleanup_old_versions`。

**P1 修订**：正确性门禁已全部通过（`Δscore=2.4e-07~1.01e-06`、`Recall` 全 1.00000、`RRF` 全 1.0000），技术立项保留；但**当前端到端仅 1.05~1.25×，不上线、不启动核心编码**，必须在 P0 整理后的库上以端到端 P95 重评。首发仍捆绑三项（第十二、十三章）。

**P2**：GPU/Hybrid 继续推迟——GPU 对元数据 IO 零帮助，即便 compaction 后 Lance 降到数百毫秒，CPU GEMM 25 ms 也已足够。

## 14.3 阶段 1 设计补充

- `ScalarColumnCache` 的**冷启动成本**必须作为 `/status` 指标上报；在建库期高频失效（20 秒冷启动反复支付）时引擎应自动回退 Lance 原路径，复用方案 9.4 降级状态机。
- 基准脚本已加 `--repeat N`（计时取中位数）与 `candidate_cold_start_ms` / `candidate_hot_ms` / `speedup_resident_cache_hot`：常驻缓存热查询口径 = 内核口径，但仅在缓存未失效期间成立。

---

# 十五、路线 B 原地整理落地（v4.1 阶段 0 收尾）

> 依据《PolySeek_v4.1_原地整理路线B_操作流程与性能评估.md》。用户接受路线 B、不备份不拷贝；
> 库约 238 GB、剩余空间 5%、外置盘易驱线；尚有约 14 万张未入库、大量数据只完成 `ingest_all.py --faces --faces-video`。

**四步硬顺序（沙盒真实链路实测确认）**：`cleanup → compact → reclaim → verify`。
关键修正：`64637` 个小 data files 属于**当前版本**，`cleanup` 删不掉（`data_files_removed=0`）；
只有 `compact` 把它们合并进新 manifest 后，第二次 cleanup（reclaim）才能删（`data_files_removed` 接近 64637），
**238GB 大头在 reclaim 释放**。只做一次 optimize 会误以为整理完成。

新增 `scripts/compact_lancedb.py`：`inspect / fingerprint / cleanup / compact / reclaim / verify / all`，
显式 `--i-have-stopped-all-writers`、psutil 进程扫描、原子状态 `compact_state.json`、三处 checkpoint、
API 能力探测与 ImportError 回退、行数不变护栏；`tools/verification/compare_compact.py` 做整理前后基准对比；
`tools/verification/verify_compact_plan.py` 42 项安全护栏契约验证（已纳入 10 套回归，47/47）。

安全保证对应 4 条约束：全程不写任何行/标量/SQLite/索引；只删不被最新 manifest 引用的文件；
Lance 原子 manifest + `delete_unverified` 默认 False + `script_guard` 4 秒宽限使 Ctrl+C/X/关机注销
均不破坏当前版本；每步幂等可恢复。`compact_state.json` / `compact_reports/` 在 `MS_DATA_DIR` 下、
不进 `lancedb/`、不新增表/列。

**阶段 1 门禁追加**：整理后必须以 `--full --repeat 2` 重跑并用 `compare_compact.py` 判读，
`total_fragments` 骤降、`lance_ms.p50` 数量级下降、三条正确性护栏通过、端到端 P95 稳定优于 Lance 原路径，
才启动编码。后续 14 万张入库的防再碎片化（分批+每批 rebuild_indexes、`--write-batch`、周期 compact/prune）
列为**待审核建议**，本轮不改任何默认值。

---

# 十六、全项目数据操作审查与修复（收尾）

依据《PolySeek_v4.1_全项目数据操作审查与修复报告.md》，本轮逐条走查所有写路径后修复 13 个问题：
`approve_all_ai` 触发器读回缓存导致检索漏召回、人脸表投影漂移、删除事务顺序与向量补偿、
看门狗补扫默认自动删除、`probe_media`/`cleanup_orphan_assets` 误清原文件缺失数据、
`reingest_videos` 先删旧帧后算、`to_pandas()` 大库内存、破坏性重置脚本无确认、
原地整理脚本可能建表等。全局约定固化为：原文件缺失默认保留、双表投影一致、
SQLite commit 先行于不可逆文件删除、重算类先算完再删旧行、原地整理只做物理整理。

新增 `tools/verification/verify_data_safety.py`（97 项静态契约 + 真库功能验证，已纳入回归），
`verify_compact_plan.py` 扩至 42 项，`verify_continue.py` 47/47（10 套串联），
`pytest` 87 passed / 2 skipped，176 个 `.py` 编译 0 失败。
