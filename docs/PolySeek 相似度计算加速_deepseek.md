## 结论先说

**可以在 GPU 端做相似度计算，但不建议把“当前 CPU 逐向量 cosine”直接搬到 CUDA，也不建议首发就默认 GPU/混合。**  
当前 24 万图片 + 800 视频、768 维 SigLIP2、512 维人脸、prefilter 后暴力 cosine、top_k 最高 10000 的规模，**计算量本身不大**：单通道 768 维全表精确 cosine 只有约 **0.369 GFLOP**。慢的主因是：

1. Lance/Rust 侧是 **逐向量 SIMD 迭代器**，不是 `[B,D] × [D,N]` 的 BLAS GEMM；
2. 3～4 个通道并发，**各扫一遍全表**；
3. 人脸通道多探针，**探针数 × 一次 512 维全表扫描**；
4. top_k=10000，3～4 通道就是 3～4 万条结果，**结果物化、Python 排序、RRF 字典操作**可能比 cosine 本身还贵；
5. 每次查询还有 Python/Rust 边界、Arrow 批扫描、mask、top-k 归并成本。

所以推荐路线仍然是：**CPU 批量 GEMM 先行 → 可选 Torch GPU 常驻后端 → hybrid 混合后置**。GPU 可行，但只有在“向量常驻显存 + 批量查询 + 设备侧 top-k + prefilter 语义可等价下推”时才容易赢；否则每查搬 737 MiB 光 PCIe 理论就约 23 ms，比算还贵。

---

## 一、目前 CPU 端到底怎么算

根据你给的文档，当前热路径是：

`LanceVectorIndex.search`  
→ `table.search(list(vector)).distance_type("cosine").where(prefilter=True).limit(limit)`  
→ LanceDB Rust 扫描  
→ `lance-linalg` 的 `cosine_batch`  
→ 对 Arrow 批次按 dimension 切块，逐候选调用 `cosine_fast`  
→ f32/f16 走 AVX2/AVX-512/NEON SIMD  
→ 返回 `_distance`，Python 侧 `score = 1 - _distance`  
→ 各通道结果交给 RRF，按名次融合。

关键点：

- **Python 侧没有 cosine 循环**，不是“Python 逐对算慢”；
- `cosine_batch` 返回的是**逐项迭代器**，不是 `[B,Q]×[Q,N]` GEMM；
- 3～4 通道并发，各扫一遍 media/face 表；
- 人脸通道是**多探针对 `face_index.search` 逐探针调用**，再按 `vector_id` 取 max；
- RRF 只看 rank，不看原始 cosine 值，但 cutoff 附近名次抖动仍会影响融合结果；
- top_k=10000 是隐蔽成本：每通道 1 万条，3～4 通道至少 3～4 万条记录，Python 排序/RRF 字典操作可能超过 GEMM 时间。

所以“CPU 端速度偏慢”不是算术量不够，而是**内核形状 + 重复全表扫描 + 多探针重复扫描 + 结果物化**叠加。

---

## 二、CPU 端如何提速

### 1. 首选：查询矩阵化 GEMM

把库向量矩阵记为 `V ∈ R^{N×D}`，查询矩阵 `Q ∈ R^{B×D}`，两者按余弦归一化：

```text
S = Q @ V.T    # [B,N]
```

每查询主 GEMM 为 `2ND` FLOP，24 万×768 约 368.64 MFLOP。  
你给的实测（沙盒 4 线程、24 万×768 f32、top_k=100）：

| 策略 | p50 | QPS | Recall@100 |
|---|---:|---:|---:|
| 批量 GEMM bs=1 | 315.70 ms | 50.7 | 0.99938 |
| 批量 GEMM bs=8 | 135.51 ms | 118.1 | 1.00000 |
| 批量 GEMM bs=16 | **102.10 ms** | **156.7** | 1.00000 |
| 分片 GEMM + 线程池 workers=2 | 178.26 ms | 89.8 | 1.00000 |

