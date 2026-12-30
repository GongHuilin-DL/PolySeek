# PolySeek 入库性能优化方案设计（**待审核，本轮不实施**）

> 依据：你提出的性能优化要求 + 上一轮已落地并验证的 3 项无损优化（`O1` 幂等快速路径 / `O2` 顺序 grab 解码 / `O3` ensure_tags 批量化）+ 上一轮 `P4~P7` 候选建议。
> 硬约束（继承并强化）：
> **不改任何一行既有向量数值、不改任何标量列内容、不改表结构、不改默认值、不改既有 API 与既有脚本参数含义**；
> 不影响已走完入库流程的数据、不影响未走完入库流程的数据、不影响搜索功能、不影响之前的系统功能和数据；
> 已入库要跳过，只有 `--force` 才重新入库。
> 本轮**只输出方案与验证设计**，你审核通过后我才正式改代码。

---

## 0. 结论摘要

1. `scripts/ingest_all.py` 是当前统一入口（图片+视频+人脸+链接感知），`scripts/ingest.py` 是**图片专用 legacy 脚本**，两者**不共享核心实现**（前者用 `app/core/ingest.py::MediaIngestor`，后者自带一套 `_ensure_tags`/`_row`/`sha256`）。你日常用 `ingest_all.py` 是对的。批量改造主干应落在 `app/core/ingest.py` + `scripts/ingest_all.py`，`scripts/ingest.py` 只做「零行为变化的轻量对齐」，避免在你不用的路径上引入风险。
2. **投影同步与索引重建确实有较大优化空间**，而且是当前系统里最被低估的 I/O 放大点：`sweep.bat` 每 10 分钟会执行 2 次全表投影重扫 + **6 次** `optimize()` + 1 次「删光全部标量索引再重建」（详见 `PolySeek_Q5_optimize节流判据分析.md` 的逐行核对）。
3. 当前**一张新图片最多被读 4 次、一个新视频最多被全片解码 3 次**，且每资产约 6~9 次 SQL、2 次 LanceDB 写、2 次 SQLite commit。批量化后目标：**每文件 1 次读、每批 1 次推理、每批 1 次 SQLite commit、每批 1 次 media 写 + 1 次 face 写**。
4. 方案采用「**分层 + 可回退**」：新增 `MediaIngestor.ingest_batch()` 与 `SigLIP2Embedder.embed_images_bytes()` 等**新方法**，现有 `ingest()` / `embed_image_bytes()` **一行不动**；`--batch 1` 精确复现现状，作为行为等价性锚点。
5. 崩溃安全沿用系统现有的「`embedding_model_version` 标记 + 幂等重跑」模型，不引入新 checkpoint 文件、不引入新表、不改触发器。
6. 唯一可能有数值差异的是 **GPU/CPU 批量推理**（新文件）与 **优化时机**（物理布局）；两者都用护栏封死：批量推理带逐样本 epsilon 校验与自动回退，已有资产一律不重算；索引/optimize 只做「冗余节流」，不改行值。

---

## 1. 入口对比：`scripts/ingest_all.py` vs `scripts/ingest.py`

### 1.1 逐项对照

| 维度 | `scripts/ingest_all.py`（当前统一入口） | `scripts/ingest.py`（legacy 图片链路） |
|---|---|---|
| 定位 | 图片 + 视频 + 人脸一体化，供 CLI 与巡检使用 | 仅图片；`process_video()` 是**死代码**（main 不调用，且引用不存在的 `get_frame_timestamps`、`embedder.model_version`、`embed_image(img)`） |
| 核心实现 | `app/core/ingest.py::MediaIngestor`（与 watcher 共用，**投影铁律唯一实现点**） | 脚本内自带 `sha256` / `_ensure_tags` / `_row` / `_tags_of`，**不走 MediaIngestor** |
| 文件发现 | `app.core.fs_walk.scan_tree()`：`IMG_EXT\|VID_EXT`、跟随目录符号链接/junction、`max_depth`、realpath 环路保护、按 `canon()` 排序、报告 dir_links/cycles/errors | `src.rglob("*")` + `IMG_EXT`：不进入目录链接、无深度/排除/环路控制 |
| 参数 | `src`(可选,默认 `samples_dir`)、`--tags`、`--limit`、`--force`、`--fps`、`--skip-video`、`--skip-image`、`--faces`、`--faces-video`、`--no-follow-links`、`--max-depth`、`--list-links`、`--dry-run`、`--no-optimize` | `src`(必填)、`--tags`、`--description`、`--no-embed`、`--force` |
| 资产创建 | `_create_asset`：图片取 `size` + `imagehash.phash`；视频用 `cv2.VideoCapture` 取 `FPS`/`FRAME_COUNT` 算 `duration` | 图片取 `size` + `phash`，可写 `--description`；无视频 |
| 版本标记 | 写 `embedding_model_version = current_model_tag()` = `settings.siglip_model_id`（`google/siglip2-base-patch16-256`）；`version_ok()` **同时接受** `settings.siglip_model_id` 与 `settings.model_version` | 写 `settings.model_version`（`siglip2-base-patch16-256@hf`）；`_row.model_version` 也是它 |
| 向量 | `_image_rows`（`embedder.embed_image(p)`）/ `_video_rows`（PySceneDetect 场景 + 顺序 `grab` 抽帧 + JPEG q90 + 嵌入 `embed_image_bytes`） | `embedder.embed_image(p)` → `_row` → `upsert_rows` |
| 人脸 | `--faces` / `--faces-video` → `_faces_image` / `_faces_video`（`_replace_face_rows` 整体替换） | 无 |
| 标签 | `ensure_tags`（已批量化：2 次 IN 查询） | `_ensure_tags`（逐标签 2 次查询） |
| 事务 | 单文件 `SessionLocal()`：asset/tag 变更 1 次 commit；`_audit()` 独立事务 1 次 commit | 同一 session 内多次 `flush`/`commit`，AuditLog 与主流程同 session |
| 收尾 | `ensure_scalar_indexes(tbl)` + `tbl.optimize()` + `ftbl.optimize()`（除非 `--no-optimize`） | 仅 `ensure_scalar_indexes(tbl)`（有新增/修复时） |
| 审计 | `_audit(operator="cli", source="cli", action=ingest/repair_embed)`，失败只 debug 日志 | `AuditLog(operator="cli", action=ingest/repair_embed, source="cli")` 同事务 |

