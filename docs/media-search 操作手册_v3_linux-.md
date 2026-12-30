# V3-

# media-search 操作手册（Linux · 命令校对修正版）

以下为整理后的项目操作文档。本文重点统一了路径变量：**`MS_DATA_DIR` 表示节点数据根目录**，所有脚本路径参数均从该变量派生，避免 `export MS_DATA_DIR=data-a` 后仍硬编码 `data-a/samples` 造成的不一致。

> 本版本与「Windows CMD 校对修正版」逐节对应，仅把命令层从 CMD 改写为 **Linux bash**（环境变量、目录创建、路径分隔、进程与端口管理、定时任务均按 bash 语法重写）。逻辑层面的 7 处命令错误与参数不一致修正（看门狗人脸参数补全、入库人脸重复说明、定时任务命名与起始目录、Broker 自检补齐、投影同步顺序依赖）全部保留。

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

- 操作系统：Linux（Ubuntu 20.04+/CentOS 8+ 等）；Shell：`bash`。
- Conda 环境：`animatediff`。首次需执行 `conda init bash` 并重开终端（或 `source ~/.bashrc`），否则 `conda activate` 不可用。
- 项目根目录：Linux 下无 Windows 的 `H:` 盘，请替换为实际路径，例如 `~/project/media-search`；若在 WSL 中访问 Windows 盘则为 `/mnt/h/project/media-search`。下文统一用 `~/project/media-search`。
- 所有命令默认在项目根目录执行。
- **Shell 环境变量是会话级的**，关闭终端即失效，且不跨终端继承。每个新终端都要重新执行：

```bash
conda activate animatediff
cd ~/project/media-search
```

并重新设置该终端所需的环境变量。

- 推荐把变量固化成 `env.sh`，用 `source` 加载：

```bash
# env.sh
export MS_NODE_ID="${MS_NODE_ID:-node-standalone}"
export MS_DATA_DIR="${MS_DATA_DIR:-data}"
export MS_EMBED_DEVICE="${MS_EMBED_DEVICE:-cpu}"
export VLM_PROVIDERS="${VLM_PROVIDERS:-ollama}"
```

加载：`source env.sh`（如需覆盖默认值，可在 source 前先 `export MS_NODE_ID=node-A MS_DATA_DIR=data-a`，或直接编辑该文件）。

### 0.3 路径变量约定

统一约定：

| 变量 | 含义 | Linux 设置写法 |
|---|---|---|
| `MS_NODE_ID` | 节点标识 | `export MS_NODE_ID=node-A` |
| `MS_DATA_DIR` | 节点数据根目录，包含数据库、`samples`、`annot` 等 | `export MS_DATA_DIR=data-a` |
| `MS_EMBED_DEVICE` | 嵌入模型设备 | `export MS_EMBED_DEVICE=cpu` |
| `VLM_PROVIDERS` | VLM 提供方 | `export VLM_PROVIDERS=ollama` |
| `MS_REMOTE_NODES` | Broker 连接的远程节点列表 | `export MS_REMOTE_NODES=http://127.0.0.1:8001,http://127.0.0.1:8002` |
| `MS_NODE_TIMEOUT` | Broker 远程节点超时时间，单位秒 | `export MS_NODE_TIMEOUT=120`（在线搜索建议下调至 10 左右，见「修订说明」附注） |

**重要约定：**

