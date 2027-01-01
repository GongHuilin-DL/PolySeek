# media-search 操作手册 v4（Windows PowerShell · 发版版）

> 本版与 v3「PowerShell 命令校对修正版」逐节对应，针对**最新发版版本**重写：补齐本轮新增的性能参数、LLM 配置体系、ONNX Runtime GPU 自动选择、8 步闭环巡检、桌面壳与验证体系，并修正 v3 中「看门狗 `--faces` 参数」这一处实际会导致命令报错的笔误（详见文末修订说明 R1）。
>
> 统一路径变量：**`MS_DATA_DIR` 表示节点数据根目录**，所有脚本路径参数均从该变量派生，避免设置 `MS_DATA_DIR=data-a` 后仍硬编码 `data-a\samples` 造成的不一致。

---

## 0. 文档说明

### 0.1 适用范围

本文档覆盖：

- 单机单节点模式：初始化、媒体入库、人脸聚类、VLM 标注、审核、投影同步、索引重建、服务启动、看门狗、闭环巡检、桌面壳、定时巡检与体检。
- 多节点模式：单机模拟 Node A / Node B，独立数据库与独立数据目录。
- Broker 联邦网关：路由与融合远程节点结果。
- 联邦容灾降级测试。
- LLM / VLM 服务配置（45 个 provider）、ONNX Runtime 执行后端选择与全量验证。
- 当前已知问题与改进建议。

### 0.2 执行环境约定

- 操作系统：Windows 10/11；Shell：**Windows PowerShell 5.1 或 PowerShell 7**。
- Conda 环境：`animatediff`。首次使用需执行 `conda init powershell` 并**重开窗口**，否则 `conda activate` 报「conda 不是可识别的命令」。
- 项目根目录：`H:\project\media-search`。如实际路径不同，请替换。
- 所有命令默认在项目根目录执行。
- **PowerShell 环境变量是会话级的**，关闭窗口即失效，且**不跨窗口继承**。每个新窗口都要重新执行：

```powershell
conda activate animatediff
Set-Location -Path 'H:\project\media-search'
```

并重新设置该窗口所需的环境变量。

- 推荐把变量固化成脚本 `Set-NodeEnv.ps1`，用**点源**加载，避免逐条手敲导致各窗口不一致：

```powershell
# Set-NodeEnv.ps1
param(
    [string]$NodeId  = 'node-standalone',
    [string]$DataDir = 'data'
)
$env:MS_NODE_ID      = $NodeId
$env:MS_DATA_DIR     = $DataDir
$env:MS_EMBED_DEVICE = 'cpu'
$env:VLM_PROVIDERS   = 'ollama'
$env:PYTHONUTF8      = '1'
$env:PYTHONIOENCODING = 'utf-8'
```

加载示例：`. .\Set-NodeEnv.ps1 -NodeId node-standalone -DataDir data`

> **控制台编码（v4 新增）**：项目 CLI 会输出 `✓` / `→` / emoji 等符号。Windows 控制台默认代码页可能为 `936`(GBK)，若遇到
> `UnicodeEncodeError: 'gbk' codec can't encode character '\u2713'`，执行 `chcp 65001` 并设置
> `$env:PYTHONUTF8 = '1'`、`$env:PYTHONIOENCODING = 'utf-8'`。
> 最新版 `app/core/graceful_exit.py` 已内置 `configure_console()` 兜底：检测到当前 stdout/stderr 编码无法编码这些符号时，
> 自动把 errors 策略改为 `backslashreplace`（不可编码字符显示为 `\u2713`），**不改编码、不改退出码**，UTF-8 终端逐字不变。
> `scripts/sweep.bat` 已在开头统一设置 `chcp 65001` + 两个 Python 环境变量，无需额外处理。

### 0.3 路径变量约定

统一约定：

| 变量 | 含义 | 示例 |
|---|---|---|
| `MS_NODE_ID` | 节点标识 | `$env:MS_NODE_ID = 'node-A'` |
| `MS_DATA_DIR` | 节点数据根目录，包含数据库、`samples`、`annot` 等 | `$env:MS_DATA_DIR = 'data-a'` |
| `MS_EMBED_DEVICE` | 嵌入模型设备 | `$env:MS_EMBED_DEVICE = 'cpu'`（或 `cuda` / `auto`） |
| `MS_FACE_CTX_ID` | InsightFace 执行后端（v4 新增） | `auto`（GPU 优先）/ `-1` 或 `cpu`（强制 CPU）/ `0`、`1`（指定 GPU） |
| `MS_ORT_DLL_DIRS` | ONNX Runtime 附加 DLL 目录（v4 新增，`;` 分隔） | `C:\cudnn\bin;C:\cuda\bin` |
| `VLM_PROVIDERS` | VLM 提供方（逗号分隔，可多后端） | `$env:VLM_PROVIDERS = 'ollama'` |
| `VLM_PROXY` / `VLM_PROXIES` / `VLM_NO_PROXY` | 全局代理 / `provider=URL` 映射 / 免代理主机（v4 新增） | `$env:VLM_PROXY = 'http://127.0.0.1:7890'` |
| `MS_REMOTE_NODES` | Broker 连接的远程节点列表 | `http://127.0.0.1:8001,http://127.0.0.1:8002` |
| `MS_NODE_TIMEOUT` | Broker 远程节点超时时间，单位秒 | `10`（在线搜索建议值；默认 120，见 4 节） |

**重要约定：**

