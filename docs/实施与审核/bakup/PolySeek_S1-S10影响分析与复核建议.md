# PolySeek 功能不足建议 S1–S10 影响分析与复核清单

> 目的：按你的硬约束逐条复核 10 条建议 —— **不影响已走完入库流程的数据、不影响未走完入库流程的数据、不影响搜索功能、不影响之前的系统功能和数据**。
> 本轮只做分析与复核结论，**不改任何代码**；你审核通过后我才动手。
> 口径：以代码具体实现为准；`README.zh-CN.md` / `README.md` / `docs/media-search 操作手册_v3_命令校对修正版.md` 为较新文档。

---

## 0. 判定口径

先把「之前的系统功能和数据」拆成四类，逐条分别判定：

| 类别 | 代码中的实际形态 | 典型例子 |
|---|---|---|
| **A 已完成入库的数据** | `assets.embedding_model_version` 非空且 `version_ok()==True`；`media_vectors` / `face_vectors` 有行；`is_searchable` 由触发器按标签/描述/关系维护 | 已走完 ingest_all → VLM 标注 → 批准 → resync_projection 的资产 |
| **B 未走完入库流程的数据** | `is_searchable=False` 的「孤岛」资产；有向量但无标签/描述；`annotation_suggestions.status='proposed'` 待审建议；`tasks.status='pending'`；`faces.person_id` 为空；`face_vectors.person_id` 为空 | 索引已入库、VLM 未标注或标注未批准的资产 |
| **C 搜索功能** | `compile_query` → 四通道 → `fold` → 加权 RRF → `hydrate_hits` → `Broker`；只读 `media_vectors`/`face_vectors`/`assets`/`asset_tags`/`tags` | `/api/search`、`/api/search/stream`、`/api/smart_search`、联邦网关 |
| **D 既有系统功能与行为** | 脚本参数与默认值、API 契约、触发器、投影铁律、watcher 事件语义、sweep 巡检链路、管理端审核/删除/身份管理 | `sweep.bat` 8 步、`run_watcher.py`、管理面板 |

**零影响判据（四条全满足才判「通过」）**：
1. 不 UPDATE / DELETE / 回填任何 A、B 类既有行；
2. 不新增必填参数、不改默认值、不改既有参数的含义；
3. 不改动 C 的读取路径、谓词、向量数值、标量列与排序键；
4. 不缩小 D 的既有行为（收紧、删步骤、改路径都算影响）。

---

## 1. 结论摘要

| # | 建议 | A 已完成 | B 未完成 | C 搜索 | D 系统功能 | 判定 | 复核结论 |
|---|---|---|---|---|---|---|---|
| S1 | `approve_all_ai.py` 改用 `_now()` 格式 | 无 | 无 | 无 | 无 | ✅ 通过 | **采用**（不回填） |
| S2 | 标注缓存跟随 `MS_DATA_DIR` + `--apply` 校验 asset_id | 无 | 无 | 无 | ⚠ 缓存路径变化 | ⚠ 有条件 | **采用，但必须带 legacy 回退** |
| S3 | `/api/preview` 限制为 DB 登记路径 | 无 | 无 | 无 | ❌ 收紧 API 行为 | ❌ 不通过 | **暂缓 / 开关化** |
| S4 | 视频重入库精确清理残留帧向量 | ❌ 会删既有行 | 无 | ❌ 结果集会变 | ⚠ 行为变化 | ❌ 不通过 | **改为默认关闭的可选开关 + 仅告警** |
| S5 | 删除 `scripts/ingest.py` 死代码 `process_video` | 无 | 无 | 无 | 无 | ✅ 通过 | **采用** |
| S6 | 修正 `test_reconcile.py` 陈旧断言 | 无 | 无 | 无 | 无 | ✅ 通过 | **采用** |
| S7 | `sweep.bat` 步骤 4 去掉 `ingest_faces.py --video` | 无 | 无 | 无 | ⚠ 覆盖率变化 | ⚠ 有条件 | **暂缓 / 做成可选开关** |
| S8 | `move`/`rewrite_prefix` 改 SQL 粗筛 + Python 精核 | 无（结果行相同） | 无 | 无 | 无 | ✅ 通过 | **采用** |
| S9 | `save_clusters` 只读必要列 + 分块更新 | 无（行值相同） | 无 | 无 | ⚠ 失败模式变化 | ⚠ 有条件 | **采用（限内存/分块，不改失败语义）** |
| S10 | `SmartSearchRequest` 补 4 个透传字段 | 无 | 无 | 无 | 无（纯新增） | ✅ 通过* | **采用（纯新增，默认等价）** |