- `MS_DATA_DIR` 是节点数据根目录，不是 `samples` 目录。
- 媒体目录统一写为：`"$MS_DATA_DIR/samples"`（**正斜杠 `/`**，不要用 `\`）。
- VLM 缓存统一写为：`"$MS_DATA_DIR/annot/vlm_cache.jsonl"`。
- **变量必须用 `export` 导出**，否则子进程（`python`、`uvicorn`、cron 调起的脚本）读不到。
- 不要在 `export MS_DATA_DIR=data-a` 后硬编码 `data-a/samples`。
- 若代码内部用 `os.path.join`，Linux 下自动使用 `/`；从 Windows 迁移过来的脚本/配置注意路径分隔符与换行符（应为 LF，必要时 `dos2unix` 转换）。

### 0.4 端口与目录规划

| 角色 | `MS_NODE_ID` | `MS_DATA_DIR` | 端口 | 说明 |
|---|---|---|---|---|
| 单机单节点 | `node-standalone` | `data` | `8000` | 默认单机模式 |
| Node A | `node-A` | `data-a` | `8001` | 联邦节点 A |
| Node B | `node-B` | `data-b` | `8002` | 联邦节点 B |
| Broker | `broker-gateway` | `data-broker` | `8000` | 联邦网关，不加载重型模型 |

> 端口互斥提示：`8000` 同时被「单机单节点」与「Broker」使用，两者**不可同时启动**，否则后启动者报 `Address already in use`。若确需并存，请把其中之一改为空闲端口并同步修改 `MS_REMOTE_NODES` 与验收地址。可用 `ss -lntp | grep :8000` 或 `lsof -i :8000` 检查占用（无输出即未占用）。

---

## 1. 单机单节点模式

### 1.1 设置环境与初始化目录

```bash
conda activate animatediff
cd ~/project/media-search

export MS_NODE_ID=node-standalone
export MS_DATA_DIR=data
export MS_EMBED_DEVICE=cpu
export VLM_PROVIDERS=ollama

mkdir -p "$MS_DATA_DIR/samples"
mkdir -p "$MS_DATA_DIR/annot"

python scripts/show_settings.py
```

验收：`show_settings.py` 输出的节点 ID、数据目录等应与当前终端环境变量一致（可用 `env | grep -E 'MS_|VLM_'` 复核）。

> 若系统仅有 `python3`，把后续所有 `python` 换成 `python3`，或 `alias python=python3`。

### 1.2 数据库初始化

```bash
python scripts/init_db.py
```

### 1.3 媒体入库

全量入库，带全局标签，并在入库时一并提取图片与视频人脸（`--faces` 处理图片、`--faces-video` 处理视频帧）：

```bash
python scripts/ingest_all.py "$MS_DATA_DIR/samples" --tags 测试数据 --faces --faces-video
```

若只测试少量文件，使用 `--limit`：

```bash
python scripts/ingest_all.py "$MS_DATA_DIR/samples" --tags 测试数据 --faces --faces-video --limit 10
```

说明：当前 `ingest_all.py` 会处理数据目录下的所有文件、文件符号链接指向的文件、普通子目录下的所有文件，也会处理目录符号链接（Linux 下 `ln -s /external/dir data/samples/ext` 这类目录软链接同样会被遍历到）。加入 `--faces` 后，入库阶段即完成人脸特征提取，无需再单独运行 `ingest_faces.py`（见 1.4）。

### 1.4 人脸入库与身份聚类

> **注意（与 1.3 的分工）**：若已在 1.3 使用 `--faces --faces-video` 一体化入库，本步的 `ingest_faces.py` **可跳过**，避免重复提取；但 `cluster_faces.py` 聚类**仍须执行**（一体化入库只做特征提取，不做聚类）。仅当 1.3 未加 `--faces` 时，才需在此单独运行 `ingest_faces.py`。

单独提取人脸特征并写入 `face_vectors`（`ingest_faces.py` 默认只处理图片，加 `--video` 可处理视频帧；此处视频参数名为 `--video`，与 `ingest_all.py`/`run_watcher.py` 的 `--faces-video` 不同，**两者不可互换**）：

```bash
python scripts/ingest_faces.py "$MS_DATA_DIR/samples" --video
```

执行 DBSCAN 聚类，生成 `person_id`（无论走哪条入库路径，本步都必须执行）：

```bash
python scripts/cluster_faces.py --eps 0.6 --min-samples 2 --metric cosine
```

### 1.5 VLM 智能标注与审核

调用 Ollama 生成标注建议。必须指定 `--cache`，防止缓存污染：

```bash
python scripts/annotate_vlm.py --providers ollama --concurrency 3 --model ollama=qwen2.5vl:7b --cache "$MS_DATA_DIR/annot/vlm_cache.jsonl"
```

将建议导入数据库：

```bash
python scripts/annotate_vlm.py --apply --cache "$MS_DATA_DIR/annot/vlm_cache.jsonl"
```

批量批准所有 AI 建议，或进入 Web 界面手动审核批准：

```bash
python scripts/approve_all_ai.py
```

### 1.6 投影同步与索引重建

> **顺序依赖（重要）**：必须先完成审核批准（`approve_all_ai.py` 或 Web 批准），**再**执行投影同步与索引重建。若先 `resync_projection` 后批准，LanceDB 标量列会缺少新增标签与状态，索引等于白建。正确链路：`ingest_all` → `cluster_faces` → `annotate_vlm`（生成）→ `annotate_vlm --apply` → `approve_all_ai` → `resync_projection --apply` → `rebuild_indexes`。

确保 SQLite 中的标签、状态同步到 LanceDB 标量列（须在审核批准之后执行）：

```bash
python scripts/resync_projection.py --apply
```

重建标量索引，优化查询性能：

```bash
python scripts/rebuild_indexes.py
```

### 1.7 启动服务与验收

```bash
uvicorn app.main:app --host 127.0.0.1 --port 8000
```

验收：浏览器访问 `http://127.0.0.1:8000`，确认搜索、审核和资产展示正常。前台运行按 `Ctrl+C` 停止；如需后台运行可用：

