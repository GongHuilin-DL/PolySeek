PolySeek 相似度计算加速：最终技术方案与实施建议
一、总体结论
综合两份附件、项目的代码级现状和已有基准结果，我认为，PolySeek 的相似度计算完全有必要进行架构优化，也具备使用 GPU 加速的条件。

但是，不应该把这项工作简单理解为将 CPU 上的 cosine 计算替换为 CUDA 计算。真正需要优化的是整个向量检索计算链路。

我建议将最终方案确定为：
PolySeek Similarity Engine
统一相似度计算引擎，支持三种执行策略
CPU 批量 GEMM 后端
第一阶段实施 · 首要交付
NumPy / BLAS、多核执行、批量矩阵乘法、分块 Top-K。

GPU 批量 GEMM 后端
第二阶段实施 · 可选加速
PyTorch CUDA、向量常驻显存、分块矩阵乘法、GPU Top-K。

CPU + GPU 混合后端
第三阶段实施 · 高级策略
Query / Channel / Row 分片，双端并行与确定性结果归并。

统一调度与回退
必须具备

auto / cpu / gpu / hybrid，GPU 不可用、故障或不满足过滤条件时自动回退 CPU。

最终不应该形成三套彼此独立的搜索系统，而应该形成一套共用数据、过滤条件、相似度定义、Top-K 和结果协议的执行引擎，只替换计算后端。

我认为这比直接修改 LanceVectorIndex.search()，或者把全部检索迁移到 Faiss、cuVS 更合理。
二、先明确目前真正的性能问题
2.1 CPU 目前是如何计算相似度的？
根据附件第 10.1 节提供的代码调用关系，目前实际执行链路如下：
SearchService.search()
        |
        +-- VisualChannel
        |      |
        |      +-- LanceVectorIndex.search()
        |
        +-- TextSemanticChannel
        |      |
        |      +-- LanceVectorIndex.search()
        |
        +-- FaceChannel
        |      |
        |      +-- 多个探针逐一调用 search()
        |
        +-- 其他检索通道
               |
               v
       LanceDB Query Builder
               |
               v
       Rust Scanner / Arrow Batch
               |
               v
       lance-linalg
               |
               v
       cosine_batch()
               |
               v
       逐候选向量调用 cosine_fast()
               |
               v
       AVX2 / AVX-512 等 SIMD
               |
               v
       返回 _distance
               |
               v
       Python: score = 1 - _distance
               |
               v
       RRF 多通道融合


这里有一个非常重要的认识：

目前不是 Python 在执行 24 万次 Python cosine 循环。

Python 将查询向量和检索参数传递给 LanceDB，真正的相似度计算在 Lance 的 Rust 实现中完成。

其底层使用 SIMD 指令对候选向量逐条执行点积、范数和余弦距离计算，而不是把多个查询组织成矩阵，调用 BLAS 的矩阵乘法。

这一点决定了优化方向。

附件还指出了几个具体问题：
性能问题	当前表现	优化方向
相似度内核	逐候选 SIMD 计算	批量 GEMM
多通道检索	3～4 个通道分别扫描	合并兼容查询
人脸检索	多个探针重复扫描	多探针矩阵化
CPU 并行	Lance 内部并行与通道并发叠加	统一线程预算
Top-K	每个通道最多 10000 条	分块 Top-K、控制结果物化
结果融合	Python 字典、排序及 RRF	紧凑结果结构和高效归并
因此，我建议不要第一步就研究 CUDA Kernel，而是先把计算模型从：
\[
\text{一个查询向量}\rightarrow \text{逐个候选向量计算}
\]

转换为：
\[
\text{多个查询向量}\rightarrow \text{一次矩阵乘法}
\]

这既是 CPU 加速的核心，也是 GPU 加速的基础。
2.2 目前的计算量并不大
以 24 万条视觉向量、每条 768 维为例：
\[
N=240000,\quad D=768
\]

一次完整点积扫描约为：
\[
N\times D=184,320,000\ MAC
\]

按一次乘法和一次加法计算，约：
\[
0.369\ GFLOP
\]

这个计算规模对于现代 CPU 和 GPU 都不算大。

真正的问题是，24 万条向量需要被读取、过滤、计算、排序，而每个通道可能重复执行这些过程。

这里还需要纠正调研文档中的一个单位问题：视觉向量的 FP32 数据量是 737.28 MB（十进制），约 703.13 MiB，并不是 737.28 MiB。FP16 对应 368.64 MB，约 351.56 MiB。这个差别不影响总体显存可行性，但后续显存预算和基准报告应统一使用 MB 或 MiB，避免混用。
2.3 GPU 并不是唯一瓶颈解决方案
这里有一个容易忽略的问题：

GPU 加速的理论收益需要和数据传输、候选过滤及 Top-K 开销一起计算。

假设每次检索都从 CPU 内存把视觉向量矩阵复制到 GPU，那么每次需要传输约 737 MB 数据。PCIe 传输耗时可能已经超过实际相似度计算耗时。

所以 GPU 方案必须满足：
1. 向量矩阵在 GPU 上常驻。
2. 查询时只传输查询向量和必要的过滤信息。
3. 在 GPU 上完成相似度计算和局部 Top-K。
4. 最终只把 Top-K 的 ID 和 Score 返回 CPU。
5. 数据库新增、删除、更新时同步向量缓存。
否则 GPU 后端可能只增加一次数据复制和同步操作，不能保证加速。
三、CPU 端：我建议采用的具体方案
CPU 优化是整个项目最应该先完成的工作。
3.1 从 Lance SIMD 逐向量计算转向 NumPy / BLAS GEMM
设：
- \(N\)：向量库中候选向量数量。
- \(D\)：向量维度。
- \(B\)：本次批量参与计算的查询向量数量。
库向量矩阵：
\[
V\in \mathbb{R}^{N\times D}
\]

查询矩阵：
\[
Q\in \mathbb{R}^{B\times D}
\]

先对查询向量和数据库向量做归一化，然后：
\[
S=Q V^T
\]

