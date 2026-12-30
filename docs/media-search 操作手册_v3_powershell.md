# media-search 操作手册_v3_powershell

# media-search 操作手册（Windows PowerShell · 命令校对修正版）

以下为整理后的项目操作文档。本文重点统一了路径变量：**`MS_DATA_DIR` 表示节点数据根目录**，所有脚本路径参数均从该变量派生，避免设置 `MS_DATA_DIR=data-a` 后仍硬编码 `data-a\samples` 造成的不一致。

> 本版本与「Windows CMD 校对修正版」逐节对应，仅把命令层从 CMD 改写为 **Windows PowerShell**（环境变量、目录创建、路径分隔、进程与端口管理、计划任务均按 PowerShell 语法重写）。逻辑层面的 7 处命令错误与参数不一致修正（看门狗人脸参数补全、入库人脸重复说明、计划任务命名与起始目录、Broker 自检补齐、投影同步顺序依赖）全部保留。

---

## 0. 文档说明

### 0.1 适用范围

本文档覆盖：

- 单机单节点模式：初始化、媒体入库、人脸聚类、VLM 标注、审核、投影同步、索引重建、服务启动、看门狗、定时巡检。
- 多节点模式：单机模拟 Node A / Node B，独立数据库与独立数据目录。
- Broker 联邦网关：路由与融合远程节点结果。
- 联邦容灾降级测试。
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
```

加载示例：`. .\Set-NodeEnv.ps1 -NodeId node-standalone -DataDir data`

### 0.3 路径变量约定

统一约定：

| 变量 | 含义 | PowerShell 设置写法 |
|---|---|---|
| `MS_NODE_ID` | 节点标识 | `$env:MS_NODE_ID = 'node-A'` |
| `MS_DATA_DIR` | 节点数据根目录，包含数据库、`samples`、`annot` 等 | `$env:MS_DATA_DIR = 'data-a'` |
| `MS_EMBED_DEVICE` | 嵌入模型设备 | `$env:MS_EMBED_DEVICE = 'cpu'` |
| `VLM_PROVIDERS` | VLM 提供方 | `$env:VLM_PROVIDERS = 'ollama'` |
| `MS_REMOTE_NODES` | Broker 连接的远程节点列表 | `$env:MS_REMOTE_NODES = 'http://127.0.0.1:8001,http://127.0.0.1:8002'` |
| `MS_NODE_TIMEOUT` | Broker 远程节点超时时间，单位秒 | `$env:MS_NODE_TIMEOUT = '120'`（在线搜索建议下调至 10 左右，见「修订说明」附注） |

**重要约定：**

- `MS_DATA_DIR` 是节点数据根目录，不是 `samples` 目录。
- 媒体目录统一写为：`"$env:MS_DATA_DIR\samples"`（也可用 `Join-Path $env:MS_DATA_DIR 'samples'`）。
- VLM 缓存统一写为：`"$env:MS_DATA_DIR\annot\vlm_cache.jsonl"`。
- **PowerShell 中不能用 `set "VAR=value"` 设环境变量**（`set` 是 `Set-Variable` 的别名，只作用于当前作用域，子进程 `python`/`uvicorn` 读不到），必须用 `$env:VAR = 'value'`。
- 不要在同一流程中混用 `$env:MS_DATA_DIR = 'data-a'` 和硬编码 `data-a\samples`。

### 0.4 端口与目录规划

| 角色 | `MS_NODE_ID` | `MS_DATA_DIR` | 端口 | 说明 |
|---|---|---|---|---|
| 单机单节点 | `node-standalone` | `data` | `8000` | 默认单机模式 |
| Node A | `node-A` | `data-a` | `8001` | 联邦节点 A |
| Node B | `node-B` | `data-b` | `8002` | 联邦节点 B |
| Broker | `broker-gateway` | `data-broker` | `8000` | 联邦网关，不加载重型模型 |

> 端口互斥提示：`8000` 同时被「单机单节点」与「Broker」使用，两者**不可同时启动**，否则后启动者报 `address already in use`。若确需并存，请把其中之一改为空闲端口并同步修改 `MS_REMOTE_NODES` 与验收地址。可用 `Get-NetTCPConnection -LocalPort 8000` 检查占用（无输出即未占用）。

---

## 1. 单机单节点模式

### 1.1 设置环境与初始化目录

```powershell
conda activate animatediff
Set-Location -Path 'H:\project\media-search'