```bash
nohup uvicorn app.main:app --host 127.0.0.1 --port 8000 > uvicorn.log 2>&1 &
# 查 PID：pgrep -f "uvicorn app.main"；停止：kill <PID>
```

**启动前确认没有 Broker 占用 `8000`（见 0.4）。**

### 1.8 启动看门狗

另开一个终端，设置与节点一致的环境变量后启动：

```bash
conda activate animatediff
cd ~/project/media-search

export MS_NODE_ID=node-standalone
export MS_DATA_DIR=data
export MS_EMBED_DEVICE=cpu
export VLM_PROVIDERS=ollama

# 全自动闭环：入库 → 人脸 → VLM → 自动批准（真正丢进去就能搜）
# bash 续行用反斜杠 \ ，放在行末、后面不能有空格
python scripts/run_watcher.py "$MS_DATA_DIR/samples" --tags 测试数据 \
    --faces --faces-video --annotate --auto-approve --providers ollama
```

基础版不带打标签：

```bash
python scripts/run_watcher.py "$MS_DATA_DIR/samples"
```

基础版带打标签：秒级向量 + 人脸，`--tags` 可为新增数据打一个标签：

```bash
python scripts/run_watcher.py "$MS_DATA_DIR/samples" --tags 测试数据
```

说明：

- 向 `"$MS_DATA_DIR/samples"` 添加图片、视频文件后，看门狗会自动触发入库。
- 支持指向图片/视频文件的软链接，支持文件夹软链接，默认支持文件夹递归遍历入库。
- 全自动闭环中 `--faces`（图片人脸）与 `--faces-video`（视频人脸）需成对使用，与 1.3 入库参数保持一致；只写 `--faces-video` 会漏提图片人脸。
- 基础版（不带 `--annotate/--auto-approve`）自动入库后，仍需在 Web 界面审核批准，或执行 `python scripts/approve_all_ai.py` 一键入库新增数据，再按 1.6 顺序同步投影与索引。
- 看门狗终端与节点服务终端应使用相同的 `MS_DATA_DIR`，避免数据目录不一致。
- Linux 下大量文件监听可能触发 inotify 上限，必要时提高：`sudo sysctl -w fs.inotify.max_user_watches=524288`（持久化写入 `/etc/sysctl.conf` 后 `sudo sysctl -p`）。

### 1.9 挂定时巡检

Linux 下用 `cron` 实现每 10 分钟巡检。先确认巡检脚本：CMD 版为 `scripts/sweep.bat`，Linux 需使用对应的 shell 脚本（下文记作 `scripts/sweep.sh`；若仓库无 `.sh` 版本，请改用等价调用方式）。用 `crontab -e` 追加下面一行（注意 cron **不会继承当前终端的环境变量**，需在命令里显式 `cd` 到项目根并设好变量；conda 环境用绝对路径的 python/激活脚本）：

```cron
*/10 * * * * cd /home/USER/project/media-search && source ~/miniconda3/etc/profile.d/conda.sh && conda activate animatediff && MS_DATA_DIR=data MS_NODE_ID=node-standalone bash scripts/sweep.sh data node-standalone >> /home/USER/mediasearch-sweep.log 2>&1
```

