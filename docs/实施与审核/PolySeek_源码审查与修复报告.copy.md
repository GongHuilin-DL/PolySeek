# PolySeek 源码级审查 / 逻辑 Bug 修复 / 功能不足建议 / 入库性能优化报告

> 口径：以**代码具体实现**为准；文档以 `README.zh-CN.md`、`README.md`、`docs/media-search 操作手册_v3_命令校对修正版.md` 为较新版本，其余版本只作背景参考。
> 工作副本：`/data/workspace/PolySeek`（由 `PolySeek.zip` 解压，`.git` 历史保留）。
> 全程约束：找 bug、修 bug，不新增功能、不改数据结构、不改默认值、不改 API 语义；功能不足只出建议待审核；性能优化不改数据库内容、不改检索数值。

---

## 0. 审查方法与基线

**审查范围**：`app/` 下 4 个包共 50 余个模块全部通读（`core` / `infra` / `modules` / `workers`），`scripts/` 中与入库、标注、投影、对账、评测相关的 30 余个脚本，以及 `tests/` 全部 23 个测试文件、`static/admin.html` 的关键调用点。重点链路：

```
fs_walk / watcher → MediaIngestor.ingest → SQLite(触发器) + LanceDB(向量/投影)
→ annotate_vlm / approve_all_ai / AnnotationService → sync_projection
→ compile_query → 四通道 → fold → RRF → hydrate_hits → Broker(单机/联邦)
```

**验证基线**：安装最小依赖集后运行 `pytest`：86 passed / 1 failed（`tests/test_reconcile.py::test_empty_inputs` 断言陈旧，属既有测试债务，与本次改动无关）；`tests/test_dll_load.py`、`tests/test_ort_cuda.py` 因沙盒无 torch 无法收集，已跳过。

**环境限制**：沙盒 `/data/workspace` 挂载不支持 SQLite WAL 与 LanceDB 原子 rename，因此用「内存 SQLite（StaticPool）+ 纯 Python 伪 LanceDB 表（实现 `to_lance/merge_insert/delete` 最小接口）」做逻辑复现，用真实 `cv2` 生成合成视频做解码等价性验证。所有结论均指向与存储挂载无关的代码逻辑。

---

## 1. 源码级审查结论

### 1.1 关键不变量（确认代码与较新文档一致）

| 不变量 | 代码落点 | 状态 |
|---|---|---|
| `MS_DATA_DIR` 唯一隔离源，`meta.db`/`lancedb/`/`annot/`/`samples/` 全部派生 | `app/core/config.py:60-84` | ✅ |
| `is_searchable` 只由 6 个 SQLite 触发器维护；`base_where` 恒含 `is_searchable = true` | `app/infra/triggers.py`、`compiler.py:127` | ✅ |
| 入库投影铁律 `ensure_tags → flush → refresh(asset) → 真实字段写 LanceDB` | `app/core/ingest.py:140-150` | ✅ |
| 四通道并发召回 → 折叠 → 加权 RRF（`Σ w/(k+rank)`）→ `per_asset_limit` → 水合 | `search/service.py`、`fusion.py`、`postprocess.py` | ✅ |
| 联邦网关并发扇出（`asyncio.as_completed`）、远端 400 不算宕机、瘦身模式不加载模型 | `broker.py:69-107`、`remote_node.py`、`main.py:35-129` | ✅ |
| v3 手册的 `--faces/--faces-video` 一体化、`--annotate/--auto-approve` 闭环、目录链接跟随 + 环路保护 | `scripts/ingest_all.py`、`app/core/watcher.py`、`fs_walk.py` | ✅ |

### 1.2 文档与代码的口径差（仅记录，不视为 bug）

1. v3 手册门禁要求打印「联邦 Broker 模式：连接 2 个远程节点」，`main.py` 实际打印逐条 `🔗 远端节点 …`，无该汇总行。
2. 手册用纯 URL 形式 `MS_REMOTE_NODES` 时，`config.remote_node_specs` 生成 `remote-<host-port>` 形式的 `node_id`；README 用 `node-A=http://…` 标签写法。两套写法影响联邦结果命名空间，不影响功能。
3. v2 手册 5.4 提出的「区分连接/读取超时 + 并发扇出」疑问，在代码中已实现（`httpx.Timeout(self.timeout, connect=10.0)` + `as_completed`），v3 取 120 秒为配置选择而非缺陷。
4. `docs/api_contract.md` 的 `channels` 示例字段 `count` 与实际 `hits/elapsed_ms/error` 不同；`docs/使用指南.md` 目录树写 `media.db`，实际为 `data_dir/meta.db`。
5. `使用指南.md` FAQ 记录的历史问题（投影漂移、端口 `embed_query_faces` 脱节、`file_path` 取错对象）在当前代码中均已修复，本次审查逐一复核通过。