$env:MS_NODE_ID      = 'node-standalone'
$env:MS_DATA_DIR     = 'data'
$env:MS_EMBED_DEVICE = 'cpu'
$env:VLM_PROVIDERS   = 'ollama'

New-Item -ItemType Directory -Force -Path "$env:MS_DATA_DIR\samples" | Out-Null
New-Item -ItemType Directory -Force -Path "$env:MS_DATA_DIR\annot"   | Out-Null

python scripts/show_settings.py
```

验收：`show_settings.py` 输出的节点 ID、数据目录等应与当前窗口环境变量一致（可用 `Get-ChildItem Env: | Where-Object Name -match 'MS_|VLM_'` 复核）。

### 1.2 数据库初始化

```powershell
python scripts/init_db.py
```

### 1.3 媒体入库

全量入库，带全局标签，并在入库时一并提取图片与视频人脸（`--faces` 处理图片、`--faces-video` 处理视频帧）：

```powershell
python scripts/ingest_all.py "$env:MS_DATA_DIR\samples" --tags 测试数据 --faces --faces-video
```

若只测试少量文件，使用 `--limit`：

```powershell
python scripts/ingest_all.py "$env:MS_DATA_DIR\samples" --tags 测试数据 --faces --faces-video --limit 10
```

说明：当前 `ingest_all.py` 会处理数据目录下的所有文件、文件符号链接指向的文件、普通子目录下的所有文件，也会处理目录符号链接。加入 `--faces` 后，入库阶段即完成人脸特征提取，无需再单独运行 `ingest_faces.py`（见 1.4）。

### 1.4 人脸入库与身份聚类

> **注意（与 1.3 的分工）**：若已在 1.3 使用 `--faces --faces-video` 一体化入库，本步的 `ingest_faces.py` **可跳过**，避免重复提取；但 `cluster_faces.py` 聚类**仍须执行**（一体化入库只做特征提取，不做聚类）。仅当 1.3 未加 `--faces` 时，才需在此单独运行 `ingest_faces.py`。

单独提取人脸特征并写入 `face_vectors`（`ingest_faces.py` 默认只处理图片，加 `--video` 可处理视频帧；此处视频参数名为 `--video`，与 `ingest_all.py`/`run_watcher.py` 的 `--faces-video` 不同，**两者不可互换**）：

```powershell
python scripts/ingest_faces.py "$env:MS_DATA_DIR\samples" --video
```

执行 DBSCAN 聚类，生成 `person_id`（无论走哪条入库路径，本步都必须执行）：

```powershell
python scripts/cluster_faces.py --eps 0.6 --min-samples 2 --metric cosine
```

### 1.5 VLM 智能标注与审核

调用 Ollama 生成标注建议。必须指定 `--cache`，防止缓存污染：

```powershell
python scripts/annotate_vlm.py --providers ollama --concurrency 3 --model ollama=qwen2.5vl:7b --cache "$env:MS_DATA_DIR\annot\vlm_cache.jsonl"
```

将建议导入数据库：

```powershell
python scripts/annotate_vlm.py --apply --cache "$env:MS_DATA_DIR\annot\vlm_cache.jsonl"
```

批量批准所有 AI 建议，或进入 Web 界面手动审核批准：

```powershell
python scripts/approve_all_ai.py
```

### 1.6 投影同步与索引重建

> **顺序依赖（重要）**：必须先完成审核批准（`approve_all_ai.py` 或 Web 批准），**再**执行投影同步与索引重建。若先 `resync_projection` 后批准，LanceDB 标量列会缺少新增标签与状态，索引等于白建。正确链路：`ingest_all` → `cluster_faces` → `annotate_vlm`（生成）→ `annotate_vlm --apply` → `approve_all_ai` → `resync_projection --apply` → `rebuild_indexes`。

确保 SQLite 中的标签、状态同步到 LanceDB 标量列（须在审核批准之后执行）：

```powershell
python scripts/resync_projection.py --apply
```

重建标量索引，优化查询性能：

```powershell
python scripts/rebuild_indexes.py
```

### 1.7 启动服务与验收

```powershell
uvicorn app.main:app --host 127.0.0.1 --port 8000
```

验收：浏览器访问 `http://127.0.0.1:8000`，确认搜索、审核和资产展示正常。前台运行按 `Ctrl+C` 停止。**启动前确认没有 Broker 占用 `8000`（见 0.4）。**