得到：
\[
S\in\mathbb{R}^{B\times N}
\]

其中：
\[
S_{ij}=\cos(Q_i,V_j)
\]

这就是最适合 BLAS 的矩阵乘法形式。
原来的计算方式
Query 1 → 240000 次候选相似度
Query 2 → 240000 次候选相似度
Query 3 → 240000 次候选相似度
每个查询重复触发一次向量扫描及相似度计算。

优化后的计算方式
Query 1、2、3 ... B
一次批量矩阵乘法
\(Q_{B\times D}\ @\ V^T_{D\times N}\)

BLAS / OpenBLAS / MKL

B 组相似度结果及各自的 Top-K

3.2 目前已有实验结果说明什么？
附件中的基准原型给出了以下结果：

沙盒测试：24 万 × 768 FP32，16 条查询，OMP_NUM_THREADS=4，top_k=100。
批大小	p50	QPS
1	315.70 ms	50.7
8	135.51 ms	118.1
16	102.10 ms	156.7
B=16 相比 B=1，测试中取得约 3.1 倍的吞吐提升。

不过，这组数据有两个重要限制：
- 它是合成数据上的批量 GEMM 实验，并不是目标机器上 LanceDB 原始检索路径与 GEMM 后端的完整对照。
- B=16 的吞吐收益不能直接理解为单个用户的交互查询延迟下降 3.1 倍。
附件也明确说明了这一点：Lance 原路径的真实 Ground Truth 尚待目标机实测。
PolySeek_检索相似度CPU-GPU混合加速方案调研.md

因此，我建议将这组结果作为 CPU GEMM 方案的立项依据，而不是作为生产环境已经取得 3.1 倍加速的证明。
3.3 CPU 后端的数据结构
建议增加一个常驻内存的向量矩阵缓存，不要每次查询都通过 LanceDB 重新读取 24 万条向量。

例如：
class CpuVectorStore:
    def __init__(self):
        self.vectors = None
        self.global_ids = None
        self.id_to_row = None
        self.table_version = None
        self.dimension = None

    def load_snapshot(self, table):
        ...

    def append(self, rows):
        ...

    def invalidate(self, table_version):
        ...

    def search_batch(self, queries, candidate_ids, top_k):
        ...


这里的几个字段非常重要：
字段	用途
vectors	连续存储的归一化 FP32 向量矩阵
global_ids	矩阵行对应的业务 ID
id_to_row	业务 ID 到矩阵行号的映射
table_version	保证缓存和 LanceDB 数据版本一致
dimension	防止不同特征维度的向量混用
建议采用 C-contiguous 的二维 NumPy 数组，必要时使用 numpy.memmap 将矩阵持久化到 MS_DATA_DIR。

对于目前的数据规模，CPU 端使用 FP32 矩阵完全合理。不要为了减少内存占用立即引入 FP16 或 PQ。

如果向量已经在加载时完成归一化，后续就可以直接计算矩阵内积，不需要每次重复计算所有库向量的范数。
3.4 CPU 端的 Top-K 也必须优化
不能只把 cosine 改成 GEMM，却继续在 Python 中创建和排序大量中间对象。

例如，不能这样处理：
scores = queries @ vectors.T
all_results = scores.tolist()
all_results.sort()


这会造成不必要的对象创建和排序开销。

建议设计统一的分块 Top-K：
输入 Q、V、candidate_ids、top_k
             |
             v
         行分块
             |
             v
       BLAS 批量 GEMM
             |
             v
       每块局部 Top-K
             |
             v
       合并当前 Top-K
             |
             v
       全局 Top-K
             |
             v
       返回 ID / Score


初始化参数：
参数	初始值
cpu_chunk_rows	16384
top_k	沿用现有调用参数
cpu_blas_threads	auto
cpu_query_threads	1
cpu_channel_threads	受全局线程预算控制
对于 24 万条向量，16384 行一块，大约需要处理 15 个块。每块只保留局部 Top-K，再合并，可以避免完整保存所有中间结果。

注意，Top-K 的局部裁剪必须保留全局 Top-K 的正确性。遇到边界同分时，不能让 argpartition 或某个线程的完成顺序决定结果，必须使用确定性的全局 ID 规则。
3.5 多核心与多线程：不能简单地越多越快
这是 CPU 方案中特别需要重视的地方。

当前项目已经通过：
asyncio.to_thread(...)


让多个检索通道并发执行。

而 NumPy 的矩阵乘法又可能调用多线程 BLAS。

如果同时设置：
- 4 个检索通道；
- 每个通道 4 个查询工作线程；
- 每次矩阵乘法 8 个 BLAS 线程；
那么就可能产生严重的线程超订阅。

我建议采用一个统一的 SimilarityScheduler，而不是让每个检索通道自行创建线程池。

具体分成两种运行情况：

情况 A：单次交互检索、低延迟优先

不同通道可以有限并行，每个计算任务使用较少的 BLAS 线程，避免多个通道争抢 CPU。

情况 B：大量并发检索、吞吐优先

调度器把相同向量库、相同过滤条件的查询汇集成一个 Batch，再通过 BLAS 多线程执行 GEMM。

两种模式通过基准测试自动选择。

附件已经验证过分片线程池不一定有效：chunk=16384 + workers=2 的 p50 从 135.51 ms 恶化到了 178.26 ms。这说明必须把 BLAS 内部线程和外部线程统一管理。
PolySeek_检索相似度CPU-GPU混合加速方案调研.md

3.6 人脸检索应当单独优化
目前人脸通道是多探针逐一调用 face_index.search()，再按照 vector_id 对结果取最大相似度。

这个位置实际上有一个非常直接的优化机会。

假设一次人脸检索有 4 个探针：
Face Query 1 ─┐
Face Query 2 ─┼── 原来：4 次 512 维全表搜索
Face Query 3 ─┤
Face Query 4 ─┘


改成：
Q_face = [q1, q2, q3, q4]

S_face = Q_face @ V_face.T


