# PolySeek / media-search v4 发版 Feature 说明

> **对比基线**：本文所说"原始旧版"，指 v2 / v3 系列操作手册所描述的那一版 media-search——
> 单机/多节点/Broker 联邦检索骨架 + 逐文件入库 + 单张 VLM 标注 + 固定 Ollama 后端 +
> 基础管理面板 + `sweep.bat` 巡检。v4 是在该基线上经过多轮「源码审查 → 性能优化 → 功能完善 →
> 深度勘察修复 → 续轮自查 → 跨平台加固」后形成的首个可发版版本。
>
> 本文只陈述**实际落在代码里**的改进，所有性能数字与验证结果均来自 `docs/实施与审核/` 下的实施报告与
> `tools/verification/` 下可重复运行的验证脚本。

---

## 0. 发版概览

| 项 | 内容 |
|---|---|
| 版本定位 | 功能完整、性能深度优化、跨平台可发版 |
| 兼容性 | **数据库 schema、向量表结构、触发器、既有 API 一字未改**；不新增数据表/列（运行态文件为 `MS_DATA_DIR/.optimize_state.json`、`compact_state.json` 与 `compact_reports/`）。为落实「本地原文件缺失默认保留」，4 个破坏性运维 CLI 的默认行为改为「预览/保留」（`run_watcher --rescan-delete`、`cleanup_orphan_assets --apply`、`probe_media --purge-missing`、`fix_face_vectors --apply`），详见本轮修复报告 |
| 升级方式 | 覆盖代码文件即可，无需迁移数据、无需重建索引；旧数据、旧搜索行为、旧配置继续可用 |
| 平台 | Windows CMD / Windows PowerShell 5.1&7 / Linux bash & WSL（三份 v4 操作手册随版交付） |
| 主要风险面 | 新增批量参数默认开启（`--batch 16`、`--batch-size 16`），但都带 `--batch 1` / `--batch-size 1 --no-batch-request` 精确回退开关与等价性护栏 |

**规模数字一览**：

| 指标 | 原始旧版 | v4 |
|---|---|---|
| 内置 LLM/VLM provider | 13（云端 13 + 本地 5 共 18 个） | **45**（本地 5 / 国内官方 17 / 国内平台 9 / 海外官方 5 / 海外平台 9） |
| 前端 tab | 5 个 | **6 个**（新增「⚙️ LLM 配置」） |
| LLM 管理 API | 0 | **12 个** `/api/admin/llm/*` |
| 检索召回上限 | 5000（每通道 2000） | **10000**（每通道 10000），前端 21 档 |
| 验证脚本 | 少量冒烟 | **11 个**可重复验证脚本 + 2 个只读基准原型（`tools/verification/` 共 13 个），`pytest` 87 passed / 2 skipped（Windows 87 passed） |
| 巡检 | `sweep.bat` 有调用、无文档详解 | 8 步闭环详解 + **新增 `scripts/sweep.sh`（Linux）** |
| ONNX Runtime 后端 | 恒 CPU | **自动 GPU 优先 / CPU 兜底**（含真实 session 冒烟判定） |

---

## 1. 性能优化（本版投入最大的部分）

### 1.1 入库批量化：`ingest_batch()` 编排核心

原始旧版是**逐文件** `ingest()`：每张图读 4 次文件、每图取 1 次模型锁、每图 2 次 Lance 写 + 2 次 SQLite commit。
v4 在 `app/core/ingest.py` 新增 `ingest_batch` / `_ingest_chunk` / `_ingest_chunk_fast` /
`_partition_batches` / `_create_asset_from_blob` 等，**既有方法签名一字未改**：

```
① 内存准备（读一次 → 哈希/元数据/两种 JPEG 字节 → 批量推理，不写任何存储）
② 对 force/repair 资产：先算完再删旧行
③ 1 次 upsert_rows(media) + 1 次 upsert_rows(face)
④ 1 次 SQLite commit（assets / asset_tags / embedding_model_version）
⑤ 1 次 audit_many commit
⑥ 末尾 ensure_scalar_indexes + optimize（Q5 节流）
```

写入顺序与旧版单文件**同构**，因此 L2 崩溃安全（SQLite WAL + LanceDB 多版本 + 幂等标记）不变。

**端到端 stub 实测（3 张图、batch=2）**：[`PolySeek_本轮修复与优化实施报告.md`]

| 指标 | 逐文件 | 批量 | 降幅 |
|---|---|---|---|
| Lance `merge_insert`（media / face） | 3 / 3 | 2 / 2 | **-33%** |
| SQLite commit | 6 | 4 | **-33%** |
| 每张新图文件读次数 | 4 | 1 | **-75%** |
| 每个新视频全片解码次数 | 3 | 1（场景检测）+1（复用帧） | **-33%** |
| 模型锁获取 | 每图 1 次 | 每批 1 次 | 与 batch 成反比 |
| 一轮 `sweep` 的 optimize | 6 次 | 1~2 次 | **-67%~-83%** |

`batch=16`（v4 默认）时摊薄比例进一步扩大。另有前序单项基准：
**幂等快速路径 100.2ms → 2.97ms**、**视频顺序 grab 2.5×**、`ensure_tags` 批量化 **3.2×**（`audit_verify.py` 复测为标签 2.4×、顺序解码 3.0×、幂等快速路径等价）。

### 1.2 等价性护栏（性能不以正确性为代价）

