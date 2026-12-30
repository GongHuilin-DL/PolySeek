# media-search 操作手册_v2-powershell

# media-search 操作手册（Windows PowerShell 版）

## 0. 文档说明

### 0.1 适用范围

单机单节点（初始化、入库、人脸聚类、VLM 标注、审核、投影同步、索引重建、服务启动、看门狗）、多节点（单机模拟 Node A / Node B）、Broker 联邦网关、联邦容灾降级测试、已知问题与改进建议。

### 0.2 执行环境约定

- 操作系统：Windows 10/11；Shell：**Windows PowerShell 5.1 或 PowerShell 7**。
- Conda 环境：`animatediff`（首次需执行 `conda init powershell` 并重开窗口，否则 `conda activate` 不可用）。
- 项目根目录：`H:\project\media-search`，如实际路径不同请替换。
- 所有命令默认在项目根目录执行。
- **PowerShell 环境变量是会话级的**，关闭窗口即失效。每个新窗口都要重新执行：

```powershell
conda activate animatediff
Set-Location -Path 'H:\project\media-search'
```

- 推荐把变量固化成脚本 `Set-NodeEnv.ps1`，用点源加载，避免逐条手敲：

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
```

加载：`. .\Set-NodeEnv.ps1 -NodeId node-standalone -DataDir data`

### 0.3 路径变量约定

| 变量 | 含义 | PowerShell 设置写法 |
|---|---|---|
| `MS_NODE_ID` | 节点标识 | `$env:MS_NODE_ID = 'node-A'` |
| `MS_DATA_DIR` | 节点数据根目录（含数据库、`samples`、`annot`） | `$env:MS_DATA_DIR = 'data-a'` |
| `MS_EMBED_DEVICE` | 嵌入模型设备 | `$env:MS_EMBED_DEVICE = 'cpu'` |
| `VLM_PROVIDERS` | VLM 提供方 | `$env:VLM_PROVIDERS = 'ollama'` |
| `MS_REMOTE_NODES` | Broker 远程节点列表 | `$env:MS_REMOTE_NODES = 'http://127.0.0.1:8001,http://127.0.0.1:8002'` |
| `MS_NODE_TIMEOUT` | 远程节点超时（秒） | `$env:MS_NODE_TIMEOUT = '10'` |

**重要约定：**

- `MS_DATA_DIR` 是数据根目录，**不是** `samples` 目录。
- 媒体目录统一写为 `"$env:MS_DATA_DIR\samples"`（或 `Join-Path $env:MS_DATA_DIR 'samples'`）。
- VLM 缓存统一写为 `"$env:MS_DATA_DIR\annot\vlm_cache.jsonl"`。
- 目录创建统一用 `Test-Path` 判空后 `New-Item`，等价于 CMD 的 `if not exist ... mkdir`。
- **PowerShell 中不能用 `set "X=Y"` 设环境变量**（`set` 是 `Set-Variable` 别名，只作用于当前作用域），必须用 `$env:X = 'Y'`。
- 不要在设置 `MS_DATA_DIR` 后再硬编码 `data-a\samples`。

### 0.4 端口与目录规划

| 角色 | `MS_NODE_ID` | `MS_DATA_DIR` | 端口 | 说明 |
|---|---|---|---|---|
| 单机单节点 | `node-standalone` | `data` | `8000` | 默认单机模式 |
| Node A | `node-A` | `data-a` | `8001` | 联邦节点 A |
| Node B | `node-B` | `data-b` | `8002` | 联邦节点 B |
| Broker | `broker-gateway` | `data-broker` | `8000` | 联邦网关，不加载重型模型 |

**【P1】端口互斥说明：** `8000` 同时被「单机单节点」与「Broker」使用，**两者不可同时启动**，否则后启动者报 `address already in use`。若确需并存，请把其中一个改为空闲端口（如 Broker 改 `8080`），并同步修改 `MS_REMOTE_NODES` 与验收地址。可用 `Get-NetTCPConnection -LocalPort 8000` 检查占用。

## 1. 单机单节点模式

### 1.1 设置环境与初始化目录

```powershell
conda activate animatediff
Set-Location -Path 'H:\project\media-search'

