# 24 万级多模态向量检索中余弦相似度计算的 CPU / GPU / 混合加速方案调研

## 执行摘要

对 PolySeek / media-search 当前规模（约 24 万图片、800 多视频、768 维 SigLIP2、512 维人脸、prefilter 后暴力余弦、top_k 最高 10000、3～4 通道并发）而言，**计算本身并不大：一次 768 维全表精确余弦只有 240000×768 = 1.843 亿 MAC，即 0.369 GFLOP**；真正决定体验的是当前实现把“一对多相似度”落成了 Rust 侧逐向量 SIMD 迭代器，而不是批量 GEMM，并且每次查询还承担 Python/Rust 边界、Arrow 批扫描、掩码构造、top-k 归并和结果物化。官方 Lance 余弦实现确实是 `norm + dot + 1-distance` 的逐行迭代器，代码路径中没有 BLAS/GEMM 调用[1]。因此推荐顺序是：**第一优先级为“仅 CPU”的批量 GEMM / BLAS + 分片 + 查询与通道并行；第二优先级才是 `torch` 常驻 GPU 的可选后端；混合模式作为后续增强，而不是首发默认**。原始 fp32 视觉向量仅 737.28 MiB，fp16 为 368.64 MiB，常见 6～8GB 独显可以常驻；但 top_k=10000、Faiss-GPU 的 k≤2048 限制、IDSelector/prefilter 语义缺口，会使“直接换 Faiss-GPU”成为高风险路线。最大风险不是峰值算力，而是 **prefilter 语义、边界打分与排序细节、GPU 环境碎片化**；必须以新增 `similarity_backend` 实现和等价性测试隔离，不修改既有 `LanceVectorIndex.search` 签名。

## 一、问题边界与结论口径

本报告只讨论“标量过滤之后，对候选向量做余弦打分并取 top-k”的计算路径，不把端到端检索器重写、模型训练、存储格式迁移或分布式部署纳入范围。已知检索入口为 `table.search(query).distance_type("cosine").where(where, prefilter=True).limit(top_k)`，分数为 `1 - _distance`；Lance 官方定义 cosine distance 为越小越近，Lance Rust 源码中的具体表达是 `1.0 - xy / x_norm / y_norm`[1]。这与项目“score = 1 - distance”的换算一致：score 越大越相似。需要特别注意，Lance 返回的 `_distance` 是余弦距离而不是“余弦相似度”，如果距离因浮点误差出现极小负值，`1-distance` 会略大于 1；护栏只应截断最终展示值，不应在排序前无差别钳位，否则可能改变边界顺序。

**本项目的首要矛盾是内核形状而非算术强度不足。** 当前“n 次一对一相似度”在 Lance 无索引精确路径中按 Arrow 批次扫描，在 Rust `lance-linalg` 中对每个候选向量调用 SIMD cosine；它利用了 f32/f16 的 AVX2/AVX-512/NEON 等指令，但 `cosine_batch` 返回的是逐项迭代器，而非 `[B,Q]×[Q,N]` GEMM[1]。这在单次查询时并不荒谬：GEMM 的理论计算量完全相同，但逐行路径难以持续喂满多核、难复用查询范数和缓存块，且每批都产生距离数组、局部堆和 Python 侧对象。若把同通道若干查询拼成矩阵，计算会自然成为 BLAS/cuBLAS 擅长的形状。

**24 万规模决定了“精确优先、近似可选”。** 一次全表 f32 向量读取量为 24万×768×4 = 737.28 MiB；若只做 dot 和为 top_k=10000 维护堆，算术与内存访问的比并不支持“GPU 必然快”。GPU 只有在向量常驻显存、批量查询、输出不回传全量距离矩阵时才容易胜出。若每次都 H2D 搬运 737 MiB，PCIe 4.0×16 的理论 31.5 GB/s 也要约 23 ms，实际有效带宽与驱动开销更高；单查询 0.369 GFLOP 的算术量不足以隐藏这种搬运。因此 GPU 方案的核心不是“买更快的卡”，而是**进程生命周期内常驻 V 矩阵、增量 append、只在设备侧输出 top-k**。

![24万×768向量的显存预算](PolySeek_相似度加速调研附件/fig1_memory.png)
*图 1：不同存储口径下的常驻显存。数据来源：按 N=240000、D=768 精确计算；PQ 96 字节/code 按 Faiss GPU 文档允许上限估算。*

[下载预算计算表](PolySeek_相似度加速调研附件/data_budget.csv)

## 二、现状归因：当前“n 次一对一”究竟由谁计算

**当前热路径是 Lance/Rust 列式扫描 + Arrow 批次 + SIMD 逐向量内核，而不是 Python 循环，也不是 NumPy BLAS。** Python 的 LanceDB query builder 主要把查询向量转为 float32、保存 filter/prefilter/k/metric，然后交由 Rust scanner。Rust 查询对象设置 nearest、filter、prefilter、nprobes 等字段并形成 streaming scan。Lance 的 cosine 源码先计算查询范数，再对 batch 按 dimension 切块并逐条调用 cosine_fast；f32 使用 SIMD load/mul/add/reduce，f16 在对应 CPU 特性下分派到 AVX2、AVX-512 或 NEON 内核[1]。因此“Python 循环慢”不是当前主因，真正的可优化空间在于把**多行候选 × 多查询**一起送入 GEMM，以及避免重复范数、重复掩码和重复结果物化。

**Rayon/线程池存在，但不等于一次 cosine 已充分利用全部核心。** Lance 扫描可以并发读取 fragment/batch，prefilter 会构造 row-id mask；其并行度受 fragment 数、batch 大小、IO、调度器和 top-k 归并影响。即使多个片段并行，每个片段内部仍可能逐向量调用 SIMD 内核。对于 24 万行、单个大 Lance fragment，如果扫描并行度不足，“多核已用满”不能从代码存在线程池直接推出。Windows Conda 环境中 NumPy 可能链接 OpenBLAS/MKL，PyTorch 可能使用 OpenMP/oneDNN；NumPy 官方明确提醒线性代数后端可能自行使用多线程，外层线程池再并行会造成 oversubscription[2]。因此任何“查询并行 × BLAS 线程”都必须有总线程预算。

