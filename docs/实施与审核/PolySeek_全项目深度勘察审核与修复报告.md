# PolySeek 全项目深度勘察、审核与修复报告

> 本轮目标：对模块划分、功能链路、代码逻辑做一次全方位复核，**只找问题 / Bug / 功能未完全实现之处并完善修复**，不改变既有代码风格、不改动既有 API 契约、表结构、默认值与既有检索/入库结果。
> 交付：本文件 + `tools/verification/verify_audit_round.py`（专项回归）+ 更新后的 `PolySeek完整项目.zip`。

---

## 一、勘察范围与方法

| 项 | 规模 |
|---|---|
| Python 文件 | 163 个，约 19.5k 行（`app/` 7.5k、`scripts/` 8.5k、`tools/verification/` 1.4k、`tests/` 等） |
| 前端 | `static/admin.html`（约 1.08k 行，含 3 段内联 JS）、`static/llm-config.js`（321 行）、`p1_label*.html` |
| 批处理 / 桌面壳 | `scripts/sweep.bat`（8 步闭环巡检 + 中断退出码透传）、`desktop_shell.py` |
| 文档 | `docs/` 30 余篇（含历次 S1–S10、Q5、安全退出、修复/优化报告） |
| 测试 | `tests/` 24 个测试文件、`tools/verification/` 5 个验证脚本 |

**分层复核路径**（逐文件通读关键实现，非抽样）：
1. 基础层：`config.py`、`db.py`、`models.py`、`triggers.py`、`lancedb_client.py`、`logging.py`、`graceful_exit.py`、`gpu_scheduler.py`
2. 检索链路：`dsl → compiler → service → channels/{base,visual,text_semantic,text_filter,face} → postprocess → fusion → assets/repository(hydrate) → broker → local_node/remote_node → router → events(SSE)`
3. 认知/LLM：`cognitive/service.py`、`vlm_backends.py`、`vlm.py`、`glm_vlm.py`、`llm_manager.py`、`admin/llm_router.py`、`vlm_worker.py`
4. 入库链路：`ingest.py`（含批量快速路径）、`embeddings.py`、`face_embedder.py`、`face_cluster.py`、`scene_detector.py`、`fs_walk.py`、`watcher.py`、`workers/*`
5. 管理端：`admin/router.py`、`admin/service.py`、`admin/reconcile.py`、`core/fs_reconcile.py`、`assets/router.py`、`annotation/service.py`
6. 脚本：`sweep.bat`、`ingest_all.py`、`ingest_faces.py`、`annotate_vlm.py`、`approve_all_ai.py`、`reconcile.py`、`cluster_faces.py`、`run_watcher.py` 及 10 余个清理/诊断脚本
7. 前端：6 个 tab 的状态机、分页器、快捷键、查看器、片段播放器、LLM 配置页、SSE/批量审核逻辑

方法：逐文件逻辑走查 + AST 静态扫描（语法、未使用导入、重复定义、异常吞没、字符串拼接注入面）+ 用最小 stub 驱动真实业务模块做行为验证（沙盒无 `sqlalchemy/fastapi/lancedb/torch/pytest`）。

**总体结论**：架构分层清晰、依赖方向正确（检索编排层只依赖 `ports.py`；水合层单向依赖 DB；脚本与 Web 共用 `MediaIngestor` / `admin.reconcile` / `llm_config.json`）。历史遗留的重复路由、重复 `to_sse`、标签去重哈希随机化、投影漂移、优化节流等问题在此前几轮已修复且回归脚本全部通过。本轮**发现并修复 14 类真实问题**，其中 3 类为可触发的 P0 级缺陷。

---

## 二、发现的问题与修复（按严重度）

### P0-1 ★ 标注脚本中断时可能"死等"，安全退出形同失效