### 1.3 审查中确认为稳定可复现的逻辑 Bug

共 4 个，全部已修复，详见第 2 节。另有 1 个数据规范瑕疵（`reviewed_at` 格式）与若干不足点，列入第 3 节建议，不擅自改动。

---

## 2. 逻辑 Bug 修复详细说明

### BUG-1 `soft` 删除不隐藏资产：SQLite 与 LanceDB 投影脱节

- **现象**：`DELETE /api/admin/assets/{id}?policy=soft` 或 watcher `--delete-policy soft` 后，管理端显示 `is_searchable=False`，但 V/T-c/T-s/F 四个通道仍能召回该资产。
- **复现**：内存 SQLite + 伪表构造 1 个已入库资产（media 1 行、face 1 行，投影 `is_searchable=True`），调用 `delete_asset(..., "soft", ...)`。修复前：`media.is_searchable=True`、`face.is_searchable=True`、`is_searchable = true` 命中 1 行，而 SQLite 已是 `False`。
- **成因**：`delete_asset` 的 soft 分支只把 SQLite 的 `is_searchable` 置 False（`app/modules/admin/service.py` 原 33-35 行），完全没有调用 `sync_projection`。检索的 `base_where` 是 **LanceDB 侧谓词**，SQLite 的值不参与召回判定；`face_vectors` 同样带 `is_searchable` 列且 F 通道用 `base_where`，因此连人脸通道也漏。与项目反复强调的「投影铁律」相矛盾。
- **修复**：
  - 在 soft 分支的同一事务内读取该资产的真实 `tags/duration/has_mosaic` 与 `is_searchable=False`，构造投影参数；
  - `commit()` 之后新增 `_sync_hidden_projection()`（`service.py:26`），对 `media_tbl` 与 `face_tbl` 都调用 `sync_projection`，只改标量列、向量原样回写；
  - 投影同步失败时把已翻牌的表补偿回原值、回滚 SQLite 隐藏状态并向上抛错，避免留下「SQLite 已隐藏 / 投影仍可见」的单向漂移（含 media 成功、face 失败的半途失败场景）；
  - 对无 `to_lance` 的测试替身自动跳过，保持 `tests/test_admin.py` 的 `FakeTbl` 契约不变。
- **影响面**：只影响 soft 策略；`index_only`/`index_file` 分支一字未动。不动表结构、不动删除接口、不删向量行（soft 仍保留索引与文件，可恢复）。`_bulk_update_person_ids` 的 `person_id` 不受影响。
- **回归**：复现脚本 `after: media/face.is_searchable = False`、`is_searchable=true 行 = 0`；`pytest tests/test_admin.py -q` 4 项全通过。

### BUG-2 浏览模式（`browse`）排序被 Broker 覆盖

- **现象**：纯 T-s 浏览（仅 `filters`，无向量通道）本应「按入库时间倒序」，实际按 RRF 分数排序，新入库资产可能排在旧资产之后。
- **复现**：`SearchService` + `Filters(tags_any=["海边"])`，自定义水合层让 C（`2026-02-01`）比 A（`2026-01-01`）新但 A 的 `rrf_score` 更高：`service` 直出 `['C','A']`（正确），经 `Broker` 后变成 `['A','C']`。
- **成因**：`hydrate_hits` 在 `browse=True` 时按 `(created_at, asset_id)` 倒序排好并赋 `rank`（`assets/repository.py:68-71`），但 `Broker.run_stream` 把结果交给 `_merge`，后者无条件按 `-rrf_score → node_rank → node_id` 重排（`broker.py` 原 128-130 行）。单机模式同样套一层 Broker，所以单机也受影响。现有测试 `test_filter_browse_ok` 恰好 recency 与 RRF 顺序一致，未能暴露。
- **修复**：`run_stream` 先计算 `browse`，把 `browse=browse` 传给 `_merge`；`_merge` 在 browse 时按 `(created_at, asset_id, node_id)` 倒序（与水合层口径一致，多节点加 node_id 作确定性 tie-break），非 browse 路径完全不变。
- **影响面**：仅 browse 分支排序键；`rrf_score`、`sources`、`rank`、per_asset_limit、联邦 RRF、SSE 事件序列均不变。
- **回归**：`broker 返回顺序: ['C','A']`；`tests/test_api.py`、`tests/test_search_step2.py`、`tests/test_sse.py`、`tests/test_broker.py` 全通过。