### 1.2 关键结论

- **两者互相兼容但不等价**：`version_ok()` 双标签接受，所以 `ingest_all.py` 会跳过 `ingest.py` 入库的资产，反之 `ingest.py` 的 skip 条件是 `a.embedding_model_version == settings.model_version`，**不会跳过** `ingest_all.py` 写的 `google/siglip2-...` 标签资产 → 用 `ingest.py` 重扫会被重复嵌入（并触发 unique 冲突风险）。这是既有行为，本轮**不改**，但批量设计必须保留 `version_ok()` 的双标签语义，否则会破坏「已入库要跳过」。
- **共享与不共享**：`ingest_all.py` 与 `run_watcher.py` 共用 `MediaIngestor` → 改核心即同时惠及两者；`ingest.py` / `ingest_faces.py` / `cluster_faces.py` 是独立脚本，需要各自改。
- **批量改造优先级**：`app/core/ingest.py` + `ingest_all.py` > `ingest_faces.py` > `watcher.rescan()` > `cluster_faces/face_cluster` > `resync_projection/rebuild_indexes` > `ingest.py`（legacy，仅最小对齐）。

---

## 2. 现状 I/O 与事务盘点（优化前的基线）

### 2.1 单张新图片（带 `--faces`，当前代码）

| 阶段 | I/O / 事务 | 代码位置 |
|---|---|---|
| 幂等判定 | 1× `select(Asset)` by path；新资产时 1× **全文件 sha256 读** | `ingest.py:124-136` |
| 资产创建 | `Image.open(p)` **第 2 次读**（size + phash） | `ingest.py:183-191` |
| 标签 | 2 次 IN 查询（已优化） + `flush` + `refresh(a)` + `asset_tags()` 1 次 join 查询 | `ingest.py:51-79,156-159` |
| SigLIP 嵌入 | `embedder.embed_image(p)` → `Path(path).read_bytes()` **第 3 次读** + 1 次模型前向 | `embeddings.py:111-121`、`ingest.py:217-223` |
| media 写 | `upsert_rows(tbl,[row])` = 1 次 `merge_insert` | `ingest.py:222` |
| 人脸 | `p.read_bytes()` **第 4 次读** + `detect_faces` + `delete(asset_id)` + `upsert_rows(ftbl, rows)` | `ingest.py:299-304,286-297` |
| SQLite | 主事务 1 次 commit + `_audit` 独立事务 1 次 commit | `ingest.py:174,180` |

→ **4 次文件读、约 6~8 次 SQL、2 次 Lance 写、2 次 SQLite commit / 张**；`ingest_all.py` 的循环就是把这个成本逐张重复 N 次。

### 2.2 单个新视频（`--faces-video`）

| 阶段 | 解码/读 | 代码位置 |
|---|---|---|
| sha256 | 1 次全文件读 | `ingest.py:34-39` |
| 元数据 | `cv2.VideoCapture` 开一次（不解码） | `ingest.py:193-200` |
| 场景检测 | `detect_scenes(p)` → PySceneDetect **全片解码 1 遍** | `scene_detector.py:12-41`、`ingest.py:226-235` |
| 抽帧嵌入 | `cv2.VideoCapture` + `grab/retrieve` **全片解码 2 遍**，每采样帧 PIL JPEG q90 → `embed_image_bytes` | `ingest.py:238-264` |
| 人脸 | `_faces_video` 读 `media_vectors` 对齐帧 + `cv2.VideoCapture` **全片解码 3 遍**，每帧 `cv2.imencode` q90 → `detect_faces` | `ingest.py:306-352` |

→ **3 次全片解码 + 1 次全文件读**；每采样帧 1 次模型前向 + 1 次人脸检测。

### 2.3 投影同步 / 索引重建的放大效应

| 调用点 | 现状代价 |
|---|---|
| `sync_projection(tbl, aid, ...)` | 每次 = 1 次 `to_lance().to_table(filter=asset_id)` 全行读（含 768/512 维向量）+ 1 次 `merge_insert` 全行回写 |
| `approve_all_ai.py` | 对 `affected` 集合**逐资产**调用 `sync_projection` → N 次读 + N 次写 + 1 次 `optimize()` |
| `AnnotationService.approve` → `build_index_propagator` | 每批准 1 条建议 → 1 次 `sync_projection` |
| `admin/service.py` soft 隐藏（本轮已修） | 每次 2 表 × 1 次 `sync_projection` |
| `resync_projection.py --apply` | 1 次 `to_lance().to_table().to_pylist()` **全表含向量读入内存** → 漂移检测 → 分块 `upsert_rows`（已有 `--batch 500`）→ `tbl.optimize()` → 末尾 `tbl.to_pandas()` **再次全表含向量读入** |
| `rebuild_indexes.py` | `list_indices()` → **删光全部索引**（含 5 个标量索引）→ `ensure_scalar_indexes` 重建 5 个 → `tbl.optimize()` |
| `sweep.bat` 每轮 | 步骤 2 与 7 各一次 `resync_projection.py --apply`（2 次全表重扫 + 2 次 optimize）；步骤 7 `rebuild_indexes.py`（删/建索引 + 1 次 optimize）；步骤 3 `ingest_all.py`（`ensure_scalar_indexes` + `tbl.optimize()` + `ftbl.optimize()`）；另有 watcher `maybe_optimize()` 每 1800s |
| **隐性代价** | `merge_insert` 即使标量值未变也会**生成新 LanceDB 片段**，导致碎片增多、`scan`/`search` 变慢，进而更依赖 `optimize()` —— 形成正反馈 |