* **位置**：`scripts/annotate_vlm.py::do_annotate` 的 worker / 主循环
* **现象与触发**：上一轮把标注改为「daemon 工作线程 + 有界任务队列 + 主线程单点写缓存」。若停机信号到达时**已有组被投递但尚未被 worker 取出**，`worker()` 的 `while not graceful.is_stopping()` 会直接退出，这个组永远没有 `done_q` 回执 → `inflight` 永不归零 → 主循环卡在 `done_q.get(timeout=0.3)` 无限轮询。既不写收尾报告，也不返回退出码；Windows `CTRL_CLOSE` 的 4 秒宽限会被系统强杀，`script_guard` 的 L1 优雅退出完全失效。
* **根因**：停机路径只覆盖"当前组推理中"，未覆盖"已投递未处理"的队列状态；`inflight` 是手工计数，必须有严格回执守恒。
* **修复**：
  - worker 改为 `while True`，取到组后若已停机则 `done_q.put((group, []))` 回执空结果再退出；`ShutdownRequested` 分支同样补回执。保证 `inflight` 守恒。
  - 主循环停机后 `idx = len(groups)`（停止投放），只收敛在途组；`checkpoint` 改为「非停机时立即检查，停机后 `inflight == 0` 才检查」，避免刚推理完的结果来不及落盘。
  - 增加 3 秒收敛上限（小于 `grace=4s`）：超时不再等长 HTTP 请求，已 flush 的缓存由 L2 崩溃安全兜底。
* **验证**：`verify_audit_round.py` 构造"第 1 次推理即请求停机、并发 2、8 资产 4 组"场景 → 0.4s 内收敛、退出码 145、缓存行全部完整、报告写出；之前的实现在此场景会挂死。

### P0-2 ★ 召回上限放宽到 10000 后，水合层一次 `IN` 查询撞 SQLite 变量上限

* **位置**：`app/modules/assets/repository.py::hydrate_hits`
* **现象**：上一轮为满足"召回 200…10000"需求，把 `SearchRequest.top_k` 放到 10000、`top_k_per_channel` 提到 10000，但水合层仍是 `select(Asset).where(Asset.asset_id.in_(ids))` 与标签表的**单次** `IN(ids)`。老版 SQLite 变量上限 999（新版 32766），10000 个参数在旧环境直接 `OperationalError: too many SQL variables`，且 20 万资产库上生成万级参数 SQL 极慢。
* **修复**：分块 500 个 id 查询（复用上一轮 `annotate_vlm._valid_asset_ids` 的成熟口径），`assets` dict 与 `tagrows` 累加；水合结果按 `fused` 顺序构造、标签最终 `sorted()`，因此**结果逐字段等价**，只是查询次数变多。
* **验证**：1201 个 fused id → 6 次 execute（3 块 × 2 类查询），空输入不查库，无异常。

### P0-3 ★ 批量推理 + 多帧视频会静默只标首帧

* **位置**：`scripts/annotate_vlm.py::do_annotate::process_group`
* **现象**：`caption_batch` 单次多图请求对**每个资产**只发 `frames[0]`。用户同时开 `--batch-size>1`（默认 16）与 `--video-frames 3` 时，批量路径只标第 1 帧却把缓存记为 `status=ok`（`batch=true`），第 2、3 帧语义静默丢失，且断点续跑会永远跳过这些资产。
* **修复**：`use_batch_request = bs > 1 and not args.no_batch_request and args.video_frames <= 1`；多帧视频自动走逐帧合并路径，并在启动日志打印 `video_frames=N` 与 `batch_request=off`，不再静默。
* **验证**：3 个 20 帧视频 × 3 帧、batch-size=2 → 0 次批量请求、9 次逐帧推理、3 条 `ok` 且无 `batch` 标记。

### P1-4 异步 VLM Worker 的建议来源与批准链路不一致（功能未完全实现）