然后按照原有逻辑：
1. 每个探针独立产生 Top-K。
2. 按 vector_id 合并。
3. 对重复 ID 保留最大相似度。
4. 按原有规则排序。
这样能够减少重复扫描和调度开销，同时保留当前人脸通道的结果语义。

这里不要贸然改变为先跨探针取最大值再选 Top-K，因为目前代码先按每个探针取得 Top-K、再去重，两种处理顺序在存在多个脸部向量对应同一媒体时不一定等价。
3.7 视觉与文本语义通道可以合并吗？
附件指出这两个通道使用同一个 media 向量表。

这是一个值得进一步利用的优化机会。

假设：
- VisualChannel 有一个查询向量。
- TextSemanticChannel 有一个查询向量。
- 两者使用相同的 768 维特征空间。
- 过滤条件及数据库快照完全一致。
那么可以将两条查询合并为：
\[
Q=
\begin{bmatrix}
q_{\text{visual}}\\
q_{\text{text}}
\end{bmatrix}
\]

然后一次执行：
\[
S=QV^T
\]

但必须检查查询模型、向量维度、归一化方式、过滤条件及表版本，不能只因为维度都是 768 就直接合并。

特别是不同模型产生的 768 维向量，即使维度相同，也可能不属于同一个向量空间。
四、GPU 端：推荐采用 PyTorch CUDA，而不是直接更换 Faiss
4.1 GPU 方案应该怎么设计？
我建议首发 GPU 后端使用 PyTorch。

原因是：
- 可以直接调用 CUDA GEMM。
- 有成熟的 Tensor 运算和 Top-K 操作。
- 可管理常驻显存中的向量矩阵。
- 与现有 Python 后端容易集成。
- 不需要先引入 Faiss 或 cuVS 的复杂索引体系。
其基本结构如下：
GPU Similarity Backend
初始化 / 首次加载

CPU 向量缓存 → GPU FP32 向量矩阵

一次初始化，后续查询复用

Query Batch

Q [B,D]


Vector Cache

V [N,D]



CUDA GEMM
\(S=Q V^T\)

GPU 分块 Top-K

分块计算、局部筛选、全局归并，过滤后再确定有效结果。

D2H

仅返回 Top-K 的 ID 与 Score


实现示意：
import torch
import torch.nn.functional as F


class TorchGpuSimilarity:
    def __init__(self, vectors, device="cuda:0"):
        self.device = torch.device(device)

        self.vectors = torch.as_tensor(
            vectors,
            dtype=torch.float32,
            device=self.device,
        )

        self.vectors = F.normalize(
            self.vectors,
            p=2,
            dim=1,
        ).contiguous()

    @torch.inference_mode()
    def search_batch(
        self,
        queries,
        top_k,
        chunk_rows=65536,
    ):
        q = torch.as_tensor(
            queries,
            dtype=torch.float32,
            device=self.device,
        )

        q = F.normalize(q, p=2, dim=1)

        # 生产实现还需要在这里加入：
        # 1. 候选集过滤
        # 2. 各分块局部 Top-K
        # 3. 全局 Top-K 归并
        # 4. 稳定 ID 排序
        # 5. FP32 边界复核

        results = []

        for start in range(
            0, self.vectors.shape[0], chunk_rows
        ):
            end = min(
                start + chunk_rows,
                self.vectors.shape[0],
            )

            scores = q @ self.vectors[start:end].T

            k = min(top_k, scores.shape[1])

            values, indices = torch.topk(
                scores,
                k=k,
                dim=1,
                largest=True,
                sorted=True,
            )

            results.append((values, indices + start))

        return results


这段代码只是核心计算原型，尚不是可以直接替换 PolySeek 生产检索的完整实现。生产版本必须处理过滤、ID 映射、Top-K 合并、边界同分和缓存更新。
4.2 显存能否容纳目前的数据？
根据目前向量数量估算：
向量库	FP32	FP16
24 万 × 768	703.13 MiB	351.56 MiB
24 万 × 512	468.75 MiB	234.38 MiB
注意第二行是假设人脸向量也有 24 万条，实际预算应该使用 N_face × 512，不能直接拿图片数量代替人脸向量条数。

即使同时加载视觉和人脸矩阵，基础向量存储也不算大，但还要考虑：
- CUDA Runtime 和其他 GPU 模型。
- PyTorch 显存缓存分配器。
- GEMM 临时工作区。
- 查询批次和 Top-K 输出缓冲区。
- 显卡上其他程序的占用。
以你此前提供的 RTX 4070 Laptop 8GB 显卡为目标机，常驻 FP32 矩阵在内存预算上是可行的，但必须以运行时实际可用显存为准。

我的建议：
- 第一版采用 FP32 存储及 FP32 计算。
- GPU 最低可用显存阈值由实际矩阵大小和工作区计算，不写死 1.5GB。
- 建议保留约 15% 的可用显存安全余量。
- 显存不足时，不进行强制缓存加载，而是自动改用 CPU。
PyTorch 使用缓存分配器，不能仅依据 nvidia-smi 中的显存数字判断 Tensor 实际占用，应结合 memory_allocated()、memory_reserved() 和设备可用显存共同监控。

PyTorch 2.15 documentation

4.3 GPU 必须分块，而不是完整物化所有结果
虽然 24 万条向量不算大，但 Top-K 最高允许 10000 条，查询批次最大可以到 64。

如果完整保存全部相似度矩阵：
\[
64\times240000\times4
\]

就需要约 58.6 MiB 的分数工作区，尚未包含其他临时变量。

这在 8GB 显卡上不是不能接受，但没有必要把它作为长期架构。

推荐：
参数	初始建议
gpu_batch_size	8
gpu_batch_size_max	64
gpu_chunk_rows	65536
gpu_dtype	FP32
gpu_topk_location	GPU
gpu_vector_cache	常驻
gpu_memory_reserve_ratio	0.15
每个分块执行：
\[
S_i=Q V_i^T
\]

取每块局部 Top-K，然后合并到全局 Top-K。

这样可以控制临时显存占用，而且不需要把全量分数矩阵回传 CPU。
4.4 FP16 暂时不要作为默认配置
虽然 RTX 4070 支持高效的低精度计算，但当前项目的核心要求是检索结果稳定。

