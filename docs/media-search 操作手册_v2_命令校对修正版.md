# media-search 操作手册_v2-linux

# media-search 操作手册（修订版）

> 本版本在第 1 轮检查报告基础上，将 P1-P6 六处修订直接补入正文：端口互斥提示、超时取值与并发说明、入库-批准-投影同步的先后依赖、Broker 验收自检、统一窗口分配表、手动标注工具的环境说明。各处修订以「【修订 Px】」标注，便于对照。

## 0. 文档说明

### 0.1 适用范围

本文档覆盖：

- 单机单节点模式：初始化、媒体入库、人脸聚类、VLM 标注、审核、投影同步、索引重建、服务启动、看门狗。
- 多节点模式：单机模拟 Node A / Node B，独立数据库与独立数据目录。
- Broker 联邦网关：路由与融合远程节点结果。
- 联邦容灾降级测试。
- 当前已知问题与改进建议。

### 0.2 执行环境约定

- 操作系统：Windows CMD。
- Conda 环境：`animatediff`。
- 项目根目录：`H:\project\media-search`。如实际路径不同，请替换。
- 所有命令默认在项目根目录执行。
- 每个新开的 CMD 窗口都必须重新执行：

```bat
conda activate animatediff
cd /d H:\project\media-search
```

并重新设置该窗口所需的环境变量。

### 0.3 路径变量约定

统一约定：

| 变量 | 含义 | 示例 |
|---|---|---|
| `MS_NODE_ID` | 节点标识 | `node-standalone`、`node-A`、`node-B`、`broker-gateway` |
| `MS_DATA_DIR` | 节点数据根目录，包含数据库、`samples`、`annot` 等 | `data`、`data-a`、`data-b`、`data-broker` |
| `MS_EMBED_DEVICE` | 嵌入模型设备 | `cpu` |
| `VLM_PROVIDERS` | VLM 提供方 | `ollama` |
| `MS_REMOTE_NODES` | Broker 连接的远程节点列表 | `http://127.0.0.1:8001,http://127.0.0.1:8002` |
| `MS_NODE_TIMEOUT` | Broker 远程节点超时时间，单位秒 | `10` |

> 【修订 P2：超时取值】`MS_NODE_TIMEOUT` 示例值由原来的 `120` 调整为 `10`。在线搜索场景下 120 秒的降级等待不可接受，与第 3 节「秒级启动 / 网关轻量化」取向冲突。10 秒为远程节点「连接 + 读取」的总等待上限，可按实际网络与节点负载上下微调。
>
> 重要前提：Broker 对 `MS_REMOTE_NODES` 中的多个远程节点应为并发请求而非串行等待。若为并发，单节点宕机时最坏等待时间约等于 `MS_NODE_TIMEOUT`；若当前实现为串行，最坏耗时会按节点数叠加（如 2 节点 x 10 秒 = 20 秒），需在脚本层面确认并发模型（详见 5.4）。
>
> 如需更精细控制，建议后续区分「连接超时」（TCP 建连，建议 3-5 秒）与「读取超时」（首字节/完整响应，建议 10-30 秒），避免建连失败被读取超时拖满。

**重要约定：**

- `MS_DATA_DIR` 是节点数据根目录，不是 `samples` 目录。
- 媒体目录统一写为：`"%MS_DATA_DIR%\samples"`。
- VLM 缓存统一写为：`"%MS_DATA_DIR%\annot\vlm_cache.jsonl"`。
- Windows CMD 中推荐使用 `set "VAR=value"` 形式，路径含空格时用双引号包裹。
- 不要在同一流程中混用 `MS_DATA_DIR=data-a` 和硬编码 `data-a\samples`。

### 0.4 端口与目录规划

| 角色 | `MS_NODE_ID` | `MS_DATA_DIR` | 端口 | 说明 |
|---|---|---|---|---|
| 单机单节点 | `node-standalone` | `data` | `8000` | 默认单机模式 |
| Node A | `node-A` | `data-a` | `8001` | 联邦节点 A |
| Node B | `node-B` | `data-b` | `8002` | 联邦节点 B |
| Broker | `broker-gateway` | `data-broker` | `8000` | 联邦网关，不加载重型模型 |

> 【修订 P1：端口互斥】`8000` 同时被「单机单节点」（1.7）与「Broker」（第 3 节）使用，二者互斥，不可同时启动，否则后启动的一方会得到 `address already in use` 端口冲突错误。
> - 只跑单机检索：按第 1 节启动 `node-standalone`（占用 8000），不要再启动 Broker。
> - 跑联邦检索：按第 2 节启动 Node A（8001）/ Node B（8002），再按第 3 节启动 Broker（8000）。
> - 若确需与单机服务并存调试，请为 Broker 临时换一个端口（如 `8000` 改为 `8100`），并相应调整访问地址。