- `MS_DATA_DIR` 是节点数据根目录，不是 `samples` 目录。
- 媒体目录统一写为：`"$env:MS_DATA_DIR\samples"`（也可用 `Join-Path $env:MS_DATA_DIR 'samples'`）。
- VLM 缓存统一写为：`"$env:MS_DATA_DIR\annot\vlm_cache.jsonl"`。
- LLM 配置文件统一为：`"$env:MS_DATA_DIR\llm_config.json"`（配置页与 CLI 共用，页面对 API Key 显示 `***`）。
- **PowerShell 中不能用 `set "VAR=value"` 设环境变量**（`set` 是 `Set-Variable` 的别名，只作用于当前作用域，子进程 `python`/`uvicorn` 读不到），必须用 `$env:VAR = 'value'`。
- 不要在同一流程中混用 `$env:MS_DATA_DIR = 'data-a'` 和硬编码 `data-a\samples`。
- 所有 `MS_` 前缀变量由 `app/core/config.py` 统一读取（`.env` 也可配置），`VLM_*` 系列由 `annotate_vlm.py` 读取。

### 0.4 端口与目录规划

| 角色 | `MS_NODE_ID` | `MS_DATA_DIR` | 端口 | 说明 |
|---|---|---|---|---|
| 单机单节点 | `node-standalone` | `data` | `8000` | 默认单机模式 |
| Node A | `node-A` | `data-a` | `8001` | 联邦节点 A |
| Node B | `node-B` | `data-b` | `8002` | 联邦节点 B |
| Broker | `broker-gateway` | `data-broker` | `8000` | 联邦网关，不加载重型模型 |

> 端口互斥提示：`8000` 同时被「单机单节点」与「Broker」使用，两者**不可同时启动**，否则后启动者报 `address already in use`。若确需并存，请把其中之一改为空闲端口并同步修改 `MS_REMOTE_NODES` 与验收地址。可用 `Get-NetTCPConnection -LocalPort 8000` 检查占用（无输出即未占用）。

### 0.5 v4 新增能力速览

| 类别 | 内容 |
|---|---|
| 入库性能 | `ingest_all.py --batch/-b`（默认 16）、`--prefetch`、`--verify-epsilon`、`--optimize-min-interval`，幂等快速路径、`ingest_batch` 批量事务 |
| 标注能力 | `--batch-size/-B`（默认 16，单次多图请求）、`--no-batch-request`、`--only-missing`、`--cache-stats`、`--list-models`、`--list-providers`、`--media-type video --video-frames N` |
| LLM 配置 | 45 个 provider（6 分组）、Web「⚙️ LLM 配置」页、12 个 `/api/admin/llm/*` 端点、`--model/--base-url/--api-key/--rpm/--provider-config`、纯文本 LLM 标记 |
| GPU 后端 | `app/core/ort_runtime.py` 自动「GPU 优先 / CPU 兜底」，`doctor.py` 诊断段、启动日志打印「实际 EP」 |
| 安全退出 | `app/core/graceful_exit.py`（Ctrl+C / 终端 X / 关机）、退出码 130/143/145、L2 崩溃安全 |
| 代理与网络 | 全局 / provider 级 / 自定义服务专属代理（http/https/socks5），本地 loopback 恒直连，配置页与 CLI 共用，凭据脱敏 |
| 巡检 | `scripts/sweep.bat` 8 步闭环（v4 详解），`scripts/sweep.sh`（Linux 对应版） |
| 跨平台 | WSL/Linux 下两个 Windows DLL 诊断测试自动 `skip`；验证脚本不再硬编码沙盒绝对路径 |
| 桌面壳 | `desktop_shell.py`（uvicorn + pywebview） |
| 验证体系 | `pytest -q` 87 passed / 2 skipped；`tools/verification/` 16 个脚本，`verify_continue.py` 串联 10 套全量回归 |

---

## 1. 单机单节点模式

### 1.1 设置环境与初始化目录

```powershell
conda activate animatediff
Set-Location -Path 'H:\project\media-search'

$env:MS_NODE_ID       = 'node-standalone'
$env:MS_DATA_DIR      = 'data'
$env:MS_EMBED_DEVICE  = 'cpu'
$env:VLM_PROVIDERS    = 'ollama'
chcp 65001 | Out-Null
$env:PYTHONUTF8       = '1'
$env:PYTHONIOENCODING = 'utf-8'

New-Item -ItemType Directory -Force -Path "$env:MS_DATA_DIR\samples" | Out-Null
New-Item -ItemType Directory -Force -Path "$env:MS_DATA_DIR\annot"   | Out-Null

python scripts/show_settings.py
python scripts/doctor.py
```

验收：`show_settings.py` 输出的节点 ID、数据目录等应与当前窗口环境变量一致（可用 `Get-ChildItem Env: | Where-Object Name -match 'MS_|VLM_'` 复核）；`doctor.py` 的「ONNX Runtime / 人脸后端」段会给出可用 EP 与建议 `face_ctx_id`（v4 新增诊断）。

### 1.2 数据库初始化

```powershell
python scripts/init_db.py
```

### 1.3 媒体入库

全量入库，带全局标签，并在入库时一并提取图片与视频人脸（**v4 默认 `--batch 16` 批量事务**）：

```powershell
python scripts/ingest_all.py "$env:MS_DATA_DIR\samples" --tags 测试数据 --faces --faces-video
```

若只测试少量文件，使用 `--limit`；若需与旧版逐文件行为逐字段对照，用 `--batch 1` 精确回退：

```powershell
python scripts/ingest_all.py "$env:MS_DATA_DIR\samples" --tags 测试数据 --faces --faces-video --limit 10
python scripts/ingest_all.py "$env:MS_DATA_DIR\samples" --tags 测试数据 --batch 1
```

常用可选参数（全部可选，不改默认值行为）：