FP16 可能改变相似度边界上的排序，尤其是 Top-K=10000 时，边界附近的结果数量较多。

因此分三个阶段：
阶段	矩阵存储	计算精度	建议
第一版	FP32	FP32	默认
性能优化	FP16	FP32 累加	验证后开放
高级优化	FP16 / 混合精度	自适应复核	最后研究
另外，不建议一开始就允许 TF32 自动参与计算。先固定 FP32 路径作为正确性基线，之后再独立测试 TF32 是否能在保持召回的同时提高吞吐。
4.5 Faiss 与 cuVS 应该怎么选择？
我的最终建议仍然是：
技术	对 PolySeek 的适用性	结论
PyTorch CUDA GEMM	计算自由度高，易与现有后端融合	首选
Faiss GPU	有 Top-K 上限和过滤语义适配问题	暂不选
NVIDIA cuVS Brute-force	精确检索，支持 Python bitmap prefilter	后续实验
Triton 自定义 Kernel	可做融合优化，但维护成本高	暂不选
LanceDB CUDA Indexing	不能直接等同于当前查询执行 GPU 化	不作为本次方案
有两个值得根据最新官方资料补充的情况：

第一，Faiss GPU 文档仍列出了 k 和 nprobe 不超过 2048 的约束，而 PolySeek 的最大 top_k 是 10000，因此不适合直接替换当前后端。

GitHub

第二，NVIDIA 当前的 cuVS Brute-force Python API 明确提供 bitmap prefilter，可按查询和向量位置表达是否允许参与计算，而且支持精确检索。这比 Faiss 更符合 PolySeek 的过滤需求。

NVIDIA cuVS+1

不过，cuVS 仍然需要验证 CUDA、CuPy、RMM、Python 版本以及 Windows/Conda 安装组合，不能因为 API 功能符合要求，就认定部署也没有问题。

最终选择 PyTorch 作为正式 GPU 后端，cuVS 作为后续性能对照实验。
五、一个必须解决的问题：BatchSize 与 ChunkSize 不是一回事
这是我认为现有方案设计中最容易引发实际开发问题的地方。

需要严格区分两个批量参数。
参数	含义	作用
query_batch_size	一次计算多少条查询向量	提高 GEMM 的计算效率
chunk_rows	每次处理多少条数据库候选向量	控制 CPU 内存和 GPU 显存工作区
例如：
query_batch_size = 8
chunk_rows = 65536

Q: [8, 768]
V: [240000, 768]

第 1 块：[8, 65536]
第 2 块：[8, 65536]
第 3 块：[8, 65536]
第 4 块：[8, 44352]


这种情况才是真正的 8 条查询批量检索，每次扫描 65536 条候选向量。

但是，PolySeek 当前的实际搜索请求通常不是同时产生 8 条同类型查询向量。

举个例子，一次用户输入可能产生：
- 1 条视觉查询向量。
- 1 条文本语义查询向量。
- 4 条人脸探针向量。
其中人脸探针可以直接组成一个 Batch；视觉和文本查询则需要确认向量空间及过滤条件兼容之后才能合并。

因此，我建议设计一个真正的微批调度器：
用户搜索请求 / 并发搜索请求
             |
             v
      SimilarityScheduler
             |
             v
      按兼容条件分组
             |
      +------+------+
      |             |
      v             v
   视觉向量组     人脸向量组
      |             |
      v             v
    GEMM           GEMM
      |             |
      v             v
  独立 Top-K      独立 Top-K
      |             |
      +------+------+
             |
             v
         RRF 融合


调度器只能合并满足以下条件的查询：
1. 使用同一个向量表。
2. 向量维度一致。
3. 使用相同的相似度度量及归一化约定。
4. 使用同一个数据快照。
5. 过滤条件相同，或者能够提供各自独立的过滤掩码。
我的参数建议
配置	默认值	范围
query_batch_size	8	1～64
batch_wait_ms	0	0～3 ms
cpu_chunk_rows	16384	自动校准
gpu_chunk_rows	65536	自动校准
交互模式默认不等待凑批；吞吐量优先模式可以允许 1～3 ms 的微批等待。

如果只有一条查询，就立即执行 B=1，不应该为了凑满 8 条查询人为增加等待时间。
六、Prefilter：这是整个 CPU/GPU 架构中最关键的兼容问题
这个部分我认为应该提升为独立的核心模块，而不是把它简单地当成 GPU 后端的一个参数。
6.1 为什么不能忽略过滤？
目前的查询逻辑是：
table.search(query)
    .distance_type("cosine")
    .where(where, prefilter=True)
    .limit(top_k)


也就是说，最终参与相似度排名的是符合 where 条件的候选向量。

Lance 当前文档明确区分了 prefilter 和 postfilter：前者先筛选候选再取 Top-K，后者先取向量最近邻再过滤，后者可能返回不足 k 条。

Lance+1

因此新后端必须完整保留：
\[
TopK(\{v_i\mid filter(v_i)=True\})
\]

而不是：
\[
Filter(TopK(\{v_i\}))
\]

这两个表达式一般不等价。
6.2 新增 CandidateProvider
我建议把候选集合的获取独立出来：
               Search Request
                     |
                     v
              CandidateProvider
                     |
              解析过滤条件
                     |
          +----------+----------+
          |                     |
          v                     v
      支持的过滤条件         不支持的过滤条件
          |                     |
          v                     v
    获取候选 ID / Bitmap    Lance 原始搜索
          |
          v
     计算候选选择率
          |
     +----+-----+
     |          |
     v          v
  高选择率    低选择率
     |          |
     v          v
  全量计算   Gather 候选向量
  + Bitmap   后再计算


这里的 CandidateProvider 必须复用现有 DSL 和数据访问逻辑，不能重新开发一套与 LanceDB 不一致的过滤系统。

建议只支持明确、可验证的谓词类型，例如：
- 媒体类型。
- 媒体 ID 集合。
- 文件夹或集合范围。
- 数据状态。
- 项目已有的其他结构化标量过滤条件。
对于复杂 SQL 表达式或暂时无法准确映射的过滤条件，直接回退原有 Lance 检索。

