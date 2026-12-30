# PolySeek 本轮「分析解答 + 小功能完善」实施报告

> 交付：完整项目压缩包 `PolySeek完整项目.zip`（含全部代码文件与文档）。
> 需求逐条分析详见 `PolySeek_标注脚本与LLM配置需求分析.md`，本文只列改动与验证。

## 1. 需求 → 落地对照

| # | 需求 | 落地 | 状态 |
|---|---|---|---|
| 1a | 讲清两个标注脚本作用与区别 | 分析文档 §1；`annotate_vlm_ex.py` 改为 35 行兼容薄壳（原参数透传），防御补丁已并入规范版 | ✅ |
| 1b | 跳过已处理图片/视频、断点续处理 | 缓存 `status=ok` 跳过 + `--cache-skip-status` + `--cache-stats`；坏行容错；**视频抽代表帧后可标注**；`do_apply` 分块 IN 校验（20 万资产不炸） | ✅ |
| 1c | 安全退出（Ctrl+C / 终端 X / 关机注销） | 规范版 + `_ex` 共用 `graceful_exit`；daemon 工作线程 + 有界队列 + 主线程单点写缓存 + 组边界检查点 + 收尾钩子 + 退出码；L2 崩溃安全 | ✅ |
| 1d | 灵活选择不同 ollama / llama.cpp / 云端 LLM API | `--model/--base-url/--api-key/--provider-config`、`VLM_API_KEYS`、`register_provider_specs`、`list_service_models`；Web 配置页与 CLI 共用 `llm_config.json` | ✅ |
| 1e | 批量推理、可设 batchsize | `--batch-size/-B`（默认 16）+ `caption_batch`/`VlmPool.caption_batch`（单请求多图、自动降级）；`--no-batch-request` 回退逐张；sweep 显式 `--batch-size 1` 保持巡检语义 | ✅ |
| 2 | 召回上限扩展到 10000；搜索结果翻页快捷键 | 21 档；DSL `le=10000`、每通道上限 10000；四页面统一 `PAGE_NAV` 快捷键 + 首页/尾页按钮 | ✅ |
| 3 | 资产/审核/人脸页翻页快捷键 | 同上映射（`assetsGo`/`suggestionsGo`/`personsGo`） | ✅ |
| 4 | 智能搜索可选模型 + 专门配置页 + 自动/手动接管 + 路径配置 | 新「⚙️ LLM 配置」tab、12 个 `/api/admin/llm/*` 端点、`app/core/llm_manager.py`、`static/llm-config.js`、智能搜索下拉 + `llm_provider/model/base_url` | ✅ |

## 2. 新增文件

| 文件 | 内容 |
|---|---|
| `app/core/llm_manager.py` | 配置原子读写/脱敏、自定义 provider 注册、本地服务探测、模型清单与拉取、自动/手动接管、服务启停、池热切换与按请求取池 |
| `app/modules/admin/llm_router.py` | 12 个 LLM 管理端点（新增前缀，不碰既有路由） |
| `static/llm-config.js` | LLM 配置页逻辑 + 智能搜索模型选择器 |
| `tools/verification/verify_llm_frontend.py` | 本轮 88 项综合验证 |
| `docs/实施与审核/PolySeek_标注脚本与LLM配置需求分析.md` | 需求逐条分析（含改造前现状、缺口、取舍、限制） |
| `docs/实施与审核/PolySeek_本轮标注脚本与前端完善实施报告.md` | 本文 |

## 3. 修改文件

| 文件 | 要点 |
|---|---|
| `scripts/annotate_vlm.py` | 重写标注主流程：视频代表帧、断点续跑增强、组级批量推理/自动降级、daemon 有界队列、安全退出收尾、配置合并（Web/CLI/env/文件）、`--list-models/--cache-stats` 等 |
| `scripts/annotate_vlm_ex.py` | 兼容薄壳（透传给规范版） |
| `app/core/vlm_backends.py` | `register_provider_specs` / `list_provider_specs` / `list_service_models`；`build_pool` 新增可选 `api_keys`/`provider_specs`；`HttpVlmBackend.caption_batch` + `VlmPool.caption_batch`（不改既有方法） |
| `app/main.py` | 挂载 `llm_admin_router`；lifespan 用配置化池 + 可选自动接管；关闭时回收托管服务 |
| `app/modules/search/router.py` | `SmartSearchRequest` 新增 3 个可选 LLM 字段；`cognitive_for()` 按请求选池；不传时行为不变 |
| `app/modules/search/dsl.py` | `top_k` 上限 5000 → 10000 |
| `app/core/config.py` | `top_k_per_channel` 2000 → 10000（上限，非每次取满） |
| `static/admin.html` | 新增 LLM 配置 tab/面板、召回 21 档、智能搜索 LLM 下拉、分页器首尾页按钮与提示、`PAGE_NAV` 快捷键、引入 `llm-config.js` |
| `scripts/sweep.bat` | 标注步骤显式 `--batch-size 1`（保持巡检逐张输出语义），其余 8 步与中断退出码透传不变 |