---

## 3. 投影同步与索引重建能否优化（回答你的提问）

**可以，而且是本轮性价比最高、风险最低的一块**。原则：只减少「无意义读写」，不改变任何行值、不删除任何既有行、不改脚本既有参数的含义。

| 编号 | 方案 | 现状 → 改后 | 等价性 / 零影响依据 |
|---|---|---|---|
| **Q1** | 新增 `sync_projections(tbl, updates: dict[aid, projection])` 批量版（`app/infra/lancedb_client.py`） | N 次 `to_table(filter=aid)` + N 次 `merge_insert` → **1 次 `to_table(filter="asset_id IN (...)")` + 1 次 `upsert_rows`**（内部分块，默认 500 行/块，沿用 `resync_projection.py` 的 `--batch` 口径） | 每行仍读取全列后只覆盖 4 个标量列，`vector` 原样回写；标量目标值与逐资产版本**完全相同**；行顺序不影响结果 |
| **Q2** | 写前「漂移检测」：当前 4 个标量列已等于目标值的行**不参与 upsert** | 现状：`approve_all_ai.py` 对全部 affected 资产无条件写 | `resync_projection.py` 已用同一判据（`want != cur`）。跳过 no-op 写 → **行值不变但少生成碎片**，检索结果不变，物理布局更优 |
| **Q3** | `resync_projection.py` 按需列读 + 分块读全行 | 全表含向量 `to_pylist()` → ① `to_lance().to_table(columns=["vector_id","asset_id","tags","duration","has_mosaic","is_searchable"])` 做漂移检测；② 对每个 `fixed` 分块用 `filter="vector_id IN (...)"` 读全行 → update 标量 → `upsert_rows` | 漂移检测的 `want`/`cur` 构造逻辑一字不改；`fixed` 行的 `r.update(want)` 一字不改；末尾分布打印改用 `to_table(columns=["media_type","is_searchable"])` 计数，输出数值不变 |
| **Q4** | `rebuild_indexes.py` 不再无差别 `drop_index` 全部索引 | 现状删光所有（含标量）再重建 5 个 → 改为：**只删向量索引**（IVF_PQ 类），标量索引保留并交给幂等的 `ensure_scalar_indexes` 补齐缺失项 | 最终索引集合相同；`ensure_scalar_indexes` 已是幂等实现（`lancedb_client.py:46-59`）；不触碰任何数据行 |
| **Q5** | `optimize()` 冗余节流 | `sweep.bat` 一轮里 6 次 optimize → 引入「按片段数/距上次 optimize 时间」的节流判断，重复调用直接跳过；`ingest_all.py` 末尾与 watcher `maybe_optimize()` 共用同一判据 | `optimize()` 只做物理碎片合并、不改行值、不改检索结果；跳过冗余调用对 A/B/C 无影响，只减少 I/O |
| **Q6** | `ensure_scalar_indexes` 调用合并 | `ingest_all.py` 末尾、`watcher.maybe_optimize()`、`rebuild_indexes.py` 三处重复 → 统一为「只在索引缺失时创建」（已经是这个语义，不做额外改动，仅避免重复调用） | 幂等，无行为变化 |

**明确不做**：不改 `sync_projection` 单资产版本签名（管理端、标注服务、soft 删除都依赖它）；不给 `resync_projection.py` 增加自动删除孤立向量的能力（那是 `cleanup_orphan_frames.py` 的职责）；不改 `--apply`/`--batch` 既有语义。

---

## 4. 批量改造总体设计

### 4.1 分层

```
第 5 层  脚本/巡检入口：ingest_all.py(--batch) / ingest_faces.py(--batch)
                       / run_watcher.py(--batch) / cluster_faces.py(--batch)
                       / resync_projection.py(已有 --batch) / rebuild_indexes.py
第 4 层  编排：MediaIngestor.ingest_batch(paths, ...)   ← 新增
              现有 MediaIngestor.ingest(p, ...) 保持不动（--batch 1 走它）
第 3 层  批量端口：SigLIP2Embedder.embed_images_bytes(list[bytes])
                  FaceEmbedder.detect_faces_many(list[bytes])
                  ensure_tags_batch / asset_tags_batch / audit_many
                  sync_projections / upsert_rows(分批)
第 2 层  单次读取复用：FileBlob(path, data, sha256, pil_jpeg, cv_jpeg, meta)
第 1 层  存储原语：SQLite（SQLAlchemy）、LanceDB（merge_insert）、触发器（不动）
```

### 4.2 `--batch` 参数定义

| 脚本 | 新参数 | 默认 | 语义 |
|---|---|---|---|
| `ingest_all.py` | `--batch` / `-b` | **16（已确认）** | 每批文件数；`1` = 精确走现有 `ingest()` 单文件路径 |
| `ingest_faces.py` | `--batch` | 同上 | 每批独立人脸入库的资产数 |
| `cluster_faces.py` | `--batch` | 500 | `save_clusters` 分块回写大小 |
| `run_watcher.py` | `--batch` | 1（**watcher 默认保持现状**） | 补扫/事件聚合批量上限 |
| `--prefetch` | 可选 | `batch*2` | 并行准备线程的上限（仅影响内存与 I/O 并发，不影响结果） |

既有参数与默认值**一个都不改**；所有新增参数可选、有确定默认、且可一键退回现状（`--batch 1`）。

### 4.3 等价性锚点

**`--batch 1` 必须逐字段复现现状**（包括 `_row_base` 的字段、`vector_id` 命名、`model_version`、时间戳、`scene_id`、`tags` 列表顺序、`is_searchable`、`bbox`、`person_id`、`audit` 内容）。所有验证都以 `--batch 1` 为对照组，`--batch N` 为实验组。

### 4.4 八项要求 → 落地对照