---

## 1. 单机单节点模式

### 1.1 设置环境与初始化目录

```bat
conda activate animatediff
cd /d H:\project\media-search

set "MS_NODE_ID=node-standalone"
set "MS_DATA_DIR=data"
set "MS_EMBED_DEVICE=cpu"
set "VLM_PROVIDERS=ollama"

if not exist "%MS_DATA_DIR%\samples" mkdir "%MS_DATA_DIR%\samples"
if not exist "%MS_DATA_DIR%\annot" mkdir "%MS_DATA_DIR%\annot"

python scripts/show_settings.py
```

验收：`show_settings.py` 输出的节点 ID、数据目录等应与当前窗口环境变量一致。

### 1.2 数据库初始化

```bat
python scripts/init_db.py
```

### 1.3 媒体入库

全量入库，带全局标签：

```bat
python scripts/ingest_all.py "%MS_DATA_DIR%\samples" --tags 测试数据
```

若只测试少量文件，使用 `--limit`：

```bat
python scripts/ingest_all.py "%MS_DATA_DIR%\samples" --tags 测试数据 --limit 10
```

说明：当前 `ingest_all.py` 会处理数据目录下的所有文件、文件符号链接指向的文件、普通子目录下的所有文件，但会忽略目录符号链接。

### 1.4 人脸入库与身份聚类

提取人脸特征并写入 `face_vectors`。默认只处理图片，加 `--video` 可处理视频帧：

```bat
python scripts/ingest_faces.py "%MS_DATA_DIR%\samples" --video
```

执行 DBSCAN 聚类，生成 `person_id`：

```bat
python scripts/cluster_faces.py --eps 0.6 --min-samples 2 --metric cosine
```

### 1.5 VLM 智能标注与审核

调用 Ollama 生成标注建议。必须指定 `--cache`，防止缓存污染：

```bat
python scripts/annotate_vlm.py --providers ollama --concurrency 3 --model ollama=qwen2.5vl:7b --cache "%MS_DATA_DIR%\annot\vlm_cache.jsonl"
```

将建议导入数据库：

```bat
python scripts/annotate_vlm.py --apply --cache "%MS_DATA_DIR%\annot\vlm_cache.jsonl"
```

批量批准所有 AI 建议，或进入 Web 界面手动审核批准：

```bat
python scripts/approve_all_ai.py
```

### 1.6 投影同步与索引重建

> 【修订 P3：流程先后依赖】本步骤必须在 1.5 的审核批准（`approve_all_ai.py` 或 Web 手动批准）完成之后执行，顺序不可颠倒。原因是 `resync_projection.py` 是把 SQLite 中已确定的标签、状态同步进 LanceDB 标量列；若先于批准执行，新增的标签/状态尚未落定，投影里会缺数据，随后 `rebuild_indexes.py` 建的索引也就白建，检索结果会缺失新内容。正确链路为：
> `ingest_all`（入库）→ `annotate_vlm --apply` → `approve_all_ai`（状态/标签写定到 SQLite）→ `resync_projection --apply`（同步进 LanceDB）→ `rebuild_indexes`（建标量索引）。

确保 SQLite 中的标签、状态同步到 LanceDB 标量列：

```bat
python scripts/resync_projection.py --apply
```

重建标量索引，优化查询性能：

```bat
python scripts/rebuild_indexes.py
```

### 1.7 启动服务与验收

```bat
uvicorn app.main:app --host 127.0.0.1 --port 8000
```

验收：浏览器访问 `http://127.0.0.1:8000`，确认搜索、审核和资产展示正常。

> 注意：本端口 `8000` 与第 3 节 Broker 端口相同，二者互斥，详见 0.4「修订 P1」说明。

### 1.8 启动看门狗

另开一个 CMD 窗口，设置与节点一致的数据目录后启动：

```bat
conda activate animatediff
cd /d H:\project\media-search

set "MS_NODE_ID=node-standalone"
set "MS_DATA_DIR=data"
set "MS_EMBED_DEVICE=cpu"
set "VLM_PROVIDERS=ollama"

python scripts/run_watcher.py "%MS_DATA_DIR%\samples"
```

说明：

