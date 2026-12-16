# Media Search 多模态检索平台 - 全链路操作与运维指南

本指南面向开发者、运维人员及系统管理员，涵盖从环境部署、数据自动化入库、多节点联邦编排到认知增强检索的全生命周期操作规范。

---

## 一、 系统架构概览

本平台采用**端口-适配器（Ports & Adapters）** 架构，核心设计如下：
1. **四通道检索引擎**：视觉(V)、语义(T-c)、标签(T-s)、人脸(F) 独立召回，经加权 RRF 融合与视频帧折叠后输出。
2. **多节点联邦 (Broker)**：支持单机直连与多 Node 横向扩展，Broker 负责跨节点并发扇出与二次 RRF 聚合。
3. **认知增强层 (Cognitive Layer)**：引入 LLM 意图路由，实现 Query 改写、动态调权与多模态 RAG 总结。
4. **自动化数据流水线**：Watchdog 监听 + 异步 VLM 队列 + 人工审核闭环，实现“文件落地即可搜”。

---

## 二、 环境准备与服务启动

### 2.1 核心依赖
确保已安装 Python 3.10+ 并激活虚拟环境（如 `animatediff`）。
```powershell
pip install fastapi uvicorn sqlalchemy lancedb insightface onnxruntime-gpu watchdog httpx
```

### 2.2 环境变量配置
系统通过环境变量控制 VLM 后端、节点身份及联邦拓扑。

| 变量名 | 说明 | 示例值 |
| :--- | :--- | :--- |
| `VLM_PROVIDERS` | VLM 标注后端池（支持故障转移） | `ollama,dashscope,zhipu` |
| `DASHSCOPE_API_KEY` | 阿里云百炼 API Key | `sk-xxx` |
| `ZHIPU_API_KEY` | 智谱 AI API Key | `xxx` |
| `NODE_ID` | 当前节点标识（用于多节点隔离） | `node-A` |
| `REMOTE_NODES` | **Broker 专属**：远端节点 URL 列表 | `http://127.0.0.1:8001,http://127.0.0.1:8002` |
| `MOCK_VLM` | 设为 1 启用 Mock VLM（测试用） | `1` |

### 2.3 启动模式

#### 模式 A：单机标准模式（开发/小规模）
直接启动，系统自动加载本地 LanceDB 并挂载 VLM 异步队列。
```powershell
uvicorn app.main:app --port 8000 --host 0.0.0.0
```
*启动日志应包含：`✅ [Lifespan] 人脸模型预热完成` 及 `🚀 VLM Worker 已启动`。*

#### 模式 B：多节点联邦模式（生产/横向扩展）
通过 Docker Compose 或多终端启动多个 Node，最后启动 Broker。
```powershell
# 终端 1：启动 Node A
$env:NODE_ID="node-A"; $env:LANCEDB_URI="data/lancedb_a"
uvicorn app.main:app --port 8001

# 终端 2：启动 Node B
$env:NODE_ID="node-B"; $env:LANCEDB_URI="data/lancedb_b"
uvicorn app.main:app --port 8002

# 终端 3：启动 Broker (网关)
$env:NODE_ID="broker"; $env:REMOTE_NODES="http://127.0.0.1:8001,http://127.0.0.1:8002"
uvicorn app.main:app --port 8000
```

---

## 三、 数据入库与自动化流水线

### 3.1 批量历史入库
对存量数据进行全量扫描、向量化及场景切分。
```powershell
python scripts/ingest_all.py data/samples --tags "真实数据"
```

### 3.2 Watchdog 增量监听（无人值守）
启动守护进程，监听 `data/samples` 目录。新增/修改文件将自动触发向量化，并推入 VLM 异步队列。
```powershell
python scripts/run_watcher.py data/samples
```

### 3.3 VLM 批量标注与审核
若需对全量历史数据补充 AI 标签，使用多后端池脚本：
```powershell
# 1. 调用 VLM 生成 proposed 建议
python scripts/annotate_vlm.py --providers ollama,dashscope --concurrency 3

# 2. 批量批准（进程内极速写入并同步投影）
python scripts/approve_all_ai.py --apply
```
> **核心机制**：只有状态为 `approved` 的标签/描述，才会触发 SQLite 触发器将 `is_searchable` 置为 `True`，进而被 T-s 通道召回。

---

## 四、 检索引擎 API 规范