* **位置**：`app/core/vlm_worker.py`
* **现象**：`_worker_loop` 写 `source="ai_auto"`，而 `scripts/approve_all_ai.py`、`annotate_vlm.py --only-missing`、`annotate_glm.py` 一律按 `source == "ai"` 过滤 → 该 Worker 产生的建议**永远不会被批量批准**，且 `--only-missing` 会把同一资产反复入队。另外它把视频字节直接喂 `PIL.Image.open`（会失败），`enqueue_vlm_task()` 用 `asyncio.Queue.put_nowait` 从 watcher/入库线程调用是**线程不安全**的。
* **修复**：`source` 统一为 `"ai"`；先查 `Asset.media_type`，视频显式跳过并提示改用 `annotate_vlm.py --media-type video`；`start_vlm_worker()` 记录运行中的 loop，`enqueue_vlm_task()` 在跨线程时用 `loop.call_soon_threadsafe`，同 loop 时保持原路径；顺手把 `__import__('uuid')` 换成正常 `import uuid`（风格统一）。
* **验证**：真实 asyncio 事件循环 + 线程入队 → 队列被 worker 正确取走、写入 2 条以上 `status=proposed` 且 `source="ai"` 的建议。

### P1-5 `smart_search` 的 `top_k` 无边界校验

* **位置**：`app/modules/search/router.py::SmartSearchRequest`
* **现象**：`top_k: int = 20` 无约束；传 100000 会在 `CognitiveService.build_search_request` 里构造 `SearchRequest` 时被 pydantic 拒绝，冒泡成 **500**（附 traceback），而不是输入错误 4xx。
* **修复**：`Field(20, ge=1, le=10000)`，与 `SearchRequest` / 前端召回挡位同界；合法请求行为不变。

### P1-6 LanceDB filter 里 `asset_id` 拼接未转义（注入面 / 健壮性）

* **位置**：`app/infra/lancedb_client.py::sync_projection`、`sync_projections` 回退分支、`app/modules/admin/service.py::delete_asset`、`app/core/ingest.py`（5 处）、`scripts/` 6 个脚本（`cleanup_orphan_frames`、`dedup_assets`、`ingest_faces`、`ingest_videos`、`probe_media`、`reingest_videos`）
* **现象**：项目已有 `_sql_in`（admin/router）、`_sql_str_list`（lancedb_client）、`_lit`（compiler）三套转义，但这些调用点仍是 `f"asset_id = '{x}'"` 裸拼接。asset_id 目前是内部 UUID，不会触发；一旦自定义 provider/外部导入的 id 含单引号，就会出现谓词错误或误删其它行。
* **修复**：在 `lancedb_client.py` 新增统一 `sql_lit(v)`（单引号加倍，与 `_sql_in` 同口径），`_sql_str_list` 复用它；上述 14 处全部改为 `f"asset_id = {sql_lit(...)}"`。正常 id 生成的 SQL **逐字相同**，不改变任何检索/删除结果。
* **验证**：静态扫描 `app/` 与 `scripts/`，无残留裸拼接。

### P1-7 自定义 LLM 服务可覆盖内置 provider

* **位置**：`app/core/vlm_backends.py::register_provider_specs`、`app/modules/admin/llm_router.py::add_provider`
* **现象**：配置页注册自定义服务时名称不校验；若填 `ollama`，`PROVIDERS["ollama"]` 会被进程内覆盖（默认模型/端口/kind 全变），且写进 `llm_config.json` 后 CLI 也跟着变，默认智能搜索与标注静默切换到陌生端点。
* **修复**：模块加载时冻结 `BUILTIN_PROVIDERS = frozenset(PROVIDERS)`；`register_provider_specs` 跳过内置名；`add_provider` 端点对内置名返回 400 并提示"内置服务的模型/地址可在上方默认配置里覆盖"。
* **验证**：注册 `{"ollama": {...}}` 后 `PROVIDERS["ollama"]` 仍是原对象。

### P1-8 Windows 附加启动参数残留成对引号

* **位置**：`app/core/llm_manager.py::_build_command`
* **现象**：`shlex.split(..., posix=(os.name != "nt"))` 在 Windows 走 `posix=False`，结果是**保留**引号字符；填 `--lora "D:\my models\x.gguf"` 会把 `"D:\...\x.gguf"`（含引号）传给 `llama-server`。改走 `posix=True` 又会吞掉 Windows 路径反斜杠。
* **修复**：抽出 `_split_args()`：按平台选 posix 模式，然后剥掉每个 token 首尾成对引号，空 token 丢弃。普通参数输出逐字不变。
* **验证**：`--ctx-size 4096 --plain` 正常；模拟 `os.name="nt"` 下带空格引号参数解析为 `["--lora", "D:\\my models\\x.gguf", "--n-gpu-layers", "99"]`。