### BUG-3 联邦模式吞掉 `invalid_image` / `channel_not_ready` 客户端错误

- **现象**：网关向远端发送非法图片时，所有节点返回 400 `{"code":"invalid_image"}`，网关却返回 200 + 空 `items`、`degraded=False`，用户拿不到错误原因；单机模式同样输入会正确返回 400。
- **复现**：`Broker([ErrClient()])`，`ErrClient.run` 返回 `NodeResult(client_error={"code":"invalid_image",...})` → 修复前 `items=[]`、`degraded=False`、无异常。
- **成因**：`run_stream` 中「所有节点都报客户端错误且无结果」的兜底只处理 `code == "invalid_face"` 并抛 `NoFaceDetectedError`，其余 code 静默放过。同一类错误还包括远端 `channel_not_ready`（未装配 F 通道）。
- **修复**：在兜底分支补 `invalid_image` → `InvalidImageError`、`channel_not_ready` → `ChannelNotReadyError(channel, step)`；二者本就在 `CLIENT_ERRORS` 与 `_client_error_response` 的映射内，router 会转成 400（SSE 转成 `error` 事件）。触发条件保持「无结果且所有节点都报客户端错误」不变，避免部分节点出错时误伤正常结果。
- **影响面**：只改变错误语义；成功路径、降级路径、`invalid_face` 路径不变。
- **回归**：复现脚本 `抛出: InvalidImageError base64 解码失败`；`tests/test_sse.py::test_stream_invalid_input_emits_error_event` 通过。

### BUG-4 人脸重新入库后残留「幽灵人脸」向量

- **现象**：对已有人脸向量的资产执行 `--force` 或模型版本变更后重入库，若这次没检测到人脸，`face_vectors` 里的旧行不会清除，F 通道仍可召回已不存在的人脸（且 `person_id`、bbox 一并残留）。
- **复现**：伪表预置 1 行 `A_face0`，用恒返回空的假人脸检测器调用 `_faces_image` → 修复前 `face_vectors 行数 = 1`。
- **成因**：`_faces_image` 在 `if not dets: return 0`、`_faces_video` 在 `if not rows: return 0` 时提前返回，跳过了后面的 `delete(asset_id)`；只有「检测到脸」才做整体替换。与 `_video_rows` 明确采用的「先算完再删旧行 → 再写新行」语义不一致。
- **修复**：抽出 `_replace_face_rows(asset_id, rows)`（`ingest.py:286`），两个入口统一走它：先删该资产旧行（失败记 warning 而非静默 `pass`），再 `upsert_rows` 新行；`rows` 为空时只删不写。`_faces_video` 在「media 表无该资产帧」时仍提前返回**不删**（保护异常状态下的数据），其余情况一律替换。
- **影响面**：只影响「重入库该资产且确实无人脸」这一路径；新增/正常人脸入库行内容（`vector_id`、`bbox`、`timestamp`、`scene_id`、`frame_index`、`person_id=None`）完全不变；不动 SQLite `faces` 表与聚类结果。
- **回归**：`重入库检测人脸数: 0 | face_vectors 行数: 0`；全套测试通过。

**修复汇总（4 个文件）**：`app/modules/admin/service.py`、`app/modules/search/broker.py`、`app/core/ingest.py`、`scripts/ingest_faces.py`（后者为性能优化顺带）。测试基线保持不变：86 passed，1 个既有陈旧断言失败。

---

## 3. 功能不足与改进建议（**仅建议，等你审核，审核通过后我再改**）

按「是否动数据库 / 是否动 API」标注，均未实施。