> 说明：
> - 把 `USER` 替换为实际用户名，`~/miniconda3` 替换为实际 conda 安装路径（`conda info --base` 可查）。
> - cron 起始目录不是项目根，故命令内**先 `cd` 再执行**，与 CMD 版在 `/tr` 内先 `cd /d` 同理，避免相对路径 `data` 解析失败。
> - 若希望以 root/SYSTEM 等价的方式统一调度，也可改用 systemd timer（`OnUnitActiveSec=10min`），本手册以 cron 为主。

### 1.10 手动标注工具

手动标注工具为（需在已 `export MS_DATA_DIR=...` 的节点终端内运行，与节点服务保持同一数据目录）：

```bash
python scripts/p1_label_server.py
```

考虑到人工标注工作量大、易受个人主观影响，推荐优先使用 AI 自动标注流程。

---

## 2. 多节点模式

使用单机模拟两个节点 A 和 B。每个节点使用独立数据库和独立数据目录。每个节点启动流程可参考"单机单节点模式"，但必须使用各自的 `MS_DATA_DIR`。

**终端分配表（便于容灾测试时准确定位，建议配合 `tmux`/`screen` 分窗，会话名与编号一致）：**

| 终端 | 用途 | 端口 | `MS_DATA_DIR` |
|---|---|---|---|
| 终端 1 | Node A 服务 | 8001 | `data-a` |
| 终端 2 | Node B 服务 | 8002 | `data-b` |
| 终端 3 | Broker 网关 | 8000 | `data-broker` |
| 终端 4 | Node A 看门狗 | — | `data-a` |
| 终端 5 | Node B 看门狗 | — | `data-b` |

### 2.1 Node A 初始化与启动（终端 1）

```bash
conda activate animatediff
cd ~/project/media-search

export MS_NODE_ID=node-A
export MS_DATA_DIR=data-a
export MS_EMBED_DEVICE=cpu
export VLM_PROVIDERS=ollama

mkdir -p "$MS_DATA_DIR/samples" "$MS_DATA_DIR/annot"

python scripts/show_settings.py

python scripts/init_db.py
python scripts/ingest_all.py "$MS_DATA_DIR/samples" --tags NodeA --faces --faces-video
# 已用 --faces 一体化入库，ingest_faces.py 可跳过；cluster_faces.py 仍须执行
python scripts/cluster_faces.py --eps 0.6 --min-samples 2 --metric cosine
python scripts/annotate_vlm.py --providers ollama --concurrency 3 --model ollama=qwen2.5vl:7b --cache "$MS_DATA_DIR/annot/vlm_cache.jsonl"
python scripts/annotate_vlm.py --apply --cache "$MS_DATA_DIR/annot/vlm_cache.jsonl"
python scripts/approve_all_ai.py
python scripts/resync_projection.py --apply
python scripts/rebuild_indexes.py

uvicorn app.main:app --host 127.0.0.1 --port 8001
```

### 2.2 Node B 初始化与启动（终端 2）

```bash
conda activate animatediff
cd ~/project/media-search

export MS_NODE_ID=node-B
export MS_DATA_DIR=data-b
export MS_EMBED_DEVICE=cpu
export VLM_PROVIDERS=ollama

mkdir -p "$MS_DATA_DIR/samples" "$MS_DATA_DIR/annot"

python scripts/show_settings.py

python scripts/init_db.py
python scripts/ingest_all.py "$MS_DATA_DIR/samples" --tags NodeB --faces --faces-video
# 已用 --faces 一体化入库，ingest_faces.py 可跳过；cluster_faces.py 仍须执行
python scripts/cluster_faces.py --eps 0.6 --min-samples 2 --metric cosine
python scripts/annotate_vlm.py --providers ollama --concurrency 3 --model ollama=qwen2.5vl:7b --cache "$MS_DATA_DIR/annot/vlm_cache.jsonl"
python scripts/annotate_vlm.py --apply --cache "$MS_DATA_DIR/annot/vlm_cache.jsonl"
python scripts/approve_all_ai.py
python scripts/resync_projection.py --apply
python scripts/rebuild_indexes.py

uvicorn app.main:app --host 127.0.0.1 --port 8002
```