| 护栏 | 说明 |
|---|---|
| `--batch 1` | 精确走旧版 `ingest()` 逐文件路径 |
| 首块 `1e-5` 校验 | `embeddings.embed_images_bytes` 对批量推理首块与单张结果比对，超阈值或异常自动降级逐样本（`--verify-epsilon` 可调，`--no-verify-batch` 可关） |
| 批内异常 | 任何非停机异常 → 整批回退逐文件 `ingest()` |
| 视频批固定为 1 | `MediaIngestor._partition_batches` 不混批，检查点落在单视频完成处 |
| `tags` 非空 | 用逐资产查询保证标签列表顺序，封死保序风险 |
| 保长返回 | `_ingest_chunk_fast` 严格按输入顺序返回，缺项补 `Outcome("error")`，杜绝 watcher `zip(paths, outs)` 错位 |
| AST 契约 | `verify_round.py` 对 `ingest.py` 18 个既有方法、`lancedb_client.py` 10 个既有函数的签名做逐字断言 |

### 1.3 大库与长链路优化

| 场景 | 旧版 | v4 |
|---|---|---|
| 召回 10000 时水合 `hydrate_hits` | 单次 `IN(ids)`，老版 SQLite 变量上限 999 直接 `OperationalError: too many SQL variables` | **500 个 id 分块查询**，结果按 `fused` 顺序构造、标签 `sorted()`，逐字段等价 |
| `annotate_vlm.py --apply` 去重 | 一次 `SELECT` 全表 `AnnotationSuggestion`（20 万图 ≈ 140 万行全载入内存） | **只按本次 plan 涉及的 asset_id 分块 200 查询**，语义严格等价；新增 `annotate_vlm:apply-dedup` 检查点 |
| `--apply` 校验 asset_id | — | `_valid_asset_ids` 500/批分块 IN，脏 asset_id 自动跳过并提示 |
| LanceDB `optimize()` | 一轮巡检 6 次 | Q5 = A+B：编排层去重 + 跨进程 1800s 时间窗（`maybe_optimize`，原子 `os.replace`、损坏/时钟回拨 fail-safe），一轮降到 1~2 次 |
| 投影同步 | 全列读 | `resync_projection.py` 按需列读 + 分块回写；`sync_projections` 对无漂移行跳过 |
| 人脸聚类回写 | 全表读 | `face_cluster.save_clusters` 只读必要列 + 按 `vector_id` 分块回写 |
| 管理端路径改写 | 全表 `select(Asset)` | S8：SQL 粗筛 + Python 精核 |
| 人脸批量 | 逐图推理 | `FaceEmbedder.detect_faces_many`：并行准备图像、锁内逐图推理，**不改推理数值 / bbox / 检测分，保序** |

### 1.4 新增性能参数速查（全部可选）

| 脚本 | 参数 | 默认 | 说明 |
|---|---|---|---|
| `ingest_all.py` | `--batch/-b` | **16** | 1 = 精确回退旧版 |
| | `--prefetch` | 0（自动） | 并行准备线程上限 |
| | `--no-verify-batch` / `--verify-epsilon` | 关 / `1e-5` | 首块等价校验与自动降级 |
| | `--no-optimize` / `--optimize-min-interval` | 关 / 0 | Q5-B 时间窗，巡检传 1800 |
| `run_watcher.py` | `--batch/-b` | 1 | 仅 rescan 补扫聚合；实时事件逐条 |
| `ingest_faces.py` | `--batch/-b` / `--prefetch` | 1 / 0 | 巡检传 16 |
| `cluster_faces.py` | `--batch` | 500 | person_id 分块回写 |
| `approve_all_ai.py` | `--batch` | 500 | 批量投影 |
| `annotate_vlm.py` | `--batch-size/-B` | **16** | 单次请求多图；`--no-batch-request` 关闭 |

---

## 2. 新功能

### 2.1 LLM / VLM 服务配置体系（最大功能增量）

原始旧版基本写死 Ollama。v4 形成完整的「配置页 + CLI + 环境变量 + 配置文件」四通道体系：

- **新增 `app/core/llm_manager.py`**：配置原子读写 / 脱敏（`***`）、自定义 provider 注册、本地服务探测（ollama / llama.cpp）、模型清单与拉取、自动/手动接管、服务启停、池热切换与按请求取池。
- **新增 `app/modules/admin/llm_router.py`**：12 个 `/api/admin/llm/*` 端点（providers / config / config/provider / detect / models / service/start / service/stop / service/autotakeover / pull / apply / test / status）。
- **新增 `static/llm-config.js` + 管理面板「⚙️ LLM 配置」tab**：选服务/模型、填 ollama.exe / llama-server.exe 路径、GGUF 与 mmproj、启动/停止/接管、拉取模型、脱敏显示、测试连通性。
- **CLI 通道**：`--providers`（逗号分隔多后端）、`--model provider=model`（可重复）、`--base-url`、`--api-key`、`--rpm`、`--provider-config <json>`、`--list-providers`、`--list-models`。
- **环境变量通道**：`VLM_PROVIDERS` / `VLM_MODELS` / `VLM_BASE_URLS` / `VLM_API_KEYS` / `VLM_PROVIDER_CONFIG`，与配置页共用 `MS_DATA_DIR/llm_config.json`，优先级合并。
- **内置 provider 从 13 家补到 40 家云端 + 5 个本地 = 45 个**，按 6 组 `<optgroup>` 展示；`ProviderSpec` 新增 `vision` / `category` 字段。
  - 新增国内官方：Z.ai 国际站、DeepSeek、MiniMax、讯飞星火、百川、360 智脑、小米 MiMo、腾讯 TokenHub；
  - 新增国内平台：魔搭、模力方舟、无问芯穹、派欧云、华为云 MaaS、天翼云息壤、优刻得、白山智算；
  - 新增海外官方：Anthropic Claude、xAI Grok、Mistral；
  - 新增海外平台：Groq、Together、Fireworks、DeepInfra、Novita、NVIDIA NIM、HuggingFace Router、Cerebras（OpenRouter 原有）。
  - `vision=False` 的 4 家纯文本 LLM 在下拉标 `· 纯文本`，误用于图片标注时快速失败并提示"请用于智能搜索/chat"；`chat()` 端口不受影响。