不要尝试在第一版解析任意 SQL 表达式并自行实现等价执行。
6.3 过滤选择率决定采用哪种计算方式
设：
\[
s=\frac{N_{\text{eligible}}}{N_{\text{total}}}
\]

例如：
过滤选择率	候选量	初步处理方式
100%	240000	直接矩阵乘法
50%	120000	完整扫描并应用 Bitmap
25%	60000	测试 Bitmap 与 Gather
5%	12000	优先 Gather 候选向量
0.5%	1200	直接处理小型候选矩阵
建议以 25% 作为初始切换阈值，最终由不同设备上的基准结果校准。

例如，在 GPU 上：

高选择率：

可以计算完整的相似度分数，再把不满足条件的分数设置为负无穷，然后执行 Top-K。

低选择率：

先根据候选 ID 从 GPU 常驻矩阵中 Gather 对应向量，再计算较小的 GEMM。

这两条路径都必须确保 Top-K 之前已经排除了不符合过滤条件的向量。
6.4 数据库版本与向量矩阵必须一致
还有一个比计算速度更重要的问题：

假如 GPU 保存了 24 万条向量，LanceDB 后来执行了删除、更新或 Compaction，那么 GPU 中的行位置可能不再对应数据库当前记录。

所以不能只依赖物理行号。

建议使用：
SimilarityIndexSnapshot
    |
    +-- table_version
    +-- cache_generation
    +-- vector_row_ids
    +-- business_ids
    +-- id_to_row
    +-- vectors
    +-- valid_mask
    +-- dimension


具体原则：
- 使用稳定的向量记录 ID 和业务 ID 建立映射。
- 新增记录，在确认写库成功后增量 append。
- 更新、删除及 Compaction 触发缓存校验或重建。
- GPU 缓存和 CPU 缓存必须绑定同一个数据版本。
- 一旦无法证明缓存和候选集合来自同一个有效快照，当前请求回退到 Lance 原路径。
- 缓存更新采用新快照构建后原子替换，不允许搜索过程中修改正在使用的矩阵。
这也是为什么我建议首先实现独立的数据缓存和候选集模块，再接入 CPU 和 GPU 后端。
七、CPU + GPU 混合计算：建议调整原方案的优先次序
混合方案值得保留，但不建议一开始就把 GPU 固定分配 70%、CPU 固定分配 30%。

我更倾向于以下三种执行粒度。
7.1 Query 级并行：优先实现
推荐首先实现
不同查询任务分别分配给 CPU 或 GPU：
          Query Scheduler
                 |
          +------+------+
          |             |
          v             v
       Query A        Query B
          |             |
          v             v
         GPU           CPU
          |             |
          v             v
        Top-K         Top-K
          |             |
          +------+------+
                 |
                 v
           Search Results


这种方式的优点：
- 每个查询只由一个设备负责。
- 不需要将一次查询的结果跨设备合并。
- CPU 和 GPU 可以同时工作。
- 比较适合多个用户同时检索。
- 不需要让两个设备同时保存同一查询的分片结果。
但是，它更适合提升整体吞吐量，而不是保证单条查询的最低延迟。
7.2 Channel 级并行：第二优先级
例如：
视觉通道       → GPU
文本语义通道   → GPU 或 CPU
人脸通道       → CPU
其他通道       → 动态选择


由于人脸和视觉采用不同的向量维度、数据表和检索方式，可以根据负载情况分配。

好处是现有多通道检索架构不需要彻底推倒重来。

但是需要注意，当前四个通道已经并行执行，因此不能认为将它们分配到 CPU/GPU 就必然获得加速。仍然要比较每个通道的耗时、设备利用率和整体检索 P95。
7.3 Row 级数据并行：第三优先级
针对单条查询的混合加速
这是文档中重点讨论的模式。

例如：
       总计 240000 个候选向量
                  |
          +-------+-------+
          |               |
          v               v
      GPU 分片          CPU 分片
      168000 条          72000 条
          |               |
          v               v
      GPU GEMM           CPU GEMM
          |               |
          v               v
       Local Top-K      Local Top-K
          |               |
          +-------+-------+
                  |
                  v
             Global Top-K
                  |
                  v
              最终结果


原文中的 0.7 比例可以作为实验起点，但不能直接作为默认配置。

原因是 CPU 和 GPU 的单位时间计算能力并不相同。

假设：
- GPU 处理速度为 \(P_g\) 行/秒。
- CPU 处理速度为 \(P_c\) 行/秒。
在忽略调度和归并开销的理想情况下，为了使两边接近同时完成，GPU 的数据分配比例应该是：
\[
r_g=\frac{P_g}{P_g+P_c}
\]

因此，GPU 分配 70% 只是一个需要实测的初值，而不是普遍适用的最优值。

另外，混合模式必须同时保留 CPU 与 GPU 的向量数据缓存，确保两个设备能够独立处理自己的行分片。
7.4 我建议的混合策略最终优先级
模式	主要目标	开发难度	推荐顺序
Query Parallel	多查询吞吐量	低	1
Channel Parallel	多通道资源利用	中	2
Row Parallel	单条检索延迟	高	3
Row Parallel 的关键是最终结果的确定性归并。

每个分片返回：
(global_id, score, shard_id)


最后根据：
score 降序
global_id 升序


进行确定性排序。

这里还要特别注意：不能简单地在比较器里写 abs(score_a-score_b)<eps 就认为两个分数相等，因为这种模糊相等关系可能不满足传递性，影响排序正确性。

正确做法是先用分数找到 Top-K 边界，再对边界附近的候选进行统一精度复核；只有经过统一复核后确实同分的候选，才以 global_id 排序。

此外，PyTorch 官方明确说明，torch.topk 对同分元素的索引顺序不保证稳定。因此不能将它直接作为最终的确定性排序规则。可以让它负责筛选，再进行包含 ID 次级键的稳定排序。