**prefilter 会把理论 O(ND) 变成随选择率变化的问题，但也可能引入比 cosine 更贵的掩码成本。** Lance 官方说明 prefilter=True 是在 top-k 选择前限定候选行，prefilter=False 则是先取 top-k 再过滤，可能返回不足 k 条[3]。对高选择率过滤（例如仅限定媒体库），过滤后仍需扫描大部分向量，GEMM 收益最大；对极低选择率过滤，先生成 bitmap/row-id mask 再 gather 候选向量可能比直接扫描更慢，也破坏连续矩阵布局。合理策略是：候选比例 `s = eligible_rows / total_rows` 高于阈值（建议初值 0.25，需实测）走“掩码后批量 gather + GEMM”；低于阈值走“候选 ID 批量取向量 + 小 GEMM”；无法低成本获得候选集合时仍调用 Lance 原路径。

**当前结果通道的 top_k=10000 是比余弦本身更隐蔽的成本。** 每个通道保留 10000 个 `(score,id)`，3～4 个通道即至少 3～4 万个结果记录；Python 排序、Arrow/Pandas 转换和 RRF 字典操作可能超过 GEMM 时间。内核优化必须返回紧凑的 `(int64 id, float32 score)`，避免先构造 24 万×查询数的完整距离矩阵。RRF 只使用名次，公式通常为 `sum(weight/(rank+k0))`，因此不跨通道比较 cosine 原始值；这降低了量化误差跨通道传播风险，但不意味着边界名次抖动无害，详见第六章。

## 三、CPU 方案：从逐向量 SIMD 升级为批量 GEMM 与分片归约

### 3.1 CPU 计算模型与预算

把库向量矩阵记为 `V ∈ R^{N×D}`，查询矩阵为 `Q ∈ R^{B×D}`，且两者按余弦归一化，则 `S = Q @ V^T ∈ R^{B×N}`。每查询主 GEMM 为 `2ND` FLOP，24 万×768 即 368.64 MFLOP；512 维人脸为 245.76 MFLOP。若额外在 fp32 下计算范数，库范数可随数据常驻并增量维护，查询范数仅 O(BD)。top-k 的复杂度约为每查询 `O(N log k)`；k=10000 时不能忽略。因而 CPU 优化要同时解决三件事：用 GEMM 降低逐行调度和循环开销；用行分片把内存流与 top-k 归并并行；控制 BLAS 线程、查询线程与通道线程的乘积。

![查询批量与理论计算量](PolySeek_相似度加速调研附件/fig2_gflop.png)
*图 2：批量增加只线性增加总 FLOP，但为 GEMM 和设备占用提供更好形状。数据来源：按 2·B·N·D 计算，未含范数、top-k 与传输。*

**推荐 CPU 基线是“归一化向量常驻 + `numpy.dot`/`torch.matmul` 批量 GEMM + 分块 top-k”。** 为兼容 numpy<2，优先用现有 NumPy/已安装 torch；启动时探测 BLAS 与线程，而非假定 MKL。查询进入通道后等待极短 micro-batch 窗口（建议 1～3 ms 或最多 8/16 条；本地交互可为 0，即立即执行），归一化后调用一次 GEMM。对 N=240000 不分块时，B=16 的分数矩阵为 16×240000×4 ≈ 14.65 MiB，完全可行；B=64 约 58.6 MiB，仍有 L3/cache 压力但可接受。若同时处理多通道，必须按通道分别计算，因为维度和权重不同。

### 3.2 分片、查询级与通道级并行

**行分片适合提高多核利用率，但分片数不能机械等于核数。** 将 V 按 8192～65536 行切为连续块，每块输出本地 top_k；最终对少量块结果做归并。连续块保留顺序访问，每个线程维护局部堆，避免全局锁。分片过细会导致重复查询范数、归并开销和线程调度；分片过粗会出现尾延迟。建议默认 chunk_rows=16384（视觉）与 24576（人脸，因维度低可稍大），由基准在真实 CPU 上选择。Lance row group/fragment 可作为初始分片边界，因为能复用现有元数据与 mmap 页局部性；但不应强制与 fragment 完全一致，否则小 fragment 会导致任务碎片。

**查询并行应服从 BLAS 内并行。** 若物理核为 C，建议总并行槽位约 `min(物理核数, 内存带宽饱和点)`。两种线程排布需基准比较：一是 `BLAS threads=C, query threads=1`，适合 B≥8 的大 GEMM；二是 `BLAS threads=2～4, query shards=C/(2～4)`，适合 B=1 的低延迟交互。3～4 个检索通道可以并发，但通道并发与查询并行共享同一线程池；不能出现“4 通道 × 8 查询 × 16 BLAS 线程”的超订阅。NumPy 官方建议在外层已并行时把 BLAS 限为 1，以避免争抢[2]。实现应提供 `cpu_blas_threads`、`cpu_query_threads`、`cpu_channel_threads`，并在 auto 模式下做一次性校准。

**CPU 上的批量化优先于过早引入 IVF_PQ。** 各手段的适用边界如下：

| 手段 | 适用条件 | 预期收益量级 | 精度/内存/维护代价 | 结论 |
|---|---|---:|---|---|
| 查询向量矩阵化 GEMM | 同通道可微批；候选连续 | 对当前逐行路径可达数倍，需实测 | 无精度损失；B×N 分数工作区 | 首选 |
| 行分片 + 局部 top-k 归并 | 多核、单查询低延迟 | 近线性至带宽上限，之后衰减 | 无精度损失；归并逻辑 | 首选 |
| 查询/通道并行 | 多查询或 3～4 通道并发 | 降低总时延，可能增单查尾延迟 | 需防超订阅 | 有条件首选 |
| 库范数预计算 | cosine 重复查询 | 减少每查 O(ND) 范数读取/计算 | 240000×4≈0.92 MiB | 必做 |
| mmap/页缓存常驻 | 内存充足、冷启动敏感 | 降低首次查询 IO | RSS 与 OS 页面压力 | 建议 |
| fp16 存储 | 内存/带宽受限且 CPU 有有效 fp16 内核 | 理论带宽减半，实测不确定 | 边界排名微变；需双路径校验 | 可选 |
| SQ8/PQ | N 远大于 24 万或内存不足 | 扫描与内存显著下降 | 有召回损失、训练/重建/版本维护 | 暂不推荐 |
| IVF_PQ/IVF_SQ | 可接受 ANN、过滤后候选仍大 | 扫描量按 nprobe/分区下降 | recall 需调 nprobe/refine；索引维护 | 规模化备选 |
| 标量索引下推 | 过滤高选择性 | 若候选大幅缩小则显著 | 索引维护；查询 planner 不一定下推 | 建议评估 |

Lance/LanceDB 支持 IVF、PQ、SQ、RQ、HNSW 等组合，但“建立索引”不自动意味着所有过滤和精确路径下都能使用；官方同时说明 prefilter 使候选受约束但不让 ANN 变成精确搜索[3]。对 24 万行，额外索引的维护复杂度可能高于一次 0.369 GFLOP 的收益。应将量化/IVF 定位为数据增长到百万级或内存紧张时的后备，而不是发版阻塞项。