| # | 现状与风险 | 具体建议 | 影响面 |
|---|---|---|---|
| S1 | `scripts/approve_all_ai.py:55` 把 `datetime.datetime` 直接赋给 String 列 `reviewed_at`。实测能写入，但值为 `2026-12-28 15:11:28.216734`，与 `AnnotationService._now()` 的 ISO-Z 格式 `...Z` 混杂，跨来源按时间排序/展示口径不统一 | 改用项目统一的 `_now()` 字符串格式 | 不动库结构，仅数据格式 |
| S2 | `scripts/annotate_vlm.py` 的 `CACHE_DIR = Path("data/annot")` 硬编码，`vlm_report.json` 与默认缓存路径不跟随 `MS_DATA_DIR`；`do_apply` 也不校验缓存里的 `asset_id` 是否属于当前节点 | 路径从 `settings.annot_dir` 派生；`--apply` 前用一次批量 `select(Asset.asset_id)` 过滤外来 id | 不动库，增强多节点隔离（v3 手册已强调缓存防串台） |
| S3 | `/api/preview`（`main.py:159`）只挡 `..`，`os.path.abspath` 后可读取本机任意绝对路径文件 | 限定为 DB 已登记路径白名单，或限制在 `samples_dir`/已解析链接目标内 | 收紧 API 行为，需确认前端预览用法 |
| S4 | `_video_rows` 中 `self.tbl.delete(f"asset_id = ...")` 异常被 `except: pass` 静默吞掉；重入库抽帧数变少（改 fps / 视频变短）时可能残留旧帧向量 | 改为按本批 `vector_id` 精确清理多余行，删除失败记 warning 并仍允许 upsert | 不动库，只强化清理 |
| S5 | `scripts/ingest.py` 的 `process_video` 是死代码（main 不调用），且引用不存在的 `scene_detector.get_frame_timestamps`、`embedder.model_version`、`embed_image(img)`，`vector` 未转 list，`rows` 缺投影列 | 删除该死函数或在文件头明确标注「已废弃，统一用 `ingest_all.py`」 | 纯代码清理 |
| S6 | `tests/test_reconcile.py::test_empty_inputs` 断言仍是 3 键字典，而 `reconcile()` 早已扩展为 9+ 键 → 测试套件稳定 1 failed | 更新为「子集断言」或对齐完整返回 | 只改测试，不动实现 |
| S7 | `scripts/sweep.bat` 步骤 3 已用 `--faces --faces-video` 一体化入库，步骤 4 仍执行 `ingest_faces.py --video`（虽有 `done` 集合跳过，但仍全目录 `rglob` + 逐文件 stat + 读 LanceDB 列） | 步骤 4 仅保留 `cluster_faces.py`，人脸入库改为可选开关 | 巡检流程调整，需审核 |
| S8 | `MediaIngestor.move` / `rewrite_prefix` / watcher 删除兜底均 `select(Asset)` 全表扫后 Python 侧 canon 比对，大库 O(n) 且占内存 | 用 SQL `LIKE` 粗筛 + Python 精核（与 `watcher.rescan` 已有做法一致），或批量 UPDATE | 不动库结构 |
| S9 | `app/core/face_cluster.py::save_clusters` 用 `to_pandas()` 拉全表（含 512 维向量）只为拿 `vector_id→asset_id`，随后又 `to_lance().to_table()` 全表重写 `person_id` | 只读必要列 + 按 `vector_id` 分块更新，复用 `admin/router.py::_bulk_update_person_ids` 的分块模式 | 不动库结构，降内存峰值 |
| S10 | `SmartSearchRequest`（`search/router.py:70`）只有 `text/image/face_image/enable_rag/top_k`，而 `CognitiveService.build_search_request` 已支持透传 `filters`、`per_asset_limit`、`face_granularity`、`fold` → 智能搜索无法使用这些能力 | 给请求模型补同名字段并透传 | **新增 API 字段**，需审核 |

另：README 已列 known limitations（跨主机预览代理、PG/Alembic、Celery/Redis、语义关键帧、IVF_PQ 自动重建）不在本轮建议范围内。

---

## 4. 入库性能优化（已实施，不改变数据库与功能）

原则：**只做确定性无损优化** —— 不改任何一行向量数值、不改任何标量列内容、不改表结构、不改默认值、不改 API 与脚本参数；每项都做了「行为等价性」验证。

### O1 幂等快速路径：跳过已完成资产的全文件 SHA-256

`MediaIngestor.ingest` 原本无条件 `sha256(p)`（分块读整个文件），随后对已完成且非 force 的资产直接 `skip`。对 watcher 周期补扫、`ingest_all.py` 重跑、`sweep.bat` 每 10 分钟巡检，这意味着把整个媒体库（含 GB 级视频）反复读一遍只为算一个用不上的哈希。

**改动**（`app/core/ingest.py:125`）：先按 `file_path` 精确查一次；仅当「新资产 / 版本失效 / `--force`」时才计算哈希并走原来的 `(file_hash == h) | (file_path == posix)` OR 查询与路径纠正逻辑。

**等价性**：`skip` 分支条件与原逻辑完全一致；新资产、force、`repair` 路径的哈希与 SQL 一字未改。唯一边缘差异：库内同时存在「同内容不同路径」的重复资产时，skip 返回的 `asset_id` 可能不同（仅用于日志/统计），且不再触发原逻辑在 unique 约束下会产生的 IntegrityError —— 属于把损坏场景从「报错」变为「无害跳过」，`dedup_assets.py` 仍是标准修复入口。

**基准**（合成 32MB 文件、内存 SQLite）：重复扫描 `sha256` 调用 1 → **0** 次，耗时 **100.2ms → 2.97ms**；首次入库仍 `new`、force 仍 `repair` 且哈希调用保持 1 次。