结论：**bs 1→16 拿到 3.1× 延迟下降，零精度代价、零新增重依赖、Windows/Linux 同源**。这是最短路径。

### 2. 归一化向量常驻 + 库范数预计算

- 库向量归一化后常驻内存/mmap；
- 库范数 `240000×4 ≈ 0.92 MiB`，随数据增量维护；
- 查询范数只 O(BD)；
- 避免每次查询重复算范数。

### 3. 行分片 + 局部 top-k 归并，但不要机械等于核数

建议视觉 `chunk_rows=16384`，人脸可 `24576`，每块输出本地 top-k，最后归并。  
但实测显示：**分片 + 外层线程池反而从 135.5 ms 劣化到 178.3 ms**，说明 BLAS 内并行 × 外层线程池会超订阅。分片数、`cpu_blas_threads`、`cpu_query_threads` 必须一次性校准。

线程排布建议：

- B≥8 大 GEMM：`BLAS threads=C, query threads=1`；
- B=1 低延迟：`BLAS threads=2～4, query shards=C/(2～4)`；
- 3～4 通道并发共享同一线程池，不能出现“4 通道 × 8 查询 × 16 BLAS 线程”的超订阅；
- NumPy 官方也提醒 BLAS 可能自行多线程，外层并行时要把 BLAS 限为 1 或做总线程预算。

### 4. 人脸多探针批量化

当前人脸通道是“探针数 × 一次 512 维全表扫描”。  
应把多探针拼成 `Q` 矩阵，一次 GEMM，再按 `vector_id` 取 max。这个优化 CPU/GPU 都受益。

### 5. 同表同过滤条件的通道合并查询

视觉/文本语义共享同一个 media 向量表，如果 `where` 和候选集相同，可把多个通道查询拼进同一 `Q`，减少全表扫描次数。不同 `where` 分组处理。

### 6. 先收敛 top_k

`top_k=10000` 是召回上限，不一定是展示需要。先把每通道 top_k 收敛到实际展示/融合需要，能直接减少结果物化和 RRF 字典操作。这个不改语义，成本最低。

### 7. 暂不推荐过早 IVF/PQ

24 万规模下，额外索引维护复杂度可能高于一次 0.369 GFLOP 的收益。IVF_PQ/SQ8 定位为百万级或内存紧张时的后备。`build_indexes.py` 可建 IVF_PQ，但巡检链路目前主动删向量索引，需先阶段 0 基准确认收益。

---

## 三、GPU 端如何实现相似度加速

### 1. 可行路径：常驻显存 + 分块 GEMM + 设备侧 top-k

推荐 GPU 内核不是“24 万次 Python cosine 搬 CUDA”，而是：

```text
Vg = normalize(V).cuda()          # 进程生命周期常驻，支持增量 append
Qg = normalize(Q).cuda()
for tile in row_tiles:            # 例如 16384～65536 行
    S = Qg @ Vg[tile].T           # fp16 输入、fp32 accumulate（若硬件/库支持）
    idx, val = torch.topk(S, k, dim=1)
    更新全局 (id, score) top-k
只回传 top_k
```

关键要求：

- **向量库常驻显存**，不能每次 search 把 737 MiB 搬上 GPU；
- 写库成功后只把新增行 H2D append，同步 ID→行号映射、范数、删除/可见性版本；
- Lance 表 compaction/版本变化时，GPU cache 以 manifest/version 为键失效或增量校验；
- 分块 GEMM，**不要物化完整 `B×N` 分数矩阵**；B=64 时 24 万×4 ≈ 58.6 MiB，仍有压力；
- 每块 `torch.topk`，维护全局堆，只 D2H top_k；
- 多 GPU 首发只用 device 0，24 万规模多卡分片收益不充分。

### 2. 显存预算

- 视觉 fp32：240000×768×4 = **737.28 MiB**；
- 视觉 fp16：**368.64 MiB**；
- 512 维人脸 24 万行 fp32：**491.52 MiB**；fp16：245.76 MiB；
- 预计算 fp32 范数：0.92 MiB/库；
- 加工作区、驱动、输出、预留，6～8GB 独显可以常驻视觉库；如果视觉+人脸同时常驻，fp32 约 1.23GB，加工作区/驱动，6GB 可用但需实测，8GB 更稳；
- 建议 `gpu_memory_reserve_ratio=0.15`。