- **内置名保护**：`BUILTIN_PROVIDERS = frozenset(PROVIDERS)`，自定义规格不能覆盖 `ollama` 等内置服务；`/config/provider` 对内置名返回 400。
- **多后端池**：`HttpVlmBackend` / `VlmPool` 支持轮询 + 故障转移 + 冷却熔断、限流（rpm）、错误分类（鉴权/余额/模型不存在 → 本次运行禁用；内容安全 → 跳过资产；限流/超时 → 冷却切下一家）。

### 2.1b 代理与网络（海外云端 LLM 可达性，发版前补齐）

原始旧版没有任何代理入口，45 个 provider 里的海外官方 / 海外平台在国内网络下等同不可用。v4 新增完整的四通道代理体系：

- **新增 `app/core/proxy_support.py`**：归一化（裸地址补 `http://`）、凭据掩码、`NO_PROXY` 后缀/通配语义、loopback 判定、`resolve_proxy()` 优先级解析、`client_kwargs()` 统一产出 httpx 参数。优先级：provider 级显式代理 > 免代理(no_proxy/本地) > 全局配置 > 环境变量 > 无代理。
- **全程 `trust_env=False`**：代理决策由本模块完全接管，避免 httpx 在显式代理之外再读环境变量，杜绝「本地 ollama 被全局代理劫持」「配置页关掉代理仍被环境代理接管」。
- **配置三键**：`llm_config.json` 新增 `proxy` / `proxies` / `no_proxy`；`save_config` 支持脱敏串回传（`***` 表示保持原值），`sanitize_config` 掩码 `user:pass@`，`/status` 返回 `proxy_status()` 摘要。
- **Web 配置页**：新增「④ 代理与网络」卡片（全局代理、免代理主机），自定义服务注册表单新增「专属代理」，状态栏显示脱敏后的生效代理。
- **CLI / 环境变量**：`--proxy URL`（全局）与 `--proxy provider=URL`（单服务，可重复）、`--no-proxy`；`VLM_PROXY` / `VLM_PROXIES` / `VLM_NO_PROXY`，与配置文件共用优先级合并。
- **池级分组**：`build_pool` 先为每个 provider 解析代理串，相同串共享一个 `httpx.Client`（连接池复用），不同串各自建 client；`socks5://` 缺 `httpx[socks]` 时可读跳过，上层 `get_pool_for` / `test_chat` 已有异常兜底。
- **覆盖面**：`HttpVlmBackend`、`list_service_models`（含 llama.cpp `/props`）、`_service_up`（本地探测恒直连）、`pull_model` 流式拉取、`test_chat`、`build_configured_pool`、`get_pool_for`、`apply_to_app` 全部透传，不留「配置页设了、CLI 没设」的死角。

### 2.2 标注与断点续跑

- **断点缓存**：`status=ok` 跳过、`--cache-skip-status`、`--cache-stats`、坏行容错；缓存路径跟随 `settings.annot_dir`（`MS_DATA_DIR`），支持 legacy 只读回退。
- **批量推理**：`--batch-size/-B`（默认 16）+ `HttpVlmBackend.caption_batch` / `VlmPool.caption_batch`，单次请求多图、解析长度校验、失败自动降级逐张；`--no-batch-request` 一键回退。
- **视频标注**：`--media-type video --video-frames 1..8`，抽代表帧后可标注；**多帧时自动关闭 batch_request**，避免静默只标首帧。
- **异步 worker 化**：daemon 工作线程 + 有界任务队列 + 主线程单点写缓存 + 组边界检查点 + 收尾钩子，中断不再死等（见 3 节 P0-1）。
- **`annotate_vlm_ex.py`** 收敛为 35 行兼容薄壳，原参数透传给规范版，防御补丁统一。
- **`--probe` / `--force` / `--only-missing` / `--asset-id` / `--max-side` / `--jpeg-quality` / `--timeout` / `--max-retries` / `--fill-queries`** 等运维参数齐备。

### 2.3 智能搜索与前端

- **智能搜索可选 LLM**：`SmartSearchRequest` 新增 `llm_provider` / `llm_model` / `llm_base_url`，`cognitive_for()` 按请求选池。**显式选择某服务时严格只用该服务**，不会故障转移到默认池里的其它云端后端（避免费用/数据外发）。
- **召回上限 10000**：DSL `le=10000`、`top_k_per_channel=10000`，前端 21 档召回下拉。
- **键盘快捷键**：四分页页面统一 `PAGE_NAV`（`←/→/Home/End`、`P/N`、`PageUp/PageDown`），查看器/播放器打开时让位。
- **XSS 加固**：新增 `escHtml()`，18 处动态文本（文件名、AI 标签/描述、路径、错误信息）统一转义。
- **SSE 流式搜索** `/api/search/stream`、`/api/smart_search`、联邦融合与结果后处理链路保持兼容。