### O2 视频人脸入库：顺序 `grab` 取代逐帧随机 `seek`

`MediaIngestor._faces_video` 与 `scripts/ingest_faces.py::faces_of_video` 对 media 表已抽样的每个 `frame_index` 执行 `cap.set(CAP_PROP_POS_FRAMES, idx); cap.read()`。长 GOP 视频上每次随机 seek 都要回到关键帧重解，600 个采样帧 = 600 次关键帧回溯。

**改动**（`ingest.py:319`、`ingest_faces.py:92`）：`frames` 本就按 `frame_index` 升序，改为从当前位置顺序 `cap.grab()` 到下一个目标帧再 `cap.retrieve()`，中间帧只解复用不解码；非单调的异常数据才回退到旧的 seek 路径。人脸检测输入仍是 `cv2.imencode(".jpg", frame, quality=90)`，**编码方式与质量参数一字未改**。

**等价性**：合成 600 帧 mp4、60 个采样帧，逐帧比对两种解码产出的 JPEG 字节 —— **完全一致**（`True`）。因此人脸检测分数、512 维嵌入、bbox、`vector_id` 全部不变，数据库内容零影响。

**基准**：随机 seek **75.6ms** → 顺序 grab **30.1ms**（**2.5x**）；帧数越多、GOP 越长收益越大。

### O3 `ensure_tags` 批量化：消除逐标签 SQL 往返

原本每标签 2 次 SELECT（`Tag` 查询 + `AssetTag` 关联查询），`--tags a,b,c,d` × 数千资产 = 上万次往返。

**改动**（`app/core/ingest.py:51`）：`dict.fromkeys` 保序去重后，一次 `IN` 查出已有 Tag、一次 `IN` 查出已有关联，循环内只做 `s.add`；新 Tag 仍 `flush()` 后立即加入本地缓存，语义（含重复标签、空白 trim、新建 Tag、`source="manual"`）完全等价。

**等价性**：60 资产 × 5 标签（含重复与带空格项），比较最终 `tags` 与 `asset_tags(asset_id, tag名, source)` 全量状态 —— **一致**。

**基准**：SELECT **600 → 119** 次，耗时 **214.9ms → 67.2ms**（**3.2x**）。

### 4.4 未实施的优化候选（等你指定「环节」后再动）

以下均涉及数值/流程变化或改动面较大，按你的要求不擅自实施：

- **P4 投影同步批量化**：`approve_all_ai.py` 对每个资产各做一次 `sync_projection`（N 次 LanceDB 过滤查询 + N 次 merge_insert）。可改为按 `asset_id IN (...)` 分块读、批写，标量内容不变，纯 I/O 收益；但改动的是批准闭环脚本，建议审核后做。
- **P5 视频入库与人脸入库共用一次解码**：`_video_rows` 已顺序解码一次并生成 PIL JPEG，`_faces_video` 又解一次。可把帧字节在内存中传给后者省掉第二次解码，但需统一 JPEG 编码方式（PIL vs cv2），**可能改变人脸向量数值**，风险高，需你明确同意。
- **P6 SigLIP 批量推理**：把逐帧 `embed_image_bytes` 合成 batch。fp16 下 batch 与单张推理存在微小数值差异，会改变向量库内容，与「不对当前数据库造成影响」冲突，不建议现在做。
- **P7 `sync_projection` 通用批量版**：把公共函数扩展为支持多资产，收益面覆盖 watcher/标注/批准全链路，但需重新验证所有调用点，风险高于 P4。

---

## 5. 验证记录与交付状态

| 项目 | 结果 |
|---|---|
| `pytest -q`（排除 2 个 torch 环境探测测试） | 86 passed, 1 failed（既有陈旧断言 `test_reconcile.py::test_empty_inputs`，与本次改动无关） |
| BUG-1~4 复现脚本（修复前 → 修复后） | 4/4 由「异常」转「正确」 |
| 优化等价性验证 | `ensure_tags` 结果一致；视频帧 JPEG 字节完全一致；快速路径 `new/skip/repair` 三态正确 |
| 改动文件 | `app/modules/admin/service.py`、`app/modules/search/broker.py`、`app/core/ingest.py`、`scripts/ingest_faces.py` |
| 未改动 | 数据库 schema、触发器、配置默认值、API 契约、脚本参数、前端、`tests/` |

**下一步**：请先审核第 3 节 S1–S10 建议（可指定其中若干条，通过后我再改），并指定第 4.4 节中希望继续优化的入库环节（P4 最稳妥、P5 收益最大但需接受数值变化评估）。
