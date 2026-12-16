# 聚影 PolySeek

**本地优先的图片 / 视频多模态检索平台。**

[English](README.md) · [许可证](LICENSE)

聚影为你自己的媒体库建立索引，让**标签、文本语义、视觉相似、人脸身份**四路信号同时召回，
再用加权 RRF 融合成一个排序。文件、数据库、模型全部在你自己的机器上。

---

## 为什么做这个

多数相册搜索只给你一种信号（通常是 CLIP 相似度）和一个排序。但真实查询要复杂得多：
*「去年冬天那个在会议室演讲、穿红外套的人」* —— 这同时需要人脸身份、语义理解和元数据过滤，
而且融合方式必须**可度量、可调参**。

项目建立在三条承诺上：

1. **端口-适配器** —— 换掉 SigLIP、InsightFace 或 VLM 后端，检索编排层一行都不用改。
2. **质量可度量** —— 内置 TREC 风格评测链路（多配置候选池、人工相关性判定、
   nDCG / Recall / MRR / bpref）。
3. **单机起步，可横向扩展** —— 同一套代码既能单机直跑，也能作为网关联邦多个独立节点。

---

## 功能

**检索**
- 四通道并行：`filter`(T-s) / `semantic`(T-c) / `visual`(V) / `face`(F)
- 加权 RRF 融合（`rrf_k` 默认 60，对齐 Elasticsearch / Milvus 语义）
- 视频场景级折叠 —— 同一视频不会用相邻帧霸占前十
- 每资产片段数上限（field collapse 语义）
- 人脸粒度切换：按人脸 / 按资产
- SSE 渐进式返回（`/api/search/stream`）

**入库与标注**
- 图片/视频统一幂等入库（SHA-256 + 感知哈希，支持软链接）
- PySceneDetect 镜头边界检测 + 抽帧向量化
- Watchdog 目录监听（带防抖）→ 增量入库
- 多后端 VLM 池（Ollama / llama.cpp / LM Studio / vLLM + 12 家云端 API），
  支持故障转移、限流、内容拦截识别、断点续跑
- 两段式标注：AI 生成建议 → 人工批准 → SQLite 触发器置位 `is_searchable`
  → 投影同步到 LanceDB

**身份与认知**
- DBSCAN 人脸聚类，可视化身份合并 / 拆分
- LLM 意图路由：查询改写、标签抽取、通道权重动态调整
- 可选 RAG 结果总结
- 数据驱动标签挖掘（`mine_visual_tags.py`）—— 实测**你的模型在你的库上**哪些标签
  真的能检索到，而不是手写词表

**运维**
- 管理面板：智能搜索 / 资产列表 / 标注审核 / 人脸身份 / 对账报告
  （7 套主题 + 自定义取色、亮暗模式、服务端分页、可缩放平移旋转的图像查看器、
  视频片段跳播、人脸框绘制、批量批准/拒绝）
- 对账、孤儿清理、去重、投影重同步、索引重建
- `doctor.py` 全链路体检

**联邦**
- 网关并发扇出到独立节点、归并结果、节点故障时优雅降级；网关不加载本地模型（瘦身模式）

---

## 架构

```
                     ┌──────────────────────────────┐
  浏览器 / CLI ────► │  FastAPI  (/api/search, ...)  │
                     └──────────────┬───────────────┘
                                    │
                     ┌──────────────▼───────────────┐
                     │  认知层（可选）               │  意图 → 改写 → 权重
                     └──────────────┬───────────────┘
                                    │
                     ┌──────────────▼───────────────┐
                     │  Broker（单机 | 联邦）        │
                     └──────┬────────────────┬──────┘
                            │                │
                  LocalNodeClient     RemoteNodeClient ──► 其他节点
                            │
              ┌─────────────▼──────────────┐
              │  SearchService             │
              │  ┌────┬────┬────┬────┐     │
              │  │ T-s│ T-c│  V │  F │     │  并行召回
              │  └────┴────┴────┴────┘     │
              │   折叠 → 加权 RRF           │
              └─────────────┬──────────────┘
                            │
         ┌──────────────────┴──────────────────┐
         │                                     │
   SQLite（权威源）                    LanceDB（向量 + 标量投影）
   assets / tags / faces               media_vectors / face_vectors
   suggestions / audit
```