### 2.4 安全退出（L1）与崩溃安全（L2）

- **新增 `app/core/graceful_exit.py`**：`ShutdownRequested(BaseException)`（不被宽泛 `except Exception` 吞）、`install()`（POSIX SIGINT/TERM/HUP；Windows `SetConsoleCtrlHandler` 处理 CTRL_CLOSE/LOGOFF/SHUTDOWN）、`checkpoint()` / `script_guard()` / `register_cleanup()` / `finish()`，grace 4 秒、回调只 set 标志。
- 覆盖 14 个 CLI 脚本；完成当前原子单元（Lance 写 + SQLite commit + 审计）后打印 `[SHUTDOWN]` 断点，退出码 **130 / 143 / 145**；`sweep.bat` 对 ≥130 终止后续步骤并原样透传。
- L2 崩溃安全沿用 SQLite WAL + `synchronous=NORMAL` + `foreign_keys=ON`、LanceDB 多版本、`embedding_model_version` 幂等标记、`vector_id` 幂等键，以及 `cleanup_orphan_frames.py` / `resync_projection.py` / `reconcile.py` / `doctor.py` 对账自愈链路。

### 2.5 ONNX Runtime / InsightFace GPU 自动选择

- **新增 `app/core/ort_runtime.py`**：`resolve_providers()` 两层判据——`get_available_providers()` 检出 CUDA EP 后，再用内存中 85 字节最小 ONNX 模型真正创建一次 session 并核对 `get_providers()`（ORT 在 CUDA 初始化失败时**不抛异常、静默回退 CPU**，只看"没报错"会漏判）。
- GPU 分支给 `['CUDAExecutionProvider','CPUExecutionProvider']` + `provider_options=[{"device_id":"0"},{}]` + `ctx_id=0`（`ctx_id<0` 会被 InsightFace `set_providers(['CPU'])` 打回 CPU）；失败回退 CPU 并打印可读原因，**绝不中断 lifespan**。
- Windows 下用 `os.add_dll_directory` 按 `MS_ORT_DLL_DIRS` → `CUDA_PATH/bin` → `torch/lib` → `onnxruntime/capi` 注册，句柄常驻防 GC；非 Windows no-op。
- `MS_FACE_CTX_ID`（`auto` / `-1` / `cpu` / 指定 GPU id）与 `MS_ORT_DLL_DIRS` 两个新变量。
- `FaceEmbedder.execution_info()` 回执**实际生效**的 EP；`app/main.py` 预热后打印「实际 EP」并在"计划 GPU 却落到 CPU"时告警；`scripts/doctor.py` 新增「ONNX Runtime / 人脸后端」诊断段。

### 2.6 巡检、桌面壳与运维

- **`scripts/sweep.bat` 8 步闭环**（v4 完整文档化）：0 隔离验证 → 1 建表 → 2 投影对齐 → 3 补扫入库（`--batch 16`）→ 4 人脸增量+聚类 → 5 VLM 标注（Ollama 未就绪自动跳过，`--batch-size 1` 保持逐张语义）→ 6 批准 → 7 投影/索引/对账 → 8 体检（`doctor.py` + `diagnose_coverage.py`）。日志落 `MS_DATA_DIR/logs/sweep_*.log`。
- **新增 `scripts/sweep.sh`**：与 bat 8 步逐节对应的 bash 版（含 conda 激活、`PYTHONUTF8=1`、中断码透传、日志与关键指标），消除 v3 Linux 手册里"若仓库无 `.sh` 版本请改用等价调用"的悬空引用。
- **新增 `desktop_shell.py`**：uvicorn 子进程 + pywebview 桌面窗口，`--no-server` / `--server-python` / `--port` 等参数，含控制台关闭回调。
- `show_settings.py` 变量自检、`doctor.py` 全链路体检（依赖 / 配置 / 样本 / 元数据库 / 向量库 / ORT 后端）、`reconcile.py` 对账、`diagnose_coverage.py` 覆盖诊断。
- 三平台定时任务：CMD `schtasks`、PowerShell `Register-ScheduledTask`、Linux `cron`（或 systemd timer），任务名统一 `MediaSearch-Sweep*`，动作内先 `cd` 到项目根。

---

## 3. Bug 修复清单

### 3.1 源码级逻辑 Bug（早期轮次）

| Bug | 现象 | 修复 |
|---|---|---|
| `soft` 删除不隐藏资产 | SQLite 与 LanceDB 投影脱节 | `app/modules/admin/service.py` 对齐删除语义 |
| 浏览模式（`browse`）排序被 Broker 覆盖 | 联邦下按时间浏览失效 | `app/modules/search/broker.py` |
| 联邦吞掉 `invalid_image` / `channel_not_ready` | 客户端错误被当 500 | broker 的 `client_error` 链路 |
| 人脸重入库残留"幽灵人脸"向量 | 检索出现不存在的人脸 | `app/core/ingest.py` + `scripts/ingest_faces.py` 精确清理 |

### 3.2 深度勘察 P0 / P1 / P2（13 项）