| 参数 | 默认 | 说明 |
|---|---|---|
| `--batch/-b` | `16` | 批量事务上限；`1` = 精确走旧版 `ingest()` |
| `--prefetch` | `0`（自动） | 并行准备线程上限 |
| `--no-verify-batch` / `--verify-epsilon` | 关 / `1e-5` | 首块批量推理等价性校验与自动降级 |
| `--no-optimize` / `--optimize-min-interval` | 关 / `0` | Q5-B 跨进程 optimize 时间窗节流，巡检传 `1800` |
| `--no-follow-links` / `--max-depth` | 关 / `40` | 目录符号链接跟随与最大遍历深度 |
| `--list-links` / `--dry-run` | — | 只列出目录链接 / 只列文件不入库 |

说明：`ingest_all.py` 会处理数据目录下的所有文件、文件符号链接指向的文件、普通子目录下的所有文件，也会处理目录符号链接（含环路检测）。加入 `--faces` 后，入库阶段即完成人脸特征提取，无需再单独运行 `ingest_faces.py`（见 1.4）。

### 1.4 人脸入库与身份聚类

> **注意（与 1.3 的分工）**：若已在 1.3 使用 `--faces --faces-video` 一体化入库，本步的 `ingest_faces.py` **可跳过**，避免重复提取；但 `cluster_faces.py` 聚类**仍须执行**（一体化入库只做特征提取，不做聚类）。仅当 1.3 未加 `--faces` 时，才需在此单独运行 `ingest_faces.py`。

单独提取人脸特征并写入 `face_vectors`（`ingest_faces.py` 默认只处理图片，加 `--video` 可处理视频帧；此处视频参数名为 `--video`，与 `ingest_all.py`/`run_watcher.py` 的 `--faces-video` 不同，**两者不可互换**）：

```powershell
python scripts/ingest_faces.py "$env:MS_DATA_DIR\samples" --video --batch 16
```

执行 DBSCAN 聚类，生成 `person_id`（无论走哪条入库路径，本步都必须执行；`--batch` 默认 500 为 person_id 分块回写大小）：

```powershell
python scripts/cluster_faces.py --eps 0.6 --min-samples 2 --metric cosine --batch 500
```

> **GPU 后端（v4 新增）**：人脸模型由 `app/core/ort_runtime.py` 自动选择执行后端——`get_available_providers()` 检出 CUDA EP 后，再用内存中的最小 ONNX 模型真正创建一次 session 并核对 `get_providers()`，确认 CUDA 真正生效才给 InsightFace 传 `['CUDAExecutionProvider','CPUExecutionProvider']` + `ctx_id=0`；否则回退 CPU 并打印可读原因。启动日志会打印 `[face] ...` 与「实际 EP」。
> 想强制 CPU 用 `$env:MS_FACE_CTX_ID = '-1'`；指定第二块卡用 `$env:MS_FACE_CTX_ID = '1'`；cuDNN 装在非标准目录用 `$env:MS_ORT_DLL_DIRS = 'C:\cudnn\bin'`。

### 1.5 VLM 智能标注与审核

调用 Ollama 生成标注建议。必须指定 `--cache`，防止缓存污染；`--batch-size` 默认 16 启用「单次请求多图」批量推理，不支持该形式的服务会自动降级逐张：

```powershell
python scripts/annotate_vlm.py --providers ollama --concurrency 3 --model ollama=qwen2.5vl:7b --cache "$env:MS_DATA_DIR\annot\vlm_cache.jsonl"
```

常用变体：

```powershell
# 精确回退逐张推理（与巡检一致）
python scripts/annotate_vlm.py --providers ollama --batch-size 1 --no-batch-request --cache "$env:MS_DATA_DIR\annot\vlm_cache.jsonl"

# 视频代表帧标注（1-8 帧）；多帧时自动关闭 batch_request 以免静默丢帧
python scripts/annotate_vlm.py --providers ollama --media-type video --video-frames 3 --cache "$env:MS_DATA_DIR\annot\vlm_cache.jsonl"

# 只补缺失 / 只看断点统计 / 列举服务与模型
python scripts/annotate_vlm.py --providers ollama --only-missing --cache "$env:MS_DATA_DIR\annot\vlm_cache.jsonl"
python scripts/annotate_vlm.py --cache-stats --cache "$env:MS_DATA_DIR\annot\vlm_cache.jsonl"
python scripts/annotate_vlm.py --list-providers
python scripts/annotate_vlm.py --list-models --providers ollama
```

将建议导入数据库：

```powershell
python scripts/annotate_vlm.py --apply --cache "$env:MS_DATA_DIR\annot\vlm_cache.jsonl"
```

批量批准所有 AI 建议，或进入 Web 界面手动审核批准：

```powershell
python scripts/approve_all_ai.py
```

> **多后端 / 云端 LLM（v4 大幅扩充）**：`PROVIDERS` 现有 **45 个**（本地 5 / 国内官方 17 / 国内平台 9 / 海外官方 5 / 海外平台 9），配置页下拉按 6 组 `<optgroup>` 展示，`· 纯文本` 标记 DeepSeek / 讯飞星火 / 百川 / 360 智脑（可用于智能搜索 chat，不用于图片标注）。
> CLI 例：`python scripts/annotate_vlm.py --providers ark,dashscope --api-key ark=xxx --model ark=doubao-1-5-vision-pro-32k-250115`；
> 自建网关用 `--provider-config my_llm.json`；环境变量 `VLM_PROVIDERS` / `VLM_MODELS` / `VLM_BASE_URLS` / `VLM_API_KEYS` / `VLM_PROVIDER_CONFIG` 与配置页共用 `llm_config.json`。