### 4.1 基础四通道搜索 (`POST /api/search`)
直接透传 DSL，由编译器生成各通道执行计划。
```json
{
  "semantic_text": "海边 穿红裙子的女孩",
  "visual_image": "<base64>",
  "filters": { "tags_any": ["户外", "海滩"], "mode": "both" },
  "top_k": 20,
  "per_asset_limit": 1
}
```

### 4.2 认知增强智能搜索 (`POST /api/smart_search`)
拦截器模式：LLM 分析意图 -> 改写 Query -> 动态调整通道权重 -> 执行检索 -> (可选) RAG 总结。
```json
{
  "text": "帮我找一下上周拍的那个在会议室演讲的人，要高清的",
  "enable_rag": true,
  "top_k": 10
}
```
**响应结构**：
```json
{
  "cognitive_plan": {
    "rewritten_text": "man speaking in conference room, high resolution, portrait",
    "extracted_tags": ["会议室", "演讲", "高清"],
    "adjusted_weights": { "visual": 1.2, "semantic": 1.0, "filter": 1.5, "face": 1.0 }
  },
  "ai_summary": "为您找到 3 段符合会议室演讲场景的高清视频，主要人物为...",
  "search_result": { "items": [...] }
}
```

---

## 五、 运维、诊断与修复工具箱

当数据出现不一致或性能下降时，使用以下脚本进行干预。

### 5.1 投影一致性修复
解决 SQLite 元数据与 LanceDB 标量投影（如 `is_searchable`, `tags`）的单向漂移。
```powershell
python scripts/resync_projection.py --apply
```

### 5.2 资产对账与清理
比对文件系统与数据库，清理孤儿文件或僵尸记录。
```powershell
# 生成对账报告 (也可通过前端 /api/admin/reconcile 查看)
python scripts/diagnose_coverage.py

# 清理 LanceDB 中的孤立向量行
python scripts/cleanup_orphan_frames.py
```

### 5.3 人脸身份聚类与管理
- **重新聚类**：`python scripts/cluster_faces.py --eps 0.4`
- **身份合并**：`POST /api/admin/persons/merge` (Body: `{"target": "pid_A", "sources": ["pid_B"]}`)
- **身份拆分**：`POST /api/admin/persons/split` (Body: `{"person_id": "pid_A", "face_ids": ["fid_1"]}`)

---

## 六、 前端管理面板指南 (`http://127.0.0.1:8000`)

面板采用 Tailwind CSS 构建，支持 7 种主题色与亮/暗模式切换。

| 面板名称 | 核心功能 | 操作建议 |
| :--- | :--- | :--- |
| **🔍 智能搜索** | 支持图/文/脸混合检索，提供“✨ 智能模式”开关调用 LLM 认知层。 | 测试 RAG 总结时开启智能模式；以脸搜脸需上传清晰人脸图。 |
| **📁 资产列表** | 服务端分页浏览，支持按标签、媒体类型、检索状态过滤。 | 使用 `policy=soft` 隐藏敏感资产，保留物理文件。 |
| **🏷️ 标注审核** | 批量批准/拒绝 VLM 生成的 `proposed` 建议。 | 数据量大时，使用“全选当前页”+“批量批准”提升效率。 |
| **👤 人脸身份** | 可视化 DBSCAN 聚类结果，支持框选人脸拆分或合并身份。 | 发现同一人被拆成多个 ID 时，使用“合并模式”。 |
| **📊 对账报告** | 实时展示 DB-FS 差异、孤岛资产（不可检索）。 | 定期巡检，发现 `db_missing_file` 需检查磁盘挂载。 |

---

## 七、 附录：P1 检索质量评估 (基线测试)

为验证系统检索准确率，平台内置了 TREC 风格的评估套件。

1. **构建候选池**：
   ```powershell
   python scripts/p1_build_pool.py --top-k 50 --pool-cap 120
   ```
2. **人工标注**：
   启动独立标注服务（端口 8010，不污染生产库）：
   ```powershell
   python scripts/p1_label_server.py
   ```
   浏览器访问 `http://127.0.0.1:8010`，使用 `WASD` 导航，`0-3` 数字键极速打分。
3. **计算指标 (nDCG/Recall)**：
   ```powershell
   python scripts/p1_eval.py --split test
   ```

---
*文档版本：v2.0 (包含联邦 Broker 与认知增强层)*
*最后更新：2026-12-14*