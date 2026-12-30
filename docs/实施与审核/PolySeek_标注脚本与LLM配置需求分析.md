# 标注脚本 / LLM 灵活配置 / 前端快捷键：需求分析与实施说明

> 基于最新 `PolySeek完整项目` 逐文件核对后的结论；本轮已按结论完成编码。

---

## 1. `annotate_vlm.py` 与 `annotate_vlm_ex.py` 的作用与区别

### 1.1 二者各自的作用

**两者本质是同一份脚本**：多后端 VLM **批量标注**工具，职责链路为

```
SQLite assets → 挑选待标注资产 → 图片字节 → VLM 后端池（故障转移/限流/重试）
 → 解析 JSON 得到 description / tags / has_mosaic
 → JSONL 缓存 vlm_cache.jsonl → --apply 写入 AnnotationSuggestion(proposed)
 → 管理面板/approve_all_ai.py 批准 → 标签/描述落库 → 投影同步到 LanceDB
```

公共能力（改造前就有）：
- `--providers` 指定后端（来自 `app/core/vlm_backends.py::PROVIDERS`），`--model` / `--base-url` / `--rpm` 按 provider 覆盖；
- `VlmPool` 轮询 + 故障转移 + 冷却熔断；`ContentBlocked` / `BackendFatal` / 限流重试分类；
- `--probe`（探针）、`--import-only`/`--apply`（预览-应用两段式）、`--fill-queries`（填 P1 评测查询文本）、`--list-providers`；
- `--media-type image|video|all`、`--only-missing`、`--force`、`--limit`、`--asset-id`、`--max-tags`；
- `ThreadPoolExecutor(concurrency)` 并发，每条结果即时写 JSONL 缓存，末尾产出 `vlm_report.json`。

### 1.2 改造前的实质差异（忽略 CRLF/LF 换行差异后仅 3 处）

| 差异点 | `annotate_vlm.py`（规范版） | `annotate_vlm_ex.py`（历史 "ex" 版） |
|---|---|---|
| 文件头注释 | 无「容错能力」说明 | 注明「自动跳过缓存中无效的 asset_id，而不是直接崩溃」 |
| `do_apply` 防御 | 上一轮 S2 改成 `SELECT Asset.asset_id WHERE IN(...)` 一次批量校验 | 在 `with SessionLocal()` 里 `SELECT Asset.asset_id` 全量取集合后过滤，打印「⚠️[防御] 自动跳过 N 条无效建议」；`plan` 为空时提前 return |
| 缓存目录 / 安全退出 | S2：`settings.annot_dir`（跟随 `MS_DATA_DIR`）、legacy 只读回退；`graceful.script_guard()` + 检查点 | `Path("data/annot")` 硬编码；**无任何信号处理/收尾钩子** |
| 行尾 | LF | CRLF（所以整文件 `diff` 看起来全是差异，实际语义差异只有上面几处） |

**结论**：`_ex` 不是另一个功能的脚本，只是历史上一次「缓存串台脏数据」事故后复制出去的**加固分叉**；两者 99% 代码逐字相同。上一轮 S2 已把防御合并进规范版，导致 `_ex` 反而落后（缺缓存隔离、缺安全退出、缺断点增强）。

**本轮处置**：把 `annotate_vlm_ex.py` 改为 35 行**兼容薄壳**，原样透传所有 CLI 参数给规范版 `main()`；所有新能力只实现一次。历史 `ex` 的防御语义（无效 asset_id 过滤 + 空 plan 提前返回）在规范版 `do_apply` 中保留，并顺手修掉一个大库隐患：`IN` 查询改为 **500 个一批**，否则 20 万资产一次 `IN` 会触发 SQLite「too many SQL variables」。

---

## 2. 逐条回答你的 4 个质疑（改造前状态 → 本轮处置）

### 2.1 「能跳过已处理的图片/视频、支持断点续处理吗？」

**改造前：图片能，视频事实上不能。**

- 已有机制：`do_annotate` 从 JSONL 缓存读 `{asset_id: 最新记录}`，`todo = [a for a in assets if --force or 缓存无该 id or status != "ok"]`。所以 `status=ok` 的图片会跳过；`failed/blocked/parse_failed` 每次会重试（这通常是想要的）。`--only-missing` 再按 `AnnotationSuggestion.source="ai"` 二次过滤。每条结果 `json.dumps + flush()` 落盘，崩溃后不丢已推理成果。
- **但存在 4 个真实问题**：
  1. **视频根本标注不了**：`work()` 把 `Path(file_path).read_bytes()` 直接喂给 `HttpVlmBackend._encode()`，里面是 `PIL.Image.open(...)` —— 对 `.mp4/.mkv` 必然抛 `UnidentifiedImageError`，800 多个视频会全部记为 `failed` 并每轮重试，白烧资源。
  2. **20 万张图一次性提交 20 万个 future**：`futs = {ex.submit(work, a): a for a in todo}` 会把 20 万个 `Future` 全塞进内存队列；`ThreadPoolExecutor` 只跑 `concurrency` 个，但队列本身已是隐患。
  3. **缓存容错差**：`load_cache` 单行坏 JSON 直接 `json.loads` 抛异常 → 整轮启动失败；没有按状态统计/查看断点的入口。
  4. **缓存目录硬编码分歧**（`_ex` 用 `data/annot`，规范版用 `MS_DATA_DIR/annot`），多节点/多数据集时容易读错缓存，看上去像「没跳过」。