## 四、GPU 方案：常驻显存、设备侧 top-k 与过滤兼容性

### 4.1 显存与计算预算

视觉库 fp32 为 737.28 MiB，fp16 为 368.64 MiB；512 维人脸若同为 24 万行，fp32 为 491.52 MiB、fp16 为 245.76 MiB。预计算 fp32 范数仅 0.92 MiB/库。单查询 B=1 时，若物化完整分数矩阵需 240000×4 ≈ 0.92 MiB，B=64 则 58.6 MiB；因此不应在 GPU 上保存完整 `B×N` 分数再用 PyTorch 排序，而应分块 GEMM + 每查询局部 top-k，或调用 cuVS brute-force。cuVS 官方说明其内存主体为数据集、可选范数、当前 query batch 与输出缓冲区，不另建图或分区索引[4]。以“视觉 fp16 + 范数 + B=64 分数/索引工作区 + 输出”估算，500 MiB 级基础占用之外仍需数百 MiB 中间区；把 1.5 GB 作为最低可用显存门槛偏稳妥，2 GB 以上更合适，最终峰值需实测。

**首选 GPU 内核是“归一化 + `Q@V.T` + 分块 top-k”，而不是把 24 万次 Python cosine 搬去 CUDA。** Torch 方案最易融合到现有可选依赖：进程启动时把 `V`、范数、有效 ID 映射常驻 CUDA；查询归一化后 `scores = Q @ V.t()`；逐 tile 调 `torch.topk`，保留全局 `(id, score)`；只回传 top_k。若安装 CUDA 扩展，可进一步采用 cuVS brute-force；cuVS 明确支持 exact brute-force、独立工作分片的 stream pool 和 bitmap prefilter[4]。Triton/Cupy 自定义 kernel 仅在 profiler 证明“归一化+gather+mask+top-k 融合”是瓶颈时才值得；首发不应自研 kernel，因为正确性、Windows 编译、驱动兼容成本远高于调用成熟 GEMM/top-k。

### 4.2 batchsize 与 GPU 常驻策略

**默认 batchsize 应由显存与尾延迟共同决定，而不是追求最大吞吐。** 建议视觉 fp32 默认 B=8，允许界面 1～64；人脸默认 B=16；hybrid 的 GPU tile 从 32 或 64 条查询、16384～65536 行候选起步。B=1 时 kernel launch、同步和 Python 调用占比高；B=8～32 通常能改善占用，但本地交互的等待窗口会损害首字/首屏延迟。应实现动态微批：队列在 `batch_wait_ms` 内凑批，队列空则立即执行。不要为了 GPU 占用人为推迟交互查询。

**向量库必须常驻显存并支持增量 append。** 启动或首次使用 GPU 后端时加载 V；写库成功后仅把新增行 H2D append，并同步 ID→行号映射、范数、删除/可见性版本。若 Lance 表发生重写、compaction、版本变化，GPU cache 必须以 manifest/version 为键失效或增量校验。绝不能“每次 search 都把全库搬运到 GPU”。对于多 GPU，首发只使用 device 0；多卡分片会增加归并和版本一致性复杂度，收益在 24 万规模下不充分。

### 4.3 Faiss、cuVS 与 LanceDB GPU 的边界

**LanceDB 的官方 GPU 能力是索引构建加速，不是可直接替换当前搜索的 GPU 查询 API。** 文档说明 Embedded 可用 `accelerator="cuda"` 手动训练 IVF_PQ，要求 PyTorch>2.0；自动 GPU indexing 仅 Enterprise。文档没有承诺 `table.search(...).distance_type("cosine").prefilter(True)` 会在 GPU 执行[5]。因此不能把“create_index 支持 cuda”宣传成“LanceDB 查询已 GPU 化”。

**Faiss-GPU 对本项目有两个直接阻断项。** 其一，传统 Faiss GPU 的 k 与 nprobe 必须 ≤2048，而项目 top_k 上限为 10000；虽然可通过过采、分片或 cuVS 路径规避，但这已经不是简单替换。其二，Faiss GPU 未支持 CPU 版完整的 IDSelector 过滤语义；公开 issue 维护者明确确认 IDSelector-based filtering 不在 GPU 实现中支持[6]。Faiss `IndexFlatIP` 可做 cosine（预先归一化），但 prefilter 需要外部候选 gather，可能重新引入大量 H2D/D2H。Faiss-GPU 因而是“可基准的库”，不是默认后端。

**cuVS 比传统 Faiss-GPU 更贴近本项目过滤需求，但部署门槛更高。** 其 brute-force API 可接收 per-query bitmap，1 表示允许、0 表示排除[4]，语义上可映射 prefilter；不过 Lance SQL WHERE 到设备 bitmap 的编译、ID 重映射、候选版本一致性都需要自研。cuVS Python 的 Windows wheels、CUDA runtime、驱动和 Conda 兼容矩阵必须作为独立可行性门禁；官方能力不等于项目现有 Windows+Conda 环境可直接安装。若基准显示 Torch GEMM 已能达到要求，应避免为少量尾延迟引入这一依赖。

## 五、混合方案：数据并行 + 任务并行的确定性归并

**推荐混合形态不是“CPU 和 GPU 随意各算一半”，而是统一分片协议下的可重复 top-k 归约。** 数据并行按 row range 切分：GPU 持有 `V_gpu[0:g]`，CPU 映射/持有 `V_cpu[g:N]`；两侧对相同归一化查询计算本地 top_k，再按全局 row id 归并。GPU 比例 `g/N` 初始建议 0.7：让 GPU 承担连续大块，CPU 利用其已常驻页缓存并覆盖 GPU 回退。比例必须可配置，不应写死。任务并行还包括：按查询分片（奇数 query 走 GPU、偶数走 CPU）和按通道分片（视觉 GPU、人脸 CPU）。三者不能同时无界展开；建议默认 **数据并行**，低候选/高过滤时切 **查询并行**，通道差异明显时让 planner 选择通道映射。

**混合归并必须消除设备边界造成的排序偏差。** 每个 worker 返回 `(global_id, float32_score, shard_id, shard_rank)`，主归并按 `(-score, global_id)` 做稳定排序；不能用 Python `dict` 按分数覆盖，也不能依赖两侧 shard 完成顺序。若 score 差值小于 `eps_rank`（默认建议 1e-6，需按真实 embedding 分布校准），回算 fp32 高精度点积与范数做 tie-break；仍相同则按 global_id 升序。这样同一输入和分片边界下结果可重复。cuVS 官方也提醒 brute-force 是精确的，但 ties 可能导致跨运行顺序不同，cutoff 附近增加 k 有助于稳定比较[4]。