$env:MS_NODE_ID      = 'node-standalone'
$env:MS_DATA_DIR     = 'data'
$env:MS_EMBED_DEVICE = 'cpu'
$env:VLM_PROVIDERS   = 'ollama'

if (-not (Test-Path "$env:MS_DATA_DIR\samples")) {
    New-Item -ItemType Directory -Path "$env:MS_DATA_DIR\samples" | Out-Null
}
if (-not (Test-Path "$env:MS_DATA_DIR\annot")) {
    New-Item -ItemType Directory -Path "$env:MS_DATA_DIR\annot" | Out-Null
}

python scripts/show_settings.py
```

验收：`show_settings.py` 输出的节点 ID、数据目录应与当前窗口环境变量一致。

### 1.2 数据库初始化

```powershell
python scripts/init_db.py
```

### 1.3 媒体入库

```powershell
python scripts/ingest_all.py "$env:MS_DATA_DIR\samples" --tags 测试数据
```

只测试少量文件：

```powershell
python scripts/ingest_all.py "$env:MS_DATA_DIR\samples" --tags 测试数据 --limit 10
```

说明：`ingest_all.py` 处理数据目录下所有文件、指向文件的符号链接、普通子目录内文件，但忽略目录符号链接。

### 1.4 人脸入库与身份聚类

```powershell
python scripts/ingest_faces.py "$env:MS_DATA_DIR\samples" --video
python scripts/cluster_faces.py --eps 0.6 --min-samples 2 --metric cosine
```

### 1.5 VLM 智能标注与审核

```powershell
python scripts/annotate_vlm.py --providers ollama --concurrency 3 --model ollama=qwen2.5vl:7b --cache "$env:MS_DATA_DIR\annot\vlm_cache.jsonl"
python scripts/annotate_vlm.py --apply --cache "$env:MS_DATA_DIR\annot\vlm_cache.jsonl"
python scripts/approve_all_ai.py
```

也可在 Web 界面手动审核批准。

### 1.6 投影同步与索引重建

**【P3】顺序依赖：必须先完成审核批准（`approve_all_ai.py` 或 Web 批准），再执行投影同步与索引重建。** 若先 `resync_projection` 后批准，LanceDB 标量列会缺少新增标签与状态，索引等于白建。正确链路：

`ingest_all` → `ingest_faces`/`cluster_faces` → `annotate_vlm`（生成）→ `annotate_vlm --apply` → `approve_all_ai` → `resync_projection --apply` → `rebuild_indexes`

```powershell
python scripts/resync_projection.py --apply
python scripts/rebuild_indexes.py
```

### 1.7 启动服务与验收

```powershell
uvicorn app.main:app --host 127.0.0.1 --port 8000
```

验收：浏览器访问 `http://127.0.0.1:8000`，确认搜索、审核、资产展示正常。停止服务按 `Ctrl+C`。**注意：启动前确认没有 Broker 占用 `8000`（见 0.4）。**

### 1.8 启动看门狗

另开一个 PowerShell 窗口，设置与节点一致的环境变量后启动：

```powershell
conda activate animatediff
Set-Location -Path 'H:\project\media-search'
. .\Set-NodeEnv.ps1 -NodeId node-standalone -DataDir data

python scripts/run_watcher.py "$env:MS_DATA_DIR\samples"
```

说明：

- 向 `"$env:MS_DATA_DIR\samples"` 添加图片/视频后自动触发入库；支持指向图片/视频文件的软链接，不支持文件夹软链接，默认递归遍历。
- 自动入库后仍需 Web 审核批准，或执行 `python scripts/approve_all_ai.py` 一键入库（批准完成后按 1.6 顺序同步投影与索引）。
- 看门狗窗口与节点服务窗口必须使用相同的 `MS_DATA_DIR`。

### 1.9 手动标注工具

```powershell
python scripts/p1_label_server.py
```

**【P6】环境要求：** 该工具同样读写当前节点的数据库，必须在**已设置对应 `MS_DATA_DIR` 的窗口**内运行（建议紧接 `. .\Set-NodeEnv.ps1` 之后），与节点服务保持同一数据目录。人工标注工作量大且受主观影响，推荐优先使用 AI 自动标注流程。