### 3. batchsize

- 界面可指定 `batchsize`，默认 **8**，范围 1～64；
- 视觉 fp32 默认 8，人脸默认 16；
- 交互场景 `batch_wait_ms` 默认 0，最多 1～3 ms 微批；不要为了 GPU 占用人为推迟交互查询；
- GPU tile 从 32/64 条查询 × 16384～65536 行候选起步；
- CPU 实测 bs=16 最佳，但默认 8 更保守，界面可调。

### 4. fp16 只做存储/带宽优化，不做默认排序精度

- fp16 V 常驻，查询 fp32；
- GEMM fp16 输入、fp32 accumulate；
- 范数保留 fp32；
- 当 `|score_cpu - score_gpu| > 2e-3` 或 top-100 名次差异 >1，触发 fp32 重算；
- 阈值需用真实 24 万向量标定；
- `fp16_storage` 默认 false，验证后才开。

### 5. Faiss-GPU 与 cuVS 的边界

- **Faiss-GPU 有两个硬阻断**：
  1. 传统 Faiss GPU 的 k 与 nprobe 必须 ≤2048，而项目 top_k=10000；
  2. Faiss GPU 未支持 CPU 版完整 IDSelector 过滤语义，公开 issue 维护者确认。
- **cuVS** 的 brute-force 支持 per-query bitmap prefilter（1 允许、0 排除），更贴合，但 Windows/Conda/CUDA 依赖门槛高，需独立可行性门禁。
- **LanceDB `accelerator="cuda"` 只加速索引构建，不是查询 GPU 化**；文档没有承诺 `table.search(...).prefilter(True)` 在 GPU 执行。
- 因此 Faiss-GPU/cuVS 只作实验对照，不进入默认依赖；首发用 Torch GEMM + topk 最稳。

### 6. prefilter 必须等价

prefilter 必须发生在候选进入相似度内核前，或通过 bitmap 屏蔽。  
**绝不能在 GPU 先取全局 top_k 再过滤**，那会改变语义并可能返回不足 k。  
如果 SQL WHERE 编译成 bitmap，必须保证删除行、空向量、NaN/Inf、ID 映射与 Lance planner 一致；无法确认下推等价时自动回退 Lance 原路径。

选择率策略建议：

- `s = eligible_rows / total_rows`；
- `s > 0.25`：掩码后批量 gather + GEMM；
- `s < 0.25`：候选 ID 批量取向量 + 小 GEMM；
- 无法低成本获得候选集合：仍走 Lance 原路径。

---

## 四、CPU + GPU 混合计算

推荐混合形态不是“CPU 和 GPU 随意各算一半”，而是**统一分片协议下的确定性 top-k 归约**。

### 1. 分片粒度

- **row 数据并行（默认）**：GPU 持有 `V_gpu[0:g]`，CPU 持有 `V_cpu[g:N]`；两侧算本地 top_k，再按全局 row id 归并；
- **query 任务并行**：奇数 query 走 GPU、偶数走 CPU，适合低候选/高过滤；
- **channel 分片**：视觉 GPU、人脸 CPU，适合通道差异明显；
- 三种不能同时无界展开；默认 row，低候选切 query，通道差异明显时 planner 选 channel。

### 2. 混合比例与参数

- `hybrid_gpu_ratio` 默认 **0.7**，界面范围 0.1～0.9；
- `hybrid_shard_mode`：`row/query/channel`，默认 `row`；
- 混合默认关闭，只有基准显示 GPU 常驻可用、CPU 仍有空闲、prefilter 可一致编译后才启用。

### 3. 确定性归并

每个 worker 返回：

```text
(global_id, float32_score, shard_id, shard_rank)
```