> *S10 属「API 表面扩张」但非「行为改变」；若你要求 API 定义一字不动，则转暂缓。

**推荐执行白名单**：S1、S5、S6、S8、S9（限内存与分块部分）、S2（带 legacy 回退）、S10（纯新增）。
**建议暂缓**：S3、S4（按原方案）、S7（按原方案）。

---

## 2. 逐条详细分析

### S1 — `scripts/approve_all_ai.py` 的 `reviewed_at` 改用项目统一的 `_now()` 字符串格式

**现状**：`now = datetime.datetime.utcnow()`（第 49 行）直接赋给 `AnnotationSuggestion.reviewed_at`，而该列在 `app/infra/models.py:97` 是 `String`。SQLAlchemy/SQLite 会把 datetime 转成 `"2026-12-28 15:11:28.216734"`（实测可写入）。项目统一格式是 `_now()` 的 `"2026-12-28T15:11:28.216734Z"`（`models.py:8-9`，`annotation/service.py:17-18` 有一份同实现）。

**改动**：把赋值改为 `_now()` 风格字符串（建议 `from app.infra.models import _now`，避免第三份重复实现）。

**影响面逐项**：
- **A 已完成数据**：`reviewed_at` 只在**批准动作发生时**写入；已批准的建议行不会被 UPDATE，历史值原样保留 → **零影响**。注意会形成两种格式并存，但这正是「不回填既有数据」的必然结果，符合你的要求。
- **B 未完成数据**：`status='proposed'` 的建议 `reviewed_at` 为 NULL，不受影响 → **零影响**。
- **C 搜索**：`reviewed_at` 不参与任何检索路径；`list_suggestions` 排序用的是 `created_at.desc()`，不是 `reviewed_at`；不进 LanceDB 投影、不触发触发器 → **零影响**。
- **D 系统功能**：仅影响管理端 `SuggestionResponse.reviewed_at` 的**新增**显示值格式（空格 → `T`/`Z`）。没有任何代码按该列做范围查询或排序，因此无功能差异；顺带消除 `datetime.utcnow()` 的弃用告警。

**风险点**：如果未来有人按 `reviewed_at` 做字符串排序，混格式会不一致 —— 属于未来约束，不是当前影响；可在文档里注明「历史行保持原格式」。

**结论**：✅ 完全符合你的要求，**采用**，明确「不做历史回填、不做格式迁移」。

---

### S2 — `scripts/annotate_vlm.py` 缓存路径跟随 `settings.annot_dir`，`--apply` 校验 asset_id 属于当前节点

**现状**：`CACHE_DIR = Path("data/annot")` 硬编码（第 42 行），默认 `--cache` = `data/annot/vlm_cache.jsonl`，`vlm_report.json` 也写这里；`MS_DATA_DIR=data-a` 时仍读写 `./data/annot`。`sweep.bat` 显式传 `--cache "%DATA_DIR%\annot\vlm_cache.jsonl"`，所以**巡检链路本来就是对的**，受影响的是手工直接执行 `python scripts/annotate_vlm.py ...` 的场景。`do_apply` 目前不校验缓存记录里的 `asset_id` 是否在当前节点 DB 中。

**改动**：(a) `CACHE_DIR` 与默认 `--cache` 从 `settings.annot_dir` 派生；(b) `--apply` 前对 plan 里的 asset_id 做一次批量 DB 存在性过滤。

**影响面逐项**：
- **A / B 数据**：不写 `assets`/`asset_tags`/`assets.description` 以外的表；`do_apply` 只新增 `proposed` 建议，过滤外来 id 只会**少写**非法行，不会改既有行 → **零影响**。
- **C 搜索**：`proposed` 建议不影响 `is_searchable`（只有 approved 才回写资产并同步投影）；过滤掉外来 id 反而避免未来批准时写入孤儿建议 → **零影响**。
- **D 系统功能**：**唯一风险点** —— 对于 `MS_DATA_DIR != ./data` 且曾手工跑过 `annotate_vlm.py --providers ...`（未传 `--cache`）的环境，历史 VLM 缓存落在 `./data/annot/vlm_cache.jsonl`。改路径后新脚本读不到它：`--only-missing` 以 DB 里的 `source='ai'` 建议为准（不受影响），但 `--apply` 的"累计可用缓存"会减少，可能导致**重复调用 VLM**、多花时间/配额；已有的描述与标签建议本身不会丢。