**端口**：`Embedder`、`FaceEmbedder`、`VectorIndex`、`NodeClient`、`VlmBackend`。
适配器可替换，编排层只依赖协议。

---

## 快速开始

### 1. 安装

```bash
conda create -n polyseek python=3.10 -y
conda activate polyseek

# 先按 CUDA 版本装 torch
pip install torch==2.3.1 torchvision==0.18.1 --index-url https://download.pytorch.org/whl/cu121
# 纯 CPU：
# pip install torch==2.3.1 torchvision==0.18.1 --index-url https://download.pytorch.org/whl/cpu

pip install -r requirements.txt
```

### 2. 配置

所有配置项使用 **`MS_` 前缀**。隔离只由 `MS_DATA_DIR` 一个变量决定。

| 变量 | 默认 | 说明 |
|---|---|---|
| `MS_NODE_ID` | `node-01` | 节点标识 |
| `MS_DATA_DIR` | `./data` | 数据根目录（`meta.db` / `lancedb/` / `annot/` / `samples/`）|
| `MS_EMBED_DEVICE` | `auto` | `auto` \| `cuda` \| `cpu` |
| `MS_REMOTE_NODES` | 空 | 非空 → 进入联邦网关模式 |
| `MS_NODE_TIMEOUT` | `120` | 远端节点超时（秒）|
| `MS_TOP_K_PER_CHANNEL` | `2000` | 单通道召回深度 |
| `VLM_PROVIDERS` | `ollama` | VLM 后端，逗号分隔（**无** `MS_` 前缀）|

```bash
cp .env.example .env    # 然后编辑
```

### 3. 单机入库

```bash
export MS_NODE_ID=node-01
export MS_DATA_DIR=data
mkdir -p data/samples data/annot
# 把图片/视频放进 data/samples

python scripts/init_db.py
python scripts/ingest_all.py data/samples --tags mylib
python scripts/ingest_faces.py data/samples
python scripts/cluster_faces.py --eps 0.6 --min-samples 2

# 可选：VLM 自动标注（需 Ollama 已启动）
python scripts/annotate_vlm.py --providers ollama --concurrency 2 \
    --cache data/annot/vlm_cache.jsonl
python scripts/annotate_vlm.py --apply --cache data/annot/vlm_cache.jsonl
python scripts/approve_all_ai.py

python scripts/resync_projection.py --apply
python scripts/rebuild_indexes.py
python scripts/doctor.py

uvicorn app.main:app --host 127.0.0.1 --port 8000
```

浏览器打开 <http://127.0.0.1:8000>。

**Windows CMD** 用 `set MS_DATA_DIR=data`（等号两边无空格、值不加引号）。
⚠️ 在 **PowerShell** 里 `set` **不会**设置环境变量，那里要用 `$env:MS_DATA_DIR="data"`。

### 4. 联邦模式（单机多进程模拟）

```bash
# 窗口 1 —— 节点 A
export MS_NODE_ID=node-A MS_DATA_DIR=data-a
uvicorn app.main:app --port 8001

# 窗口 2 —— 节点 B
export MS_NODE_ID=node-B MS_DATA_DIR=data-b
uvicorn app.main:app --port 8002

# 窗口 3 —— 网关（不加载本地模型）
export MS_NODE_ID=broker MS_DATA_DIR=data-broker
export MS_REMOTE_NODES=node-A=http://127.0.0.1:8001,node-B=http://127.0.0.1:8002
python scripts/init_db.py
uvicorn app.main:app --port 8000
```

每个节点需要独立的 `MS_DATA_DIR` 并各自跑一遍入库。在 8000 端口搜索会得到归并结果；
关掉节点 A，网关仍能返回节点 B 的数据。

---

## 接口

### `POST /api/search`

```json
{
  "semantic_text": "红外套 会议室 演讲",
  "filters": { "tags_any": ["室内"], "media_type": "image", "mode": "both" },
  "fusion": { "weights": { "visual": 1.0, "semantic": 1.2, "filter": 1.0, "face": 1.0 }, "rrf_k": 60 },
  "top_k": 20,
  "per_asset_limit": 1
}
```

`visual_image` / `face_image` 接受 base64。响应含 `channels`（各通道命中数与耗时）、
`errors`、`items`；联邦模式下还有 `nodes_queried` / `nodes_responded` / `degraded`。