主归并按 `(-score, global_id)` 稳定排序；不能用 Python dict 按分数覆盖，不能依赖 shard 完成顺序。  
若 `|score 差| < eps_rank`（默认 1e-6，按真实 embedding 分布校准），回算 fp32 高精度点积与范数做 tie-break；仍相同按 global_id 升序。  
这样同一输入和分片边界下结果可重复。cuVS 官方也提醒 brute-force 精确但 ties 可能跨运行顺序不同，cutoff 附近增加 k 有助于稳定比较。

### 4. 双缓冲与 watchdog

GPU 用 2 个 stream 分阶段：H2D/查询归一化、GEMM/topk、D2H；CPU 线程池处理另一分片。  
所有 GPU 调用设 watchdog：队列等待、kernel、D2H 总超时超阈值则取消本批并让 CPU 全量兜底；已返回准确结果不能回滚，后续查询切 degraded CPU。

混合理论收益上限：全库至少被两侧读一次，70% GPU + 30% CPU 理想时延约 `max(0.7T_gpu_scan, 0.3T_cpu_scan)+merge`，不是简单取 GPU 全量时延。

---

## 五、界面配置与回退状态机

### 1. 普通用户只暴露三项

| 界面项 | 默认 | 范围 | 说明 |
|---|---:|---|---|
| 计算后端 | `auto` | auto / 仅 CPU / 仅 GPU / 混合 | 无 GPU 时 auto 恒为仅 CPU |
| 批大小 batchsize | **8** | 1～64 | 程序默认值即表中默认；界面覆盖后写配置 |
| GPU 占比（仅混合） | 0.7 | 0.1～0.9 | 数据并行的行分片比例 |

高级项折叠：`cpu_blas_threads`、`cpu_query_threads`、`cpu_chunk_rows`（默认 16384）、`gpu_chunk_rows`（65536）、`hybrid_shard_mode`（row/query/channel）、`batch_wait_ms`（默认 0，交互优先）、`fp16_storage`（默认 false）、`fallback_enabled`（true）。

配置建议独立 `MS_DATA_DIR/similarity_config.json`，与 `llm_config.json` 解耦，避免 LLM 热切换清空池时误伤相似度后端。

### 2. 后端接口

新增 `SimilarityBackend`，不改 `LanceVectorIndex.search` 签名：

```text
SimilarityBackend.search_batch(Q, where, top_k) -> (ids, scores, meta)
warmup() / append(rows) / invalidate(table_version) / stats()
meta: {backend, fallback_reason, timing, device, batchsize}
```

原结果字段逐字不变，`meta` 为可选附加字段；通过 feature flag + `/api/admin/similarity/config` 与 `/api/admin/similarity/status` 切换；`scripts/doctor.py` 增加“相似度后端”诊断段。

### 3. 回退状态机

`Uninitialized → Probing → Ready(CPU/GPU/Hybrid) → DegradedCPU`

触发回退条件：

- GPU 不可用、CUDA 驱动/torch CUDA 导入失败；
- 显存不足；
- kernel/D2H 异常；
- 结果含 NaN/Inf；
- prefilter 无法等价编译；
- 单批异常只回退该批；连续失败达到阈值进入 `DegradedCPU`，指数退避后 health probe 恢复。

即使选“仅 GPU”，兜底仍是 CPU，只影响性能不改变 API 语义。无 GPU、本地 loopback 默认 CPU GEMM，不启动网络或 Triton server。

### 4. auto 校准

`auto` 不是猜，而是短校准：

- 首次 warmup 用代表性查询测 Lance 原路径、CPU GEMM；
- 检测到 CUDA、驱动、torch CUDA、可用显存、符号正常后，用 16/64 条探测 batch 测 GPU；
- 默认优化交互 P95；若 GPU 相对 CPU GEMM 收益低于 **15%**，选 CPU；
- 校准结果按 GPU UUID、驱动、torch 版本、表版本缓存，环境变化失效。

---

## 六、验收与风险

### 验收门槛建议