### 2.3 启动节点看门狗（可选，终端 4 / 终端 5）

Node A 看门狗，另开终端：

```bash
conda activate animatediff
cd ~/project/media-search

export MS_NODE_ID=node-A MS_DATA_DIR=data-a MS_EMBED_DEVICE=cpu VLM_PROVIDERS=ollama

python scripts/run_watcher.py "$MS_DATA_DIR/samples" --tags NodeA \
    --faces --faces-video --annotate --auto-approve --providers ollama
```

Node B 看门狗，另开终端：

```bash
conda activate animatediff
cd ~/project/media-search

export MS_NODE_ID=node-B MS_DATA_DIR=data-b MS_EMBED_DEVICE=cpu VLM_PROVIDERS=ollama

python scripts/run_watcher.py "$MS_DATA_DIR/samples" --tags NodeB \
    --faces --faces-video --annotate --auto-approve --providers ollama
```

说明：`uvicorn` 启动后终端会被服务占用，看门狗应另开终端启动（对应终端分配表 4、5）。

### 2.4 挂定时巡检

用 `crontab -e` 追加 Node A / Node B 两条巡检（同样在命令内先 `cd` 到项目根并设好变量）：

```cron
*/10 * * * * cd /home/USER/project/media-search && source ~/miniconda3/etc/profile.d/conda.sh && conda activate animatediff && MS_DATA_DIR=data-a MS_NODE_ID=node-A bash scripts/sweep.sh data-a node-A >> /home/USER/mediasearch-sweep-a.log 2>&1
*/10 * * * * cd /home/USER/project/media-search && source ~/miniconda3/etc/profile.d/conda.sh && conda activate animatediff && MS_DATA_DIR=data-b MS_NODE_ID=node-B bash scripts/sweep.sh data-b node-B >> /home/USER/mediasearch-sweep-b.log 2>&1
```

---

## 3. 启动 Broker 联邦网关（终端 3）

Broker 只负责路由和融合，不需要加载沉重的 SigLIP2 和 InsightFace 模型。通过设置 `MS_REMOTE_NODES` 自动进入网关瘦身模式。