| 你的要求 | 落地手段 | 章节 |
|---|---|---|
| gpu/cpu 批量推理 | `embed_images_bytes()` 一次 `get_image_features(**batch_inputs)`；`detect_faces_many()` 并行准备 + 单锁内逐图推理（保数值） | §5.1、§5.2 |
| 内存索引预跳过 | 一次 `select(...).where(file_path.in_(batch))` + 一次 `select(...).where(file_hash.in_(...))` 构造内存索引，`version_ok()` 双标签判定 | §5.3 步骤 1 |
| 单次读取复用 | `p.read_bytes()` 一次 → `FileBlob` 供 sha256 / phash / SigLIP / 人脸复用；视频一次 `grab` 循环同时产出两种 JPEG 字节 | §5.3、§5.4 |
| 并行准备 | `ThreadPoolExecutor` 只做读文件/解码/编码（I/O + PIL/cv2 释放 GIL），推理仍在模型锁内串行；结果按原索引归位 | §5.3 步骤 2 |
| 批量事务 | 每批 1 个 `SessionLocal()`：批量建资产、批量标签、批量 `refresh`、1 次 `commit`；`audit_many()` 1 次 commit | §5.3 步骤 5 |
| 批量 Lance 写 | 每批 1 次 `upsert_rows(tbl, media_rows)` + 1 次 `upsert_rows(ftbl, face_rows)`；`_faces_video` 的帧对齐查询合并为 1 次 `asset_id IN (...)` | §5.3 步骤 6 |
| 崩溃安全 | 沿用 `embedding_model_version` 标记 + 幂等重跑；批内「先算完再删旧行再批量写再 commit」；不引入 checkpoint/新表 | §8 |
| 已入库跳过 / `--force` | 跳过判定与 `version_ok()` 完全不变；`--force` 维持「全量重算」语义 | §5.3 步骤 1 |

---

## 5. 逐模块详细修改方案

### 5.1 `app/core/embeddings.py` — SigLIP 批量端口（新增方法，不改既有方法）

**新增** `SigLIP2Embedder.embed_images_bytes(self, data_list: list[bytes]) -> np.ndarray`（shape `[N, dim]`，`float32`，L2 归一化，与 `embed_image_bytes` 的 `_norm` 完全一致）：

1. `with self._lock: self._load()` —— 与单样本共用同一把锁，**整批只获取一次**（单样本路径是每图一次）；
2. 逐个 `Image.open(io.BytesIO(d)).convert("RGB")`；
3. 新增 `_image_inputs_batch(imgs)`：`self._processor(images=imgs, return_tensors="pt")` 或 `self._image_processor(images=imgs, ...)`；沿用 `_image_inputs` 的规则「只把浮点张量转 `device/dtype`，整型 mask/shape 张量不转 half」；
4. `with self._t.inference_mode(): feats = self._model.get_image_features(**inputs)`；`return self._norm(feats)` → `[N, dim]`；
5. **不支持批量或异常时的回退**：拆成逐样本 `embed_image_bytes`（注意 `threading.Lock` 非重入，需抽出不带锁的 `_embed_one_unlocked` 内部函数，避免死锁）；
6. `embed_image` / `embed_image_bytes` / `embed_text` / `_load` / `unload` **一行不动**。

**数值护栏（关键）**：新增 `--verify-batch`（默认开启首块校验，失败仅降级不报错）：对每批第一块，同时用 `embed_images_bytes(chunk)` 与逐样本 `embed_image_bytes` 计算，断言 `max|Δ| <= 1e-5`（float32 余弦量级）；超阈值则**自动回退逐样本推理**并记录 warning。**这只作用于本次新入库文件**，已入库资产一律跳过、绝不重算，因此既有向量数值 100% 不变。

### 5.2 `app/core/face_embedder.py` — 人脸「批量操作 + 并行准备」（不改推理数值）

InsightFace `FaceAnalysis.get()` 本身是逐图接口，强行拼 ONNX batch 会改变检测数值与 bbox，违反「不改既有数据」。因此：

- **新增** `detect_faces_many(list[bytes]) -> list[list[det]]`：用 `ThreadPoolExecutor` 并行做 `Image.open` → `thumbnail(max_side=1024, LANCZOS)` → `np.array`（与 `detect_faces` 内 64-83 行完全一致），然后**在同一把 `self._lock` 内**逐图调用 `self._app.get(img_array)`、`det_score >= min_det_score`、`normed_embedding` / `bbox.tolist()` / `float(det_score)`。
- 结果按输入顺序返回（保序），每张图的解码与推理输入与现状**逐字节相同** → 嵌入、bbox、检测分数**位级不变**。
- `detect_faces` / `embed_query_faces` / `embed_image_bytes` **一行不动**（`FaceChannel` 与 `FaceEmbedder` 的查询侧契约不变）。

### 5.3 `app/core/ingest.py` — 编排核心 `ingest_batch()`（新增；`ingest()` 不动）

**新增** `MediaIngestor.ingest_batch(paths, *, tags=(), force=False, faces=True, faces_video=False, batch_size=16) -> list[Outcome]`，按 `batch_size` 切块，每块执行：

**步骤 1 · 内存索引预跳过 + 版本判定**
- 1 次 `select(Asset).where(Asset.file_path.in_(batch_posix))` → `by_path: dict[str, Asset]`；
- 对每个路径按**与 `ingest()` 完全相同的条件**判定：`a is None or not version_ok(a.embedding_model_version) or force` 才需要 sha256；否则直接进 `skip` 集合（若 `tags` 非空，收集进 `projection_updates`，批末用 `sync_projections` 一次同步，目标值仍取自 `asset_tags` 与 `a` 的真实字段）；
- 对需要哈希的文件，从 `FileBlob` 的 bytes 计算 sha256（**不额外读盘**），1 次 `select(Asset).where(Asset.file_hash.in_(hashes))` → `by_hash`；
- 解析顺序保持现状：`by_path` 优先，其次 `by_hash`（含 `a.file_path != path_posix` 时的路径纠正），最后 `is_new`。
- **`version_ok` 的双标签集合原样保留**（否则 `ingest.py` 入库的资产会被误判为需重算）。