**CPU 线程池与 CUDA stream 应通过双缓冲重叠，而不是共享可变分数矩阵。** GPU 用 2 个 stream：H2D/查询归一化、GEMM/topk、D2H 分阶段；CPU 线程池处理另一分片。短查询不值得 CUDA Graph；若 B 固定且 benchmark 证明 launch 开销显著，可后续评估 graph。所有 GPU 调用设 watchdog：队列等待、kernel、D2H 总超时超阈值则取消本批并让 CPU 全量兜底。已返回的准确结果不能因超时回滚；后续查询切到 degraded CPU 模式。

![三种策略的定性决策矩阵](PolySeek_相似度加速调研附件/fig3_decision.png)
*图 3：推荐先 CPU GEMM，GPU 作为可回退后端；评分为本报告依据官方能力边界作出的工程判断，不代表硬件实测。*

混合方案的理论收益有上限：全库必须至少被两侧读取一次，若 GPU 比例 70%、CPU 30%，理想时延约为 `max(0.7T_gpu_scan, 0.3T_cpu_scan)+merge`，而不是简单取 GPU 全量时延。若 CPU 与 GPU 显存/内存间存在版本不一致，收益再大也不能掩盖错误。因此混合默认关闭，只有在基准显示 GPU 常驻可用、CPU 仍有空闲、prefilter 可一致编译后才启用。

## 六、正确性、口径与工程护栏

**余弦口径的唯一真值应以 Lance `_distance` 为准，GPU 只负责产生等价排序证据。** 排序分数定义为 `score=cosine_similarity=dot(q,v)/(||q|| ||v||)`；Lance distance `d=1-score`。新后端应返回 score，兼容层再返回与原 API 一致的 `_distance=1-score`。归一化 GEMM 与 Lance 原始逐向量路径因求和顺序和 rsqrt 实现不同，float32 ULP 不会逐位相同；这可以接受，但须在 cutoff 附近做双重校验。

**fp16 只建议作为存储/带宽优化，不应成为默认排序精度。** 建议流程为 fp16 V 常驻，查询 fp32；GEMM 用 fp16 输入、fp32 accumulate（硬件/库保证时），范数用 fp32；当 `|score_cpu-score_gpu| > 2e-3` 或 top-100 名次差异超过 1 时触发 fp32 重算。阈值是工程初值而非数学保证，应用真实 24 万向量标定。若 GPU 只有 fp16 accumulate 或驱动路径不支持 fp32 accumulate，则应禁用该设备的快速路径。NVIDIA 资料也提醒大 reduction 和部分操作用 fp16 可能损失精度，因此范数保留 fp32 是必要护栏[7]。

**top-k 归并必须是确定性的，且要保护 prefilter 语义。** 同一 query、同一表版本、同一 eligible row set 下，重复执行应返回相同 top_k ID 序列；评分允许微小浮点差。边界相等时以 global_id 决定，而不是设备顺序。prefilter 必须发生在候选进入相似度内核前或等价地通过 bitmap 屏蔽；绝不能在 GPU 先取全局 top_k 后再过滤，那会改变语义并可能返回不足 k。若把 SQL WHERE 编译成 bitmap，必须保证删除行、空向量、NaN/Inf、ID 映射与 Lance planner 完全一致。对于无法确认下推等价的谓词，自动回退 Lance 原路径。

**RRF 降低了分数尺度敏感，但没有消除名次敏感。** RRF 只看每通道 rank，因此 0.9000 与 0.9001 本身不会因加权直接改变融合分；但若两者跨越 top-k cutoff 或互换相邻 rank，便可能改变最终顺序，尤其权重不同且多通道候选重合时。测试不能只报告 cosine MSE，还要报告：per-channel Recall@k、rank correlation、RRF output set agreement、top-1/top-10 变更率。应在 cutoff 附近构造近重复向量和完全等分向量，验证稳定排序。

**兼容方式是新增后端实现，不修改既有搜索签名。** 建议新增 `SimilarityBackend` 接口与原 `LanceVectorIndex.search` 并存：原端口继续调用 Lance；新实现提供 `search_batch / warmup / append / invalidate / stats`。通过 feature flag 和 backend enum 切换，返回结构增加可选的 `backend`、`fallback_reason`、`timing`，不改变原有结果字段。这样可独立回滚，也不会让 GPU 依赖变成启动硬依赖。

## 七、配置面、自动选择与回退状态机

**配置模型应让“auto 可解释、manual 可指定、失败可降级”。** 建议配置项如下：

| 配置 | 默认（无 GPU） | 默认（有可用 GPU） | 说明 |
|---|---:|---:|---|
| `similarity_backend` | `cpu` | `auto` | 可选 auto/cpu/gpu/hybrid |
| `cpu_blas_threads` | 物理核数的一半 | 2～4 | 0/auto 表示校准 |
| `cpu_query_threads` | 1 | 1～2 | 与 BLAS 线程联动 |
| `cpu_channel_threads` | 通道数 | 通道数 | 总线程预算受控 |
| `cpu_chunk_rows` | 16384 | 16384 | 视觉，人脸可 24576 |
| `gpu_batchsize` | 8 | 8 | 界面可设 1～64 |
| `gpu_chunk_rows` | 65536 | 65536 | tile 化 GEMM/top-k |
| `gpu_memory_reserve_ratio` | — | 0.15 | 预留驱动与其他进程 |
| `hybrid_gpu_ratio` | — | 0.7 | 仅 hybrid 有效 |
| `hybrid_shard_mode` | — | `row` | row/query/channel |
| `batch_wait_ms` | 0 | 1～3 | 微批等待，交互优先 |
| `fp16_storage` | false | false | 验证后才开启 |
| `fallback_enabled` | true | true | gpu/hybrid 必须兜底 |

**`auto` 应是经短校准后的策略，而不是猜测。** 进程首次 warmup 用代表性查询分别测 Lance 原路径、CPU GEMM；若检测到 CUDA、驱动、torch CUDA、可用显存和符号均正常，再在后台用 16/64 条探测 batch 测 GPU。选择目标可以是 P95 延迟或吞吐，默认优化交互 P95；若 GPU 相对 CPU GEMM 的收益低于 15%，选择 CPU，避免复杂度和功耗换微小收益。校准结果按 GPU UUID、驱动、torch 版本、表版本缓存，环境变化即失效。