**护栏（采用的前提）**：
1. 优先使用 `settings.annot_dir` 下的缓存；若该路径不存在而 legacy `./data/annot/vlm_cache.jsonl` 存在，则**读取 legacy**（只读兼容，不搬移、不删除、不改写）并打印一次提示；
2. 不自动创建/清理/迁移任何既有缓存文件；
3. `--apply` 的过滤用 `select(Asset.asset_id).where(Asset.asset_id.in_(...))` 一次批量查询，保持"仅当前节点"语义，不影响 B 类孤岛资产（它们在 DB 里，会被保留）。

**结论**：⚠ 有条件通过。带上述回退后对 A/B/C/D 均无影响，**建议采用**；若不做回退，会改变既有手工流程的缓存可见性，不建议。

---

### S3 — `/api/preview` 限定为 DB 登记路径白名单

**现状**：`app/main.py:159-167` 只挡 `..`，之后 `os.path.abspath(path)` 可读本机任意绝对路径。前端调用点全部用 DB 登记路径：`static/admin.html:392/551/688` 的 `item.file_path` / `face.file_path` / `viewerUrl(it)` 均来自 `hydrate_hits`（取 `Asset.file_path`）或 `/api/admin/persons`（`select(Asset.asset_id, Asset.file_path)`）。

**改动**：加白名单（DB 路径或 `samples_dir` + 已解析链接目标）。

**影响面逐项**：
- **A / B 数据**：纯读端点，不写任何表 → **零影响**。
- **C 搜索**：与检索链路无关 → **零影响**。
- **D 系统功能**：**会改变既有 API 行为** —— 之前"任意本机可绝对路径 + 不含 `..`"可读，收紧后这些调用返回 403/404。另外两个具体风险：
  1. 联邦网关模式下 `broker_include_local=False` 时网关本地 DB 基本为空，白名单会让远程节点路径的预览从现在的 404 变成 403（README.zh-CN.md:265 已注明「跨主机预览代理未实现」，本来就不工作）；
  2. 若有外部脚本/人工调试直接用 `/api/preview?path=/some/other/dir/a.jpg`（未登记进 DB），会被拒绝。
  这属于**收紧既有系统功能**，不满足第 4 条判据。

**结论**：❌ 按原方案不通过。安全上确实值得修，但你的约束优先级更高。建议二选一：
- **暂缓**，等跨主机预览代理一并设计时统一处理；
- 或做成**默认关闭**的开关（如 `MS_PREVIEW_STRICT=0`，默认 0 = 现状；开启才白名单 + 对不在白名单的请求仅告警不拒绝），这样默认行为零变化。

---

### S4 — `_video_rows` 精确清理重入库后残留的旧帧向量

**现状**：`app/core/ingest.py:268-273` 重入库视频时 `self.tbl.delete(f"asset_id = ...")`（异常被 `except: pass` 静默吞）后 `upsert_rows(tbl, rows)`。以 `vector_id` 为 merge key，新帧覆盖同 id 行；若本次 `--fps` 变小 / 视频变短，旧帧 id（`f"{asset_id}_f{idx}"`）会残留。

**原建议**：按本批 `vector_id` 精确清理多余行，删除失败记 warning。

**影响面逐项**：
- **A 已完成数据**：**会 DELETE 既有 `media_vectors` 行** —— 直接违反「不影响已处理数据」。这些残留行虽然逻辑上是垃圾，但它们是已入库数据的一部分，且可能被检索召回。
- **B 未完成数据**：不受影响。
- **C 搜索**：删除陈旧帧会改变 V/T-c/T-s/F 通道的召回集合、`fold_channel` 的场景簇、`matched_segment_count`、RRF 名次与 `rrf_score` —— **搜索结果会变**，违反第 3 条判据。
- **D 系统功能**：`sweep.bat` 步骤 3 每次都跑 `ingest_all.py`（非 force，已入库跳过），所以正常巡检不触发；但用户手工 `--force` 或模型版本升级时会触发。