- f32 CPU GEMM 与原路径 Recall@k = 1.0；
- fp32 GPU Recall@100 ≥ 0.9999，top-10 集合变更率 ≤ 0.1%；
- fp16 Recall@100 ≥ 0.999，fp32 复核率 < 1%；
- GPU 相对 CPU GEMM 的 P95 提升 ≥ 15% 才默认启用；
- 任何情况下 prefilter 结果集不得出现非法行；
- 测试必须报告 per-channel Recall@k、rank correlation、RRF output set agreement、top-1/top-10 变更率，不能只看 cosine MSE；
- cutoff 附近构造近重复/完全等分向量，验证稳定排序和 `global_id` tie-break。

### 最大风险排序

1. **prefilter 与结果口径漂移**：GPU 先 top-k 再过滤是错的；SQL WHERE 编译 bitmap 必须与 Lance 一致；
2. **GPU/CUDA/Conda/Windows 环境碎片化**：cuVS/FAISS 安装矩阵需独立门禁；
3. **top_k=10000 与边界 tie 导致“假召回下降”**：实测 bs=1 与 bs=8 数学等价但 Recall@100=0.99938，说明必须 fp32 复核 + global_id tie-break；
4. **线程池超订阅**：4 通道 × 8 查询 × 16 BLAS 线程不可；
5. **为 24 万规模过早引入 IVF/PQ**：维护复杂度可能高于收益。

---

## 七、建议的落地顺序

**阶段 0（2～3 人日）**：目标机建立可复现基准，固定 Lance 原路径为 ground truth。用 `tools/verification/bench_similarity.py --backend all --n 240000 --json` 在用户的 Windows + Conda GPU 环境复测。沙盒无 CUDA，GPU/混合收益不能外推。

**阶段 1（3～5 人日）**：仅 CPU GEMM 后端。归一化 cache、行分片、局部 top-k、线程池与 BLAS 线程校准；不改签名；零精度损失、无新增重依赖。达到门槛即可作为默认。

**阶段 2（3～5 人日）**：可选 Torch GPU 后端。先只支持无过滤或可安全下推的连续候选；向量常驻、增量 append、设备侧 top-k、完整 CPU 回退。Faiss 仅实验对照，cuVS 先做 Windows/Conda 安装 spike。

**阶段 3（3～5 人日）**：hybrid 与界面配置。先 row-shard，再 query/channel；确定性归并、GPU watchdog、诊断信息。普通用户只暴露 auto/CPU/GPU、batchsize、混合比例。

**阶段 4**：灰度与规模化备选。按无 GPU、有 GPU 但禁用、GPU ready、hybrid 四组灰度；先影子执行比较结果，再逐步接管。数据到百万级再评估 IVF_PQ/IVF_SQ、SQ8/fp16 + refine。

**v4 发版边界**：当前 `LanceVectorIndex.search` 是唯一检索路径，v4 不动核心检索路径，相似度后端改造作为 v4.1 议题。最低成本先手是：收敛每通道 top_k 到实际展示需要 + 评估 `build_indexes.py` 的 IVF_PQ 是否值得，但都要先跑阶段 0 基准。

---

## 最终回答

**可以 GPU 端计算相似度，但推荐“CPU 批量 GEMM 先行，GPU 可选，混合后置”。**  
CPU 端已经能通过 `Q @ V.T` 批量 GEMM 拿到约 3.1× 延迟下降且零精度代价；GPU 端可行路径是“向量常驻显存 + 分块 `Q@V.T` + 设备侧 top-k + 增量 append + prefilter bitmap 等价下推”，不是直接换 Faiss-GPU。混合用 row/query/channel 分片 + 确定性归并 + watchdog 回退。界面提供 `auto/cpu/gpu/hybrid`、batchsize 默认 8（1～64）、混合比例默认 0.7（0.1～0.9）；GPU 不可用/显存不足/异常时按请求回退 CPU，连续失败降级 `DegradedCPU`。下一步最关键不是继续讨论理论，而是在目标 Windows+Conda GPU 机跑同一基准脚本，拿到第一手 GPU/混合数字，再决定 auto 是否默认启用 GPU。