> **海外云端 LLM 代理（v4 新增）**：「⚙️ LLM 配置」→「④ 代理与网络」填全局代理（如 `http://127.0.0.1:7890` 或 `socks5://user:pass@host:1080`）与免代理主机；自定义服务可在注册表单填「专属代理」。不填则自动读取系统 `HTTPS_PROXY` / `HTTP_PROXY` / `NO_PROXY`；本地 `127.0.0.1` / `localhost` 恒直连，不会被全局代理劫持。代理串含账号密码时页面回显 `***`，不会泄露。
> CLI 等价写法：`--proxy http://127.0.0.1:7890` 或 `--proxy openai=http://...`（可重复）、`--no-proxy localhost,.internal`；环境变量 `VLM_PROXY` / `VLM_PROXIES` / `VLM_NO_PROXY`。`socks5://` 需 `pip install "httpx[socks]"`。

### 1.6 投影同步与索引重建

> **顺序依赖（重要）**：必须先完成审核批准（`approve_all_ai.py` 或 Web 批准），**再**执行投影同步与索引重建。若先 `resync_projection` 后批准，LanceDB 标量列会缺少新增标签与状态，索引等于白建。正确链路：
> `ingest_all` → `cluster_faces` → `annotate_vlm`（生成）→ `annotate_vlm --apply` → `approve_all_ai` → `resync_projection --apply` → `rebuild_indexes`。

确保 SQLite 中的标签、状态同步到 LanceDB 标量列（须在审核批准之后执行）：

```powershell
python scripts/resync_projection.py --apply
```

重建标量索引，优化查询性能：

```powershell
python scripts/rebuild_indexes.py
```

两个脚本都支持 `--no-optimize` / `--optimize-min-interval`；`rebuild_indexes.py` 末尾保留一次无条件 optimize 收尾。

### 1.7 启动服务与验收

```powershell
uvicorn app.main:app --host 127.0.0.1 --port 8000
```

验收：浏览器访问 `http://127.0.0.1:8000`，确认搜索、审核、资产展示正常；管理面板有 6 个 tab（搜索 / 资产 / 审核 / 人脸 / 对账 / ⚙️ LLM 配置）。停止服务按 `Ctrl+C`。**启动前确认没有 Broker 占用 `8000`（见 0.4）。**

> **桌面壳（v4 新增，可选）**：`pip install pywebview` 后执行 `python desktop_shell.py` 自动起 uvicorn + 开窗；
> 服务已在跑时可用 `python desktop_shell.py --no-server --port 8000` 只开窗口。

### 1.8 启动看门狗

另开一个 PowerShell 窗口，设置与节点一致的环境变量后启动（建议直接点源 `Set-NodeEnv.ps1`，保证与服务窗口一致）：

```powershell
conda activate animatediff
Set-Location -Path 'H:\project\media-search'
. .\Set-NodeEnv.ps1 -NodeId node-standalone -DataDir data

# 全自动闭环：入库 → 人脸 → VLM → 自动批准（真正丢进去就能搜）
# PowerShell 续行用反引号 ` ，放在行末、后面不能有空格
python scripts/run_watcher.py "$env:MS_DATA_DIR\samples" --tags 测试数据 `
    --faces-video --annotate --auto-approve --providers ollama
```

基础版：

```powershell
python scripts/run_watcher.py "$env:MS_DATA_DIR\samples"
python scripts/run_watcher.py "$env:MS_DATA_DIR\samples" --tags 测试数据
```

> **R1（v4 关键修正）**：`run_watcher.py` **没有 `--faces` 参数**——它默认就做图片人脸，用 `--faces-video` 追加视频帧人脸，用 `--no-faces` 关闭人脸。v3 手册写的 `--faces --faces-video` 在该脚本上会报 `unrecognized arguments: --faces`。
> 参数名分工：`ingest_all.py` 用 `--faces --faces-video` 成对；`ingest_faces.py` 用 `--video`；`run_watcher.py` 用 `--faces-video`（默认已有图片人脸）+ `--no-faces`。三者不可互换。

其它常用参数：`--debounce`、`--stable-for`、`--rescan-interval`（默认 300s 周期补扫）、`--rescan-delete`（显式允许清理，默认一律保留原文件缺失数据）、`--no-rescan-delete`（兼容参数）、`--delete-policy index_file|index_only|soft`、`--batch`（仅 rescan 补扫聚合，默认 1）、`--optimize-min-interval`、`--no-follow-links`、`--max-depth`。

说明：

- 向 `"$env:MS_DATA_DIR\samples"` 添加图片、视频文件后，看门狗会自动触发入库；支持文件与文件夹软链接，默认递归遍历（含环路检测）。
- 基础版（不带 `--annotate/--auto-approve`）自动入库后，仍需在 Web 界面审核批准，或执行 `python scripts/approve_all_ai.py` 一键入库新增数据，再按 1.6 顺序同步投影与索引。
- 看门狗窗口与节点服务窗口应使用相同的 `MS_DATA_DIR`（PowerShell 会话变量不跨窗口继承，务必两端都点源同一个 `Set-NodeEnv.ps1`）。
- Ctrl+C / 终端 X / 关机注销由 `graceful_exit` 统一处理：完成当前原子单元后打印 `[SHUTDOWN]` 断点并以 130/143/145 退出。

### 1.9 闭环巡检（v4 新增详解）

`scripts/sweep.bat` 是**8 步增量闭环**，幂等可重复跑，建议每 10 分钟由计划任务调用；watcher 可同时运行（WAL 并发安全）。用法：

```powershell
cmd /c "scripts\sweep.bat data node-standalone"
cmd /c "scripts\sweep.bat data-a node-A"
```

脚本内部依次执行（日志写到 `%MS_DATA_DIR%\logs\sweep_*.log`）：

