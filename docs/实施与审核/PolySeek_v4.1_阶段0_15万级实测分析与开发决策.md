# PolySeek v4.1 阶段 0：149176 行实测深度分析与后续开发最优决策

> 输入：用户在 `H:\project\media-search`（animatediff / Python 3.10.22 / numpy 1.26.4 / Windows AMD64）
> 对 `N=149176, D=768, 458.27 MB / 437.04 MiB, table_version=223726` 的在建库运行
> `stage0_lance_baseline.py` 的两份输出（默认与 `--full`）。
>
> 用户明确说明："刚发的 PolySeek完整项目.zip 我还没下载也没测试" —— **本轮日志由旧版基准脚本产出**，
> 这一事实决定了哪些数字能用、哪些不能用。

---

## 零、决策摘要

**阶段 1（CPU GEMM 后端）立项成立，但首发内容必须改变：不能只做 GEMM，必须捆绑 `ScalarColumnCache` 与结果延迟物化。阶段 2（GPU）建议推迟。**

四条核心判断：

1. **这份日志是旧脚本跑的**：格式证据是 `×918.625 (总耗时)`（新版为 `×内核… ×端到端…`）、`Recall=0.00000` 的空集退化、`Δscore=4.22e-04` 的归一化偏差——已知 4 个口径问题全部未修。**Δscore / Recall / ×900~×4000 都不能作为结论。**
2. **不受口径 bug 影响、因而可信的结论有三条**：`table_version=223726` 与 `lance=6.8~24 秒/查询` 共同指向**碎片化/IO 惩罚而非算法性能**；**B=8 相对 B=1 在小 k 下稳定 1.9~2.8×**（真实数据真机器）；**RRF 集合一致率几乎全为 1.0**，边界漂移不影响最终融合。
3. **端到端重算**：把候选获取计入后，收益从内核口径的 ×900~×4000 降到 **位图复用 3.8~5.9×**，或 **每查询重取候选 0.48~0.73×（负收益）**。这把"候选位图复用"从优化项升为**阶段 1 的成立条件**。
4. **新发现两个高价值子项**：候选为 0 的 `tags_*` 组仍跑全表 GEMM（应短路/Gather）；`k=10000` 时 B 的收益从 2.6× 塌到 1.05×（瓶颈在重建 10000 个 `VectorHit`，需延迟物化）。

**最优开发顺序**：先换新版脚本 + 做一次 `optimize()` 取可信 Ground Truth（P0）→ 阶段 1 捆绑三项一起交付（P1）→ 入库完成后再评估 GPU（P2）。不要现在上 GPU、不要因 Δscore 引入精度机制、不要用 ×900 对外汇报。

---

## 一、先声明前提：这是旧脚本的输出

| 证据 | 旧版表现 | 新版（已交付但未下载）应有 |
|---|---|---|
| 加速比标注 | `×918.625 (总耗时)` | `×内核… ×端到端…` 双口径 |
| 空候选组 | `Recall=0.00000 RRF=0.0000` | `Recall=1.0 RRF=1.0` + `empty_ground_truth_queries` |
| 分数偏差 | `Δscore=4.22e-04` | 归一化 V 后应 `<1e-6` |
| 退化 k | 无标记 | `[k≥候选数,退化]` |
| 数据目录 | 未打印 | `MS_DATA_DIR → <绝对路径>` + `data_scale_warning` |
| 表碎片 | 未记录 | `fragment_diagnostics` |

因此下文把数据分成两类：**口径无关的可信结论**（第二节）与**被污染的不可用数字**（第三节）。

---

## 二、三条可信结论（不依赖脚本修正）

### 2.1 Lance 原路径慢得不合理 → 瓶颈是碎片/IO，不是 cosine

| 指标 | 实测 |
|---|---|
| 单次 Lance 查询 p50 | **6785 ~ 23958 ms**（6.8 ~ 24 秒） |
| 理论计算量 | `149176×768×2 = 229 MFLOP ≈ 0.229 GFLOP` |
| 与 k 的关系 | **无单调性**：`k=100` 常比 `k=10000` 更慢（`mosaic_false` 组 21858 ms vs 9745 ms） |
| 与过滤组的关系 | 同 k 下跨组差 3 倍以上，且与候选数不相关 |
| `table_version` | **223726**，而有效行仅 149176（≈1.5 版本/行） |