### 1.8 启动看门狗

另开一个 PowerShell 窗口，设置与节点一致的环境变量后启动（建议直接点源 `Set-NodeEnv.ps1`，保证与服务窗口一致）：

```powershell
conda activate animatediff
Set-Location -Path 'H:\project\media-search'
. .\Set-NodeEnv.ps1 -NodeId node-standalone -DataDir data

# 全自动闭环：入库 → 人脸 → VLM → 自动批准（真正丢进去就能搜）
# PowerShell 续行用反引号 ` ，放在行末、后面不能有空格
python scripts/run_watcher.py "$env:MS_DATA_DIR\samples" --tags 测试数据 `
    --faces --faces-video --annotate --auto-approve --providers ollama
```

基础版不带打标签：

```powershell
python scripts/run_watcher.py "$env:MS_DATA_DIR\samples"
```

基础版带打标签：秒级向量 + 人脸，`--tags` 可为新增数据打一个标签：

```powershell
python scripts/run_watcher.py "$env:MS_DATA_DIR\samples" --tags 测试数据
```

说明：

- 向 `"$env:MS_DATA_DIR\samples"` 添加图片、视频文件后，看门狗会自动触发入库。
- 支持指向图片/视频文件的软链接，支持文件夹软链接，默认支持文件夹递归遍历入库。
- 全自动闭环中 `--faces`（图片人脸）与 `--faces-video`（视频人脸）需成对使用，与 1.3 入库参数保持一致；只写 `--faces-video` 会漏提图片人脸。
- 基础版（不带 `--annotate/--auto-approve`）自动入库后，仍需在 Web 界面审核批准，或执行 `python scripts/approve_all_ai.py` 一键入库新增数据，再按 1.6 顺序同步投影与索引。
- 看门狗窗口与节点服务窗口应使用相同的 `MS_DATA_DIR`（PowerShell 会话变量不跨窗口继承，务必两端都点源同一个 `Set-NodeEnv.ps1`），避免数据目录不一致。

### 1.9 挂定时巡检

PowerShell 下推荐用原生的 `Register-ScheduledTask` 创建计划任务，**需以管理员身份打开 PowerShell**（`RunLevel Highest` + `SYSTEM` 账户）。等价于 CMD 版每 10 分钟运行一次、并在动作内先切到项目根目录（避免起始目录导致相对路径 `data` 解析失败）：

```powershell
$action    = New-ScheduledTaskAction -Execute 'cmd.exe' `
    -Argument '/c cd /d H:\project\media-search && scripts\sweep.bat data node-standalone'
$trigger   = New-ScheduledTaskTrigger -Once -At (Get-Date) `
    -RepetitionInterval (New-TimeSpan -Minutes 10) `
    -RepetitionDuration ([TimeSpan]::MaxValue)
$principal = New-ScheduledTaskPrincipal -UserId 'SYSTEM' -LogonType ServiceAccount -RunLevel Highest

Register-ScheduledTask -TaskName 'MediaSearch-Sweep' `
    -Action $action -Trigger $trigger -Principal $principal -Force
```

> 说明：`sweep.bat` 是批处理脚本，故动作仍用 `cmd.exe /c` 调起最稳妥；`-RepetitionDuration ([TimeSpan]::MaxValue)` 在个别旧版 PowerShell 上有兼容问题，如遇报错可改为 `-RepetitionDuration (New-TimeSpan -Days 3650)`。

### 1.10 手动标注工具

手动标注工具为（需在已设置 `$env:MS_DATA_DIR` 的节点窗口内运行，与节点服务保持同一数据目录）：

```powershell
python scripts/p1_label_server.py
```

考虑到人工标注工作量大、易受个人主观影响，推荐优先使用 AI 自动标注流程。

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
    --faces --faces-video --annotate --auto-approve --providers ollama
```

Node B 看门狗，另开窗口：

```powershell
conda activate animatediff
Set-Location -Path 'H:\project\media-search'
. .\Set-NodeEnv.ps1 -NodeId node-B -DataDir data-b

python scripts/run_watcher.py "$env:MS_DATA_DIR\samples" --tags NodeB `
    --faces --faces-video --annotate --auto-approve --providers ollama
```