| 步 | 内容 | 关键点 |
|---|---|---|
| 0/8 | 隔离验证 | `show_settings.py` + 校验 `MS_DATA_DIR` 确实生效，不生效即终止 |
| 1/8 | 建表与触发器（幂等） | `init_db.py` |
| 2/8 | 投影对齐 | `resync_projection.py --apply --no-optimize`，修 watcher/历史漂移 |
| 3/8 | 补扫入库 | `ingest_all.py --faces --faces-video --batch 16 --no-optimize --optimize-min-interval 1800`（兜住丢失的文件事件） |
| 4/8 | 人脸增量与聚类 | `ingest_faces.py --video --batch 16` + `cluster_faces.py --batch 500` |
| 5/8 | VLM 标注 | 先探测 Ollama，未就绪则跳过；`annotate_vlm.py --only-missing --batch-size 1` + `--apply` |
| 6/8 | 批准建议 | `approve_all_ai.py --no-optimize --optimize-min-interval 1800`（触发 `is_searchable` 置位） |
| 7/8 | 投影/索引/对账 | `resync_projection --apply --no-optimize`、`rebuild_indexes.py`、`reconcile.py` |
| 8/8 | 全链路体检 | `doctor.py`、`diagnose_coverage.py` |

任一 python 步骤返回 ≥130 即终止后续步骤并原样透传退出码；脚本开头已设 `chcp 65001` + `PYTHONUTF8=1` + `PYTHONIOENCODING=utf-8`。

### 1.10 挂定时巡检

PowerShell 下推荐用原生的 `Register-ScheduledTask` 创建计划任务，**需以管理员身份打开 PowerShell**（`RunLevel Highest` + `SYSTEM` 账户）。等价于 CMD 版每 10 分钟运行一次、并在动作内先切到项目根目录（避免起始目录导致相对路径 `data` 解析失败）：

```powershell
$action    = New-ScheduledTaskAction -Execute 'cmd.exe' `
    -Argument '/c cd /d H:\project\media-search && scripts\sweep.bat data node-standalone'
$trigger   = New-ScheduledTaskTrigger -Once -At (Get-Date) `
    -RepetitionInterval (New-TimeSpan -Minutes 10) `
    -RepetitionDuration (New-TimeSpan -Days 3650)
$principal = New-ScheduledTaskPrincipal -UserId 'SYSTEM' -LogonType ServiceAccount -RunLevel Highest

Register-ScheduledTask -TaskName 'MediaSearch-Sweep' `
    -Action $action -Trigger $trigger -Principal $principal -Force
```

> 说明：`sweep.bat` 是批处理脚本，故动作仍用 `cmd.exe /c` 调起最稳妥；v3 示例的 `-RepetitionDuration ([TimeSpan]::MaxValue)` 在个别旧版 PowerShell 上有兼容问题，v4 统一改为 `New-TimeSpan -Days 3650`。
> 查看/删除：`Get-ScheduledTask -TaskName 'MediaSearch-Sweep'`、`Unregister-ScheduledTask -TaskName 'MediaSearch-Sweep' -Confirm:$false`。

### 1.11 手动标注工具

手动标注工具为（需在已设置 `$env:MS_DATA_DIR` 的节点窗口内运行，与节点服务保持同一数据目录）：

```powershell
python scripts/p1_label_server.py
```

考虑到人工标注工作量大、易受个人主观影响，推荐优先使用 AI 自动标注流程。

### 1.12 全量验证（发版前自检）

```powershell
python -m pytest -q
python tools/verification/verify_continue.py
python scripts/doctor.py
python scripts/reconcile.py
```

`pytest -q` 在 Windows 上应为 **87 passed**（含 `test_dll_load.py` / `test_ort_cuda.py` 两个 Windows DLL 诊断跑通）；在 WSL/Linux 上这两个文件由 `pytest.skip(allow_module_level=True)` 跳过，显示 **87 passed, 2 skipped**，不会再出现 `AttributeError: module 'os' has no attribute 'add_dll_directory'` 中断收集。`verify_continue.py` 串联 10 套既有回归脚本（含 `verify_proxy.py` 64 项与 `verify_similarity_stage0.py` 84 项）并显式用 UTF-8 启动子进程；`tools/verification/bench_similarity.py` 是相似度 CPU/GPU/混合三策略的只读基准原型，不接生产检索（详见《PolySeek_检索相似度CPU-GPU混合加速方案调研.md》）。

---

## 2. 多节点模式

使用单机模拟两个节点 A 和 B。每个节点使用独立数据库和独立数据目录。每个节点启动流程可参考"单机单节点模式"，但必须使用各自的 `MS_DATA_DIR`。

**窗口分配表（便于容灾测试时准确定位）：**

| 窗口 | 用途 | 端口 | `MS_DATA_DIR` |
|---|---|---|---|
| 窗口 1 | Node A 服务 | 8001 | `data-a` |
| 窗口 2 | Node B 服务 | 8002 | `data-b` |
| 窗口 3 | Broker 网关 | 8000 | `data-broker` |
| 窗口 4 | Node A 看门狗 | — | `data-a` |
| 窗口 5 | Node B 看门狗 | — | `data-b` |

### 2.1 Node A 初始化与启动（窗口 1）