**步骤 2 · 单次读取复用 + 并行准备**
- 定义 `FileBlob`：`p.read_bytes()` **一次**，派生 `sha256`（对 bytes 做 hashlib）、`Image` 元数据（size/phash）、SigLIP 输入字节、人脸检测输入字节；
- `ThreadPoolExecutor(max_workers=prefetch)` 并行准备，结果按输入下标归位，**保持 `files` 的 `canon()` 排序语义**（`ingest_all.py` 传入的就是 `scan_tree` 排好序的列表）。

**步骤 3 · GPU/CPU 批量推理**
- 图片：`embed_images_bytes([blob.siglip_bytes for blob in batch])` → `[N,768]`，按 `vec.tolist()` 逐行赋给 `_row_base`（与 `_image_rows` 完全一致：`vector_id=a.asset_id`、`timestamp/scene_id/frame_index=None`）；
- 视频：见 §5.4，**按 `--batch` 帧分块**调用 `embed_images_bytes`；
- 人脸：`detect_faces_many([blob.face_bytes ...])`，按 `_face_row` 的既有命名与字段组装（图片 `f"{aid}_face{k}"`，视频 `f"{aid}_f{idx}_face{k}"`，`bbox=json.dumps([float(x) ...])`，`person_id=None`，`model_version=settings.face_model_version`）。

**步骤 4 · 批量事务（每批 1 次 commit）**
- 新增 `ensure_tags_batch(s, asset_ids, names)`：1 次 `select(Tag).where(name.in_(clean))`、1 次 `select(AssetTag.tag_id).where(asset_id.in_(...))`、批量 `s.add(AssetTag(...))`，一次 `flush()`；语义与已批量化的 `ensure_tags` 相同，仅把 `asset_id` 从标量扩为集合；
- 新增 `asset_tags_batch(s, asset_ids)`：1 次 join 查询返回 `(asset_id, name)`，按 DB 返回顺序 append 成 per-asset 列表（`_row_base.tags` / `sync_projection` 的值与逐资产查询一致，不做排序，避免改变既有 tags 列内容）；
- 新建资产统一 `s.add(Asset(...))` 后一次 `flush()`，再 `s.refresh()` 读回触发器置位的 `is_searchable`（**投影铁律不变**：绝不写死 `tags=[]` / `is_searchable=False`）；
- 一次 `s.commit()` 提交整批 `assets` / `asset_tags` / `embedding_model_version = current_model_tag()`。

**步骤 5 · 批量 Lance 写**
- 全批 `media_rows` 累积后：对需要替换的资产先 `tbl.delete(f"asset_id = '{aid}'")`（**与 `_video_rows` / `_replace_face_rows` 现状完全相同的删除语义与失败处理**），然后 **1 次** `upsert_rows(tbl, media_rows)`、**1 次** `upsert_rows(ftbl, face_rows)`；
- `_faces_video` 的帧对齐查询由「每资产 1 次 `to_table(filter=asset_id)`」合并为 **1 次 `to_table(filter="asset_id IN (...)")`**，返回行仍按 `frame_index` 排序，字段（`timestamp`/`scene_id`/`frame_index`）一字不改；
- 不做 S4 的"精确清理残留帧"（会删既有行），只保留现有 warning 级日志。

**步骤 6 · 审计批量化**
- 新增 `audit_many(items)`：一个 `SessionLocal()` + 一次 `commit` 写入整批 `AuditLog`（`operator`/`action`/`target_ids`/`source` 与 `_audit` 逐字段相同）；保留 `_audit` 的「失败只记 debug、不影响主流程」语义：整批失败时**回退为逐条 `_audit`**，保证不丢审计记录。
- `_audit` 本身不动（其他调用方仍可用）。

**错误隔离**：批内某文件解码/嵌入失败 → 从该批剔除、返回 `Outcome("error", ...)`，其余文件继续（与现状 `ingest()` 返回 `Outcome("error")` 后 `ingest_all.py` 循环继续的语义一致）；**不因单个坏文件回滚整批**。

### 5.4 视频：一次解码，两种编码复用（数值不变）

新增内部 `_video_frames(p, a, tags)`，把 `_video_rows` 与 `_faces_video` 的解码循环合并：

- `detect_scenes(p)` 仍调用一次（PySceneDetect 自有解码循环，新视频无法避免；**已入库视频一律跳过、不重新检测**）；`scenes` 仍用 `f"{a.asset_id[:8]}s{i}"` 确定性命名（`detect_scenes` 返回的 uuid 不采用，保持现状）；
- 单个 `cv2.VideoCapture` + `cap.grab()` 顺序遍历（沿用 `O2` 的顺序 grab 优化），在采样帧 `idx` 上 `cap.retrieve()` 得到 `frame`；
- 对同一个 `frame` 生成**两种既有字节格式**：
  - `siglip_bytes`：`Image.fromarray(cv2.cvtColor(frame, COLOR_BGR2RGB)).save(buf, JPEG, quality=90)`（与 `_video_rows` 一字不改）；
  - `face_bytes`：`cv2.imencode(".jpg", frame, [IMWRITE_JPEG_QUALITY, 90])`（与 `_faces_video` 一字不改）；
- 按 `--batch` 帧分块送 `embed_images_bytes(siglip_bytes...)`，人脸送 `detect_faces_many(face_bytes...)`；
- `ts = idx/fps`、`si = max(0, bisect_right(starts, ts) - 1)`、`vector_id=f"{aid}_f{idx}"` / `f"{aid}_f{idx}_face{k}"`、行内字段顺序与 `_row_base` 完全一致。
- **收益**：3 次全片解码 → 1 次（PySceneDetect 的场景解码保留）+ 1 次；两种消费端的输入字节与现状逐字节相同 → 向量、bbox、时间戳、scene_id 全部不变。

### 5.5 `scripts/ingest_all.py`