```bash
conda activate animatediff
cd ~/project/media-search

export MS_NODE_ID=broker-gateway
export MS_DATA_DIR=data-broker
export MS_REMOTE_NODES=http://127.0.0.1:8001,http://127.0.0.1:8002
export MS_NODE_TIMEOUT=120

mkdir -p "$MS_DATA_DIR"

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
2. 在**终端 1（Node A 服务）** 按 `Ctrl+C` 关闭 Node A（若后台运行则 `kill <PID>`）。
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

- 所有节点先 `export MS_DATA_DIR`。
- 所有脚本路径参数使用 `"$MS_DATA_DIR/samples"`、`"$MS_DATA_DIR/annot/vlm_cache.jsonl"`。
- 不再在 `export MS_DATA_DIR=data-a` 后硬编码 `data-a/samples`。

后续建议脚本层面进一步支持：

- 默认从 `MS_DATA_DIR` 推导 `samples` 和 `annot` 路径。
- 或提供统一的 `--data-root` 参数，减少手工传参导致的不一致。

### 5.3 看门狗环境变量一致性

看门狗终端建议与对应节点服务终端使用相同的：

- `MS_NODE_ID`
- `MS_DATA_DIR`
- `MS_EMBED_DEVICE`
- `VLM_PROVIDERS`

至少必须保证 `MS_DATA_DIR` 一致，否则看门狗监听目录与节点数据库目录可能不匹配。**Shell 变量不跨终端继承**，两端务必 `source env.sh` 或使用同一套 `export`。

---

## 6. 附录：命令一致性检查表

| 操作 | 统一写法 | 禁止/不推荐写法 |
|---|---|---|
| 设置环境变量 | `export MS_DATA_DIR=data-a` | `set "MS_DATA_DIR=data-a"`（CMD 写法） |
| 设置数据根目录 | `export MS_DATA_DIR=data-a` | 设置后仍硬编码 `data-a/samples` |
| 媒体入库目录 | `"$MS_DATA_DIR/samples"` | `data/samples`、`data-a/samples`、`$MS_DATA_DIR\samples` |
| VLM 缓存路径 | `"$MS_DATA_DIR/annot/vlm_cache.jsonl"` | `data/annot/vlm_cache.jsonl` |
| 创建样本目录 | `mkdir -p "$MS_DATA_DIR/samples"` | 只创建 `data/samples` |
| 切换目录 | `cd ~/project/media-search` | `cd /d H:\project\media-search` |
| 人脸开关（入库/看门狗） | `ingest_all.py`/`run_watcher.py` 用 `--faces --faces-video` 成对 | 只写 `--faces-video` 漏提图片人脸 |
| 人脸开关（独立脚本） | `ingest_faces.py` 用 `--video` | 误写成 `--faces-video`（参数名不可跨脚本互换） |
| 投影同步/索引重建时机 | 在 `approve_all_ai` 之后执行 | 在审核批准之前执行 |
| 定时任务命令 | cron 行内先 `cd <项目根> && export 变量 ... && bash scripts/sweep.sh ...` | 直接写相对路径 `data`、无 `cd`，cron 起始目录非项目根导致失败 |
| 单机与 Broker 共存 | 二选一，或换端口 | 同时占用 `8000` |
| Broker 数据目录 | `export MS_DATA_DIR=data-broker` 后用 `"$MS_DATA_DIR"` | 硬编码 `data-broker` |

### 6.2 CMD → Linux 对照表

| CMD | Linux (bash) |
|---|---|
| `set "VAR=value"` | `export VAR=value` |
| `cd /d H:\path` | `cd ~/path`（盘符路径需重新映射） |
| `if not exist "d" mkdir "d"` | `mkdir -p "d"` |
| `echo %VAR%` | `echo "$VAR"` |
| 行末续行符 `^` | 行末反斜杠 `\`（后面不能有空格） |
| `netstat -ano \| findstr :8000` | `ss -lntp \| grep :8000` 或 `lsof -i :8000` |
| `schtasks /create ...` | `crontab -e` 追加 cron 行，或 systemd timer |
| `REM 注释` | `# 注释` |
| 停服务 `Ctrl+C` | `Ctrl+C`；后台运行用 `kill <PID>`（`pgrep -f` 查 PID） |
| 路径分隔符 `\` | `/` |
| 换行符 CRLF | LF（迁移后必要时 `dos2unix`） |

---

## 修订说明

本版本相对「Windows CMD 校对修正版」只替换命令层（CMD → Linux bash），逻辑层面的 7 处修正完整保留：

- **E1 / E2**：1.8 全自动看门狗命令、2.3 Node A/B 看门狗命令原先只写 `--faces-video`，与 1.3 / 2.1 / 2.2 的 `--faces --faces-video` 成对用法不一致，会漏提图片人脸——统一补为 `--faces --faces-video`。
- **E3**：1.3 `ingest_all.py --faces` 已一体化提人脸，与 1.4 的 `ingest_faces.py --video` 功能重叠——在 1.4 及 2.1 / 2.2 注明「一体化入库时 `ingest_faces.py` 可跳过，`cluster_faces.py` 仍须执行」，消除重复提取矛盾。
- **E4**：定时任务命名与项目名 media-search 统一（日志/任务名沿用 `mediasearch-sweep*`）。
- **E5**：CMD 版计划任务在 `/tr` 内先 `cd /d` 到项目根目录；Linux 版对应改为 cron 行内先 `cd <项目根>` 再执行，并显式设好 conda 环境与 `MS_*` 变量（cron 不继承终端环境），避免相对路径 `data` 解析失败。同时点明 `sweep.bat` 在 Linux 下需替换为对应的 shell 脚本（`sweep.sh`）。
- **E6**：第 3 节 Broker 补 `show_settings.py` 变量自检，与其它角色流程对称。
- **E7**：1.6 明确「先审核批准、后投影同步/索引重建」的顺序依赖，并在 6 节检查表保留对应行。

另附取值建议（未强制改动）：`MS_NODE_TIMEOUT` 全文三处一致为 `120` 秒，无"不一致"，但在线搜索场景偏大，可考虑下调至约 10 秒。

---

以上文档已统一路径变量、Linux 命令格式、端口规划、节点流程、人脸参数与定时任务写法，可直接作为项目操作手册使用。