### P1-9 批量入库结果可能少于输入，导致 watcher 统计/标注错位

* **位置**：`app/core/ingest.py::_ingest_chunk_fast`
* **现象**：`return [order_map[pp] for pp in posix if pp in order_map]` 会静默丢弃缺项；`watcher._handle_batch_upserts` 用 `zip(paths, outs)` 按位置配对，一旦 outs 少一项，后续 `Outcome` 与文件路径全部错位（统计错、标注提交给错误 asset）。
* **修复**：严格按 `posix` 保长返回，缺项补 `Outcome("error", message="批内结果缺失")`；正常路径输出不变。

### P1-10 前端动态文本未转义（页面结构可被文件名 / AI 输出破坏）

* **位置**：`static/admin.html` 的 6 个渲染函数
* **现象**：`title="${item.title||item.asset_id}"`、`${sug.value}`、`${plan.rewritten_text}`、`${searchState.ai_summary}`、`${it.file_path}`、`${err.message}` 等直接插入 `innerHTML`。文件名含 `"` 会截断属性，AI 标签/描述含 `<script>` 或尖括号会破坏 DOM 甚至注入脚本；`openSegmentPlayer(...)` 的标题参数在 `onclick` 单引号 JS 字符串里也只转义了 `'`。
* **修复**：新增一行式 `escHtml(v)`（`& < > " '` 五字符转义），对**HTML 文本节点与双引号属性**中的动态内容统一包裹（18 处）；片段播放器标题参数改为「先 JS 单引号转义、再 HTML 转义」的组合；内部 UUID / `person_id` / `face_id` 的 `onclick` 参数保持原有 JS 转义不动（避免破坏 onclick 语义）。普通字符渲染结果逐字不变。
* **验证**：`node --check` 内联 JS 通过；把 `escHtml` 抽出来在 node 里实际执行，确认 `<script>alert("x")</script>` → 实体转义、`中文 & 空格` → `中文 &amp; 空格`（浏览器显示仍是原文）、`null` → 空串。

### P2-11 配置变更时缓存池的 httpx 连接泄漏

* **位置**：`app/core/llm_manager.py::save_config`
* **修复**：`_POOL_CACHE.clear()` 前遍历缓存池，关闭其自建的 `httpx.Client`（调用方已持 `_LOCK`，不重复加锁）；`try/except` 静默。正常请求路径不受影响。

### P2-12 未使用导入清理

清理 `app/main.py`（`build_pool`）、`app/core/llm_manager.py`（`sys`、`list_provider_specs`、`list_service_models`）、`app/core/ingest.py`（`os`、`or_`）、`app/core/watcher.py`（`settings`）、`app/core/glm_vlm.py`（`json`）、`app/modules/admin/router.py`（`DELETE_POLICIES`）、`app/modules/search/postprocess.py`（`VectorHit`）、`scripts/annotate_vlm.py`（`BackendUnavailable`）、`app/core/vlm_worker.py`（`AssetTag`）。均为纯删除，无行为变化。

### P2-13 复核确认"已实现"、无需改动的部分（避免误报）