PyTorch 2.16 documentation+1

八、最终的软件架构建议
我建议新增一个独立模块，名称可以定为：

SimilarityEngine

它统一管理 CPU、GPU 和 Hybrid 三种计算策略。

推荐目录结构：
app/
├── core/
│   └── similarity_config.py
│
├── infra/
│   └── lancedb_client.py
│
├── modules/
│   └── similarity/
│       ├── __init__.py
│       │
│       ├── engine.py
│       │
│       ├── scheduler.py
│       │
│       ├── base.py
│       │
│       ├── candidate_provider.py
│       ├── vector_store.py
│       ├── topk.py
│       ├── merger.py
│       │
│       ├── backends/
│       │   ├── lance_backend.py
│       │   ├── cpu_backend.py
│       │   ├── gpu_backend.py
│       │   └── hybrid_backend.py
│       │
│       └── diagnostics.py
│
└── modules/
    └── search/
        ├── channels/
        ├── service.py
        └── fusion.py


各模块的职责：
模块	职责
engine.py	总入口，选择后端和执行策略
scheduler.py	查询批处理、线程调度、GPU任务调度
base.py	统一后端接口和结果定义
candidate_provider.py	过滤条件解析、候选 ID / Bitmap
vector_store.py	CPU/GPU 向量缓存和数据版本管理
cpu_backend.py	NumPy / BLAS 批量计算
gpu_backend.py	PyTorch CUDA 计算
hybrid_backend.py	CPU/GPU 并行执行
topk.py	分块 Top-K
merger.py	跨分片结果归并
lance_backend.py	保留原始 Lance 检索能力
diagnostics.py	性能、显存、缓存和回退状态诊断
统一接口
建议定义以下接口：
class SimilarityBackend:

    def warmup(self):
        ...

    def search(
        self,
        query,
        candidate_plan,
        top_k,
    ):
        ...

    def search_batch(
        self,
        queries,
        candidate_plan,
        top_k,
    ):
        ...

    def append(self, rows):
        ...

    def invalidate(self, table_version):
        ...

    def stats(self):
        ...

    def close(self):
        ...


统一返回格式：
{
    "ids": [...],
    "scores": [...],
    "meta": {
        "backend": "cpu",
        "device": "CPU",
        "batch_size": 1,
        "candidate_count": 240000,
        "table_version": "...",
        "fallback_reason": None,
        "timing": {
            "candidate_ms": 0.0,
            "compute_ms": 0.0,
            "topk_ms": 0.0,
            "merge_ms": 0.0
        }
    }
}


这套接口不要求改动视觉、人脸、文本语义各通道的业务实现。

只需要让它们原先调用的相似度检索入口在内部委托给 SimilarityEngine，并保留原始 Lance 实现作为对照和回退。

原有输出结构和 RRF 算法均保持不变。
九、界面与配置：应该提供什么给用户？
我建议不要把所有底层参数都暴露给普通用户。

普通用户只需要控制计算策略和批量规模，线程、内存、分块等参数由程序自动优化。
9.1 搜索界面配置
建议在搜索界面增加一个折叠面板：
⚡ 相似度计算
设计建议

计算后端自动选择（推荐）
仅 CPU
GPU 优先（异常时 CPU 回退）
CPU + GPU 混合


查询 Batch Size
8

1

64

默认 8。表示同一批次处理的查询向量数量，不是数据库候选向量分块大小。
高级计算参数交互原型仅用于展示建议的设置方式；当前选择不会连接或改变你的 PolySeek 程序。
我建议保留四个可选值：
- auto：根据设备和当前工作负载自动选择。
- cpu：强制使用 CPU 计算。
- gpu：优先使用 GPU，异常时允许回退 CPU。
- hybrid：同时使用 CPU 和 GPU。
其中 gpu 的实际运行后端必须在状态面板中展示，避免 GPU 发生故障后 CPU 接管了计算，而界面依然显示正在使用 GPU。
9.2 配置文件
独立保存到：
MS_DATA_DIR/
    similarity_config.json


建议初始配置：
{
  "enabled": true,
  "backend": "auto",

  "query_batch_size": 8,
  "max_query_batch_size": 64,
  "batch_wait_ms": 0,

  "cpu": {
    "blas_threads": "auto",
    "query_threads": "auto",
    "channel_threads": "auto",
    "chunk_rows": 16384
  },

  "gpu": {
    "enabled": true,
    "device": "auto",
    "dtype": "float32",
    "chunk_rows": 65536,
    "memory_reserve_ratio": 0.15
  },

  "hybrid": {
    "shard_mode": "auto",
    "gpu_ratio": "auto"
  },

  "accuracy": {
    "fp16_storage": false,
    "boundary_refine": true,
    "deterministic_merge": true
  },

  "fallback": {
    "enabled": true,
    "max_consecutive_failures": 3,
    "retry_enabled": true
  }
}


这里我特意把 gpu_ratio 设计成 auto，不建议正式环境一上来就固定 0.7。
9.3 管理接口与运行状态
增加：
GET  /api/admin/similarity/config

PUT  /api/admin/similarity/config

GET  /api/admin/similarity/status


运行状态应该至少包含：
状态信息	内容
Requested Backend	用户选择的策略
Active Backend	当前真正执行计算的后端
GPU Status	CUDA、驱动及设备是否可用
GPU Memory	allocated / reserved / available
Vector Cache	数据缓存加载及同步状态
Table Version	当前向量表版本
Batch Size	请求的批大小和实际凑批数量
Candidate Count	当前过滤后的候选数量
Fallback Reason	降级原因
Timing	各计算环节耗时
尤其要区分请求批大小和实际批大小。例如：
Configured batch_size: 8
Actual query batch_size: 2


这对于分析为什么 GPU 吞吐没有达到预期非常重要。
9.4 自动回退状态机
建议采用：
Uninitialized

Probing

检测 CUDA、显存、后端能力、向量缓存

Ready CPU


Ready GPU


Ready Hybrid



GPU 错误 / OOM / 数据版本异常 / 不支持的过滤条件

Degraded CPU