- 向 `"%MS_DATA_DIR%\samples"` 添加图片、视频文件后，看门狗会自动触发入库。
- 支持指向图片/视频文件的软链接。
- 目前不支持文件夹软链接，默认支持文件夹递归遍历入库。
- 自动入库后，仍需在 Web 界面审核批准，或执行 `python scripts/approve_all_ai.py` 一键入库新增数据，随后按 1.6 的依赖顺序（先批准、后 `resync_projection --apply` 与 `rebuild_indexes`）刷新投影与索引。
- 看门狗窗口与节点服务窗口应使用相同的 `MS_DATA_DIR`，避免数据目录不一致。

### 1.9 手动标注工具

> 【修订 P6：手动标注环境说明】`p1_label_server.py` 同样要读写当前节点的数据库与数据目录，必须在对应节点已 `set "MS_DATA_DIR=..."`（及 `MS_NODE_ID` 等）的窗口环境内运行，与节点服务保持同一数据目录，否则会出现「标注工具看到库 A、服务读到库 B」的目录错位问题（呼应 5.3）。建议在已配置好环境变量的服务窗口另开子窗口，或先重复执行 1.1 的 `set` 命令再启动本工具。

手动标注工具为：

```bat
python scripts/p1_label_server.py
```

考虑到人工标注工作量大、易受个人主观影响，推荐优先使用 AI 自动标注流程。

---

## 2. 多节点模式

使用单机模拟两个节点 A 和 B。每个节点使用独立数据库和独立数据目录。每个节点启动流程可参考"单机单节点模式"，但必须使用各自的 `MS_DATA_DIR`。

> 【修订 P5：统一窗口分配表】多节点 + Broker 场景会同时打开多个 CMD 窗口，为避免与第 4 节「窗口 1 = Node A」之类指代错位，统一按下表分配窗口。编号与端口绑定后请全程沿用：

| 窗口 | 角色 | `MS_NODE_ID` | `MS_DATA_DIR` | 端口 | 启动命令要点 |
|---|---|---|---|---|---|
| 窗口 1 | Node A 服务 | `node-A` | `data-a` | `8001` | 2.1 全流程 + `uvicorn ... --port 8001` |
| 窗口 2 | Node B 服务 | `node-B` | `data-b` | `8002` | 2.2 全流程 + `uvicorn ... --port 8002` |
| 窗口 3 | Broker 网关 | `broker-gateway` | `data-broker` | `8000` | 第 3 节（与单机服务互斥，见 P1） |
| 窗口 4 | Node A 看门狗 | `node-A` | `data-a` | 不起服务 | 2.3 `run_watcher.py` |
| 窗口 5 | Node B 看门狗 | `node-B` | `data-b` | 不起服务 | 2.3 `run_watcher.py` |

第 4 节容灾测试中"关闭 Node A"即指在窗口 1 按 `Ctrl+C`。

### 2.1 Node A 初始化与启动（窗口 1）

```bat
conda activate animatediff
cd /d H:\project\media-search

set "MS_NODE_ID=node-A"
set "MS_DATA_DIR=data-a"
set "MS_EMBED_DEVICE=cpu"
set "VLM_PROVIDERS=ollama"

if not exist "%MS_DATA_DIR%\samples" mkdir "%MS_DATA_DIR%\samples"
if not exist "%MS_DATA_DIR%\annot" mkdir "%MS_DATA_DIR%\annot"

python scripts/show_settings.py

python scripts/init_db.py
python scripts/ingest_all.py "%MS_DATA_DIR%\samples" --tags NodeA
python scripts/ingest_faces.py "%MS_DATA_DIR%\samples" --video
python scripts/cluster_faces.py --eps 0.6 --min-samples 2 --metric cosine
python scripts/annotate_vlm.py --providers ollama --concurrency 3 --model ollama=qwen2.5vl:7b --cache "%MS_DATA_DIR%\annot\vlm_cache.jsonl"
python scripts/annotate_vlm.py --apply --cache "%MS_DATA_DIR%\annot\vlm_cache.jsonl"
python scripts/approve_all_ai.py
python scripts/resync_projection.py --apply
python scripts/rebuild_indexes.py

uvicorn app.main:app --host 127.0.0.1 --port 8001
```

### 2.2 Node B 初始化与启动（窗口 2）