## 2. 多节点模式

用单机模拟两个节点，各自独立数据库与数据目录，流程同第 1 节，但必须使用各自的 `MS_DATA_DIR`。

**【P5】窗口分配表（避免指代混乱）：**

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

if (-not (Test-Path "$env:MS_DATA_DIR\samples")) { New-Item -ItemType Directory -Path "$env:MS_DATA_DIR\samples" | Out-Null }
if (-not (Test-Path "$env:MS_DATA_DIR\annot"))   { New-Item -ItemType Directory -Path "$env:MS_DATA_DIR\annot" | Out-Null }

python scripts/show_settings.py
python scripts/init_db.py
python scripts/ingest_all.py "$env:MS_DATA_DIR\samples" --tags NodeA
python scripts/ingest_faces.py "$env:MS_DATA_DIR\samples" --video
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

if (-not (Test-Path "$env:MS_DATA_DIR\samples")) { New-Item -ItemType Directory -Path "$env:MS_DATA_DIR\samples" | Out-Null }
if (-not (Test-Path "$env:MS_DATA_DIR\annot"))   { New-Item -ItemType Directory -Path "$env:MS_DATA_DIR\annot" | Out-Null }

python scripts/show_settings.py
python scripts/init_db.py
python scripts/ingest_all.py "$env:MS_DATA_DIR\samples" --tags NodeB
python scripts/ingest_faces.py "$env:MS_DATA_DIR\samples" --video
python scripts/cluster_faces.py --eps 0.6 --min-samples 2 --metric cosine
python scripts/annotate_vlm.py --providers ollama --concurrency 3 --model ollama=qwen2.5vl:7b --cache "$env:MS_DATA_DIR\annot\vlm_cache.jsonl"
python scripts/annotate_vlm.py --apply --cache "$env:MS_DATA_DIR\annot\vlm_cache.jsonl"
python scripts/approve_all_ai.py
python scripts/resync_projection.py --apply
python scripts/rebuild_indexes.py

uvicorn app.main:app --host 127.0.0.1 --port 8002
```

### 2.3 启动节点看门狗（可选，窗口 4 / 窗口 5）

```powershell
# 窗口 4：Node A 看门狗
conda activate animatediff
Set-Location -Path 'H:\project\media-search'
. .\Set-NodeEnv.ps1 -NodeId node-A -DataDir data-a
python scripts/run_watcher.py "$env:MS_DATA_DIR\samples"
```

```powershell
# 窗口 5：Node B 看门狗
conda activate animatediff
Set-Location -Path 'H:\project\media-search'
. .\Set-NodeEnv.ps1 -NodeId node-B -DataDir data-b
python scripts/run_watcher.py "$env:MS_DATA_DIR\samples"
```

说明：`uvicorn` 启动后窗口被服务占用，看门狗须另开窗口（对应上表窗口 4、5）。

## 3. 启动 Broker 联邦网关（窗口 3）

Broker 只负责路由与融合，不加载 SigLIP2 / InsightFace，设置 `MS_REMOTE_NODES` 后自动进入网关瘦身模式。

```powershell
conda activate animatediff
Set-Location -Path 'H:\project\media-search'

$env:MS_NODE_ID      = 'broker-gateway'
$env:MS_DATA_DIR     = 'data-broker'
$env:MS_REMOTE_NODES = 'http://127.0.0.1:8001,http://127.0.0.1:8002'
$env:MS_NODE_TIMEOUT = '10'

if (-not (Test-Path "$env:MS_DATA_DIR")) { New-Item -ItemType Directory -Path "$env:MS_DATA_DIR" | Out-Null }

python scripts/show_settings.py   # 【P4】变量自检：确认 MS_REMOTE_NODES / MS_NODE_ID 生效
python scripts/init_db.py