- 新增 `--batch`/`-b`（默认见 §10）；循环由「逐文件 `ing.ingest()`」改为「按 `--batch` 切块调用 `ing.ingest_batch()`」；
- `--batch 1` 时**直接调用现有 `ing.ingest()`**（不走新编排），作为精确回退路径；
- 统计口径不变：`cnt`（new/repair/skip/missing/error）、`n_rows`、`n_faces`、每 50 个文件的进度打印、`--limit`/`--dry-run`/`--list-links`/`--no-optimize` 行为不变；
- 末尾 `ensure_scalar_indexes` + `optimize` 保持不变（可叠加 Q5 节流）；
- 输出文案仅新增一行 `batch=N` 的提示。

### 5.6 `scripts/ingest.py`（legacy）

你日常不用它，且它有独立的版本标签与写入格式，**不做批量编排改造**，只做零行为变化的轻量对齐：
- 删除死函数 `process_video`（= S5）；
- 把「无条件 `sha256(p)`」替换为与 `MediaIngestor` 同样的幂等快速路径（路径命中且版本有效 → 不读文件），`--force` 与新建资产仍按原 OR 查询；
- 其余（`_ensure_tags`、`_row`、`model_version`、`--description`、`--no-embed`、审计同事务）**一字不动**。
- 理由：若给它套用 `MediaIngestor` 会改变 `model_version` 标签与审计方式，属于「影响之前的系统功能」，不符合约束。

### 5.7 `scripts/ingest_faces.py`（独立人脸入库）

- 新增 `--batch`；`done` 集合仍一次性读 `face_tbl` 的 `asset_id` 列（现状已优）；
- 批内：1 次 `select(Asset).where(Asset.file_path.in_(batch_paths))` 替代逐文件查询；`p.read_bytes()` 一次（`faces_of_image` 改为接收 bytes）；并行准备 + `detect_faces_many`；累积 `rows` 后 **1 次** `upsert_rows(face_tbl, rows)`；
- `_row()` 字段与值（含 `person_id=None`、`bbox` 的 `json.dumps([float...])`、`model_version`、`tags`、`duration`、`has_mosaic`、`is_searchable`）**一字不改**；`--force` / `--tags` / `--video` / `--limit` 语义不变；
- **不改** `src.rglob("*")` 为 `scan_tree()` —— 那会改变覆盖集合（链接感知），属于系统功能变化，另案审核；
- 视频分支保留已落地的顺序 grab 解码（`O2`），按批合并 `media_tbl` 的帧对齐查询为 `asset_id IN (...)`。

### 5.8 `scripts/cluster_faces.py` + `app/core/face_cluster.py`

- `cluster_faces()`：`tbl.to_pandas()` → `tbl.to_lance().to_table(columns=["vector_id","vector"])`，其余（归一化、DBSCAN 参数、`label_to_person`、噪声点 None）一字不改；**必须保持行读取顺序**，否则 `face_ids ↔ labels` 映射变化会改变 person_id 分配；
- `save_clusters()`：`to_pandas()[["vector_id","asset_id"]]` → `to_table(columns=["vector_id","asset_id"])`；全表 `to_table().to_pylist()` 回写 → **按 `vector_id` 分块**（`--batch`，默认 500）读全行 → `r["person_id"] = face_to_person.get(...)` → `upsert_rows`；`faces` 表的 insert/update 逻辑与统计输出不变；
- **明确保留**「每轮重跑 DBSCAN 生成全新 `person_<uuid>` 并覆盖全部 person_id」的既有行为（见 S9 旁注），本轮不"顺手修"。

### 5.9 `scripts/run_watcher.py` + `app/core/watcher.py`

- **默认 `--batch 1` = 现状**（事件驱动天然逐文件，不改时序语义）；
- 提供 `--batch N`（>1）时，只在**两条不改变语义的路径**启用批处理：
  1. `rescan()` 补扫：现状会把所有 `missing` 路径一次性 `q.put(("upsert", ...))` 入队 → 主循环改为**一次 drain 最多 N 条同类型 upsert** 交给 `ingest_batch()`。这是积压补入库的最大来源，收益最高且不影响实时事件语义；
  2. 可选 `--batch-window` 秒级聚合：仅对连续 upsert 事件聚合，delete/move/dirmove/dirchange **永远单条处理**（顺序敏感），`wait_stable()` 仍逐文件执行。
- `_handle` 的 `stats`、日志、`annotator.submit()` 提交时机保持不变（每个 `new`/`repair` 的图片仍各自 submit 一条）；`rescan_delete` 三重护栏、`refresh_roots()`、`maybe_optimize()` 全部不动。

### 5.10 `app/infra/lancedb_client.py` / `resync_projection.py` / `rebuild_indexes.py`

按 §3 的 Q1–Q6 实施；`media_schema` / `face_schema` / `connect` / `ensure_*_table` / `LanceVectorIndex`（检索路径）**一行不动**。

---

## 6. 确定性 / 无损保证矩阵

| 内容 | 是否变化 | 保证方式 |
|---|---|---|
| 已入库资产的 `media_vectors.vector` / `face_vectors.vector` | **绝不变** | 一律 skip，不调用嵌入模型；`--force` 才重算且是用户显式意图 |
| 已入库资产的全部标量列（tags/duration/has_mosaic/is_searchable/timestamp/scene_id/frame_index/bbox/person_id/model_version） | **绝不变** | Q2 漂移检测跳过 no-op 写；Q1 批量版只覆盖 sync_projection 原有的 4 列且目标值相同；S9 分块回写行值相同 |
| SQLite 的 `assets` / `asset_tags` / `tags` / `faces` / `annotation_suggestions` 既有行 | **绝不变** | 批量事务只 INSERT 新资产/新标签关联；skip 分支的 tags 补写沿用现状逻辑（这本来就是既有行为） |
| 表结构、触发器、索引类型、配置默认值、既有脚本参数、API 契约 | **绝不变** | 只新增可选参数与新增方法 |
| 检索链路（compiler/channels/fusion/postprocess/hydrate/Broker） | **绝不变** | 不改任何检索代码，不改任何被检索的行值 |
| **新增文件**的向量数值 | 可能有 ≤1e-5 级差异（批量 GEMM） | `--verify-batch` 首块逐样本比对，超阈值自动回退逐样本推理；`--batch 1` 精确复现 |
| `optimize()` 时机 / Lance 片段物理布局 | 会变化（减少冗余合并） | 不改行值、不改检索结果；只影响物理 I/O |
| 崩溃时的部分写入边界 | 会变化（批粒度） | 见 §8，恢复模型与现状同构且更可重跑 |