0.229 GFLOP 在现代 CPU 上是毫秒级；8.7 秒不可能由 cosine 造成。耗时与 k、候选数都无单调关系，说明**主导项是 IO / fragment 调度 / 缓存状态 / 系统噪声**，不是计算。

`table_version=223726` 对应 22.4 万个 manifest 版本——写入几乎逐行或极小批，LanceDB manifest 历史极长；若期间未充分 `optimize()`，会累积大量小 fragment 与 deletion 文件。**注意：manifest 版本数 ≠ fragment 数**，不能凭 1.5 版本/行直接断定碎片数量，必须实测。这正是本轮给脚本新增 `fragment_diagnostics()`（`total_fragments / total_data_files / total_deletion_files`）的原因，并在 `total_fragments > 100` 时打印告警。

> **决策含义**：当前 Ground Truth 测的是"在建库 + 未整理"的碎片化惩罚，不是 LanceDB 算法性能。若 `optimize()` 后 Lance 从 8.7 秒降到 200 ms，架构收益比会整体变化一个数量级——**做决策前必须把碎片惩罚剥离**。

### 2.2 B=8 相对 B=1 的收益稳定成立（真实数据 + 真机）

这个比较在同一过滤组、同一 k 内进行，不受 Lance 基线异常影响，也不受归一化 bug 影响（GEMM 侧口径一致）：

| 过滤组 / k | B=1 (ms/query) | B=8 (ms/query) | 倍数 |
|---|---:|---:|---:|
| none / 10 | 11.59 | 4.35 | **2.66×** |
| none / 100 | 13.35 | 5.07 | **2.63×** |
| none / 1000 | 17.35 | 9.93 | 1.75× |
| none / 10000 | 286.17 | 273.67 | **1.05×** |
| media_image / 100 | 52.04 | 27.69 | 1.88× |
| mosaic_false / 100 | 13.13 | 5.48 | 2.40× |
| duration_gte / 100 | 12.56 | 5.66 | 2.22× |
| duration_gte / 1000 | 92.60 | 47.42 | 1.95× |
| tags_all / 100 | 52.30 | 18.61 | 2.81× |
| tags_any / 100 | 44.03 | 17.66 | 2.49× |

**规律清晰**：k ≤ 1000 时 B=8 稳定 **1.75~2.81×**，与此前沙盒 24万×768 的 3.1× 同量级；**k=10000 收益塌到 1.05×**。

这给方案 9.2 节的 `query_batch_size=8` 默认值提供了第一次真机真数据支撑，也给"微批调度器"的立项提供了依据。但注意：**`×` 是吞吐/总耗时口径，不等于单用户交互延迟下降 2.6 倍**——方案 3.2 节的警告依然有效。

### 2.3 RRF 几乎不受边界漂移影响 → 阶段 1 正确性风险低

全部 60 个 `k`/`B`/过滤组组合中，`rrf_set_agreement` 只有 `media_image / k=10000` 一例为 `0.9990`，其余**全部 1.0000**。即使 `Recall@100` 掉到 0.99125（8 个 ID 边界漂移），折叠 + RRF 后的最终融合集合也不变。

这实证支持方案"RRF 只看名次、不跨通道比较原始 cosine"的判断：**只要 Top-K 前 100 名附近的少量浮动不跨通道放大，最终检索结果稳定**。阶段 1 的正确性护栏应聚焦 `Recall@k` 与 `rank_shift_p95`，不必为分数微差引入复杂机制。

---

## 三、被口径 bug 污染、不可用于决策的数字