说明：`uvicorn` 启动后窗口会被服务占用，看门狗应另开窗口启动（对应窗口分配表 4、5）。

### 2.4 挂定时巡检

以**管理员身份**打开 PowerShell 执行；与 1.9 同理，在动作内先 `cd /d` 到项目根目录：

```powershell
$principal = New-ScheduledTaskPrincipal -UserId 'SYSTEM' -LogonType ServiceAccount -RunLevel Highest

$actA  = New-ScheduledTaskAction -Execute 'cmd.exe' -Argument '/c cd /d H:\project\media-search && scripts\sweep.bat data-a node-A'
$trgA  = New-ScheduledTaskTrigger -Once -At (Get-Date) -RepetitionInterval (New-TimeSpan -Minutes 10) -RepetitionDuration ([TimeSpan]::MaxValue)
Register-ScheduledTask -TaskName 'MediaSearch-Sweep-A' -Action $actA -Trigger $trgA -Principal $principal -Force

$actB  = New-ScheduledTaskAction -Execute 'cmd.exe' -Argument '/c cd /d H:\project\media-search && scripts\sweep.bat data-b node-B'
$trgB  = New-ScheduledTaskTrigger -Once -At (Get-Date) -RepetitionInterval (New-TimeSpan -Minutes 10) -RepetitionDuration ([TimeSpan]::MaxValue)
Register-ScheduledTask -TaskName 'MediaSearch-Sweep-B' -Action $actB -Trigger $trgB -Principal $principal -Force
```

---

## 3. 启动 Broker 联邦网关（窗口 3）

Broker 只负责路由和融合，不需要加载沉重的 SigLIP2 和 InsightFace 模型。通过设置 `MS_REMOTE_NODES` 自动进入网关瘦身模式。

```powershell
conda activate animatediff
Set-Location -Path 'H:\project\media-search'

$env:MS_NODE_ID      = 'broker-gateway'
$env:MS_DATA_DIR     = 'data-broker'
$env:MS_REMOTE_NODES = 'http://127.0.0.1:8001,http://127.0.0.1:8002'
$env:MS_NODE_TIMEOUT = '120'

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

---

## 4. 联邦容灾降级测试

1. 访问 `http://127.0.0.1:8000` 进行搜索，结果应混合来自 Node A 和 Node B 的资产。
2. 在**窗口 1（Node A 服务）** 按 `Ctrl+C` 关闭 Node A。
3. 再次在 Broker `http://127.0.0.1:8000` 搜索。
4. 系统应在 `MS_NODE_TIMEOUT` 时间内返回 Node B 的结果，且 Broker 不崩溃。

说明：超时时间由 `MS_NODE_TIMEOUT` 控制，示例为 120 秒。若超时后未返回 Node B 结果，请检查 Node B 是否运行、`MS_REMOTE_NODES` 是否配置正确。若 Broker 对远程节点为串行请求，最坏耗时会随节点数叠加，建议下调超时并实现为并发请求。

---

## 5. 已知问题与改进建议

### 5.1 目录符号链接支持

当前现象（该版本已解决）：

- `scripts/ingest_all.py` 会处理数据目录下的所有文件、文件符号链接指向的文件、普通子目录下的所有文件，也会处理目录符号链接。
- `scripts/run_watcher.py` 会处理数据目录下的所有文件、文件符号链接指向的文件、普通子目录下的所有文件，也会处理目录符号链接。

影响（已解决）：

- 导入外部数据目录时不便，无法通过目录符号链接挂载外部媒体目录。

建议（已解决）：

- 在遍历逻辑中支持跟随目录符号链接。
- 增加环路检测，避免符号链接循环导致无限递归。
- 增加最大遍历深度、排除目录、白名单目录等配置。
- 看门狗与入库脚本保持一致的符号链接处理策略。

### 5.2 路径参数一致性

本版文档已统一：

- 所有节点先设置 `$env:MS_DATA_DIR`。
- 所有脚本路径参数使用 `"$env:MS_DATA_DIR\samples"`、`"$env:MS_DATA_DIR\annot\vlm_cache.jsonl"`。
- 不再在设置 `MS_DATA_DIR=data-a` 后硬编码 `data-a\samples`。

后续建议脚本层面进一步支持：