**回退必须是按请求可恢复、按进程可降级。** 状态机为：`Uninitialized → Probing → Ready(CPU/GPU/Hybrid) → DegradedCPU`。GPU 不可用、显存不足、kernel/D2H 异常、结果含 NaN/Inf、prefilter 无法等价编译时，记录结构化 reason 并用 CPU 完成本次请求；“仅 GPU”模式的兜底仍是 CPU，只影响性能不改变 API 语义。连续失败达到阈值后进入 DegradedCPU；指数退避后做一次 health probe，成功才恢复。hybrid 若一侧失败，优先把未完成分片交给 CPU，而不是返回部分结果。

**本地 loopback / 无 GPU 的默认行为是 CPU GEMM，不启动网络或服务依赖。** 本地单机场景直接使用进程内库向量与线程池；不引入 Triton server。Triton 只有在未来多模型、多租户、独立 GPU 服务化时才有价值。无 GPU、CUDA driver 不可用、Windows Conda 中 torch CUDA 导入失败，都应静默走 CPU，并在诊断页显示原因，不弹阻塞错误。

## 八、等价性与基准方法

**基准必须把“计算内核”与“完整检索入口”分开测。** 数据用 24 万×768 f32 合成向量，另做 512 维人脸；至少包含均匀分布、聚类分布、归一化边界、近重复、完全等分五类。查询量建议 1000 条 warmup 后统计，top_k 取 10/100/1000/10000，prefilter 选择率取 100%、25%、5%、0.5%。对照组至少为：Lance 原路径、NumPy/torch CPU GEMM、CPU 分片、Torch GPU、cuVS GPU（若 Windows 环境可安装）、hybrid row/query/channel。指标包括 p50/p95/p99 单查延迟、批吞吐、H2D/D2H 字节、显存峰值、RSS、召回率@topk、rank correlation、RRF set agreement、fallback rate。

**正确性分三级，不能只比 top-1。** L0 为数学单测：cosine、零向量、NaN、边界 score；L1 为精确基准：Lance 原路径作为 ground truth，检查 ID set、rank、score；L2 为模糊等价：允许 fp16 float32 容差，近 tie 触发高精度复核。召回率定义为新后端 top-k 与原精确后端 top-k 的交集/k；同时报告 `rank-shift p95` 和 `cutoff disagreement`。RRF 应用真实权重和 3～4 通道同时执行，观察最终融合列表而非只看单通道。

**基准必须记录硬件和软件版本，拒绝跨机外推。** 至少记录 CPU 型号/物理核、内存通道、Windows/Linux 版本、numpy/torch/lancedb 版本、BLAS 实现、GPU 型号/显存/驱动/CUDA、功耗与是否 WSL。报告中的加速比只能在相同机器、相同数据和相同 top_k 下比较。ANN-Benchmarks 的核心方法是同时展示 recall 与 queries/s，而非只报延迟；其公开实验也强调硬件和参数对结果的约束[8]。对本报告未取得目标机实测的数字，均标记为“需实测”。

建议验收门槛（初值，可在评审调整）：f32 CPU GEMM 与原路径的 Recall@k=1.0；fp32 GPU 的 Recall@100≥0.9999、top-10 集合变更率≤0.1%；fp16 模式 Recall@100≥0.999 且 fp32 复核率<1%；GPU 相对 CPU GEMM 的 P95 提升≥15% 才默认启用；任何情况下 prefilter 结果集不得出现非法行。

## 九、分期实施、风险与最终建议

**阶段 0（2～3 人日）：建立可复现基准与原路径真值。** 完成 24 万×768 合成数据、查询集、prefilter 选择率、指标脚本，固定原 Lance 路径为 ground truth。此阶段不接 GPU，先测出当前 Python 端、扫描、cosine、top-k、结果物化各占多少；若 GEMM 并不是主要耗时，后续方案应转向扫描/过滤优化。

**阶段 1（3～5 人日）：仅 CPU GEMM 后端。** 新增接口，不修改签名；实现归一化 cache、行分片、局部 top-k、线程池与 BLAS 线程校准。目标是零精度损失、无新增重依赖、Windows 与 Linux 同源。达到门槛后即可作为发版默认；这也是最低风险且最快收益的路径。

**阶段 2（3～5 人日）：可选 Torch GPU 后端。** 先只支持无过滤或可安全下推的连续候选；向量常驻、增量 append、设备侧 top-k、完整 CPU 回退。Faiss 仅作为实验对照，不进入默认依赖。cuVS 的 Windows/Conda 安装先做 spike，若无法在目标矩阵稳定安装，则明确不纳入发版。

**阶段 3（3～5 人日）：hybrid 与界面配置。** 先做 row-shard，再做 query/channel 调度；实现确定性归并、GPU watchdog、诊断信息。界面提供 backend、batchsize、chunk、hybrid ratio 和高级诊断；普通用户只暴露 auto/CPU/GPU，避免误配。

**阶段 4：灰度与规模化备选。** 按无 GPU、有 GPU 但禁用、GPU ready、hybrid 四组灰度；先影子执行比较结果，再逐步接管。若数据增长到百万级、内存或 latency 不达标，再评估 IVF_PQ/IVF_SQ、SQ8/fp16 与 refine，而不是在当前 24 万规模提前承担 ANN 调参与召回风险。

**最终判断：加速可行，但推荐“CPU GEMM 先行，GPU 可选，混合后置”。** 原因是计算规模小、原始向量可放入内存、当前实现的主要缺陷是内核形状；CPU GEMM 无精度代价且部署一致。GPU 在批量、常驻、纯连续扫描场景有潜力，但 top_k=10000 超过传统 Faiss-GPU 的 k=2048 限制，prefilter 与 Windows/Conda 依赖也是实质风险。混合能提供弹性，却增加分片一致性、确定性归并和故障恢复成本，收益未必超过 CPU+G 单后端。

**最大风险排序为：① prefilter 与结果口径漂移；② GPU/CUDA/Conda/Windows 环境碎片化；③ top_k=10000 与边界 tie 导致表面“召回下降”；④ 线程池超订阅；⑤ 为 24 万规模过早引入 IVF/PQ。缓解原则只有一条：新增可回滚后端、以 Lance 原路径为等价性真值、以真实目标机 P95 决定是否启用，而不是以理论峰值决定。**

## 引用来源

[1] https://docs.rs/lance-linalg/4.0.0/src/lance_linalg/distance/cosine.rs.html
> “cosine_batch ... batch.chunks_exact(dimension).map(move |y| Self::cosine_fast(x, x_norm, y))”

[2] https://numpy.com.cn/doc/stable/user/basics.performant_code.html
> “某些 NumPy 操作，如矩阵乘法和线性代数函数...可能会使用底层 BLAS 库...提供的多个线程。”