| 数字 | 为什么不能信 |
|---|---|
| `Δscore = 4.09e-04 ~ 4.49e-04` | 旧脚本未归一化 `V`，`dot(q_unit, v_raw)` 与 Lance `xy/(|x||y|)` 口径不一致。上一轮沙盒实证：旧行为 `3.19e-04` → 归一化后 `4.8e-07`。**不是 FP32 精度损失，不要据此引入 fp16/TF32/边界复核** |
| `Recall@100 = 0.99125 ~ 0.99500`、`Recall@1000 = 0.998xx` | 同上，边界名次被 `|v|` 缩放漂移。归一化后应回到 1.0 |
| `tags_*` 组 `Recall=0.00000 / RRF=0.0000` | 两边都空集 = 完全一致，旧版算成 0。新版判 1.0 并标 `empty_ground_truth_queries` |
| `k=1000/10000` 的 `Recall≈1.0` | `k ≥ 候选数` 时 Top-K 退化为全量返回，新版标 `degenerate_k_ge_candidates=true`，不参与正确性判定（本轮 `k=10000 < 149176` 不退化，但 `media_image` 候选 84629 也不退化） |
| `×900 ~ ×4800` | 内核口径（不含候选获取）+ 异常慢的 Lance 基线，双重虚高 |
| `candidate_ms = 10.7 ~ 45.7 秒` | **脚本自造成本**：旧 `candidate_mask()` 用 `to_list()` 拉全表**所有列**，含 768 维 vector，等于把 458 MB 向量再反序列化成 Python list。真实 `ScalarColumnCache` 只需 5 个标量列 |

### 3.1 本轮新增第 4 处脚本修正：候选获取列裁剪

`candidate_mask()` 改为分别测三种口径：

| 字段 | 实现 | 含义 |
|---|---|---|
| `ids_only_ms` | `select(["vector_id"]).to_arrow()` | 位图最低成本 |
| `scalar_ms` | `select(vector_id + 5 标量列).to_arrow()` | **`ScalarColumnCache` 真实构建成本，作为 `candidate_ms`** |
| `full_ms` | 旧 `to_list()` 全列（仅 `--measure-full`） | 对照，默认不跑 |

沙盒 600 行自检：全列 26.4 ms vs 标量列 2.8 ms（≈9×）；15 万行上差距只会更大。**上一轮诊断说"候选获取是新瓶颈"，本轮要修正为：旧脚本的全列物化是伪瓶颈，真实标量列缓存成本低得多，但位图复用仍是决定收益正负的关键。**

---

## 四、端到端加速比重算（把候选获取计入）

公式（`queries=8`，`lance_total ≈ p50×8`，`gemm_total ≈ gemm/query×8`）：

```
speedup_end_to_end_shared     = lance_total / (gemm_total + candidate_ms)          # 位图复用
speedup_end_to_end_conservative= lance_total / (gemm_total + candidate_ms × 8)     # 每查询重取
```

用 `stage0_full.json` 的 `k=100, B=8` 四组（候选成本仍用**虚高的旧全列值**，故是下界）：

| 过滤组 | lance_total | gemm_total | candidate_ms | 内核 × | 端到端·位图复用 | 端到端·每查询重取 |
|---|---:|---:|---:|---:|---:|---:|
| none | 70980 | 40.6 | 12901 | ≈1616 | **≈5.49×** | ≈0.69× |
| media_image | 183817 | 221.5 | 35703 | ≈685 | **≈5.11×** | ≈0.64× |
| mosaic_false | 174862 | 43.8 | 45749 | ≈3631 | **≈3.82×** | ≈0.48× |
| duration_gte | 63011 | 45.3 | 10707 | ≈1603 | **≈5.86×** | ≈0.73× |

**结论稳健且与上一轮 459 行诊断一致**：只要候选位图能复用，端到端 **3.8~5.9×**；若每条查询各自扫 Lance 取候选，**0.48~0.73×（反而更慢）**。换成标量列裁剪后的 `scalar_ms`，位图复用口径只会更优。

> 这些倍数仍建立在"Lance 基线异常慢"之上，**不能外推为发版收益**；但"位图复用是收益正负的分水岭"这个结构性结论不依赖基线绝对值。

---

## 五、两个新发现的高价值子项