```powershell
conda activate animatediff
Set-Location -Path 'H:\project\media-search'
. .\Set-NodeEnv.ps1 -NodeId node-A -DataDir data-a

New-Item -ItemType Directory -Force -Path "$env:MS_DATA_DIR\samples" | Out-Null
New-Item -ItemType Directory -Force -Path "$env:MS_DATA_DIR\annot"   | Out-Null

python scripts/show_settings.py

python scripts/init_db.py
python scripts/ingest_all.py "$env:MS_DATA_DIR\samples" --tags NodeA --faces --faces-video
# 已用 --faces 一体化入库，ingest_faces.py 可跳过；cluster_faces.py 仍须执行
python scripts/cluster_faces.py --eps 0.6 --min-samples 2 --metric cosine
python scripts/annotate_vlm.py --providers ollama --concurrency 3 --model ollama=qwen2.5vl:7b --cache "$env:MS_DATA_DIR\annot\vlm_cache.jsonl"
python scripts/annotate_vlm.py --apply --cache "$env:MS_DATA_DIR\annot\vlm_cache.jsonl"
python scripts/approve_all_ai.py
python scripts/resync_projection.py --apply
python scripts/rebuild_indexes.py

uvicorn app.main:app --host 127.0.0.1 --port 8001
```

### 2.2 Node B 初始化与启动（窗口 2）

```powershell
conda activate animatediff
Set-Location -Path 'H:\project\media-search'
. .\Set-NodeEnv.ps1 -NodeId node-B -DataDir data-b

New-Item -ItemType Directory -Force -Path "$env:MS_DATA_DIR\samples" | Out-Null
New-Item -ItemType Directory -Force -Path "$env:MS_DATA_DIR\annot"   | Out-Null

python scripts/show_settings.py

python scripts/init_db.py
python scripts/ingest_all.py "$env:MS_DATA_DIR\samples" --tags NodeB --faces --faces-video
# 已用 --faces 一体化入库，ingest_faces.py 可跳过；cluster_faces.py 仍须执行
python scripts/cluster_faces.py --eps 0.6 --min-samples 2 --metric cosine
python scripts/annotate_vlm.py --providers ollama --concurrency 3 --model ollama=qwen2.5vl:7b --cache "$env:MS_DATA_DIR\annot\vlm_cache.jsonl"
python scripts/annotate_vlm.py --apply --cache "$env:MS_DATA_DIR\annot\vlm_cache.jsonl"
python scripts/approve_all_ai.py
python scripts/resync_projection.py --apply
python scripts/rebuild_indexes.py

uvicorn app.main:app --host 127.0.0.1 --port 8002
```

### 2.3 启动节点看门狗（可选，窗口 4 / 窗口 5）

Node A 看门狗，另开窗口：

```powershell
conda activate animatediff
Set-Location -Path 'H:\project\media-search'
. .\Set-NodeEnv.ps1 -NodeId node-A -DataDir data-a

python scripts/run_watcher.py "$env:MS_DATA_DIR\samples" --tags NodeA `
    --faces-video --annotate --auto-approve --providers ollama
```

Node B 看门狗，另开窗口：

```powershell
conda activate animatediff
Set-Location -Path 'H:\project\media-search'
. .\Set-NodeEnv.ps1 -NodeId node-B -DataDir data-b

python scripts/run_watcher.py "$env:MS_DATA_DIR\samples" --tags NodeB `
    --faces-video --annotate --auto-approve --providers ollama
```

> 同 R1：看门狗默认做图片人脸，`--faces-video` 追加视频帧，无需也不能写 `--faces`。

说明：`uvicorn` 启动后窗口会被服务占用，看门狗应另开窗口启动（对应窗口分配表 4、5）。

### 2.4 挂定时巡检

以**管理员身份**打开 PowerShell 执行；与 1.10 同理，在动作内先 `cd /d` 到项目根目录：

```powershell
$principal = New-ScheduledTaskPrincipal -UserId 'SYSTEM' -LogonType ServiceAccount -RunLevel Highest

$actA = New-ScheduledTaskAction -Execute 'cmd.exe' -Argument '/c cd /d H:\project\media-search && scripts\sweep.bat data-a node-A'
$trgA = New-ScheduledTaskTrigger -Once -At (Get-Date) -RepetitionInterval (New-TimeSpan -Minutes 10) -RepetitionDuration (New-TimeSpan -Days 3650)
Register-ScheduledTask -TaskName 'MediaSearch-Sweep-A' -Action $actA -Trigger $trgA -Principal $principal -Force

$actB = New-ScheduledTaskAction -Execute 'cmd.exe' -Argument '/c cd /d H:\project\media-search && scripts\sweep.bat data-b node-B'
$trgB = New-ScheduledTaskTrigger -Once -At (Get-Date) -RepetitionInterval (New-TimeSpan -Minutes 10) -RepetitionDuration (New-TimeSpan -Days 3650)
Register-ScheduledTask -TaskName 'MediaSearch-Sweep-B' -Action $actB -Trigger $trgB -Principal $principal -Force
```

---

## 3. 启动 Broker 联邦网关（窗口 3）

Broker 只负责路由和融合，不需要加载沉重的 SigLIP2 和 InsightFace 模型。通过设置 `MS_REMOTE_NODES` 自动进入网关瘦身模式。

```powershell
conda activate animatediff
Set-Location -Path 'H:\project\media-search'

$env:MS_NODE_ID       = 'broker-gateway'
$env:MS_DATA_DIR      = 'data-broker'
$env:MS_REMOTE_NODES  = 'http://127.0.0.1:8001,http://127.0.0.1:8002'
$env:MS_NODE_TIMEOUT  = '10'

New-Item -ItemType Directory -Force -Path "$env:MS_DATA_DIR" | Out-Null

python scripts/show_settings.py
python scripts/init_db.py

uvicorn app.main:app --host 127.0.0.1 --port 8000
```

**门禁要求：**

Broker 终端必须打印：

```text
联邦 Broker 模式：连接 2 个远程节点
```

（实际输出可能带一个地球图标前缀，此处按纯文本呈现。）且不应打印加载 SigLIP2 模型的日志，以实现秒级启动。**启动前确认单机节点未占用 `8000`（见 0.4）。**

