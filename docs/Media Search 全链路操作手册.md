这是一份为你量身定制的 **《Media Search 多模态检索平台：全链路运维与操作手册》**。

本手册基于你当前项目的真实脚本和架构（单机/联邦双模式、端口-适配器设计）编写。所有命令均基于 **Windows CMD** 环境，并严格遵循 `MS_` 环境变量前缀规范。

---

# 📖 Media Search 全链路操作手册

## ⚠️ 核心环境约定（必读）
1. **环境变量前缀**：本项目所有配置项均通过 `MS_` 前缀的环境变量注入（如 `MS_NODE_ID`, `MS_DATA_DIR`）。
2. **CMD 语法**：在 Windows CMD 中，设置环境变量使用 `set MS_XXX=value`（**等号两边绝对不能有空格，值不要加引号**）。
3. **隔离原则**：多节点测试时，必须为每个节点指定独立的 `MS_DATA_DIR`，否则会导致数据库和向量库互相覆盖。

---

## 第一部分：单节点标准全流程 (Standalone)

适用于日常开发、小规模数据测试或单机生产部署。

### 0. 环境准备与隔离验证
```cmd
conda activate animatediff
cd /d H:\project\media-search

:: 设置单节点环境变量
set MS_NODE_ID=node-standalone
set MS_DATA_DIR=data
set MS_EMBED_DEVICE=cpu
set VLM_PROVIDERS=ollama

:: 验证环境是否生效
python scripts/show_settings.py
```
**✅ 门禁**：输出必须显示 `node_id = 'node-standalone'`，`sqlite_path = data\meta.db`。

### 1. 数据库初始化
```cmd
python scripts/init_db.py
```
**✅ 门禁**：输出 `tables: assets, tags...`，`triggers: trg_assets...`，最后打印 `init_db OK`。

### 2. 媒体入库 (图片+视频)
```cmd
:: 全量入库（带全局标签）
python scripts/ingest_all.py data\samples --tags 测试数据

:: 若只想测试少量文件，使用 --limit
python scripts/ingest_all.py data\samples --tags 测试数据 --limit 10
```
**✅ 门禁**：末尾输出 `完成: 新增 X, 修复 0, 跳过 0, LanceDB 总计 X 行`。

### 3. 人脸入库与身份聚类
```cmd
:: 提取人脸特征写入 face_vectors (默认只处理图片，加 --video 可处理视频帧)
python scripts/ingest_faces.py data\samples

:: 执行 DBSCAN 聚类，生成 person_id
python scripts/cluster_faces.py --eps 0.6 --min-samples 2 --metric cosine
```
**✅ 门禁**：聚类输出 `身份数量: N`。若为 0 说明图片中无人脸或人脸差异过大，不影响其他通道。

### 4. VLM 智能标注与审核
```cmd
:: 调用 Ollama 生成标注建议（必须指定 --cache 防止污染）
python scripts/annotate_vlm.py --providers ollama --concurrency 2 --cache data\annot\vlm_cache.jsonl

:: 将建议导入数据库
python scripts/annotate_vlm.py --apply --cache data\annot\vlm_cache.jsonl

:: 批量批准所有 AI 建议
python scripts/approve_all_ai.py
```
**✅ 门禁**：`approve_all_ai.py` 输出 `批准 X 条建议`。

### 5. 投影同步与索引重建
```cmd
:: 确保 SQLite 的标签/状态同步到 LanceDB 标量列
python scripts/resync_projection.py --apply

:: 重建标量索引，优化查询性能
python scripts/rebuild_indexes.py
```

### 6. 启动服务与验收
```cmd
uvicorn app.main:app --host 127.0.0.1 --port 8000
```
**✅ 验收**：
- 终端打印 `📦 单机模式：本地节点 node-standalone`。
- 浏览器访问 `http://127.0.0.1:8000`，在「资产列表」能看到数据，在「智能搜索」能搜出结果。

---

## 第二部分：多节点联邦架构全流程 (Federated)

用于验证系统的横向扩展能力。我们将启动 **Node A (8001)**、**Node B (8002)** 和 **Broker 网关 (8000)**。