---

## 7. 预期收益（定性 + 可测指标）

| 指标 | 现状 | 改后（`--batch 16`） |
|---|---|---|
| 每张新图片文件读次数 | 4 | **1** |
| 每个新视频全片解码次数 | 3 | **1（场景检测）+1（复用帧）** |
| 每资产 SQL 往返 | 6~8 | **摊薄到每批 ~4 次 + O(1)/资产** |
| 每资产 SQLite commit | 2（主 + 审计） | **每批 2** |
| 每资产 Lance `merge_insert` | 2（media + face） | **每批 2** |
| 模型锁获取次数 | 每图 1 次 | **每批 1 次** |
| `sync_projection` 调用（approve_all_ai） | N 次读 + N 次写 | **1 次批量读 + 分块写 + 无漂移跳过** |
| `sweep.bat` 一轮 optimize | 6 次 + 删建 5 个标量索引 | **按 Q5 选定判据节流后 1~2 次 + 仅补缺失索引** |

上一轮已验证的单项基准可作参照：`ensure_tags` 批量化 3.2x、顺序 grab 解码 2.5x、幂等快速路径 100.2ms → 2.97ms（均带等价性证明）。

---

## 8. 崩溃安全与恢复模型（详细）

**既有恢复机制（不动）**：`assets.embedding_model_version` 是「向量已成功写入」标记，由 `version_ok()` 判定；`file_path` / `file_hash` 唯一约束；`vector_id` 是 `merge_insert` 的幂等键；`cleanup_orphan_frames.py` / `resync_projection.py` / `reconcile.py` 兜底孤儿向量与投影漂移。

**批次内的写入顺序（与现状单文件同构）**：

```
① 内存准备：读一次 → 哈希/元数据/两种 JPEG 字节 → 批量推理出全部新行
   （此前不写任何存储；任何失败都只影响该文件，直接剔除并记 Outcome("error")）
② 对 force/repair 资产：tbl.delete(asset_id)、ftbl.delete(asset_id)   ← 现状同款"先算完再删旧行"
③ 1 次 upsert_rows(tbl, media_rows)、1 次 upsert_rows(ftbl, face_rows)
④ 1 次 SQLite commit（assets / asset_tags / embedding_model_version）
⑤ 1 次 audit_many() commit
⑥ 末尾 ensure_scalar_indexes + optimize（现状时机）
```

**失败情形与恢复**：

| 崩溃点 | 状态 | 重跑行为 |
|---|---|---|
| ① 中 | 无任何写入 | 整批重跑，结果一致 |
| ② 中（删了部分旧行） | 部分资产旧向量已删，`embedding_model_version` 仍是旧值 | 重跑时 `version_ok` 仍成立 → 走 skip？**不会**：现状单文件同样在此处可能留下"版本有效但无向量"的孤儿，由 `probe_media.py` / `doctor.py` / `resync_projection.py` 体检发现；本方案不改变该既有风险，且批内先算完新行再删，窗口极小 |
| ③ 中 | LanceDB 有部分新行，SQLite 未 commit | 与现状「先写 Lance 后 commit SQLite」同构；`upsert_rows` 按 `vector_id` 幂等，重跑覆盖同 id 行；孤儿向量由 `cleanup_orphan_frames.py` 兜底 |
| ④ 中 | SQLite 未提交 | 重跑整批，`INSERT` 时 `file_path`/`file_hash` unique 冲突由 `by_path`/`by_hash` 内存索引消解（现状 OR 查询同款语义） |
| ⑤ 中 | 审计缺失 | `audit_many` 失败回退逐条 `_audit`；审计非关键路径（现状也是失败只 debug） |

**不做的事**：不引入 checkpoint 文件、不引入新表/新列、不改 `Task` 队列语义、不改触发器、不改 `version_ok()` 判定；崩溃后靠「幂等重跑 + 既有对账脚本」恢复，与系统现状一致。

---

## 9. 验证方案（动手前先固化，动手后逐项跑）

| 编号 | 验证 | 判据 |
|---|---|---|
| V1 | `--batch 1` vs `--batch 16` 在同一批样本（图片/视频/带脸/无脸/重复文件/坏文件）上跑两次独立 `MS_DATA_DIR` | SQLite `assets`/`asset_tags`/`tags`/`faces`/`audit_log` 除随机 `asset_id`/`created_at` 外逐字段一致；`audit_log` 条数与 action/operator/source/target_ids 内容一致 |
| V2 | 同上，比对 `media_vectors` / `face_vectors` 全行 | `vector_id`、`asset_id`、`node_id`、`media_type`、`model_version`、`timestamp`、`scene_id`、`frame_index`、`tags`、`duration`、`has_mosaic`、`is_searchable`、`bbox`、`person_id` 完全一致；`vector` 逐元素 `max\|Δ\| <= 1e-5`（`--batch 1` 对照组应位级一致） |
| V3 | 已入库零写入证明 | 第二次 `--batch 16` 应全 skip；对库做「行数 + 关键列聚合和 + 向量抽样 hash」前后快照，必须完全相同 |
| V4 | `--force` 语义 | 只有显式 `--force` 才出现 `repair`；`version_ok` 双标签资产（分别由 `ingest_all.py` 与 `ingest.py` 写入）都必须被 skip |
| V5 | 搜索不变 | 用 `tests/test_api.py`、`tests/test_search_step2.py`、`scripts/bench_search.py`、`scripts/smoke_check.py` 在优化前后跑同一组查询，比对 `channels`、`items` 顺序、`rrf_score`、`sources` |
| V6 | 崩溃模拟 | 在批次 ①/③/④/⑤ 各注入一次 kill，重跑后与一次性跑完的库做 V1/V2 对比（允许随机 id/时间戳差异） |
| V7 | 投影/索引 | `resync_projection.py --apply` 与 `rebuild_indexes.py` 优化前后：漂移计数、修复后分布输出、最终索引集合一致；对同一批数据做「零漂移」运行，证明 Q2 不产生任何 `upsert_rows` |
| V8 | 单项等价性 | `embed_images_bytes` 与逐样本 `embed_image_bytes` 的数值差；`detect_faces_many` 与 `detect_faces` 的 bbox/embedding/det_score 位级一致；`sync_projections` 与 N 次 `sync_projection` 的行值一致 |
| V9 | 回归 | `pytest -q`（排除 2 个 torch 环境探测测试）全绿，含上一轮 4 个 bug 的复现脚本全部保持「正确」 |
| V10 | 灰度 | 先在副本 `MS_DATA_DIR` 跑 `--batch 4` → `--batch 16`，每步做 V3 快照；通过后才切默认 |