> `MS_NODE_TIMEOUT` 默认 120 秒，在线搜索场景建议下调至 **10 秒**左右。Broker 对多个远程节点为并发请求，单节点宕机时最坏等待约等于该超时；若实测按节点数叠加，请检查并发模型。

---

## 4. 联邦容灾降级测试

1. 访问 `http://127.0.0.1:8000` 进行搜索，结果应混合来自 Node A 和 Node B 的资产。
2. 在**窗口 1（Node A 服务）** 按 `Ctrl+C` 关闭 Node A。
3. 再次在 Broker `http://127.0.0.1:8000` 搜索。
4. 系统应在 `MS_NODE_TIMEOUT` 时间内返回 Node B 的结果，且 Broker 不崩溃。

说明：超时时间由 `MS_NODE_TIMEOUT` 控制，示例为 10 秒。若超时后未返回 Node B 结果，请检查 Node B 是否运行、`MS_REMOTE_NODES` 是否配置正确。若 Broker 对远程节点为串行请求，最坏耗时会随节点数叠加，建议实现为并发请求。

---

## 5. 已知问题与改进建议

### 5.1 目录符号链接支持

当前现象（已解决）：

- `scripts/ingest_all.py` 会处理数据目录下的所有文件、文件符号链接指向的文件、普通子目录下的所有文件，也会处理目录符号链接（含环路检测、`--max-depth`、`--no-follow-links`）。
- `scripts/run_watcher.py` 同样支持目录符号链接，且与入库脚本策略一致。

影响（已解决）：可通过目录软链接挂载外部媒体目录。

### 5.2 路径参数一致性

本版文档已统一：

- 所有节点先设置 `$env:MS_DATA_DIR`。
- 所有脚本路径参数使用 `"$env:MS_DATA_DIR\samples"`、`"$env:MS_DATA_DIR\annot\vlm_cache.jsonl"`。
- 不再在设置 `MS_DATA_DIR=data-a` 后硬编码 `data-a\samples`。

后续建议脚本层面进一步支持默认从 `MS_DATA_DIR` 推导 `samples` 和 `annot`，或提供统一 `--data-root` 参数。

### 5.3 看门狗环境变量一致性

看门狗窗口建议与对应节点服务窗口使用相同的：`MS_NODE_ID`、`MS_DATA_DIR`、`MS_EMBED_DEVICE`、`VLM_PROVIDERS`。至少必须保证 `MS_DATA_DIR` 一致，否则看门狗监听目录与节点数据库目录可能不匹配。**PowerShell 变量不跨窗口继承**，两端务必点源同一份 `Set-NodeEnv.ps1`。

### 5.4 仍存在的已知取舍（发版须知）

- 批量推理（单次多图请求）输出与逐张不严格等价，可用 `--no-batch-request` / `--batch-size 1` 一键回退；巡检链路显式保持逐张。
- 视频按 1~8 张代表帧标注，不是逐帧标注；`--video-frames > 1` 时自动关闭 batch_request 以免静默丢帧。
- API Key 明文存 `MS_DATA_DIR/llm_config.json`（页面 `***` 脱敏），可用环境变量替代。
- 缓存键仍为 `asset_id`（不含模型/后端）：换模型重算需 `--force`。
- `pick_assets` 启动时仍对每个文件做一次 `is_file()` stat（20 万资产约 20 万次），只影响启动耗时，不影响正确性；若实测过慢可改惰性校验。
- 聚合平台 `default_model` 只是开箱建议值，模型上下架会变，实跑前用 `--list-models --providers <name>` 或配置页下拉确认。
- `vision=False` 的 4 家纯文本 LLM（DeepSeek / 讯飞星火 / 百川 / 360 智脑）不能用于图片标注，但可用于智能搜索的语义改写、意图识别与 RAG 总结。

---

## 6. 附录：命令一致性检查表

| 操作 | 统一写法 | 禁止/不推荐写法 |
|---|---|---|
| 设置环境变量 | `$env:MS_DATA_DIR = 'data-a'` | `set "MS_DATA_DIR=data-a"`（CMD 写法，子进程读不到） |
| 设置数据根目录 | `$env:MS_DATA_DIR = 'data-a'` | 设置后仍硬编码 `data-a\samples` |
| 媒体入库目录 | `"$env:MS_DATA_DIR\samples"` | `data\samples`、`data-a\samples` |
| VLM 缓存路径 | `"$env:MS_DATA_DIR\annot\vlm_cache.jsonl"` | `data\annot\vlm_cache.jsonl` |
| 创建样本目录 | `New-Item -ItemType Directory -Force -Path "$env:MS_DATA_DIR\samples"` | 只创建 `data\samples` |
| 切换目录 | `Set-Location -Path 'H:\project\media-search'` | `cd /d H:\project\media-search` |
| 人脸开关（入库） | `ingest_all.py` 用 `--faces --faces-video` 成对 | 只写 `--faces-video` 漏提图片人脸 |
| 人脸开关（独立脚本） | `ingest_faces.py` 用 `--video` | 误写成 `--faces-video`（参数名不可跨脚本互换） |
| 人脸开关（看门狗） | `run_watcher.py` 默认做图片人脸，追加 `--faces-video` | 写 `--faces`（该脚本无此参数，会报 unrecognized arguments） |
| 投影同步/索引重建时机 | 在 `approve_all_ai` 之后执行 | 在审核批准之前执行 |
| 计划任务命令 | `Register-ScheduledTask`，动作 `/c cd /d <项目根> && scripts\sweep.bat ...` | 动作内用相对路径且无 `cd`，起始目录非项目根导致失败 |
| 单机与 Broker 共存 | 二选一，或换端口 | 同时占用 `8000` |
| Broker 数据目录 | `$env:MS_DATA_DIR = 'data-broker'` 后用 `"$env:MS_DATA_DIR"` | 硬编码 `data-broker` |
| 控制台编码 | `chcp 65001` + `$env:PYTHONUTF8='1'` + `$env:PYTHONIOENCODING='utf-8'` | 纯 GBK 代码页直接跑带 ✓/→ 输出的脚本（旧版会崩） |
| 代理设置 | 配置页「④ 代理与网络」或 `--proxy` / `$env:VLM_PROXY` | 设了全局代理却让本地 ollama 也被代理 |
| 批量参数 | `--batch 16`（入库）/ `--batch-size 16`（标注） | 两个 batch 概念混用 |
| 行末续行 | 反引号 `` ` ``（后面不能有空格） | CMD 的 `^` |

### 6.2 CMD → PowerShell 对照表

| CMD | PowerShell |
|---|---|
| `set "VAR=value"` | `$env:VAR = 'value'` |
| `cd /d H:\path` | `Set-Location -Path 'H:\path'` |
| `if not exist "d" mkdir "d"` | `New-Item -ItemType Directory -Force -Path "d"` |
| `echo %VAR%` | `echo $env:VAR` |
| 行末续行 `^` | 行末反引号 `` ` `` |
| `A && B` | `A; B`（PS 5.1 不支持 `&&`，PS 7 支持） |
| `netstat -ano \| findstr :8000` | `Get-NetTCPConnection -LocalPort 8000` |
| `schtasks /create ...` | `Register-ScheduledTask ...` |
| `REM 注释` | `# 注释` |
| 停服务 `Ctrl+C` | 同为 `Ctrl+C` |