**本轮处置**：
- 新增 `media_bytes()`：图片直读原字节（语义不变）；**视频用 OpenCV 顺序解码 N 个均匀分布的代表帧**（`--video-frames 1..8`，默认 1）并 `imencode` 成 q90 JPEG，再走与图片完全相同的推理/缓存/批准链路；多帧结果按「首个非空描述 + 标签保序去重（≤12） + has_mosaic 取或」合并为一条缓存记录（`vector_id`/缓存键不变）。
- 断点缓存强化：`load_cache` 跳过坏行/缺 `asset_id` 行并打印计数；同 `asset_id` 取最新；**按「组」一次写入 + 一次 flush**；新增 `--cache-skip-status`（如 `blocked,parse_failed` 永久跳过）、`--cache-stats`（只看缓存分布不推理）、`--list-models`。
- `do_apply` 分块 IN 校验；`--only-missing` 与 `--force` 语义原样保留。
- 验证：6 个资产跑完后再跑 → `n_caption=0, n_batch=0`、缓存行数不变；`--force` 才重算；坏行缓存容错；视频 3 帧抽出且 PIL 可打开；`_valid_asset_ids(1201)` 恰好 3 次分块查询。

### 2.2 「具备安全退出功能吗？」

**改造前：规范版半成品，`_ex` 完全没有。**

| 场景 | 规范版（上轮后） | `_ex` |
|---|---|---|
| Ctrl+C | `graceful.script_guard()` 捕获 `KeyboardInterrupt`，但 `with ThreadPoolExecutor` 退出时 `shutdown(wait=True)` 会等待已提交任务，20 万队列下不能「及时」退出 | 无 |
| 终端「X」/关机注销 | 上轮新增的 `graceful_exit` 能捕获 Windows `CTRL_CLOSE/LOGOFF/SHUTDOWN`（回调只 set 标志、4 秒宽限），但脚本主循环只在 `as_completed` 里 `checkpoint()`，正在阻塞的 20 万 futures 仍会被 executor 等待 | 无 |
| 数据完整性 | 缓存逐条 flush 是安全的，但未完成的组没有收尾报告 | 无 |

**本轮处置（L1 协作式优雅退出 + L2 崩溃安全，与全项目方案一致）**：
- 去掉 `ThreadPoolExecutor`，改用 **daemon 工作线程 + 有界任务队列**：同时在途组数 ≤ `--concurrency`，绝不再一次创建 20 万 Future；
- **缓存只由主线程单点追加写**，每组一次 flush，停机检查点落在**组边界且写在落盘之后**：`收到停机 → 完成当前组 → 写缓存 → checkpoint 抛 ShutdownRequested → script_guard 收尾 → 退出码 130/143/145`；
- 收尾钩子：flush/close 句柄、写 `vlm_report.json`（带 `interrupted=true`）、清空在途；daemon 线程随进程退出，不等待长 HTTP 请求，保证 Windows CTRL_CLOSE 的 **4 秒宽限**内返回；
- `--apply` 在 `with SessionLocal()` 里检查点中断 → 事务回滚、不写半批建议，缓存仍在，下次可重放；
- 硬杀/断电/超时强杀由 L2 兜底：JSONL 每组 flush（无半行）、SQLite WAL + 事务原子性、幂等 `asset_id` 键，重跑自动续。
- 验证：模拟 `console:2` 中断 → 退出码 145、缓存全为完整 JSON 行、已推理成果落盘、报告 `interrupted=true`。

### 2.3 「能选别的 ollama / llama.cpp / 云端 LLM API 吗？」

**改造前：能选一部分，但不够灵活，也有坑。**