---

## 10. 实施顺序与待你确认的决策点

**分阶段（每阶段独立可审核、可回退 `--batch 1`）**：

- **P0 零风险层**：Q2/Q3/Q4/Q5/Q6（投影同步批量 + 漂移跳过 + 按需列读 + 索引/optimize 节流）+ S6 测试基线转绿。不改任何入库编排，收益立竿见影（`sweep.bat` 每轮省掉大量全表读与碎片写）。
- **P1 端口层**：§5.1 / §5.2 / §5.10 Q1 新增批量端口与 `sync_projections`；既有方法一行不动；单独跑 V8。
- **P2 编排层**：§5.3/§5.4 的 `ingest_batch()` + 视频单次解码；`ingest_all.py --batch`，默认 `--batch 1` 灰度。
- **P3 外围脚本**：§5.7/§5.8/§5.9（ingest_faces、cluster、watcher rescan 批处理）；§5.6 legacy 轻量对齐。
- **P4 默认切换**：V1–V9 全通过后才把 `ingest_all.py` 默认 `--batch` 提到已确认的 16。

**决策点状态（你已确认 4 项，Q5 待选）**：

1. ✅ **默认 `--batch` 大小 = 16**（图片 768 维，显存/内存友好）；灰度期仍可用 `--batch 1` 精确回退。
2. ✅ **watcher 只开 `rescan()` 补扫聚合**（`--batch N`），实时事件默认仍逐条（默认 1）；delete/move/dirmove/dirchange 永远单条处理。
3. ✅ **`--verify-batch` epsilon = `1e-5`**（float32 余弦量级），超阈值自动降级逐样本推理；仅作用于本次新入库文件。
4. ✅ **`scripts/ingest.py` 仅做 S5 死代码删除 + 幂等快速路径对齐，不做批量编排**（保留其 `settings.model_version` 标签与审计同事务语义）。
5. ⏳ **Q5 optimize 节流判据**：已单独出分析文档 `PolySeek_Q5_optimize节流判据分析.md`，给出 A/B/C/D 四种判据与推荐组合 A+B，待你选择后再更新本方案的 Q5 实施细节。

**本轮新增的横向约束（与批量化同一批实施）**：

- **安全退出机制**：入库流程与看门狗涉及的所有脚本需支持 `CTRL+C` / 终端「X」/ 关机注销时的协作式优雅退出，并保证崩溃安全；详见 `PolySeek_安全退出机制方案.md`。检查点要随 `--batch` 编排一起落到 `app/core/ingest.py`，不要分两次改核心文件。
- **桌面壳**：`caption-workbench` 为笔误，实际是 **PolySeek**；已按真实架构（`uvicorn app.main:app`、`workdir=仓库根`、进程内 VLM Worker）落盘 `PolySeek/desktop_shell.py`，与本文档的性能/安全方案互不耦合。

---

## 11. 与上一轮成果的关系

| 上一轮项 | 本方案中的角色 |
|---|---|
| O1 幂等快速路径 | 扩展为「内存索引预跳过」的批内判定基础，`version_ok()` 双标签原样保留 |
| O2 顺序 grab 解码 | 视频单次解码复用的基础；`ingest_faces.py` 已同步 |
| O3 ensure_tags 批量化 | 扩展为 `ensure_tags_batch`（asset_id 集合版） |
| BUG-1~4 修复 | 全部保留；`ingest_batch()` 必须复用 `_replace_face_rows` 与 soft 删除的投影同步语义 |
| P4 投影同步批量化 | 升级为 §3 Q1/Q2（加漂移跳过），本方案采纳 |
| P5 共用一次视频解码 | 本方案用「一次解码 + 两种既有编码字节」实现，**数值不变**，风险已解除 |
| P6 SigLIP 批量推理 | 本方案采纳，但加 epsilon 校验与自动回退，且仅作用于新文件 |
| P7 sync_projection 通用批量版 | 等价于 Q1，采纳 |

**配套文档**：
- `PolySeek_S1-S10影响分析与复核建议.md` —— 功能不足 10 条的影响复核（审核阶段）
- `PolySeek_Q5_optimize节流判据分析.md` —— Q5 判据选项、推荐组合与验收（待你选择）
- `PolySeek_安全退出机制方案.md` —— 入库/看门狗全链路安全退出机制（待你审核）
- `PolySeek/desktop_shell.py` —— PolySeek 桌面壳（已落盘仓库根，零侵入）

> 另：上文的 `caption-workbench` 系笔误，实际项目为 PolySeek；上一轮的套壳代码是示例，已按 PolySeek 真实架构重新落盘。你提到的附件解析失败（`资源解析服务请求失败`），分析全部基于对话上下文与仓库源码完成；若那份文档包含额外约束，重新上传后我再据此校准方案。