---

## 修订说明（v4 相对 v3）

- **R1（最重要的命令修正）**：v3 的 E1/E2 把 `run_watcher.py` 写成 `--faces --faces-video`，但该脚本**只有 `--no-faces`、`--faces-video`**，默认即做图片人脸；写 `--faces` 会直接 `unrecognized arguments`。v4 的 1.8 / 2.3 全部改为 `--faces-video`（全自动闭环）并补 `--no-faces` 说明，检查表同步加一行。
- **R2**：补齐性能参数族——`--batch/-b`、`--prefetch`、`--verify-epsilon`、`--optimize-min-interval`、`--no-optimize`、`--batch 500`，并说明 `--batch 1` 可精确回退旧版逐文件行为。
- **R3**：补齐 `annotate_vlm.py` 新参数族——`--batch-size/-B`、`--no-batch-request`、`--only-missing`、`--cache-stats`、`--list-providers`、`--list-models`、`--media-type video --video-frames`，以及多帧自动关闭批量请求的护栏。
- **R4**：新增 LLM 配置体系说明（45 provider / 6 分组 / 配置页 / 纯文本标记 / `--model --base-url --api-key --rpm --provider-config` / `VLM_*` 环境变量 / `llm_config.json`）。
- **R5**：新增 ONNX Runtime GPU 自动选择与 `doctor.py` 诊断段说明、`MS_FACE_CTX_ID` / `MS_ORT_DLL_DIRS` 变量。
- **R6**：新增控制台编码约定（GBK 兜底）与 `sweep.bat` 8 步详解；计划任务示例的 `RepetitionDuration` 改为 `New-TimeSpan -Days 3650`，并补查看/删除命令。
- **R7**：新增桌面壳、验证体系（`pytest` 87+2 / `verify_continue.py`）与「仍存在的已知取舍」小节。
- **R8**：`MS_NODE_TIMEOUT` 在 Broker 示例统一改为 10 秒（并注明默认 120），与在线搜索降级体验一致。
- **R9**：新增代理与网络能力（45 个海外 provider 可达性）：`app/core/proxy_support.py` 统一解析、`llm_config.json` 三键、配置页「④ 代理与网络」卡片与自定义服务专属代理、CLI `--proxy/--no-proxy` 与 `VLM_PROXY*` 环境变量、`build_pool` 按代理串分组共享 httpx.Client、全程 `trust_env=False` 防环境变量二次劫持、凭据脱敏；新增 `tools/verification/verify_proxy.py`（64 项）并纳入 `verify_continue.py` 全量回归。

---

以上文档已统一路径变量、命令格式、端口规划、节点流程、人脸参数、GPU 后端、LLM 配置与计划任务写法，可直接作为 v4 发版操作手册使用。

> **v4.1 相似度引擎（不在本次发版范围）**：阶段 0 已交付 `tools/verification/stage0_lance_baseline.py`（真实 Lance Ground Truth vs CPU GEMM 基准，支持 `--self-test` / `--full` / `--out`）、`tools/verification/verify_similarity_stage0.py`（84 项契约与回归护栏）及《PolySeek_v4.1_阶段0源码核对与逐文件改造清单.md》（源码核对结论、9 处修正、逐文件改造清单）。首轮目标机实测发现所测库仅 459 行（非 24 万级正式库），并暴露 3 处基准口径问题，已修正；15 万级真机实测已通过全部正确性门禁，但库在外置盘且存在 **64637 个 fragment**，当前瓶颈为小文件元数据 IO、端到端收益仅 1.05~1.25×；**须先 compaction + 旧版本清理（建议移库到内置盘/剩余空间充足盘）并重跑 `--full --repeat 2` 重评**，方可进入阶段 1。详见《PolySeek_v4.1_阶段0_15万级实测分析与开发决策.md》与《PolySeek_v4.1_阶段0_外置盘碎片环境归因与最优决策.md》（阶段 2 GPU 已推迟）。v4 核心检索路径逐字未动。