使用 CPU GEMM；不支持时使用 Lance 原路径

退避后重新执行健康探测

只有确认 CUDA 后端重新可用、缓存一致后才恢复 GPU。

回退机制分成两层：

第一层：单次请求回退。

例如 GPU 发生一次显存分配失败，只将当前请求重新提交给 CPU，不返回 GPU 已经算出的部分结果。

第二层：整个 GPU 后端降级。

连续 3 次关键错误后，进入 DegradedCPU，暂时停止 GPU 提交任务，之后通过健康探测恢复。

此外，只有支持同一候选集和过滤语义的 CPU GEMM 可以作为直接回退；如果过滤条件无法在 CPU 缓存路径复现，就必须回退 Lance 原始检索。
十、正确性与性能验收：应该如何证明优化有效？
这部分我建议设为每个开发阶段的强制验收条件。
10.1 必须使用真实 Lance 检索作为 Ground Truth
这是当前基准方案需要补齐的工作。

现有的 3.1 倍实验结果只是 GEMM 原型之间的比较，不能证明生产代码已经比 LanceDB 快 3.1 倍。

需要用真实 PolySeek 数据、真实查询向量和真实过滤条件建立基准。

建议对照：
对照组	目的
Lance 原始检索	正确性基线
CPU GEMM B=1	单查询低延迟
CPU GEMM B=8	批量性能
CPU GEMM B=16	大批量性能
CPU 分块 GEMM	分块及线程参数影响
GPU FP32 GEMM	GPU 实际加速能力
Hybrid	混合执行收益
真实数据需要覆盖：
- 视觉 768 维。
- 人脸 512 维。
- 不同人脸探针数量。
- 不同媒体类型过滤条件。
- 不同 Top-K。
- 无过滤、一般过滤、高选择性过滤。
10.2 正确性指标
不能只比较 cosine 的均方误差。

建议至少测试：
指标	目的
Candidate Set Agreement	检查过滤后的候选集合
Recall@10	检查最相关结果
Recall@100	检查常见 Top-K 结果
Recall@1000	检查大规模排序
Recall@10000	检查最大召回上限
Rank Correlation	检查整体排名
Top-1 / Top-10 Changes	检查最重要的结果变化
RRF Set Agreement	检查多通道最终融合
Fallback Rate	检查后端稳定性
验收初值沿用调研文档：
- FP32 CPU GEMM：与 Lance 基准的 Recall@K 目标为 1.0。
- FP32 GPU：Recall@100 不低于 0.9999，Top-10 集合变更率不超过 0.1%。
- FP16：Recall@100 不低于 0.999，FP32 边界复核比例低于 1%。
还需要专门构造完全同分、近似同分、零向量、NaN/Inf 和 Top-K 边界测试。

这些测试必须覆盖多通道 RRF，而不能只检查单个相似度内核。
PolySeek_检索相似度CPU-GPU混合加速方案调研.md

10.3 性能指标
建议统一报告：
性能指标	关注点
P50	一般检索响应
P95	用户实际体验
P99	极端延迟
QPS	并发吞吐
GEMM Time	相似度计算耗时
Top-K Time	排序及归并耗时
Candidate Time	过滤及候选获取
H2D / D2H	CPU/GPU 传输
Cache Time	首次加载及更新
RSS / VRAM	内存及显存消耗
同时区分：
- 冷启动检索。
- 向量缓存已经加载后的热启动检索。
- 单用户连续检索。
- 多用户并发检索。
GPU 计时必须使用 CUDA Events 或同步后的时间，否则异步执行可能导致统计结果失真。
10.4 基准参数矩阵
建议：
测试维度	取值
Query Batch	1、4、8、16、32、64
Top-K	10、100、1000、10000
Filter Selectivity	100%、25%、5%、0.5%
Face Probes	1、2、4、8
CPU Threads	1、2、4、Auto
GPU Chunk	16384、32768、65536
Hybrid Ratio	0.3、0.5、0.7、0.8
这里最重要的是保证每组测试采用同一查询集、同一个数据快照及同一个候选集。

另外，结果必须保存 JSON，便于不同运行环境和版本之间进行对比。
十一、最终实施路线：分四个阶段交付
我建议把这项改造作为 v4.1 的工作，不要为了相似度优化影响目前 v4 的既定发版边界。这与附件第 10.4 节的建议一致。
PolySeek_检索相似度CPU-GPU混合加速方案调研.md

1. 阶段 0：真实数据基准与诊断
   最高优先级
   工作内容：
   1. 检查并运行 bench_similarity.py。
   2. 在目标 Windows + Conda + CUDA 环境运行。
   3. 获取真实 Lance 原路径的性能数据。
   4. 分析各通道耗时、人脸探针重复扫描和 Top-K 成本。
   5. 测量真实候选选择率。
   交付：基准 JSON、真实性能报告、正确性基准。
   
   验收：能够确定当前瓶颈究竟在相似度计算、过滤还是结果处理。
2. 阶段 1：CPU GEMM 后端
   正式实现的第一版本
   工作内容：
   1. 新增 CPU 向量缓存。
   2. 实现 FP32 向量归一化和矩阵乘法。
   3. 实现批量计算和分块 Top-K。
   4. 实现统一 CPU 线程调度。
   5. 优化人脸多探针处理。
   6. 在兼容条件下合并视觉和文本查询。
   7. 保留 Lance 原始后端。
   交付：可以独立切换的 CPU Similarity Backend。
   
   验收：过滤结果完全一致，Recall 达标，真实数据下 P95 有实际收益。
3. 阶段 2：Torch GPU 后端
   第二个正式版本
   工作内容：
   1. 集成可选 Torch CUDA 后端。
   2. GPU 常驻向量缓存。
   3. GPU 分块 GEMM 和 Top-K。
   4. GPU 缓存增量更新与失效。
   5. 显存控制和 CUDA 异常回退。
   6. 过滤兼容性及 CPU 兜底。
   交付：CPU/GPU 可切换的 Similarity Engine。
   
   验收：实际 GPU 数据表明相对于 CPU GEMM 有稳定的收益，正确性达到标准。