- 已有：`PROVIDERS` 内置 5 个本地（`ollama`、`ollama-native`、`llamacpp`、`lmstudio`、`vllm`）与 14 个云端（`openai`、`gemini`、`dashscope`、`zhipu`、`hunyuan`、`qianfan`、`baidu-legacy`、`ark`、`siliconflow`、`openrouter`、`moonshot`、`stepfun`、`yi`）；`--model provider=model`、`--base-url provider=URL`、`VLM_MODELS`/`VLM_BASE_URLS`/`VLM_RPM` 环境变量；`ollama-native` 走原生 `/api/chat` + `images:[b64]`，其余走 OpenAI 兼容 `/chat/completions`。**换不同 ollama 模型/端口本来就可以**：`--model ollama=llava:13b --base-url ollama=http://127.0.0.1:11435/v1`。
- **缺口**：① API Key 只能靠固定环境变量，不能按 provider 显式传；② 内置表之外的自建网关/新云厂商无法注册；③ 没有「列出服务上实际有哪些模型」的能力，模型名靠手猜；④ CLI 与 Web 智能搜索各配一套，互不共享；⑤ 检测不到本地安装的 ollama / llama.cpp 时无路径配置入口。

**本轮处置（CLI + Web 共用一套配置）**：
- `app/core/vlm_backends.py` 新增 `register_provider_specs()`（注册任意 OpenAI 兼容 / Ollama 原生自定义服务）、`list_provider_specs()`（脱敏）、`list_service_models()`（Ollama `/api/tags`、OpenAI 兼容 `/models`、llama.cpp `/props`）；`build_pool()` 新增可选 `api_keys` / `provider_specs`（不传时逐字等价于旧行为）。
- 新模块 `app/core/llm_manager.py`：配置持久化到 `MS_DATA_DIR/llm_config.json`（原子写、损坏回退、脱敏视图），本地安装探测（PATH + Windows 常见安装路径 + **用户手动配置路径**）、服务状态、模型清单、模型拉取（ollama `/api/pull`）、**自动接管（auto_takeover）与手动启动/停止（固定参数模板、无 shell、exe 路径校验、只回收本程序启动的进程）**、LLM 池热切换与按请求选择缓存。
- 新端点 `/api/admin/llm/*`（12 个）：providers / config / config/provider / detect / models / service/start / service/stop / service/autotakeover / pull / apply / test / status。
- CLI 新增：`--api-key provider=KEY`、`--provider-config <json>`、`--list-models`、环境变量 `VLM_API_KEYS` / `VLM_PROVIDER_CONFIG`；**自动读取 Web 配置页保存的同一份 `llm_config.json`**（含自定义 provider、模型、地址、Key），优先级 `CLI > 环境变量 > 配置文件 > 内置默认`。
- Web「⚙️ LLM 配置」页：默认服务/模型/Base URL/API Key、自动接管开关、本地探测卡片（可填 `ollama.exe` / `llama-server.exe` 路径、GGUF 模型与 mmproj 路径、端口、附加参数，一键启动/停止）、模型清单与拉取、自定义云端服务注册/删除、保存并应用（热切换）、连通性测试。
- 智能搜索页新增「LLM 服务 / 模型」下拉（默认项 = 配置页默认池），`SmartSearchRequest` 新增 `llm_provider`/`llm_model`/`llm_base_url`（不传时逐字等价旧行为），后端 `cognitive_for()` 按选择取池（按三元组缓存，失败回退默认池）。

### 2.4 「one-by-one 推理性能低，应支持 batch 与 batchsize」

**改造前**：`work(a)` 每次只调 `pool.caption(单图)`；`--concurrency` 只是**并发多个单图请求**，并非批量推理。本地 Ollama 同一时刻通常只跑一个模型实例，多并发常变成排队 + 反复加载图像 token，收益有限。

**本轮处置（两层批量，默认开启且可回退）**：
1. **编排层分组**：`--batch-size N`（默认 16，别名 `-B`）。资产切成 N 个一组；有界队列 + daemon 线程，每组一次磁盘准备、一次缓存 flush、一个检查点；组数上限 = `--concurrency`。`--batch-size 1` 精确回到逐张语义。
2. **真·批量推理**：`HttpVlmBackend.caption_batch()` / `VlmPool.caption_batch()` —— 把 N 张图放进**一次 HTTP 请求**（OpenAI 兼容 `messages.content` 多 `image_url`；Ollama 原生 `images:[b64,...]`），提示要求返回长度恰为 N 的 JSON 数组，逐元素复用既有 `parse_result` 消毒。`--batch-size>1` 时默认开启；**任何不支持、解析失败、长度不符、网络错误都整组自动降级逐张推理**，`--no-batch-request` 可强制关闭。
3. 与巡检链路隔离：`scripts/sweep.bat` 的标注步骤显式加 `--batch-size 1`，**巡检输出语义保持逐张不变**，避免你正在测试时巡检结果被静默改变；想让巡检也批量只需去掉该参数。