### 5.1 低选择率应短路 / Gather，不能无条件全表 GEMM

`tags_all` / `tags_any` 候选为 **0**，但 `gemm/query` 仍需 4~59 ms——因为 `gemm_search()` 对全表所有 chunk 都做 `Q @ V.T`，只是事后把掩码位置设 `-inf`。候选 0 时该做的 GEMM 是一次都没必要。

这直接对应方案 6.3 节"低选择率 → 先 gather 候选向量再算小 GEMM"，以及 6.2 的"候选选择率决定计算方式"。阶段 1 的 `CandidateProvider` 必须把选择率 `s` 交给调度器：

- `s = 0` → 直接返回空结果，零 GEMM；
- `s < 阈值`（初值 0.25，需实测）→ gather 候选行组成小矩阵再 GEMM；
- `s ≥ 阈值` → 全表 GEMM + bitmap 屏蔽（当前高选择率路径）。

### 5.2 k=10000 时瓶颈在结果物化，不在 GEMM

`k=10000` 时 `gemm/query` 达 75.97 ~ 313.19 ms，且 B=8 仅比 B=1 快 1.05×（对比 k=100 的 2.63×）。说明此时主导成本是 `argpartition` 取 10000 个 + 确定性归并 + **构造 10000 个 `VectorHit` 对象**（Python 对象创建 + 元数据列取值），GEMM 占比已很小。

阶段 1 应做**延迟物化**：内核内部保持紧凑 `(row_id: int64, score: float32)`，只对最终需要的条目调用 `hit(row, score)` 重建 `VectorHit`；`top_k` 大时考虑只在 `hydrate_hits` 前物化。这与方案 3.4 节"不能继续在 Python 中创建和排序大量中间对象"完全一致，真机数据给了它优先级。

---

## 六、测量方法缺口：噪声与重复

跨过滤组、跨 k 的数字波动极大（`candidate_ms` 10.7~45.7 秒，`lance` 6.8~24 秒，`media_image/k=100/B=1` 的 gemm 52.04 ms 是同组 B=8 的 1.9 倍且与 `duration_gte` 的 12.56 ms 差 4 倍），且当前脚本**每条查询只测一次**，`p50` 是 8 条查询的单次耗时分布，没有 warmup 与重复。

在建库、后台仍在入库/写盘的状态下，IO 争抢会把任何单次测量打歪。阶段 0 收尾前应给脚本加 `--repeat N`（每配置重复 N 次取 median）与 warmup 查询，并按方案 10.3 报告 P50/P95/P99。这不是代码缺陷，是**当前数据不足以支撑精细参数校准**（如 `cpu.chunk_rows`、线程预算、`gpu_batchsize`）。

---

## 七、最优决策

### P0 · 立即执行（不改业务代码，1~2 人日）

1. **下载并换用新版脚本**，重跑 `--out ... --full`（可加 `--measure-full` 看旧口径对照）。四个口径修正：归一化 V、空集/退化 k、三种加速比、列裁剪候选成本；新增 `data_dir`、`data_scale_warning`、`raw_norm_stats`、`fragment_diagnostics`。
2. **先对在建库做一次 `tbl.optimize()`（compaction）**，optimize 前后各跑一次基准，把碎片惩罚从算法收益里剥离。记录 `total_fragments / total_data_files / total_deletion_files`。若 optimize 后 Lance 降到数百毫秒，所有收益比需重算。
3. 加 `--repeat` / warmup，降噪后再谈参数校准。
4. 门禁按《目标机结果诊断与脚本修正》第七节核对：归一化后 `score_max_abs_diff < 1e-5`、非空候选组 `Recall@k=1.0`、以 `speedup_end_to_end_*` 而非 `speedup_total` 定结论。

> 顺带一个运维提示：`table_version=223726` 而有效行 149176，且 Q5 的 `maybe_optimize(min_interval=1800)` 会节流整理。在建库阶段这个节流可能让碎片持续累积；**入库完成后建议显式跑一次 `scripts/rebuild_indexes.py` 或无条件 optimize**，再进入性能评估。