**结论**：❌ 原方案不通过。按你的要求改造为：
1. 把静默 `except: pass` 改为 `logger.warning(...)`（**只加日志，不改删除行为**）；
2. 精确清理做成**默认关闭**的可选参数（例如 `--prune-stale-frames`，默认 False），未提供时只统计并打印「检测到 N 条疑似残留帧，可用 --prune-stale-frames 清理」，不做任何删除；
3. 已有 `cleanup_orphan_frames.py` / `reconcile.py` 作为人工确认后的清理入口，保持现状。

这样默认路径对 A/B/C/D 全部零影响。

---

### S5 — 删除 `scripts/ingest.py` 里的死代码 `process_video`

**现状**：`scripts/ingest.py:68-134` 的 `process_video` 不被 `main()` 调用，且引用了不存在的 `scene_detector.get_frame_timestamps`、`embedder.model_version`、`embed_image(img)`，`vector` 未转 list，`rows` 缺投影列 —— 一旦有人调用必然失败，是纯死代码。

**改动**：删除函数或在文件头标注「已废弃，统一用 `ingest_all.py`」。

**影响面逐项**：A/B/C/D 全部**零影响**（不改 `main()`、不改参数、不改任何可执行语句、不动数据）。

**结论**：✅ 通过，**采用**（推荐直接删除，并在文件 docstring 注明 legacy 身份，减少误用）。

---

### S6 — 修正 `tests/test_reconcile.py::test_empty_inputs` 陈旧断言

**现状**：断言 `reconcile([], set()) == {"db_missing_file": [], "fs_orphan": [], "islands": []}`，而 `app/modules/admin/reconcile.py:reconcile()` 早已返回 9+ 个键（含 `fs_orphan_count`、`fs_orphan_by_dir`、`islands_count` 等），测试套件稳定 1 failed。

**改动**：把测试改为子集断言或对齐完整返回字典。

**影响面逐项**：只改 `tests/` 下的测试文件；生产代码零改动，A/B/C/D 全部**零影响**；收益是全量测试转绿，便于后续优化做回归基线。

**结论**：✅ 通过，**采用**。注意这不是"修复实现"，是让测试对齐**已实现**的行为。

---

### S7 — `sweep.bat` 步骤 4 去掉 `ingest_faces.py --video`

**现状**：`sweep.bat:72` 步骤 3 已用 `ingest_all.py "%SAMPLES%" --tags %NODE_ID% --faces --faces-video` 做一体化人脸入库；`:76` 步骤 4 仍跑 `ingest_faces.py "%SAMPLES%" --video`，后者先读 `face_tbl` 的 `asset_id` 列构造 `done` 集合，再 `src.rglob("*")` 全目录扫描，逐文件查 SQLite、跳过 `done`，对未覆盖资产补人脸。两个脚本产出的行结构一致（`vector_id` 命名、`model_version`、`bbox`、`person_id=None`、投影列均相同），所以步骤 4 对**已覆盖资产**是纯开销。

**改动**：步骤 4 只保留 `cluster_faces.py`。

**影响面逐项**：
- **A / B 数据**：不删除、不改写任何既有行；两个脚本写入的行格式一致 → **零影响**。
- **C 搜索**：已有 face 向量不变 → **零影响**。
- **D 系统功能**：**会缩小既有补漏能力**。具体边界差异：
  1. `ingest_all.py` 用 `scan_tree`（跟随目录链接/junction），`ingest_faces.py` 用 `src.rglob("*")`（不进入目录链接）—— 两者覆盖集合并不同，步骤 4 的补漏范围其实更窄，但确实是"另一个入口"；
  2. 步骤 3 与步骤 4 之间新落盘的文件、或步骤 3 因 `--faces` 参数历史原因漏做的资产，目前靠步骤 4 补；删掉后要等下一轮 sweep。
  这属于改变巡检链路的既有行为，不满足判据 4。

**结论**：⚠ 有条件。建议**暂缓按原方案执行**，改为：
- 保留步骤 4，但让它走一个轻量的"仅补漏"模式（复用 `ingest_all.py` 的 `scan_tree` 做链接感知扫描 + `done` 集合预跳过，不对已覆盖资产做任何 DB 查询与写入）；
- 或把删除做成 `sweep.bat` 的可选开关（默认保留）。
两者都保证既有覆盖率不下降。