uvicorn app.main:app --host 127.0.0.1 --port 8000
```

**门禁要求：** 终端必须打印 ` 联邦 Broker 模式：连接 2 个远程节点`，且不应出现加载 SigLIP2 的日志，以实现秒级启动。**启动前确认单机节点未占用 `8000`（见 0.4）。**

## 4. 联邦容灾降级测试

1. 访问 `http://127.0.0.1:8000` 搜索，结果应混合 Node A 与 Node B 的资产。
2. 在**窗口 1（Node A 服务）**按 `Ctrl+C` 关闭 Node A。
3. 再次在 Broker `http://127.0.0.1:8000` 搜索。
4. 系统应在 `MS_NODE_TIMEOUT`（示例 10 秒）内返回 Node B 的结果，且 Broker 不崩溃。

说明：超时由 `MS_NODE_TIMEOUT` 控制。若超时后未返回 Node B 结果，检查 Node B 是否运行、`MS_REMOTE_NODES` 是否正确。若 Broker 对远程节点是**串行**请求，最坏耗时会随节点数叠加，建议实现为并发请求并以单节点超时为准。

## 5. 已知问题与改进建议

- **5.1 目录符号链接支持不足**：`ingest_all.py` 与 `run_watcher.py` 均忽略目录符号链接，导致无法用目录软链接挂载外部媒体库。建议遍历逻辑支持跟随目录软链接，并增加环路检测、最大深度、排除/白名单目录；看门狗与入库脚本策略保持一致。
- **5.2 路径参数一致性**：本文档已统一「先设 `MS_DATA_DIR`，路径一律用 `"$env:MS_DATA_DIR\..."`」。建议脚本层默认从 `MS_DATA_DIR` 推导 `samples`/`annot`，或提供统一 `--data-root` 参数。
- **5.3 看门狗环境变量一致性**：看门狗窗口应与节点服务窗口使用相同的 `MS_NODE_ID`、`MS_DATA_DIR`、`MS_EMBED_DEVICE`、`VLM_PROVIDERS`，至少保证 `MS_DATA_DIR` 一致。PowerShell 会话变量不跨窗口继承，务必用 `Set-NodeEnv.ps1` 统一加载。
- **5.4 Broker 请求模型与超时**：建议区分「连接超时」与「读取超时」，并把远程调用改为并发，避免 `MS_NODE_TIMEOUT` 过大导致降级等待过久。

## 6. 附录

### 6.1 命令一致性检查表（PowerShell）

| 操作 | 统一写法 | 禁止/不推荐写法 |
|---|---|---|
| 设置环境变量 | `$env:MS_DATA_DIR = 'data-a'` | `set "MS_DATA_DIR=data-a"`（CMD 写法） |
| 设置数据根目录 | `$env:MS_DATA_DIR = 'data-a'` | 设置后仍硬编码 `data-a\samples` |
| 媒体入库目录 | `"$env:MS_DATA_DIR\samples"` | `data\samples`、`data-a\samples` |
| VLM 缓存路径 | `"$env:MS_DATA_DIR\annot\vlm_cache.jsonl"` | `data\annot\vlm_cache.jsonl` |
| 创建样本目录 | `New-Item -ItemType Directory -Path "$env:MS_DATA_DIR\samples"` | 只创建 `data\samples` |
| 切换目录 | `Set-Location -Path 'H:\project\media-search'` | `cd /d H:\project\media-search` |
| 投影同步/索引重建时机 | 在 `approve_all_ai` 之后执行 | 在审核批准之前执行 |
| 单机与 Broker 共存 | 二选一，或换端口 | 同时占用 `8000` |
| Broker 数据目录 | `$env:MS_DATA_DIR = 'data-broker'` 后用 `"$env:MS_DATA_DIR"` | 硬编码 `data-broker` |

### 6.2 CMD → PowerShell 对照表

| CMD | PowerShell |
|---|---|
| `set "VAR=value"` | `$env:VAR = 'value'` |
| `cd /d H:\path` | `Set-Location -Path 'H:\path'` |
| `if not exist "d" mkdir "d"` | `if (-not (Test-Path $d)) { New-Item -ItemType Directory -Path $d }` |
| `echo %VAR%` | `echo $env:VAR` |
| `A && B` | `A; B`（PS 5.1 不支持 `&&`，PS 7 支持） |
| `Ctrl+C` 停服务 | 同为 `Ctrl+C` |