### P1 · 阶段 1：CPU GEMM 立项成立，但交付内容必须改

**批准立项**（B=8 稳定 1.9~2.8×、真机真数据、RRF 稳定），但**不允许只交付 GEMM**，首发必须捆绑三项：

| 组件 | 理由 | 优先级 |
|---|---|---|
| `ScalarColumnCache`（标量列常驻 + `(table_version, where)` 位图缓存） | 位图复用 3.8~5.9×；不复用则 0.48~0.73× 负收益 | **P1 阻塞项** |
| 选择率分流（s=0 短路 / 低 s gather / 高 s bitmap） | `tags_*` 候选 0 仍跑全表 GEMM | P1 高 |
| 结果延迟物化（紧凑 `(row,score)` → 只对最终条目建 `VectorHit`） | k=10000 时 B 收益塌到 1.05×，瓶颈在物化 | P1 高 |
| CPU 批量 GEMM + `query_batch_size=8` + 确定性 Top-K | 立项依据 | P1 |
| 统一线程预算 / 微批调度器（`batch_wait_ms=0`） | 防超订阅；交互优先 | P1 |

**验收门禁改为端到端 P95**：必须优于 Lance 原路径且 `Recall@k=1.0`；内核加速比只作诊断。保持 `top_k_per_channel=10000` 不变。

### P2 · 阶段 2（GPU）建议推迟，阶段 3（Hybrid）同步后置

这是对原四阶段路线的**实质性调整**，理由：

1. **库仍在建设中**：22.4 万 manifest 版本、高频 upsert，GPU 常驻向量缓存的 `cache_generation` / `table_version` 会频繁失效，方案 6.4 节要求的"缓存与候选集同一有效快照"很难稳定成立；
2. **CPU GEMM 已把计算压到 5~50 ms**（小 k），GPU 相对 CPU GEMM 的 15% P95 启用门槛（方案十三节）未必能达成，还要承担 H2D/D2H、kernel launch 与 CUDA 同步开销；
3. 方案 4.5 节 cuVS/Faiss 的 Windows/Conda 部署 spike 在库未稳定前做，结论会被碎片与 IO 噪声污染。

**建议**：阶段 1 交付并稳定运行后，等入库完成、版本变化频率下降，再用同一套 `stage0` 指标 + `bench_similarity.py --backend all` 重新评估 GPU 收益；达标才启动阶段 2，Hybrid 顺延。**先不采购 Faiss/cuVS 实验、不写 CUDA Kernel。**

### P3 · 明确不做

- 不用 `×900~×4800` 对外汇报或写进发版 Feature；
- 不因 `Δscore=4.22e-04` 引入 fp16/TF32/精度复核机制（那是口径 bug，归一化后应 <1e-6）；
- 不降低 `top_k_per_channel=10000`（RRF 截断风险，方案第 12 节第 1 条）；
- 不现在引入 IVF_PQ / ANN（15 万级不值得，方案十四节）。

---

## 八、本轮交付与验证

| 文件 | 变更 |
|---|---|
| `tools/verification/stage0_lance_baseline.py` | **新增第 4 处修正**：候选获取列裁剪（`ids_only_ms` / `scalar_ms` / `full_ms` 三口径 + `--measure-full`）；新增 `fragment_diagnostics()` 与 `total_fragments>100` 告警；JSON 增 `candidate_detail` / `fragment_diagnostics` |
| `tools/verification/verify_similarity_stage0.py` | 新增列裁剪、碎片诊断、双口径候选成本断言（**76/76**） |
| `PolySeek_v4.1_阶段0_15万级实测分析与开发决策.md` | 本文档 |
| 清单 / 调研报告 / v4 手册 / Feature | 增补 15 万级实测归因、B 收益真机证据、阶段 1 捆绑交付与阶段 2 推迟决策 |

**未改动任何业务代码**；`pytest` 87 passed / 2 skipped，`verify_continue.py` 47/47（10 套串联），GBK 模拟两个脚本退出码 0，176 个 `.py` 编译 0 失败。