## 4. 新增 CLI / API 速查

```bash
# 断点续跑 / 批量推理（默认 batch-size 16，自动降级逐张）
python scripts/annotate_vlm.py --providers ollama --model ollama=qwen2.5vl:7b \
    --batch-size 16 --concurrency 4
python scripts/annotate_vlm.py --providers ollama --media-type video --video-frames 3
python scripts/annotate_vlm.py --list-models --providers ollama
python scripts/annotate_vlm.py --cache-stats
python scripts/annotate_vlm.py --no-batch-request --batch-size 1   # 精确回退逐张

# 任意服务：本地其它 ollama / llama.cpp / 云端 / 自建网关
python scripts/annotate_vlm.py --providers ollama --base-url ollama=http://127.0.0.1:11435/v1
python scripts/annotate_vlm.py --providers llamacpp --model llamacpp=local \
    --base-url llamacpp=http://127.0.0.1:8080/v1
python scripts/annotate_vlm.py --providers openai --api-key openai=sk-xxx --model openai=gpt-4o-mini
python scripts/annotate_vlm.py --providers my-llm --provider-config my_llm.json
# 环境变量：VLM_PROVIDERS / VLM_MODELS / VLM_BASE_URLS / VLM_API_KEYS / VLM_PROVIDER_CONFIG
```

Web：`⚙️ LLM 配置` tab → 选服务/模型 →（可选填 ollama.exe、llama-server.exe、GGUF、mmproj 路径）→ 启动/接管 → 保存并应用 → 智能搜索页下拉即可切换。

## 5. 验证结果

| 验证 | 结果 |
|---|---|
| 全项目 161 个 `.py` 编译 | 0 失败 |
| `node --check`（admin.html 3 段内联 JS + `llm-config.js`） | 通过 |
| `tools/verification/verify_llm_frontend.py` | **88 / 88 通过** |
| `tools/verification/verify_round.py`（上一轮回归） | 50 / 50 通过 |
| `tools/verification/verify_e2e.py`（上一轮端到端等价性） | 4 / 4 场景通过 |

覆盖：自定义 provider 注册/脱敏/密钥注入、`build_pool` 兼容、单次多图请求解析与两种失败降级、池级故障转移、配置原子写/`***` 保持/损坏回退/环境变量兼容、本地探测字段、命令模板与路径安全、缓存坏行容错、视频抽帧（真实 30 帧 AVI → 3 张 PIL 可打开 JPEG）、多帧合并、20 万级分块 IN、批量/逐张/降级/断点续跑/`--force` 六组端到端、模拟 `CTRL_CLOSE` 中断退出码与数据完整性、前端挡位/快捷键/端点/路由静态契约，以及上一轮全部回归。

**沙盒限制**：缺 `torch/transformers/lancedb/pyarrow/insightface/sqlalchemy/fastapi/pydantic-settings/watchdog/pytest`，无法跑真实模型推理、真实 FastAPI 与全量 pytest（`tools/verification/audit_verify.py` 因缺 sqlalchemy 亦未跑）。请在 Conda 环境补跑：

```
pytest -q
python scripts/annotate_vlm.py --list-models --providers ollama
python scripts/annotate_vlm.py --providers ollama --probe --limit 1
python scripts/annotate_vlm.py --providers ollama --batch-size 4 --limit 20
python scripts/annotate_vlm.py --apply && python scripts/approve_all_ai.py
scripts\sweep.bat data-a node-A
# 页面：6 个 tab、召回下拉、←/→/Home/End 翻页、LLM 配置页各按钮
```

## 6. 已知取舍（详见分析文档 §5）

- 批量推理输出与逐张不严格等价，提供一键回退；巡检链路显式保持逐张。
- 视频按 1~8 张代表帧标注，不是逐帧标注。
- API Key 明文存 `MS_DATA_DIR/llm_config.json`（页面脱敏），可用环境变量替代。
- 服务启停只用参数列表、校验路径、只回收本程序 PID；已在运行的服务直接复用。
- `do_apply` 全量载入建议做去重、`pick_assets` 全量载入资产（均为历史行为），不影响正确性，后续可再做分块。