---

### S8 — `move` / `rewrite_prefix` 用 SQL 粗筛 + Python 精核替代全表 `select(Asset)`

**现状**：`ingest.py:378-404` 中 `move` 遍历 `select(Asset)` 全表，`rewrite_prefix` 同样全表扫描后在 Python 侧用 `canon()` 前缀比较；`watcher.rescan()` 已经用了 `ilike` 粗筛 + Python 精核的正确范式。

**改动**：`select(Asset)` → `select(Asset).where(or_(*[Asset.file_path.ilike(p + "/%") ...]))`，再保留原有 Python 侧 `canon(...)` 精确判定。

**影响面逐项**：
- **A / B 数据**：最终被 UPDATE 的 `file_path` 值与新值计算式（`new + a.file_path[len(old):]`）完全不变；`ilike` 的通配符 `_`/`%` 只会**多取**候选行，Python 侧精确判定会把它们剔除，不会多改一行；`file_path` unique 约束、`updated_at` onupdate 行为不变 → **零影响**（结果行相同）。
- **C 搜索**：`hydrate_hits` 的 `file_url` 与预览路径依赖 `file_path`，但值本身不变 → **零影响**。
- **D 系统功能**：接口、参数、返回值（`moved` / 重写条数 n）不变 → **零影响**；纯查询侧性能提升（大库 O(n) 全表扫 → 索引/范围粗筛）。

**结论**：✅ 通过，**采用**。这是 10 条里最"干净"的一条：只改怎么找到行，不改改哪些行、改成什么。

---

### S9 — `app/core/face_cluster.py::save_clusters` 只读必要列 + 分块更新

**现状**：
- `cluster_faces()` 用 `tbl.to_pandas()` 拉全表（含 512 维 `vector`）后取 `["vector_id","vector"]`；
- `save_clusters()` 又 `tbl.to_pandas()[["vector_id","asset_id"]]`（再次全表含向量），然后 `tbl.to_lance().to_table().to_pylist()` 第三次全表读（含向量），逐行改 `person_id` 后一次 `upsert_rows` 全量回写。
- 该脚本每轮 `sweep.bat` 步骤 4 都执行：`cluster_faces()` 每次重新 DBSCAN 并生成**全新的 `person_<uuid>` 身份 ID**，覆盖所有 `person_id`。

**改动（严格限定范围）**：只把三次「全表含向量读入」改为「按需列 + 按 `vector_id` 分块读全行」，分块 `upsert_rows`；**不改动 DBSCAN 参数、不改动重聚类策略、不改动行顺序、不改动 `person_id` 赋值逻辑**。

**影响面逐项**：
- **A 已完成数据**：每一行最终写入的列值与现状**逐字段相同**（`vector` 原样回写、`person_id` 由同一份 `face_to_person` 映射而来）→ 零影响。但要注意：`upsert_rows` 的 `when_matched_update_all` 会重写整行并生成新 LanceDB 片段，现状本来就会这样；分块只是把一次大事务拆成多次小事务，**物理布局略有差异但行值不变**，`optimize()`/检索语义不变。
- **B 未完成数据**：`person_id=None` 的噪声点仍被写成 None（现状行为），不新增/不删除 `faces` 表记录逻辑（仍是 `s.get(Face, vec_id)` 后 insert/update）→ **零影响**。
- **C 搜索**：F 通道读的是 `face_vectors.vector` 与 `is_searchable` 等投影列，行值不变 → **零影响**。
- **D 系统功能**：**唯一差异是失败模式** —— 现状是"一次 upsert 要么全写要么不写"，分块后若中途崩溃会出现"部分 person_id 已更新"。聚类脚本本身可重跑（下一轮 sweep 会再全量重算并覆盖），因此可恢复；但严格说是行为变化。

**重要旁注（不在 S9 改动范围内，但必须让你知道）**：现有的「每轮 sweep 重新 DBSCAN → 生成全新 person_id → 覆盖全部身份」会**冲掉管理端 `/api/admin/persons/merge`、`/split` 的人工结果**。这是既有系统行为，不是优化引入的。本轮性能优化**必须原样保留**该行为（否则就"影响之前的系统功能"了）；若要修，另立建议单独审核。