- **P0-1 标注脚本中断死等**：停机时"已投递未处理"的组没有 `done_q` 回执，`inflight` 永不归零，主循环无限轮询，Windows 4 秒宽限被强杀。→ worker `while True` + 停机补空回执（回执守恒）、主循环 `idx=len(groups)` 停止投放、3 秒收敛上限；验证场景 0.4s 收敛、退出码 145、缓存行完整。
- **P0-2 万级召回撞 SQLite 变量上限**：水合层单次 `IN(ids)`；→ 500 分块。
- **P0-3 批量推理 + 多帧视频静默只标首帧**：`use_batch_request` 增加 `video_frames <= 1` 条件并在启动日志打印 `video_frames=N` / `batch_request=off`。
- **P1-4 异步 VLM Worker 链路不一致**：`source` 从 `ai_auto` 统一为 `ai`（否则永不被批准）、视频显式跳过、`enqueue_vlm_task` 跨线程改 `loop.call_soon_threadsafe`。
- **P1-5 `smart_search` top_k 无边界**：`Field(20, ge=1, le=10000)`，超界由 500 变 4xx。
- **P1-6 LanceDB filter 裸拼接**：新增统一 `sql_lit(v)`，14 处改为转义调用（正常 id 生成 SQL 逐字相同）。
- **P1-7 自定义服务可覆盖内置 provider**：`BUILTIN_PROVIDERS` 冻结 + 端点 400。
- **P1-8 Windows 附加启动参数残留成对引号**：`_split_args()` 按平台选 posix 模式后剥首尾成对引号。
- **P1-9 批量入库结果少于输入**：严格保长返回，补 `Outcome("error")`。
- **P1-10 前端动态文本未转义**：`escHtml()` 覆盖 18 处。
- **P2-11 配置热切换 httpx 连接泄漏**、`P2-12` 10 个文件未使用导入清理。

### 3.3 续轮自查 5 项

| # | 缺陷 | 修复 |
|---|---|---|
| A | 删除自定义 LLM 服务实际无效（DELETE 返回 200 但规格仍在，第二次 DELETE 仍 200） | `save_config(..., replace_provider_specs=True)`：同步 `PROVIDERS.pop`、清 `default_provider`、清映射、关缓存池连接 |
| B | 智能搜索显式选了服务却仍走多后端默认池（可能故障转移到云端，产生费用/数据外发） | 只有**完全不指定** `llm_provider` 才用默认池；显式传 provider 一律单服务池 |
| C | `pull_model` 失败信息不可读（`ResponseNotRead` 掩盖 HTTP 404） | 在 `httpx.stream` 上下文内 `iter_bytes()` 后判状态码，返回 `HTTP 404: {...}` |
| D | `--apply` 全表载入 140 万行建议 | 按 plan 的 asset_id 分块 200 查询 |
| E | 配置页「保存并应用」把多后端覆盖成单个 | `[p] + 原有其它 provider`，提示显示后端数量 |

### 3.4 本轮（发版前）修复：4 + 1 个回归脚本失败

用户首轮全量回归报告 `通过 35 / 失败 4`，4 个失败全部定位并修复，属两类根因；用户复测又发现 1 个同源的 GBK **解码**失败（第 5 个），一并修掉：

| 失败脚本 | 根因 | 修复 |
|---|---|---|
| `verify_llm_frontend.py`、`verify_audit_round.py` | Windows CMD 默认 cp936/GBK，`annotate_vlm.py` 打印 `✓ 缓存 → ...` 触发 `UnicodeEncodeError: 'gbk' codec can't encode character '\u2713'`，业务其实跑完却退出非 0 | `app/core/graceful_exit.py` 新增自包含 `configure_console()`：仅当当前 stdout/stderr 编码确实无法编码 `✓→⚠` 时，把 errors 改为 `backslashreplace`（不改 encoding / 换行 / 缓冲，UTF-8 逐字不变）。所有 CLI 都 import 该模块，一处兜底全覆盖；`verify_continue.py` 另给子进程显式 `PYTHONIOENCODING=utf-8` 并按 UTF-8 解码，双保险 |
| `verify_round.py`、`verify_e2e.py` | 硬编码 `ROOT = Path("/data/workspace/PolySeek")`，Windows 上被解析成 `H:\data\workspace\PolySeek` → `FileNotFoundError: app\core\graceful_exit.py` | 4 个脚本（`verify_round` / `verify_e2e` / `audit_verify` / `audit_repro`）的 ROOT 改为 `Path(__file__).resolve().parents[2]`；`tempfile.mkdtemp(dir="/data/workspace")` 去掉 dir，交系统 tempfile 分配 |
| `verify_audit_round.py`（复测第 5 个） | `os.popen(f"node {js}").read()` 按 locale(GBK) 解码 node 的 UTF-8 输出，中文里的 `0xad` 触发 `UnicodeDecodeError: 'gbk' codec can't decode byte` | 改用 `subprocess.run(["node", str(js)], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60)`，与 `verify_continue.py` 的子进程策略一致；断言加 `bool(res)` 防空输出 |

附带修复：`scripts/doctor.py` 曾把 16 个依赖名的循环写成 16 行重复的 numpy 检查（现已逐个 `importlib.import_module` 并报版本），并新增 ORT/GPU 诊断段。

---

## 4. 跨平台与工程化