```bat
conda activate animatediff
cd /d H:\project\media-search

set "MS_NODE_ID=node-B"
set "MS_DATA_DIR=data-b"
set "MS_EMBED_DEVICE=cpu"
set "VLM_PROVIDERS=ollama"

if not exist "%MS_DATA_DIR%\samples" mkdir "%MS_DATA_DIR%\samples"
if not exist "%MS_DATA_DIR%\annot" mkdir "%MS_DATA_DIR%\annot"

python scripts/show_settings.py

python scripts/init_db.py
python scripts/ingest_all.py "%MS_DATA_DIR%\samples" --tags NodeB
python scripts/ingest_faces.py "%MS_DATA_DIR%\samples" --video
python scripts/cluster_faces.py --eps 0.6 --min-samples 2 --metric cosine
python scripts/annotate_vlm.py --providers ollama --concurrency 3 --model ollama=qwen2.5vl:7b --cache "%MS_DATA_DIR%\annot\vlm_cache.jsonl"
python scripts/annotate_vlm.py --apply --cache "%MS_DATA_DIR%\annot\vlm_cache.jsonl"
python scripts/approve_all_ai.py
python scripts/resync_projection.py --apply
python scripts/rebuild_indexes.py

uvicorn app.main:app --host 127.0.0.1 --port 8002
```

> 说明：2.1 / 2.2 中 `approve_all_ai.py` 之后才接 `resync_projection.py --apply` 与 `rebuild_indexes.py`，已符合 1.6 的「先批准、后投影/索引」依赖顺序。

### 2.3 启动节点看门狗（可选）

Node A 看门狗（窗口 4），另开窗口：

```bat
conda activate animatediff
cd /d H:\project\media-search

set "MS_NODE_ID=node-A"
set "MS_DATA_DIR=data-a"
set "MS_EMBED_DEVICE=cpu"
set "VLM_PROVIDERS=ollama"

python scripts/run_watcher.py "%MS_DATA_DIR%\samples"
```

Node B 看门狗（窗口 5），另开窗口：

```bat
conda activate animatediff
cd /d H:\project\media-search

set "MS_NODE_ID=node-B"
set "MS_DATA_DIR=data-b"
set "MS_EMBED_DEVICE=cpu"
set "VLM_PROVIDERS=ollama"

python scripts/run_watcher.py "%MS_DATA_DIR%\samples"
```

说明：`uvicorn` 启动后窗口会被服务占用，看门狗应另开窗口启动（见上方窗口分配表）。

---

## 3. 启动 Broker 联邦网关（窗口 3）

Broker 只负责路由和融合，不需要加载沉重的 SigLIP2 和 InsightFace 模型。通过设置 `MS_REMOTE_NODES` 自动进入网关瘦身模式。

> 【修订 P4：Broker 验收自检】与单机（1.1）和两个节点（2.1、2.2）对称，Broker 在 `init_db.py` 之前先执行 `python scripts/show_settings.py`，确认 `MS_NODE_ID`、`MS_DATA_DIR`、`MS_REMOTE_NODES`、`MS_NODE_TIMEOUT` 已正确生效后再建库启动。
>
> 端口提示：Broker 默认占用 `8000`，不可与 1.7 的单机服务同时运行，详见 0.4「修订 P1」。

```bat
conda activate animatediff
cd /d H:\project\media-search

set "MS_NODE_ID=broker-gateway"
set "MS_DATA_DIR=data-broker"
set "MS_REMOTE_NODES=http://127.0.0.1:8001,http://127.0.0.1:8002"
set "MS_NODE_TIMEOUT=10"

if not exist "%MS_DATA_DIR%" mkdir "%MS_DATA_DIR%"

python scripts/show_settings.py

python scripts/init_db.py

uvicorn app.main:app --host 127.0.0.1 --port 8000
```

**门禁要求：**

Broker 终端必须打印：

```text
联邦 Broker 模式：连接 2 个远程节点
```

且不应打印加载 SigLIP2 模型的日志，以实现秒级启动。

---

## 4. 联邦容灾降级测试

1. 访问 `http://127.0.0.1:8000` 进行搜索，结果应混合来自 Node A 和 Node B 的资产。
2. 在窗口 1 按 `Ctrl+C` 关闭 Node A。
3. 再次在 Broker `http://127.0.0.1:8000` 搜索。
4. 系统应在 `MS_NODE_TIMEOUT` 时间内返回 Node B 的结果，且 Broker 不崩溃。

> 【修订 P2：降级等待说明】超时时间由 `MS_NODE_TIMEOUT` 控制，本版示例为 10 秒（原 120 秒已按 0.3 修订说明调小）。请确认 Broker 对 Node A / Node B 为并发请求：
> - 若并发：Node A 宕机后，最坏降级等待约等于 `MS_NODE_TIMEOUT`（约 10 秒），Node B 结果应几乎不受影响地返回。
> - 若仍为串行：最坏耗时按节点数叠加，且宕机节点会拖累正常节点，需在脚本层面改为并发（见 5.4）。
>
> 若超时后未返回 Node B 结果，请检查 Node B 是否运行、`MS_REMOTE_NODES` 是否配置正确。