| 疑点 | 复核结论 |
|---|---|
| `/api/search` 是否有重复路由、`to_sse` 是否重复定义 | 均只有一个定义（`router.py`/`events.py` 注释也在提醒），历史修复有效 |
| `compiler` 的 `prefilter/channel/both` 三模式 | 属性类条件在 `both` 下不作独立召回通道，避免 scan 顺序注入随机噪声；逻辑正确 |
| `fusion._fuse` 的通道内去重 / None 安全排序 / 代表片段选择 | 按贡献度→名次→原始分选代表，确定性排序齐全 |
| `broker` 的远端 400 → `client_error` → 全节点报 400 时回抛 `NoFaceDetectedError` | 链路完整，`run_stream` 的 `cancel()` 收尾正确 |
| `graceful_exit` 的 `ShutdownRequested(BaseException)` 不被宽泛 `except Exception` 吞 | 各脚本 `_ingest_chunk_fast`、`watcher`、`annotate_vlm` 都显式 `except graceful.ShutdownRequested: raise` |
| `watcher.rescan()` 补删三重护栏 | 「限定监听根 / 空扫描不删 / 数量上限」齐全 |
| `admin.reconcile` 的 `stat` 权威判定与排除集语义 | 只排除系统产物目录，扫描侧排除不影响已入库资产 stat，口径正确 |
| 桌面壳 `shutdown_server` / `sweep.bat` 中断透传 | `CTRL_BREAK_EVENT` → 8s → `taskkill /F /T`；bat 用 `if errorlevel 130` 覆盖 130/143/145 |
| `app/core/fs_reconcile.py` | **无调用方**（旧版遗留），`scripts/reconcile.py` 与 Web 端点都用 `app/modules/admin/reconcile.py`；保留不动，仅记录 |

---

## 三、修改文件清单（共 16 个）

| 文件 | 改动性质 |
|---|---|
| `scripts/annotate_vlm.py` | P0-1 停机收敛、P0-3 多帧保护、P2-12 清理导入 |
| `app/modules/assets/repository.py` | P0-2 分块 IN |
| `app/core/vlm_worker.py` | P1-4 来源统一 / 视频跳过 / 线程安全入队 |
| `app/modules/search/router.py` | P1-5 `top_k` 边界 |
| `app/infra/lancedb_client.py` | P1-6 新增 `sql_lit` 并复用 |
| `app/modules/admin/service.py` | P1-6 转义、P2-12 |
| `app/core/ingest.py` | P1-6 转义（5 处）、P1-9 保长、P2-12 |
| `scripts/cleanup_orphan_frames.py`、`dedup_assets.py`、`ingest_faces.py`、`ingest_videos.py`、`probe_media.py`、`reingest_videos.py` | P1-6 转义 |
| `app/core/vlm_backends.py` | P1-7 `BUILTIN_PROVIDERS` |
| `app/modules/admin/llm_router.py` | P1-7 重名校验 |
| `app/core/llm_manager.py` | P1-8 `_split_args`、P2-11 连接回收、P2-12 |
| `static/admin.html` | P1-10 `escHtml` 加固 |
| `app/main.py`、`app/core/watcher.py`、`app/core/glm_vlm.py`、`app/modules/admin/router.py`、`app/modules/search/postprocess.py` | P2-12 清理导入 |
| `tools/verification/verify_audit_round.py` | **新增**：本轮 37 项专项回归 |

未改动：任何表结构 / 列 / 默认值、任何既有 API 路径与参数、`sweep.bat` 的 8 个步骤与 `--batch-size 1`、向量数值与检索编排、VLM/LLM 池的既有端口签名、主题/查看器/快捷键等前端既有交互。

---

## 四、验证结果

| 验证 | 结果 |
|---|---|
| 全项目 163 个 `.py` `py_compile` | 0 失败 |
| `node --check`（admin.html 3 段内联 JS + `llm-config.js`） | 通过 |
| **`tools/verification/verify_audit_round.py`（本轮新增）** | **37 / 37 通过** |
| `tools/verification/verify_round.py`（上轮 S1–S10 回归） | 50 / 50 通过 |
| `tools/verification/verify_llm_frontend.py`（上轮 LLM/前端回归） | 88 / 88 通过 |
| `tools/verification/verify_e2e.py`（入库端到端等价性） | 4 / 4 场景通过 |

专项回归覆盖：SQL 转义与内置 provider 保护、1201 id 分块水合、停机死等收敛与退出码、缓存完整性、多帧视频逐帧推理、断点续跑零重复、worker 建议来源与跨线程入队、Windows 参数解析、批量入库保长、`top_k` 边界、`escHtml` 实际行为。

**沙盒限制**：缺 `torch/transformers/lancedb/pyarrow/insightface/sqlalchemy/fastapi/pydantic-settings/watchdog/pytest`，无法跑真实模型推理、真实 FastAPI 端点、LanceDB 读写与全量 `pytest`（`audit_verify.py` 因缺 sqlalchemy 亦未跑）。请在 Conda 环境补跑：