| 项 | 旧版 | v4 |
|---|---|---|
| WSL/Linux `pytest` | 两个 Windows DLL 诊断脚本在收集阶段抛 `AttributeError: module 'os' has no attribute 'add_dll_directory'`，`Interrupted: 2 errors during collection` | `pytest.skip(..., allow_module_level=True)` 守卫 + `getattr` 双保险；**87 passed, 2 skipped** |
| 第三方弃用警告 | warnings summary 里 `opentelemetry._logs` 弃用提示 | `pyproject.toml` 的 `filterwarnings` 用**正则**精准忽略这一条（`-W` 是字面量、不够精确），不掩盖项目自身警告 |
| Windows 控制台编码 | 打印 ✓/→ 直接崩 | `configure_console()` 兜底 + `sweep.bat` / `sweep.sh` 显式 `PYTHONUTF8=1`、`PYTHONIOENCODING=utf-8`、`chcp 65001` |
| 验证脚本可移植性 | 4 个脚本硬编码沙盒绝对路径 | 全部按 `__file__` 推导项目根，临时目录用系统 `tempfile` |
| 子进程回归 | `text=True` 按 locale 解码 | `encoding="utf-8", errors="replace"` + 子进程 UTF-8 环境 |
| 临时 ONNX 文件 | `test_ort_cuda.py` 在项目根写 `ort_cuda_test.onnx` | 改用 `tempfile.TemporaryDirectory()`，退出即清理 |
| 三平台手册 | v2/v3 分散 6 份、参数互相打架 | **3 份 v4 手册**（Linux / Windows CMD / Windows PowerShell），章节逐节对应、参数口径一致 |

---

## 5. 验证体系与发版门禁

### 5.1 可重复运行的验证脚本（13 个）

| 脚本 | 覆盖 | 结果 |
|---|---|---|
| `verify_continue.py` | 显式 LLM 选择语义、pull 错误可读、配置保留、真实 FastAPI 端点、真实 SQLite `do_apply` 大库分块去重、前端契约、串联 10 套回归 | **47 / 47**（真依赖路径） |
| `verify_llm_frontend.py` | 自定义 provider / 脱敏 / 批量推理解析与降级 / 配置原子写 / 本地探测 / 视频抽帧 / 中断退出码 / 前端契约 | **88 / 88** |
| `verify_audit_round.py` | 停机死等、多帧批量丢帧、大 IN 分块、SQL 转义、worker 一致性、线程安全入队、批量入库保长、前端转义 | **37 / 37** |
| `verify_round.py` | 停机语义、分区策略、epsilon 降级、人脸保序、Q5 时间窗/fail-safe、Q2 漂移跳过、AST 契约、4 处 Bug 修复 | **50 / 50** |
| `verify_e2e.py` | 真实 `ingest.py` 逐文件 vs `ingest_batch` 六类快照逐字段等价（4 场景） | **4 / 4 场景** |
| `verify_providers.py` | 45 个规格字段、41 家视觉后端端点/鉴权/图片编码、纯文本误用保护、`/models` 探测、前端分组 | **31 / 31** |
| `verify_ort_gpu.py` | GPU 真可用 / CPU 版 / 假可用静默回退 / 冒烟异常 / 显式 ctx_id / 无 onnx 包 / DLL 注册 / 真实 `_load()` 参数 | **38 / 38** |
| `verify_proxy.py` | 归一化/脱敏/NO_PROXY、优先级与环境变量、自定义规格专属代理、配置读写与掩码保持、build_pool 按代理分组、/models 透传、CLI/API/前端契约、存量行为等价 | **64 / 64** |
| `verify_similarity_stage0.py` | v4.1 阶段 0 交付物契约、现有检索路径未改动护栏、真实 Lance 基准 `--self-test` 全链路与正确性指标 | **84 / 84** |
| `verify_compact_plan.py` | 原地整理四步顺序、显式停写入、原子状态、checkpoint、能力回退、行数护栏、本地原文件保留声明 | **42 / 42** |
| `verify_data_safety.py` | 13 项数据操作修复的静态契约 + 真 SQLite/真 LanceDB 功能验证（原文件缺失默认保留、双表投影、删除事务顺序） | **97 / 97** |
| `audit_verify.py` | 入库性能等价性 + 前后基准（标签 2.4×、顺序解码 3.0×、幂等快速路径） | 3 项 True |
| `audit_repro.py` | 逻辑 bug 最小复现（内存 SQLite + 伪 LanceDB） | 只读复现通过 |

另有 **3 个只读基准 / 对比工具**（不产生"通过/失败"计数，不接生产检索）：

| 脚本 | 用途 |
|---|---|
| `bench_similarity.py` | 相似度「仅 CPU / 仅 GPU / 混合」三策略原型，含确定性归并、GPU 探测与回退、JSON 结果 |
| `stage0_lance_baseline.py` | v4.1 阶段 0：真实 Lance 原路径 Ground Truth vs CPU GEMM；`--self-test` / `--full` / `--out` |
| `compare_compact.py` | 原地整理前后 stage0 基准对比报告（碎片、端到端口径、正确性护栏、磁盘空间） |

### 5.2 门禁结果

```
pytest -q                          → 87 passed, 2 skipped (Linux/WSL)；Windows 87 passed
verify_continue.py                  → 47 / 47，10 套串联回归全 OK
全项目 176 个 .py 编译              → 0 失败
node --check（内联 JS + llm-config.js）→ 通过
bash -n scripts/sweep.sh           → 通过
```