[3] https://docs.lancedb.com/search
> “Prefiltering searches within those rows. Postfiltering removes nonmatching rows from the candidates already retrieved.”

[4] https://docs.nvidia.com/cuvs/user-guide/api-guides/indexing-guide/brute-force.md
> “Brute-force is exact, but ties can make result order look different across runs.”

[5] https://docs.lancedb.com/indexing/gpu-indexing
> “GPU acceleration can reduce the time needed to build vector indexes on large datasets.”

[6] https://github.com/facebookresearch/faiss/issues/3924
> “It is correct that IDSelector-based filtering is not currently supported on the GPU implementation.”

[7] https://developer.download.nvidia.com/video/gputechconf/gtc/2019/presentation/s9832-taking-advantage-of-mixed-precision-to-accelerate-training-using-pytorch.pdf
> “For maximal safety, perform ops that sum many values in FP32.”

[8] http://ann-benchmarks.com/edml19/
> “The plot shown depicts Recall ... against Queries per second.”

[9] https://docs.nvidia.com/cuvs/user-guide/api-guides/other-ap-is/pairwise-distances
> “Avoid materializing a full pairwise distance matrix when N * M is too large for memory.”

[10] https://docs.pytorch.ac.cn/tutorials/recipes/recipes/tuning_guide.html
> “OMP_NUM_THREADS 是可用于加速计算的最简单开关。”

[11] https://docs.lancedb.com/indexing/
> “IVF_PQ General-purpose default... IVF_FLAT... when you need maximum recall and have sufficient storage.”

[12] https://lance-format.github.io/lance-python-doc/basic-io.html
> “batch_size ... The maximum number of rows per batch. In some cases batches can be smaller than this size.”

---

# 十、项目落地补充：代码级现状、实测数据与接入设计

> 本章由项目侧补充，把上述通用调研锚定到当前代码与可复现实测；所有实测数字均来自本轮沙盒，
> **不能外推到目标机**——GPU 结论必须在用户的 Windows + Conda CUDA 环境复测后方可定论。

## 10.1 代码级现状：CPU 端到底怎么算

| 环节 | 位置 | 行为 |
|---|---|---|
| 相似度内核 | `app/infra/lancedb_client.py::LanceVectorIndex.search` | `self._t.search(list(vector)).distance_type("cosine")` → `where(prefilter=True)` → `limit(limit)` → `score = 1 - _distance`。**Python 侧没有 cosine 循环**，实际在 Lance Rust `lance-linalg` 逐向量 SIMD 迭代器 |
| 单通道入口 | `app/modules/search/channels/base.py::AnnChannel.run` | `self.index.search(self._embed(payload), where=..., limit=self.top_k)` |
| 视觉/语义通道 | `channels/visual.py`（带 128 条 embed 缓存）、`channels/text_semantic.py` | 共享同一个 media 向量表，各发一次 search |
| 人脸通道 | `channels/face.py::FaceChannel.run` | 多探针对 `face_index.search` 逐探针调用，按 `vector_id` 取 max 再按 score 排序（**探针数 × 一次 512 维全表扫描**） |
| 通道并发 | `app/modules/search/service.py::SearchService.search` | 4 个 `_run(task)` 用 `asyncio.to_thread` 并发，结果各自折叠后再 RRF |
| 融合 | `app/modules/search/fusion.py::_fuse` | 加权 RRF `Σ w/(k+rank)`，**只看名次不看原始 cosine** |
| 召回上限 | `app/modules/search/dsl.py`（`le=10000`）、`app/core/config.py`（`top_k_per_channel=10000`） | 每通道最多 10000 条命中 |
| 索引现状 | `scripts/rebuild_indexes.py`、`scripts/build_indexes.py` | `rebuild_indexes` 主动**删除向量索引**、只保留标量索引并声明"当前规模走向量暴力检索 + 标量 prefilter"；`build_indexes.py` 可建 IVF_PQ（nlist=256, m=16）但巡检链路不调用 |
| 水合 | `app/modules/assets/repository.py::hydrate_hits` | 500 id 分块 IN 查询，与相似度计算无关但计入端到端时延 |

因此用户感受到的"CPU 端速度偏慢"，由四部分叠加：**Lance 逐向量内核形状**（不是 BLAS GEMM）、**3~4 通道各扫一遍全表**、**人脸多探针重复扫描**、**top_k 最高 10000 的结果物化 / Python 排序 / RRF 字典操作**。向量计算本身只有 0.369 GFLOP/通道（见第二章），规模并不大。

一次检索的粗算：3 通道 × 24万 × 768 ≈ 1.1 GFLOP；加上人脸 512 维多探针，仍在"单卡毫不吃力、但被内核形状和内存流支配"的区间。这解释了为什么**换 GPU 不一定自动变快，而把查询拼成矩阵做 BLAS GEMM 先能拿到确定收益**。

## 10.2 本轮实测：批量 GEMM 的收益与两个陷阱

基准原型：`tools/verification/bench_similarity.py`（只读、不接生产检索）。合成 24 万×768 f32 归一化向量（聚类分布 + 近重复），16 条查询，top_k=100，`OMP_NUM_THREADS=4`，numpy 2.5.5；沙盒**无 torch / CUDA**。

| 策略 | p50 | QPS | Recall@100（相对 bs=8 真值） |
|---|---:|---:|---:|
| 批量 GEMM bs=1（等价 gemv 逐查） | 315.70 ms | 50.7 | 0.99938 |
| 批量 GEMM bs=8 | 135.51 ms | 118.1 | 1.00000（真值） |
| 批量 GEMM bs=16 | **102.10 ms** | **156.7** | 1.00000 |
| 分片 GEMM chunk=16384 + 线程池 workers=2 | 178.26 ms | 89.8 | 1.00000 |

3 万规模冒烟（含形状对照）：逐行一对一 34.58 ms → 批量 GEMM bs=16 10.15 ms；混合分片归并协议（无 GPU 时退化为 CPU 双分片）Recall@50=1.00000。

**三条可直接用的结论：**

1. **"多核心多线程批量计算"确实是最短路径**：bs 1→16 拿到 **3.1×** 延迟下降（315.7→102.1 ms），零精度代价、零新增重依赖、Windows/Linux 同源。这正是把"n 次一对一"改成 `[B,D]×[D,N]` GEMM 后由 BLAS 吃满多核的结果。
2. **分片不是越多越好**：chunk + 线程池反而从 135.5 ms 劣化到 178.3 ms，实证了第七章"BLAS 内并行 × 外层线程池超订阅"的风险。分片数、`cpu_blas_threads`、`cpu_query_threads` 必须一次性校准，不能机械等于核数。
3. **边界 tie 会造成"假召回下降"**：bs=1 与 bs=8 的数学结果等价，但浮点求和顺序不同，Recall@100=0.99938（约 0.06% 边界差异）。这验证了第六章的判断——验收不能只看 cosine MSE，必须做 per-channel Recall@k、rank correlation、RRF 输出集合一致率，并在 cutoff 附近用 fp32 高精度复核 + `global_id` tie-break。