**结论**：⚠ 有条件通过。采用「只读必要列 + 分块」，并明确：保持行顺序、保持同一份 `face_to_person`、保持最终一次 `print`/统计口径；不引入 checkpoint、不改失败时的告警级别。

---

### S10 — `SmartSearchRequest` 补 `filters` / `per_asset_limit` / `face_granularity` / `fold` 字段

**现状**：`app/modules/search/router.py:70-75` 的 `SmartSearchRequest` 只有 `text/image/face_image/enable_rag/top_k`；而 `CognitiveService.build_search_request()`（`cognitive/service.py:150-199`）已经支持从 `original_req` 透传 `filters`、`per_asset_limit`、`face_granularity`、`fold`，只是 router 构造的 dict 没带这些键。前端 `static/admin.html:359` 在智能模式下会**重建**请求体，只发 `{text, image, face_image, enable_rag, top_k}` —— 所以当前没有任何调用方发送这 4 个字段。

**改动**：给 `SmartSearchRequest` 加 4 个 `None` 默认的可选字段，并在 `smart_search()` 组装 dict 时透传（值为 None 时不传或传 None 均可，见下）。

**影响面逐项**：
- **A / B 数据**：纯请求模型，无写库 → **零影响**。
- **C 搜索**：现有调用方不发这些字段 → 字段取 None → `build_search_request` 中 `filters = dict(src.get("filters") or {})` 得到空 dict、`if isinstance(src.get("per_asset_limit"), int)` 跳过、`if src.get("face_granularity") in ("face","asset")` 跳过、`if isinstance(src.get("fold"), dict)` 跳过 → 生成的 `enhanced` `SearchRequest` 与现状**逐字段相同** → **零影响**。
- **D 系统功能**：Pydantic `BaseModel` 默认 `extra='ignore'`，新增可选字段不改变既有请求校验结果；`cognitive_plan` / `ai_summary` / `search_result` 响应结构不变 → **零影响**（属纯新增、向后兼容）。

**风险点**：属 API 表面扩张（新增可选字段）。若你要求「API 定义一字不动」，则暂缓；从「不影响之前的系统功能和数据」判据看是通过的。

**结论**：✅ 通过*，**采用**（4 个字段全部 `None` 默认，且透传代码必须保持"None 时等价于现状"）。

---

## 3. 按你的要求给出的补充建议

### 3.1 共同护栏（建议写进后续所有改动）

1. **不回填、不迁移、不格式化既有行**（S1 明确不回填；S9 明确不改行值）。
2. **不加必填参数、不改默认值**；新增能力一律 `None`/`False` 默认关闭。
3. **不做自动删除**：S4 改为告警 + 可选开关；S7 保留补漏入口；S3 不做默认收紧。
4. **保留 legacy 入口**：S2 缓存带只读回退；`scripts/ingest.py` 保持可执行（见 S5 只删死函数）。
5. **可回退**：任何新行为都能用参数或环境变量一键退回现状（`-b/--batch 1`、开关默认 False 等）。
6. **回归基线**：动手前把 S6 的测试转绿，后续每条改动都用 `pytest` + 现有 `smoke_*.py` 做前后对比。

### 3.2 建议补一条 S11（不在原 10 条内，供你决定是否纳入）

`app/core/face_cluster.py` 每轮 sweep 重新 DBSCAN 生成新 `person_id`，会覆盖人工 merge/split 结果。建议未来单独做「增量聚类 / 稳定 person_id」专题，但**本轮不要顺手改** —— 它直接改变既有数据，与你的约束冲突。我把它列出来只是让你知道有这个既有行为存在。

### 3.3 复核后建议的执行顺序

1. S6（测试基线转绿）→ S5（死代码）→ S1（格式）→ S8（SQL 粗筛）：零风险，可一批做；
2. S10（纯新增）、S2（带 legacy 回退）、S9（限内存/分块）：需各配一条等价性验证；
3. S3 / S4 / S7：按上面的"开关化/暂缓"方案**重新出方案给你审核**，不在第一批执行。

---

## 4. 待你确认

- 是否按「白名单 7 条 + 暂缓 3 条」执行？
- S10 的「API 表面扩张」是否可接受（若否，转暂缓）？
- S3 / S4 / S7 是否按我给的改造版（默认关闭的开关 / 轻量补漏）重新出方案？
- S11 是否立项为后续专题（本轮不动）？