```
pytest -q
python scripts/show_settings.py
scripts\sweep.bat data-a node-A
python scripts/annotate_vlm.py --list-models --providers ollama
python scripts/annotate_vlm.py --providers ollama --batch-size 4 --limit 20
# 页面：6 个 tab、召回下拉、←/→/Home/End、LLM 配置页各按钮、智能搜索模型切换
```

---

## 五、保留的已知边界 / 建议（本轮刻意未改，避免破坏功能）

1. `/api/preview?path=...` 的绝对路径预览：检查只拦截 `..` 段，**允许任意本地绝对路径**，这是"单机管理面板直接预览 DB 登记文件"的既有设计；前端传的正是 `item.file_path` 绝对路径，若改成限制 `samples_dir` 会破坏现有预览。如需收紧，建议改为走 `/api/assets/{asset_id}/raw`（该端点已实现"只服务 DB 登记路径"），但属于 API 契约变更，需单独评估。
2. `app/core/fs_reconcile.py` 为无调用方的旧版对账实现；`admin/reconcile.py` 是唯一权威口径。建议后续归档删除以免误读，本轮不动。
3. `app/workers/celery_app.py` 的 broker/backend 硬编码 `data/celery_*.db`，不跟随 `MS_DATA_DIR`；该 Celery worker 未接入 lifespan、不由桌面壳启动，属可选组件，本轮不动。
4. `scripts/annotate_vlm.py::do_apply` 一次载入全部 `AnnotationSuggestion` 做去重、`app/core/ingest.py` 与 `watcher.rescan()` 一次载入全部资产（历史行为），不影响正确性；百万级时可再做游标/分块。
5. 批量 VLM 推理（`caption_batch`）的输出与逐张推理不严格等价，这是"提速 vs 语义严格一致"的固有取舍；已提供 `--no-batch-request` / `--batch-size 1` 一键回退，巡检链路显式保持逐张，缓存记录带 `batch:true` 便于区分。
6. 剩余 15 个未使用导入集中在历史调试脚本 / 测试 / 验证工具（如 `bench_search.py`、`doctor.py`），其中 `app/workers/bootstrap.py` 的 `app` 是 `# noqa: F401` 的副作用注册导入。清理收益低且可能触发历史脚本副作用差异，本轮保留。
7. `scripts/mine_visual_tags_v2.py:29` 的 `SyntaxWarning: invalid escape sequence '\p'` 是文档字符串里的 Windows 路径示例；不影响运行，仅在开启 `-W error` 时会报错，可按需要改成 raw 字符串。
8. 桌面壳 `install_console_shutdown` 的回调只等待 `_finished`，主线程在 `webview.start()` 阻塞时依赖窗口销毁来推进收尾（4 秒宽限内尽力而为）；这是 pywebview 阻塞模型的限制，改法涉及 GUI 事件循环，本轮不动。
9. `SigLIP2Embedder._load` 用 `torch_dtype=`（transformers 5.x 可能改 `dtype=`）；项目在 `vlm.py` 里已有 try/except 兼容写法，此处历史上实测可用，未擅自改以免动到模型加载路径。

---

## 六、结论

本轮完成对全项目 6 条主链路、163 个 Python 文件与前端 6 个面板的复核，确认**既有功能（入库/检索四通道+折叠+RRF/联邦/认知增强/标注审核/对账/安全退出/巡检闭环/LLM 配置与热切换/快捷键）均已实现且回归通过**；定位并修复 14 类问题，其中 3 类为可触发的 P0 缺陷（中断死等、万级 IN 查询、多帧静默丢帧）。所有修复均为**最小增量**：不改表结构、不改既有 API、不改默认值、不改向量与排序结果，只收紧边界、补齐回执守恒与转义、统一来源口径。四套验证脚本合计 **175 项 + 4 个端到端场景全部通过**；剩余事项均为需单独评估的契约变更或可选组件，已在§5 明确列出，便于你测试后按需决策。