> 本轮沙盒复现过用户报告的 GBK 场景：`PYTHONIOENCODING=gbk` 下 `verify_llm_frontend.py` 88/88、
> `verify_audit_round.py` 37/37、`verify_proxy.py` 64/64、`verify_similarity_stage0.py` 84/84；真依赖路径下 `verify_continue.py` 由"35 通过 / 4 失败"变为 **43 通过 / 0 失败**。

---

## 6. 命令与参数变化速查（升级时最需要看的）

| 场景 | 旧版写法 | v4 推荐写法 |
|---|---|---|
| 媒体入库 | `ingest_all.py <samples> --tags ...` | `... --tags ... --faces --faces-video`（默认 `--batch 16` 批量） |
| 与旧版逐字段对照 | 无 | 追加 `--batch 1` |
| 独立人脸脚本 | `ingest_faces.py <samples> --video` | 可加 `--batch 16`（默认 1，行为不变） |
| 人脸聚类 | `cluster_faces.py --eps ...` | 可加 `--batch 500`（默认值即 500） |
| VLM 标注 | 单张推理 | 默认 `--batch-size 16` 单次多图；`--no-batch-request --batch-size 1` 精确回退 |
| 看门狗人脸 | **v3 手册误写 `--faces --faces-video`（脚本无 `--faces`）** | `--faces-video`（默认已做图片人脸）；关闭用 `--no-faces` |
| 看门狗全自动闭环 | — | `--annotate --auto-approve --providers ollama` |
| 多后端 / 云端 | 仅 `VLM_PROVIDERS=ollama` | `--providers ark,dashscope --api-key ark=xxx --model ark=...` 或配置页 |
| 海外云端代理 | 不支持 | 配置页「④ 代理与网络」或 `--proxy http://...` / `--proxy provider=URL`；`VLM_PROXY*` 环境变量 |
| 列举模型 | — | `--list-models --providers <name>` / 配置页下拉 |
| 体检 | `doctor.py`（仅 5 段） | `doctor.py` 新增 ORT/GPU 诊断段且修好依赖检查 |
| 巡检（Linux） | 手册假设存在 `sweep.sh` | 仓库实际提供 `scripts/sweep.sh` |
| 计划任务名 | `PolySeek-Sweep*` | `MediaSearch-Sweep*` |
| GPU 后端 | 恒 CPU | 自动；`MS_FACE_CTX_ID` 可强制/指定，`MS_ORT_DLL_DIRS` 可指 cuDNN 目录 |
| Broker 超时 | 120 秒 | 建议 `MS_NODE_TIMEOUT=10`（默认仍 120，不改兼容） |

**不变的部分**：`MS_NODE_ID` / `MS_DATA_DIR` / `MS_EMBED_DEVICE` / `VLM_PROVIDERS` / `MS_REMOTE_NODES` 语义与端口规划；
`init_db.py` / `resync_projection.py --apply` / `rebuild_indexes.py` / `approve_all_ai.py` / `annotate_vlm.py --apply` 的调用方式；
数据库、向量表、触发器、既有 REST API 与前端 5 个原有 tab。

---

## 7. 升级指引

1. **覆盖代码**：解压新版到项目根，保留原有 `MS_DATA_DIR` 各目录（数据库、LanceDB、缓存、日志、配置）。
2. **无需数据迁移**：schema / 触发器 / 向量表 / 索引均不变；`llm_config.json` 若不存在会走环境变量与内置默认值。
3. **环境变量（可选新增）**：`MS_FACE_CTX_ID`、`MS_ORT_DLL_DIRS`；建议 `PYTHONUTF8=1` + `PYTHONIOENCODING=utf-8`（Windows 另 `chcp 65001`）。
4. **Windows GPU 用户**：确认装的是 `onnxruntime-gpu` 且与 CUDA/cuDNN 版本匹配；启动看 `[face] ...` 与「实际 EP」，或跑 `python scripts/doctor.py` 看诊断段。
5. **定时任务**：把旧 `PolySeek-Sweep*` 任务删掉，按 v4 手册重建 `MediaSearch-Sweep*`；Linux 从"等价调用"改为直接 `bash scripts/sweep.sh ...`。
6. **回归自检**：按 5.2 门禁跑一遍；如需性能对照，先 `--batch 1` 再 `--batch 16` 比对快照。
7. **若发现批量推理结果不符预期**：`--no-batch-request --batch-size 1` 回到逐张语义；入库同理 `--batch 1`。

---

## 8. 已知取舍与边界（发版须知）