### `POST /api/smart_search`

```json
{ "text": "找一下上周在会议室演讲的那个人", "enable_rag": true, "top_k": 10 }
```

返回 `cognitive_plan`（改写后查询、抽取标签、调整后权重）、`ai_summary` 与底层
`search_result`。**LLM 不可用时自动降级为普通检索**，不会整体失败。

### 其他

`POST /api/search/stream`（SSE）· `GET /api/admin/assets` · `GET /api/admin/suggestions`
· `POST /api/admin/persons/merge` · `POST /api/admin/persons/split` ·
`GET /api/admin/reconcile` · `GET /healthz`

---

## 检索质量评测

```bash
python scripts/p1_make_queries.py
python scripts/p1_build_pool.py --top-k 50 --pool-cap 120
python scripts/p1_label_server.py --port 8010   # 浏览器标注，WASD + 0-3
python scripts/p1_eval.py --split test
python scripts/mine_visual_tags.py --top-n 10 --with-margin
```

`mine_visual_tags.py` 输出精确率、**lift**（精确率 ÷ 基础占比 —— 高频标签仅靠概率就能
拿到高精确率）、AP@N 以及正负样本相似度差，并生成可直接粘贴的 `VISUAL` / `META_TAGS` 词表。

---

## 性能说明

**ONNX Runtime（InsightFace）**：若日志出现
`Applied providers: ['CPUExecutionProvider']`，说明 CUDA EP 加载失败，通常是
CUDA/cuDNN 版本不匹配。几百张图用 CPU 检测完全够用。要启用 GPU 需对齐版本：
ORT 1.18.x → CUDA 12 + cuDNN 8；ORT 1.19+ → CUDA 12 + cuDNN 9。

**Ollama（VLM）**：8GB 笔记本显卡上 `qwen2.5vl:7b` 可能部分 offload 到 CPU，
代价远超 offload 百分比（层是串行执行的）。用 `ollama ps` 确认，目标是 `100% GPU`：

```bash
export OLLAMA_NUM_PARALLEL=1        # 减少 KV cache 槽位 → 更多层留在 GPU
export OLLAMA_CONTEXT_LENGTH=2048
export OLLAMA_FLASH_ATTENTION=1
export OLLAMA_KV_CACHE_TYPE=q8_0
export OLLAMA_DEBUG=0               # 降低日志噪音
ollama serve
```

若 prefill 仍慢，客户端加 `--max-side 768`，或换更小模型（`qwen2.5vl:3b`）——
粗粒度视觉标签通常不需要 7B。

---

## 已知限制

- 网关 `/api/preview` 读本地磁盘。单机联邦没问题；跨主机部署需要按节点代理预览（未实现）。
- 当前权威库是 SQLite；PostgreSQL + Alembic 在计划中，尚未完成。
- VLM 队列是进程内 `asyncio`，不是 Celery/Redis。
- 视频入库按固定 fps 抽帧；语义关键帧筛选是后续工作。
- 标签挖掘在小库（不足几百资产）上结论不稳定。
- **不内置内容审核。** 本地模型无过滤；云端服务商可能拒绝处理。使用者需自行确保合法合规
  并遵守服务商条款。

---

## 路线图

- [ ] PostgreSQL + Alembic 迁移
- [ ] Celery / Redis 任务队列
- [ ] 语义关键帧筛选（向量体积压缩约 80%）
- [ ] Docker Compose 多节点部署
- [ ] 跨主机预览代理
- [ ] 规模化后 IVF_PQ 索引自动重建

---

## 许可

代码：**MIT** —— 见 [LICENSE](LICENSE)。

**第三方模型不在本许可覆盖范围内。**
- **InsightFace 预训练模型（`buffalo_l`）官方声明仅限非商业研究用途。**
  商业使用前必须替换模型或取得商业授权。
- SigLIP 2：Apache-2.0；Qwen2.5-VL：Apache-2.0 / Qwen License（视规格而定）。
- 云端 VLM API 受各自服务条款约束。

使用者需对所索引的内容负责，并遵守相关法律法规及模型/服务商许可。

## 致谢

设计参考了 [immich](https://github.com/immich-app/immich)、
[clip-retrieval](https://github.com/rom1504/clip-retrieval)，
以及 Elasticsearch 与 Milvus 的 RRF 实现。