**验证**：`batch_size=4` 6 个资产 → 2 次批量请求、6 条带 `batch` 标记缓存；`--no-batch-request` → 6 次逐张、0 次批量；批量失败 → 自动降级逐张且不丢任务；`VlmPool.caption_batch` 故障转移到下一后端；非 JSON 数组 / 长度不符 → 抛错触发降级。

---

## 3. 前端召回挡位与键盘快捷键（需求 2/3）

| 需求 | 实施 |
|---|---|
| 召回上限 200/500/1000/1500/…/10000 | `search-topk` 选项扩为 21 档：`200, 500, 1000..10000(步长 500)`；同步把 `SearchRequest.top_k` 的 `le` 从 5000 放到 10000，`settings.top_k_per_channel` 从 2000 提到 10000（否则 4 通道最多约 8000 条唯一结果，10000 档形同虚设；该值是每通道 `limit` 上限，不是每次取满） |
| 搜索结果翻页快捷键 | 全局 `PAGE_NAV` 映射 `search/assets/suggestions/persons` 四个页面的 `go` 与 `total`；`← / PageUp / P` 上一页、`→ / PageDown / N` 下一页、`Home` 首页、`End` 尾页；查看器/片段播放器打开时让位给它们，`INPUT/TEXTAREA/SELECT/contenteditable` 聚焦或带 Ctrl/Alt/Meta 时不触发；`buildPager` 同时新增「首页/尾页」按钮与快捷键提示，原「上一页/下一页/跳转」不变 |
| 资产列表/标注审核/人脸页快捷键 | 同上映射，分别走 `assetsGo` / `suggestionsGo` / `personsGo`（服务端分页与客户端分页都统一走 `pageNav`，边界自动钳制到 `[1, totalPages]`） |

## 4. 智能搜索自由选择 LLM（需求 4）

见 §2.3、§2.4 的 Web 部分。要点：**独立配置页**（第 6 个 tab）、**自动 + 手动模型管理和服务管理**、**检测不到安装时可在界面填路径**，配置与 CLI 共用 `llm_config.json`，`apply` 热切换无需重启，服务进程由 lifespan 关闭时优雅回收。

---

## 5. 兼容性、边界与已知限制（请一并留意）

1. **既有数据/搜索结果不变**：未改任何表结构、列、默认值、向量数值、检索编排；新增的只是可选参数、可选端点、可选配置页与新增文件。唯一影响既有默认行为的两处是 `top_k` 上限与 `top_k_per_channel` 上限（**只放宽上限**，已有请求数值 ≤ 2000 时结果完全不变），以及 `sweep.bat` 标注步骤显式 `--batch-size 1`（等于改造前语义）。
2. **批量推理的输出可能与逐张不同**：多图单次请求让模型一次性输出 N 个 JSON，质量与逐张不完全等价；这是「提速 vs 语义严格一致」的固有取舍。因此提供 `--no-batch-request` / `--batch-size 1` 一键回到逐张，且巡检默认不用。**缓存记录会带 `batch:true` 标记**便于区分来源。
3. **视频标注是「代表帧」语义**：默认取中间 1 帧，最多 8 帧；不是对视频每一帧做标注（那属于 `ingest_faces.py --video` / 场景抽帧链路）。这样 800 多个视频只需 1~8 次推理/个，且缓存键仍是 `asset_id`，与既有批准链路完全兼容。
4. **API Key 存本机**：`llm_config.json` 放在 `MS_DATA_DIR` 内、页面回显一律 `***`；这是本地单机管理面板的既定安全模型。若需更强保护可改用环境变量 `VLM_API_KEYS` 或各 provider 的 `*_API_KEY`。
5. **服务启动安全**：仅用固定命令模板 + 参数列表（无 `shell=True`），exe / GGUF / mmproj 路径必须存在；已在运行的服务直接复用、不重复启动；「停止」只作用于本程序登记的 PID，不会误杀用户手动开的服务。
6. **沙盒验证范围**：本环境缺 `torch/transformers/lancedb/pyarrow/insightface/sqlalchemy/fastapi/pydantic-settings/watchdog/pytest`，因此无法跑真实模型推理、真实 FastAPI 与全量 pytest。已通过 `py_compile`（161 个 .py）、`node --check`（内联 JS + 新 JS）、`verify_llm_frontend.py`（88 项）、`verify_round.py`（50 项）、`verify_e2e.py`（4 场景）验证；请在你的 Conda 环境补跑 `pytest -q`、真实 `--list-models`、`--probe`、一次小规模 `--batch-size 4` 标注与页面点击回归。
7. **仍存在的大库注意点**：`do_apply` 会一次载入全部 `AnnotationSuggestion` 做去重（历史行为），百万级建议时内存偏高；`pick_assets` 一次 `SELECT Asset` 载入 20 万行（历史行为）。二者不影响正确性，如需可后续做游标/分块，本轮未动。