---

## 5. 已知问题与改进建议

### 5.1 目录符号链接支持不足

当前现象：

- `scripts/ingest_all.py` 会处理数据目录下的所有文件、文件符号链接指向的文件、普通子目录下的所有文件，但会忽略目录符号链接。
- `scripts/run_watcher.py` 同样会忽略数据目录下的目录符号链接。

影响：

- 导入外部数据目录时不便，无法通过目录符号链接挂载外部媒体目录。

建议：

- 在遍历逻辑中支持跟随目录符号链接。
- 增加环路检测，避免符号链接循环导致无限递归。
- 增加最大遍历深度、排除目录、白名单目录等配置。
- 看门狗与入库脚本保持一致的符号链接处理策略。

### 5.2 路径参数一致性

本版文档已统一：

- 所有节点先设置 `MS_DATA_DIR`。
- 所有脚本路径参数使用 `"%MS_DATA_DIR%\samples"`、`"%MS_DATA_DIR%\annot\vlm_cache.jsonl"`。
- 不再在 `set MS_DATA_DIR=data-a` 后硬编码 `data-a\samples`。

后续建议脚本层面进一步支持：

- 默认从 `MS_DATA_DIR` 推导 `samples` 和 `annot` 路径。
- 或提供统一的 `--data-root` 参数，减少手工传参导致的不一致。

### 5.3 看门狗环境变量一致性

看门狗窗口建议与对应节点服务窗口使用相同的：

- `MS_NODE_ID`
- `MS_DATA_DIR`
- `MS_EMBED_DEVICE`
- `VLM_PROVIDERS`

至少必须保证 `MS_DATA_DIR` 一致，否则看门狗监听目录与节点数据库目录可能不匹配。

> 同样适用于 1.9 的手动标注工具 `p1_label_server.py`：它读写当前节点数据库，需在对应节点已设置环境变量的窗口内运行，保持 `MS_DATA_DIR` 一致。

### 5.4 Broker 远程节点请求模型（新增）

> 随 P2 修订新增。当前文档未明确 Broker 对 `MS_REMOTE_NODES` 是并发还是串行请求。建议：

- 确认/改造为并发请求所有远程节点（asyncio gather 或线程池），使单节点宕机时最坏等待不超过 `MS_NODE_TIMEOUT`，且不影响正常节点。
- 区分「连接超时」与「读取超时」两个参数分别配置，避免建连失败被读取超时拖满。
- 在容灾测试（第 4 节）中补充耗时断言：关闭一个节点后，整体搜索响应应控制在 `MS_NODE_TIMEOUT` 量级内。

---

## 6. 附录：命令一致性检查表

| 操作 | 统一写法 | 禁止/不推荐写法 |
|---|---|---|
| 设置数据根目录 | `set "MS_DATA_DIR=data-a"` | 设置后仍硬编码 `data-a\samples` |
| 媒体入库目录 | `"%MS_DATA_DIR%\samples"` | `data\samples`、`data-a\samples` |
| VLM 缓存路径 | `"%MS_DATA_DIR%\annot\vlm_cache.jsonl"` | `data\annot\vlm_cache.jsonl` |
| 看门狗目录 | `"%MS_DATA_DIR%\samples"` | `%MS_DATA_DIR%/samples` 混用斜杠 |
| 创建样本目录 | `mkdir "%MS_DATA_DIR%\samples"` | 只创建 `data\samples` |
| Broker 数据目录 | `set "MS_DATA_DIR=data-broker"` 后使用 `"%MS_DATA_DIR%"` | 硬编码 `data-broker` |
| 修订新增：投影同步/索引重建时机 | 在 `approve_all_ai.py`（或 Web 批准）之后执行 `resync_projection --apply`、`rebuild_indexes` | 在批准之前 resync/重建索引（会缺新增标签与状态） |
| 修订新增：单机服务与 Broker 共存 | 二者互斥，不同时占用 `8000`；确需并存时为 Broker 换端口 | 同时启动 1.7 与第 3 节的 `--port 8000` |

---

以上文档已将第 1 轮检查发现的 P1-P6 问题改写为修订段落补入对应章节（标注「修订 Px」），并新增 5.4 与检查表两行，统一路径变量、命令格式、端口规划、流程先后依赖、窗口分配、超时取值与容灾说明，可直接作为项目操作手册使用。