4. 阶段 3：Hybrid + UI + Auto
   高级功能
   工作内容：
   1. 实现 Query、Channel、Row 三种任务分配。
   2. 实现跨设备 Top-K 归并。
   3. 自动评估 CPU/GPU 计算比例。
   4. 增加搜索面板配置。
   5. 增加运行状态、显存及降级诊断。
   6. 实现自动选择和恢复。
   交付：完整的三策略检索计算引擎。
   
   验收：单用户与多用户场景下均有明确、可复现的策略收益。

建议的阶段投入
附件给出的初始估算为阶段 0 的 2～3 人日、CPU 阶段 3～5 人日、GPU 阶段 3～5 人日、混合阶段 3～5 人日。

这些只是方案级工作量估计，并不包含项目实际代码审查、环境问题和回归测试造成的额外工作。尤其 GPU 缓存一致性和过滤编译，需要根据实际代码情况重新评估。
PolySeek_检索相似度CPU-GPU混合加速方案调研.md

每个阶段都需要能够独立运行
我不建议等到四个阶段全部开发完成后才交付。

阶段 1 完成后，PolySeek 就应该可以在没有 CUDA 的机器上使用 CPU GEMM。

阶段 2 完成后，可以选择 CPU 或 GPU。

阶段 3 完成后，才进一步开放 Hybrid 和 Auto。

这样每个版本都有独立价值，任何后续阶段出现问题都不会影响已经交付的 CPU 加速能力。
十二、我认为现有方案还需要修正的五个细节
这五点会直接影响后续实现质量，我建议在正式开发前写入技术设计文档。

1. 不要默认降低每通道 Top-K=10000。

目前 RRF 使用各通道的排名进行融合。降低每通道候选数量可能让原先能够进入最终融合列表的媒体消失。

应该拆分：
per_channel_candidate_k
final_fusion_k
final_display_k


先保持现有每通道召回上限，待验证 RRF 的结果截断边界后，再决定是否优化候选数量。

2. 不要将 GPU Cache 的物理行号当成永久 ID。

使用稳定的向量记录 ID、业务媒体 ID 和矩阵行号三层映射，特别是人脸向量可能存在一条媒体记录对应多条人脸特征的情况。

3. 不要把 batchsize=8 理解成每次检索一定有 8 条查询。

必须真正实现微批队列，才能获得矩阵化收益。没有足够的同类查询时，立即执行小批次。

4. 不要在第一版同时引入 FP16、TF32、自定义 CUDA Kernel 和 ANN。

先实现 FP32 精确计算，建立可信的正确性基准。后续每次只引入一种精度或计算优化。

5. 不要让 CPU、GPU 和 Hybrid 各自实现一套过滤、排序、结果合并逻辑。

候选集、数据版本、Top-K、排序规则必须共用，否则后面维护会非常困难。
十三、最终应该如何选择三种策略？
我的建议如下：
使用场景	选择策略	原因
无 GPU	CPU	使用 BLAS 多核加速
GPU 不可用或显存不足	CPU	确保搜索正常运行
单条查询、GPU 尚未证明有明显优势	CPU 或 Auto	避免 CUDA 启动及同步开销
GPU 常驻缓存已就绪，实际 P95 更优	GPU	减少 CPU 扫描压力
大量并发独立查询	CPU + GPU Query Parallel	提高整体吞吐
多个不同计算通道同时检索	CPU + GPU Channel Parallel	利用不同设备的并行资源
单条查询较大、双端都有空闲资源	CPU + GPU Row Parallel	尝试降低单次扫描延迟
过滤条件暂不支持	Lance 原始搜索	保证检索语义不发生变化
auto 不应简单等同于检测到 CUDA 就使用 GPU。

建议设定：只有 GPU 缓存加载成功、过滤条件可精确执行、正确性通过验收，并且在代表性工作负载下 P95 相比 CPU GEMM 至少提升 15%，才自动选择 GPU。

这个 15% 是建议的工程启用门槛，不是未经测试就能保证的性能收益。
十四、最终技术决策
我将推荐方案归纳为以下内容。
技术决策	最终选择
检索策略	精确暴力检索优先
CPU 计算	NumPy + BLAS GEMM
CPU 多线程	统一调度及线程预算
CPU 向量缓存	常驻内存 / mmap
GPU 计算	PyTorch CUDA GEMM
GPU 向量缓存	常驻显存
GPU 精度	初始 FP32
GPU Top-K	分块计算、设备侧筛选
混合执行	Query / Channel / Row
过滤兼容	独立 CandidateProvider
数据一致性	Table Version + Cache Generation
最终排序	稳定 Score + Global ID
用户配置	Auto / CPU / GPU / Hybrid
默认查询 Batch	8
GPU 默认 Chunk	65536
故障恢复	GPU → CPU GEMM → Lance
近似检索	暂不纳入第一期
我对这项工作的最终判断是：CPU 批量 GEMM 应当成为第一个正式生产后端，GPU 应当成为能够按需启用的第二个计算后端，Hybrid 则应当建立在前两者已经成熟的基础上。

目前 24 万级数据不值得为了追求 GPU 加速而提前承担 IVF_PQ、Faiss 或复杂自定义 CUDA Kernel 的维护成本。等到数据扩展到百万级以后，再重新评估 ANN 与量化才比较合理。

还有一点需要明确：我目前审查的是两份附件中记录的项目调用链、基准实验及设计，并没有取得 PolySeek 完整源代码和 bench_similarity.py 本体。因此，目录结构、接口设计和执行策略已经可以作为开发依据，但实际改造前仍需对照源码确认函数签名、索引数据结构和过滤表达式。

下一步最合适的工作是进入阶段 0：在目标 Windows + Conda + RTX 4070 环境中，先完成 Lance 原始检索与 CPU GEMM 的真实数据对照，再按照上述架构形成逐文件改造清单。

这样最终得到的不是一项孤立的 GPU 优化，而是一套可扩展、可诊断、可回退的 PolySeek 多模态向量相似度计算引擎。