- 批量推理（单次多图请求）输出与逐张不严格等价，提供一键回退；巡检链路显式保持逐张。
- 视频按 1~8 张代表帧标注，不是逐帧标注；`--video-frames > 1` 自动关闭 batch_request。
- API Key 明文存 `MS_DATA_DIR/llm_config.json`（页面 `***` 脱敏），可用环境变量替代。
- 缓存键仍为 `asset_id`（不含模型/后端）：换模型重算需 `--force`。
- `pick_assets` 启动时仍对每个文件做一次 `is_file()` stat（20 万资产约 20 万次），只影响启动耗时，不影响正确性。
- 聚合平台 `default_model` 只是开箱建议值，模型上下架会变，实跑前用 `--list-models --providers <name>` 或配置页下拉确认。
- `vision=False` 的 4 家纯文本 LLM 不能用于图片标注，但可用于智能搜索的语义改写、意图识别与 RAG 总结。
- 暂缓项（刻意未改）：S3 `/api/preview` 白名单、S4 精确清理残留帧向量、S7 去掉 sweep 步骤 4 的 `ingest_faces.py --video`、S11 稳定 person_id / 增量聚类——均会改变既有 API 行为或既有数据。
- 硬杀（`taskkill /F`、`kill -9`、断电）无法被 L1 捕获，由 L2 崩溃安全链路兜底。
- `8000` 端口由单机节点与 Broker 共用，二者互斥；`MS_NODE_TIMEOUT` 默认 120 秒，在线搜索建议下调至 10 秒。
- **检索相似度的 CPU/GPU/混合加速不在 v4 范围**：当前 `LanceVectorIndex.search` 走 LanceDB 暴力 cosine + prefilter，24 万×768 单通道仅 0.369 GFLOP，瓶颈是内核形状与结果物化而非算术量。已交付《PolySeek_检索相似度CPU-GPU混合加速方案调研.md》与只读基准原型 `tools/verification/bench_similarity.py`，建议在 v4.1 按「CPU 批量 GEMM → 可选 Torch GPU → 混合」分期推进；发版不动核心检索路径。

---

## 9. 交付物清单

| 交付物 | 说明 |
|---|---|
| `PolySeek完整项目.zip` | 完整项目（代码 / 文档 / 验证脚本 / 桌面壳 / `sweep.bat` & `sweep.sh`），排除 `.git` / `__pycache__` / `.pytest_cache` |
| `media-search 操作手册_v4_cmd.md` | Windows CMD 发版操作手册 |
| `media-search 操作手册_v4_powershell.md` | Windows PowerShell 发版操作手册 |
| `media-search 操作手册_v4_linux.md` | Linux bash / WSL 发版操作手册 |
| `PolySeek_v4_发版Feature说明.md` | 本文 |
| `docs/实施与审核/*.md` | 20 份历轮审核 / 方案 / 性能 / 修复报告（含本轮《全项目数据操作审查与修复报告》），可追溯每项改动的决策与验证 |
| `PolySeek_v4.1_阶段0源码核对与逐文件改造清单.md` | v4.1 阶段 0 源码核对结论、9 处修正、四阶段逐文件改造清单 |
| `PolySeek_v4.1_原地整理路线B_操作流程与性能评估.md` | 原地整理四步流程、安全原理、异常恢复、性能评估与防再碎片化建议 |
| `scripts/compact_lancedb.py` / `tools/verification/compare_compact.py` / `verify_compact_plan.py` | 原地整理脚本、前后性能对比、42 项安全护栏契约验证 |
| `PolySeek_v4.1_阶段0_外置盘碎片环境归因与最优决策.md` | 64637 fragment 环境归因、compaction/换盘操作顺序、根因治理建议与阶段 1 重评门禁 |
| `PolySeek_v4.1_阶段0_15万级实测分析与开发决策.md` | 149176 行真机实测归因、端到端重算、阶段 1 捆绑交付与阶段 2 推迟决策 |
| `PolySeek_v4.1_阶段0目标机结果诊断与脚本修正.md` | 目标机首轮实测归因、3 处基准口径修正、端到端加速比重算、阶段 1 候选缓存设计修订与门禁 |
| `PolySeek_检索相似度CPU-GPU混合加速方案调研.md` + `PolySeek_相似度加速调研附件/` | 检索相似度 CPU/GPU/混合三策略调研、配置与界面设计、基准实测（含 3 张图与预算表） |
| `tools/verification/*.py` | 11 个可重复运行的验证脚本 + 2 个只读基准原型 |

---

**结论**：v4 在不改动数据库结构、既有 API 与 CLI 默认行为的前提下，把入库与标注链路从"逐条同步"升级为"带等价性护栏的批量流水线"，把 LLM 从单一 Ollama 升级为 45 服务的可配置体系，补齐了安全退出、GPU 自动选择、代理与网络、跨平台与全量验证能力；发版前最后一轮修复的 4 个回归失败（GBK 编码 + 硬编码沙盒路径）与续测发现的 1 个 GBK 解码失败已全部转绿，`verify_continue.py` 47/47、`pytest` 87+2。

> **v4.1 相似度引擎（不在本次发版范围）**：阶段 0 已交付 `tools/verification/stage0_lance_baseline.py`（真实 Lance Ground Truth vs CPU GEMM 基准，支持 `--self-test` / `--full` / `--out`）、`tools/verification/verify_similarity_stage0.py`（84 项契约与回归护栏）及《PolySeek_v4.1_阶段0源码核对与逐文件改造清单.md》（源码核对结论、9 处修正、逐文件改造清单）。首轮目标机实测发现所测库仅 459 行（非 24 万级正式库），并暴露 3 处基准口径问题，已修正；15 万级真机实测已通过全部正确性门禁，但库在外置盘且存在 **64637 个 fragment**，当前瓶颈为小文件元数据 IO、端到端收益仅 1.05~1.25×；**须先 compaction + 旧版本清理（建议移库到内置盘/剩余空间充足盘）并重跑 `--full --repeat 2` 重评**，方可进入阶段 1。详见《PolySeek_v4.1_阶段0_15万级实测分析与开发决策.md》与《PolySeek_v4.1_阶段0_外置盘碎片环境归因与最优决策.md》（阶段 2 GPU 已推迟）。v4 核心检索路径逐字未动。