### 1. 初始化 Node A (窗口 1)
```cmd
conda activate animatediff
cd /d H:\project\media-search

set MS_NODE_ID=node-A
set MS_DATA_DIR=data-a
set MS_EMBED_DEVICE=cpu
set VLM_PROVIDERS=ollama

if not exist "data-a\samples" mkdir data-a\samples
if not exist "data-a\annot" mkdir data-a\annot
:: 👉 请将 A 节点的测试图片拷入 data-a\samples

python scripts/show_settings.py
python scripts/init_db.py
python scripts/ingest_all.py data-a\samples --tags NodeA
python scripts/ingest_faces.py data-a\samples
python scripts/cluster_faces.py
python scripts/annotate_vlm.py --providers ollama --concurrency 2 --cache data-a\annot\vlm_cache.jsonl
python scripts/annotate_vlm.py --apply --cache data-a\annot\vlm_cache.jsonl
python scripts/approve_all_ai.py
python scripts/resync_projection.py --apply
python scripts/rebuild_indexes.py

:: 启动 Node A
uvicorn app.main:app --host 127.0.0.1 --port 8001
```

### 2. 初始化 Node B (窗口 2)
```cmd
conda activate animatediff
cd /d H:\project\media-search

set MS_NODE_ID=node-B
set MS_DATA_DIR=data-b
set MS_EMBED_DEVICE=cpu
set VLM_PROVIDERS=ollama

if not exist "data-b\samples" mkdir data-b\samples
if not exist "data-b\annot" mkdir data-b\annot
:: 👉 请将 B 节点的测试图片拷入 data-b\samples

python scripts/show_settings.py
python scripts/init_db.py
python scripts/ingest_all.py data-b\samples --tags NodeB
python scripts/ingest_faces.py data-b\samples
python scripts/cluster_faces.py
python scripts/annotate_vlm.py --providers ollama --concurrency 2 --cache data-b\annot\vlm_cache.jsonl
python scripts/annotate_vlm.py --apply --cache data-b\annot\vlm_cache.jsonl
python scripts/approve_all_ai.py
python scripts/resync_projection.py --apply
python scripts/rebuild_indexes.py

:: 启动 Node B
uvicorn app.main:app --host 127.0.0.1 --port 8002
```

### 3. 启动 Broker 联邦网关 (窗口 3)
**注意**：Broker 只需要路由和融合，**不需要**加载沉重的 SigLIP2 和 InsightFace 模型。通过设置 `MS_REMOTE_NODES` 自动进入网关瘦身模式。

```cmd
conda activate animatediff
cd /d H:\project\media-search

set MS_NODE_ID=broker-gateway
set MS_DATA_DIR=data-broker
set MS_REMOTE_NODES=http://127.0.0.1:8001,http://127.0.0.1:8002
set MS_NODE_TIMEOUT=120

if not exist "data-broker" mkdir data-broker
python scripts/init_db.py

:: 启动 Broker
uvicorn app.main:app --host 127.0.0.1 --port 8000
```
**✅ 门禁**：Broker 终端必须打印 `🌐 联邦 Broker 模式：连接 2 个远程节点`，且**不会**打印加载 SigLIP2 模型的日志（实现秒级启动）。

### 4. 联邦容灾降级测试
1. 访问 `http://127.0.0.1:8000` 进行搜索，结果应混合来自 Node A 和 Node B 的资产。
2. **拔掉 Node A**：在窗口 1 按 `Ctrl+C` 关掉 Node A。
3. 再次在 Broker (8000) 搜索，系统应在 120 秒内（或更短，取决于超时设置）返回 Node B 的结果，且不会崩溃。

---

## 第三部分：系统运维与故障排除工具箱

当系统运行一段时间后，使用以下脚本进行体检和修复。

### 1. 全链路体检
```cmd
python scripts/doctor.py
```
**作用**：检查依赖、配置、样本数、SQLite 表/触发器完整性、LanceDB 行数。