- 默认从 `MS_DATA_DIR` 推导 `samples` 和 `annot` 路径。
- 或提供统一的 `--data-root` 参数，减少手工传参导致的不一致。

### 5.3 看门狗环境变量一致性

看门狗窗口建议与对应节点服务窗口使用相同的：

- `MS_NODE_ID`
- `MS_DATA_DIR`
- `MS_EMBED_DEVICE`
- `VLM_PROVIDERS`

至少必须保证 `MS_DATA_DIR` 一致，否则看门狗监听目录与节点数据库目录可能不匹配。**PowerShell 变量不跨窗口继承**，两端务必点源同一份 `Set-NodeEnv.ps1`。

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
| 人脸开关（入库/看门狗） | `ingest_all.py`/`run_watcher.py` 用 `--faces --faces-video` 成对 | 只写 `--faces-video` 漏提图片人脸 |
| 人脸开关（独立脚本） | `ingest_faces.py` 用 `--video` | 误写成 `--faces-video`（参数名不可跨脚本互换） |
| 投影同步/索引重建时机 | 在 `approve_all_ai` 之后执行 | 在审核批准之前执行 |
| 计划任务命令 | `Register-ScheduledTask`，动作 `/c cd /d <项目根> && scripts\sweep.bat ...` | 动作内用相对路径且无 `cd`，起始目录非项目根导致失败 |
| 单机与 Broker 共存 | 二选一，或换端口 | 同时占用 `8000` |
| Broker 数据目录 | `$env:MS_DATA_DIR = 'data-broker'` 后用 `"$env:MS_DATA_DIR"` | 硬编码 `data-broker` |

### 6.2 CMD → PowerShell 对照表

| CMD | PowerShell |
|---|---|
| `set "VAR=value"` | `$env:VAR = 'value'` |
| `cd /d H:\path` | `Set-Location -Path 'H:\path'` |
| `if not exist "d" mkdir "d"` | `New-Item -ItemType Directory -Force -Path "d"` |
| `echo %VAR%` | `echo $env:VAR` |
| 行末续行符 `^` | 行末反引号 `` ` ``（后面不能有空格） |
| `A && B` | PS 5.1 不支持 `&&`，改用 `A; B` 或 `if ($?) { B }`；PS 7 支持 `A && B` |
| `netstat -ano \| findstr :8000` | `Get-NetTCPConnection -LocalPort 8000` |
| `schtasks /create ...` | `Register-ScheduledTask ...` |
| `REM 注释` | `# 注释` |
| 停服务 `Ctrl+C` | 同为 `Ctrl+C` |

---

## 修订说明

本版本相对「Windows CMD 校对修正版」只替换命令层（CMD → PowerShell），逻辑层面的 7 处修正完整保留：

- **E1 / E2**：1.8 全自动看门狗命令、2.3 Node A/B 看门狗命令原先只写 `--faces-video`，与 1.3 / 2.1 / 2.2 的 `--faces --faces-video` 成对用法不一致，会漏提图片人脸——统一补为 `--faces --faces-video`。
- **E3**：1.3 `ingest_all.py --faces` 已一体化提人脸，与 1.4 的 `ingest_faces.py --video` 功能重叠——在 1.4 及 2.1 / 2.2 注明「一体化入库时 `ingest_faces.py` 可跳过，`cluster_faces.py` 仍须执行」，消除重复提取矛盾。
- **E4**：计划任务名与项目名 media-search 统一为 `MediaSearch-Sweep*`。
- **E5**：计划任务在动作内先 `cd /d` 到项目根目录，避免起始目录非项目根导致相对路径 `data` 解析失败；PowerShell 版改用原生 `Register-ScheduledTask`，并注明 `SYSTEM` 账户需管理员权限。
- **E6**：第 3 节 Broker 补 `show_settings.py` 变量自检，与其它角色流程对称。
- **E7**：1.6 明确「先审核批准、后投影同步/索引重建」的顺序依赖，并在 6 节检查表保留对应行。

另附取值建议（未强制改动）：`MS_NODE_TIMEOUT` 全文三处一致为 `120` 秒，无"不一致"，但在线搜索场景偏大，可考虑下调至约 10 秒。

---

以上文档已统一路径变量、PowerShell 命令格式、端口规划、节点流程、人脸参数与计划任务写法，可直接作为项目操作手册使用。