> 口径限制：逐行一对一基线是 **Python 侧形状对照**，不等于 LanceDB Rust SIMD 实现；Lance 原路径的真实 ground truth 需在目标机按阶段 0 基准补齐。本轮 GPU / 混合收益未取得实测，需在用户 Conda GPU 环境用同一脚本 `--backend all` 复测，结果用 `--json` 落盘以便多机对比。

## 10.3 界面与配置落地设计（发版后议题，不在 v4 范围）

**配置载体**：建议独立 `MS_DATA_DIR/similarity_config.json`（与 `llm_config.json` 解耦，避免 LLM 热切换清空池时误伤相似度后端），由 `app/core/similarity_config.py` 原子读写 + 脱敏（无需脱敏字段）。

**管理面板**：搜索 tab 增加「⚡ 相似度计算」折叠区，普通用户只暴露三项：

| 界面项 | 默认 | 范围 | 说明 |
|---|---:|---|---|
| 计算后端 | `auto` | auto / 仅 CPU / 仅 GPU / 混合 | 无 GPU 时 auto 恒为仅 CPU |
| 批大小 batchsize | **8** | 1~64 | 程序默认值即表中默认；界面覆盖后写配置 |
| GPU 占比（仅混合） | 0.7 | 0.1~0.9 | 数据并行的行分片比例 |

高级项（折叠）：`cpu_blas_threads`、`cpu_query_threads`、`cpu_chunk_rows`（默认 16384）、`gpu_chunk_rows`（65536）、`hybrid_shard_mode`（row/query/channel）、`batch_wait_ms`（默认 0，交互优先）、`fp16_storage`（默认 false）、`fallback_enabled`（true）。完整默认值表见第七章。

**后端接口**（新增实现，不改 `LanceVectorIndex.search` 签名）：

```
SimilarityBackend.search_batch(Q, where, top_k) -> (ids, scores, meta)
             warmup() / append(rows) / invalidate(table_version) / stats()
meta: {backend, fallback_reason, timing, device, batchsize}
```

`meta` 为可选附加字段，原结果字段逐字不变；通过 feature flag + `/api/admin/similarity/config` 与 `/api/admin/similarity/status` 切换，`scripts/doctor.py` 增加「相似度后端」诊断段（复用 `app/core/ort_runtime.py` 已验证的"GPU 优先 / CPU 兜底 / 可读原因"模式）。

**回退状态机**按第七章实现：`Uninitialized → Probing → Ready(CPU/GPU/Hybrid) → DegradedCPU`；单批异常只回退该批，连续失败降级，指数退避后 health probe 恢复。即使选"仅 GPU"，兜底仍是 CPU，只影响性能不改变 API 语义。

## 10.4 发版边界与建议

- **v4 发版不包含相似度后端改造**：当前 `LanceVectorIndex.search` 是唯一检索路径，任何切换都必须先有目标机 Lance 真值基准（阶段 0）。发版前不动核心检索路径，避免把讨论中的性能议题变成发版阻塞项。
- **本轮已交付的可复用资产**：`tools/verification/bench_similarity.py`（三策略原型、确定性归并、GPU 探测与回退、JSON 结果），以及本报告的配置/正确性/分期设计。用户可在自己的 GPU 机器直接跑 `--backend all --n 240000` 拿到第一手数字。
- **最低成本先手**：即使不上 GPU，也可先做两件不改语义的事——把每通道 `top_k` 从默认上限收敛到实际展示需要（减少 10000 条结果物化与 RRF 字典操作），以及对 24 万行评估 `build_indexes.py` 的 IVF_PQ（巡检链路目前主动删向量索引）；两者都需先跑阶段 0 基准确认收益。
- **推荐路线**（与第九章一致）：CPU 批量 GEMM → 可选 Torch GPU 常驻后端 → hybrid 与界面配置；Faiss-GPU 与 cuVS 只作实验对照，不进入默认依赖。最大风险仍是 prefilter 语义漂移与 Windows/Conda/CUDA 环境碎片化。


---

# 十一、阶段 0 已落地：真实 Lance 基准与源码核对

针对《PolySeek 相似度计算加速：最终技术方案与实施建议》指出的"实际改造前仍需对照源码确认函数签名、索引数据结构和过滤表达式"，本轮已完成复核并交付阶段 0 可执行物：

- `tools/verification/stage0_lance_baseline.py`：真实 Lance 原路径（Ground Truth） vs CPU 批量 GEMM 基准。复用 `compile_query` 生成真实 where、`scan` 同款调用取候选、`LanceVectorIndex.search` 作真值；输出 `Recall@k` / `top1_change_rate` / `top10_set_change_rate` / `rank_shift_p95` / `score_max_abs_diff` / `rrf_set_agreement` 与 `candidate_ms` / `gemm_stage_ms` / `speedup_total`，JSON schema `polyseek-stage0-baseline/1`。支持 `--self-test`（临时 Lance 表全链路自检）与 `--full`（方案 10.4 参数矩阵）。
- `tools/verification/verify_similarity_stage0.py`：56 项契约与护栏验证，确保现有检索路径签名、谓词、端口、RRF、折叠、人脸语义逐字未动；已纳入 `verify_continue.py` 全量回归（10 套串联）。
- 《PolySeek_v4.1_阶段0源码核对与逐文件改造清单.md》：14 项方案假设核对、9 处必须写入技术设计文档的修正（其中 R1"结果协议必须重建 VectorHit"为关键架构约束）、四阶段逐文件改造清单、修正后的统一接口与目标机验收步骤。

自检（600×768 临时表）证明口径对齐：归一化 GEMM 的 `dot(q,v)` 与 Lance `1 - _distance` 最大偏差 `2.4e-07`，`Recall@100 = 1.0`、RRF 集合一致率 `1.0`。该数据**仅验证链路，不是性能结论**；24 万行真实数据的瓶颈归因需在目标机运行 `--full` 后完成。

三条源码层面的关键结论简化了实施：① `compile_query` + `scan` 已提供受限谓词与候选获取，`CandidateProvider` 首版无需解析 SQL；② `vector_id` 已是稳定业务键、`tbl.version` 是现成表版本；③ `VectorIndex` 是 Protocol，用适配器注入即可让 `service.py` / `channels/*` / `fusion.py` 全部不动。