### 2. 数据一致性对账与清理
```cmd
:: 生成对账报告（检查文件丢失、孤儿文件、不可检索的孤岛资产）
python scripts/reconcile.py

:: 清理 SQLite 中文件已不存在的僵尸资产
python scripts/cleanup_orphan_assets.py --apply

:: 清理 LanceDB 中属于已删资产的孤立向量行
python scripts/cleanup_orphan_frames.py

:: 合并同文件重复入库的资产
python scripts/dedup_assets.py --apply
```

### 3. 检索质量诊断
```cmd
:: 诊断为什么某些资产搜不到（检查 is_searchable 和 tags 投影）
python scripts/diagnose_coverage.py

:: 诊断 F 通道（人脸）是否正常工作
python scripts/diagnose_face.py

:: 发起一次探针搜索，查看各通道召回的原始分数
python scripts/diagnose_search.py --text "海边 女孩" --top-k 5
```

### 4. 索引与性能调优
```cmd
:: 当数据量 > 5 万时，构建 IVF_PQ 向量索引加速 ANN 检索
python scripts/build_indexes.py --vector --nlist 256 --m 96

:: 基准测试（评估 P95 延迟）
python scripts/bench_search.py --queries 50 --top_k 20
```

---

## 第四部分：AI 后端性能优化指南

### 1. Ollama (VLM/LLM) 调优
你的 RTX 4070 Laptop (8GB) 运行 `qwen2.5vl:7b` 时，显存是瓶颈。

**优化方案**：在启动 Ollama 服务前，设置以下环境变量：
```cmd
set OLLAMA_NUM_PARALLEL=1
set OLLAMA_CONTEXT_LENGTH=2048
set OLLAMA_FLASH_ATTENTION=1
set OLLAMA_KV_CACHE_TYPE=q8_0
ollama serve
```
- `NUM_PARALLEL=1`：关闭并发槽位，节省大量 KV Cache 显存。
- `CONTEXT_LENGTH=2048`：限制上下文，防止 OOM。
- `FLASH_ATTENTION=1` + `q8_0`：启用量化 KV 和 Flash Attention，提升 Prefill 速度。

### 2. InsightFace (ONNXRuntime) 说明
**当前状态**：你的日志显示 `Applied providers: ['CPUExecutionProvider']`。
**原因**：你的 conda 环境中 `onnxruntime-gpu` 的 CUDA EP 加载失败（可能是 CUDA Toolkit 版本与 ORT 不匹配）。
**影响**：InsightFace 跑在 CPU 上。对于 83 张图入库只需几秒，**完全可接受**。
**未来优化**：如果未来数据量达到万级，建议修复 GPU 环境：
```cmd
pip uninstall onnxruntime onnxruntime-gpu
pip install onnxruntime-gpu==1.17.1 --extra-index-url https://aiinfra.pkgs.visualstudio.com/PublicPackages/_packaging/onnxruntime-cuda-12/pypi/simple/
```
*(确保系统安装了 CUDA 12.x 和 cuDNN 8.x)*

---

## 附录：常用命令速查表

| 场景 | 命令 |
| :--- | :--- |
| **验证环境隔离** | `python scripts/show_settings.py` |
| **重建数据库** | `python scripts/init_db.py` |
| **全量入库** | `python scripts/ingest_all.py <dir> --tags <tag>` |
| **强制重算向量** | `python scripts/ingest_all.py <dir> --force` |
| **只入库前10个** | `python scripts/ingest_all.py <dir> --limit 10` |
| **人脸聚类** | `python scripts/cluster_faces.py --eps 0.6` |
| **VLM 标注** | `python scripts/annotate_vlm.py --providers ollama --cache <path>` |
| **批准所有 AI** | `python scripts/approve_all_ai.py` |
| **修复投影漂移** | `python scripts/resync_projection.py --apply` |
| **重建标量索引** | `python scripts/rebuild_indexes.py` |
| **启动单机** | `uvicorn app.main:app --port 8000` |
| **启动联邦网关** | `set MS_REMOTE_NODES=...` 后启动 uvicorn |

> **💡 终极建议**：将上述 CMD 命令保存为 `.bat` 批处理文件（如 `run_node_a.bat`, `run_broker.bat`），可极大提升日常运维效率。