### 十一·补 目标机实测诊断（阶段 0 归因）

目标机（Windows / Python 3.10.22 / numpy 1.26.4）首轮 `--full` 结果暴露两个前提问题与一个真实瓶颈：

- `N=459`、`1.34 MiB`、`table_version=392`，并非 24 万级正式库；`tags_*` 候选为 0、`mosaic_false` 候选 100%，标量投影列大多未填充。所有加速比不可外推。
- 基准脚本漏了对库向量 `V` 的归一化，导致 `dot(q_unit, v_raw)` 与 Lance 的 `xy/(|x||y|)` 口径不一致：`Δscore=3.76e-04`、`Recall@100=0.99875`。沙盒实证复现（旧行为 `3.19e-04` → 归一化后 `4.8e-07`）。空候选集与 `k ≥ 候选数` 也造成指标退化，已一并修正。
- **真实瓶颈是候选获取**：`candidate_ms=3.9~41.5 ms` 高于 GEMM 内核 `0.06~4.45 ms`。把候选获取计入后，收益从内核口径 `×8~×55` 降为端到端 `×1.4~×4`（位图复用）或 `×0.2~×0.65`（每查询重新取候选）。

由此修订方案 6.3 节未回答的"位图从哪来"：阶段 1 的 `CandidateProvider` 不能每次查 Lance 取候选，需随 `VectorStore` 把 5 个标量列常驻、按 `(table_version, where)` 缓存位图；`candidate_ms` 升为验收门禁。详见《PolySeek_v4.1_阶段0目标机结果诊断与脚本修正.md》与清单第十二章。

### 十一·补二 149176 行真机实测与决策修订

在建库（Windows / numpy 1.26.4 / `N=149176` / `table_version=223726`）跑旧版基准的两份输出，给出三条**口径无关**的可信结论：① `lance=6.8~24 秒/查询` 且与 k 无单调关系，对 0.229 GFLOP 而言不成立，瓶颈是 fragment/deletion 调度而非 cosine；② 同组同 k 下 `B=8` 相对 `B=1` 在 `k≤1000` 稳定 **1.75~2.81×**，为 `query_batch_size=8` 提供首次真机支撑；③ 60 个组合中 59 个 `rrf_set_agreement=1.0`，边界漂移不放大到最终融合。

计入候选获取后，端到端收益为**位图复用 3.8~5.9×** / **每查询重取 0.48~0.73×（负收益）**；旧脚本的 `candidate_ms=10~46 秒` 是 `to_list()` 拉全列（含 458 MB 向量）的自造成本，已改为标量列裁剪三口径。另发现两个 P1 子项：候选为 0 仍跑全表 GEMM（需选择率短路/Gather）、`k=10000` 时 B 收益塌到 1.05×（瓶颈在构造 10000 个 `VectorHit`，需延迟物化）。

据此修订第十一/十二章与清单第十三章：阶段 1 立项成立但必须捆绑 `ScalarColumnCache` + 选择率分流 + 延迟物化，验收改端到端 P95；阶段 2 GPU 与阶段 3 Hybrid **推迟到入库完成、版本变化频率下降后重评**。详见《PolySeek_v4.1_阶段0_15万级实测分析与开发决策.md》。

### 十一·补三 外置盘碎片环境：归因终局与决策修订

新版脚本 + 用户补充的环境（外置 SATA SSD 经易驱线连接、剩余空间 5%）把根因钉死：`fragments=64637`（2.31 行/fragment、7.09 KB/文件）、`version_count=223726`；`lance=22~26 秒` 与 `candidate_ms(scalar)=20~21 秒` 几乎相等且与 k/选择率无关 → 64637 次小文件元数据 IO（约 0.34 ms/次）主导，USB 桥随机 IO 与满盘写入放大进一步加剧。GEMM 内核 20~72 ms 占端到端约 0.1%，故 `×内核 250~1200` 为幻觉、`×端到端 1.049~1.247` 为真实。

**正确性门禁反而全部通过**：归一化修复后 `Δscore=2.4e-07~1.01e-06`、`Recall` 全 1.00000（2 例 0.99999）、`rrf_set_agreement` 全 1.0000——共用相似度定义/结果协议/确定性排序在 15 万行真机成立，阶段 1 技术风险清零。B=8 在 k≤1000 仍稳定 1.3~3.1×，k=10000 塌到 1.0~1.2×。

据此修订执行顺序：**compaction + 改善存储位置（P0）优先于一切编码**；根因治理（写入批次解耦、周期 compaction/prune）列为待审核建议；阶段 1 保留立项但在整理后库上重评端到端 P95 才启动；GPU/Hybrid 继续推迟。脚本新增 `--repeat` 与常驻缓存热查询口径字段。详见《PolySeek_v4.1_阶段0_外置盘碎片环境归因与最优决策.md》与清单第十四章。

### 十一·补四 路线 B 原地整理落地

用户接受原地整理、不备份不拷贝。实测确认四步硬顺序 `cleanup → compact → reclaim → verify`：当前版本引用的 64637 个小 data files 首次 cleanup 不会删（`data_files_removed=0`），只有 compact 合并进新 manifest 后第二次 cleanup 才释放（沙盒 40-fragment 对照：reclaim `data_files_removed=40`），238GB 大头在 reclaim。脚本 `scripts/compact_lancedb.py` 以显式停写入确认、原子状态、三处 checkpoint、Lance 原子 manifest 与 `delete_unverified=False` 保证 Ctrl+C/点 X/关机注销不破坏当前版本；`verify` 用全量 `vector_id` 哈希、抽样向量字节、6 个标量列、真实检索 top-100 序列做等价性比对（沙盒 17/17）。阶段 1 门禁改为整理后 `--full --repeat 2` + `compare_compact.py` 判读通过才启动。详见《PolySeek_v4.1_原地整理路线B_操作流程与性能评估.md》与清单第十五章。

### 十一·补五 数据操作审查与保留策略

全项目数据操作审查修复 13 个问题（详见《PolySeek_v4.1_全项目数据操作审查与修复报告.md》）：
本地原文件缺失一律默认保留；双表投影一致；删除事务顺序与补偿；看门狗补扫需显式开关且逐条
stat 复核；原地整理脚本只读打开表、绝不建表/删行。阶段 1 门禁不变（整理后端到端 P95 稳定收益
+ 三条正确性护栏），新增 `verify_data_safety.py` 97/97 纳入回归（47/47，10 套串联）。
