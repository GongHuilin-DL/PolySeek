# PolySeek v4.1 阶段 0：外置盘 + 64637 碎片环境归因与最优决策

> 输入：新版 `stage0_lance_baseline.py` 在 `N=149176 / D=768` 在建库上的两份输出。
> 环境补充（用户提供）：**数据库位于外置 SATA 3.0 SSD，经易驱线（USB–SATA 桥）连接笔记本，剩余空间约 5%，I/O 较慢。**

---

## 零、决策摘要

**当前唯一有数量级收益的动作是「整理 LanceDB 碎片 + 改善存储位置」，不是写相似度引擎。**

新版脚本第一次把根因钉死了：

```
fragments = 64637，data_files = 64637，deletion_files = 2
→ 149176 行 / 64637 fragment ≈ 2.31 行/fragment，平均 7.09 KB/文件
```

- Lance 原路径 **22.0~26.1 秒/查询**，标量候选获取 **19.8~21.1 秒**，两者比值 **0.85~0.96**——几乎相同，说明两者被同一个东西拖住：**打开并读取 64637 个小文件的元数据/footer**。
- GEMM 内核仅 **20~72 ms**（k≤1000，B=8），占端到端 **约 0.1%**；k=10000 时 260~316 ms，占约 1.3%。
- 因此 **`×内核 250~1200` 是幻觉，`×端到端 1.049~1.247` 才是真实**：任何 CPU GEMM / GPU / Hybrid 优化，在当前环境下端到端最多改善 1~2%。

**最优决策顺序**：先停写入 → 备份 → 释放旧版本空间 → compaction → 验证 → 重测 → 才谈阶段 1；并强烈建议把库移到内置盘/剩余空间充足的盘。同时**正确性门禁已全部通过**（详见第三节），阶段 1 的技术风险已清零，只是**现在不是上线时机**。

---

## 一、环境归因：为什么 22 秒

### 1.1 碎片是主因（实测证据）

| 指标 | 实测 | 推导 |
|---|---:|---|
| `fragments` / `data_files` | **64637** | 每个查询需调度 64637 个数据文件 |
| `deletion_files` | 2 | 删除/更新几乎没积累 deletion 文件 |
| `version_count` | 223726 | 每次 `merge_insert` 提交产生一个新版本 |
| 有效行数 | 149176 | ≈ 2.31 行/fragment |
| 表数据量 | 458.27 MB | ≈ 7.09 KB/fragment |
| Lance 原路径 | 22024 ~ 26074 ms | **≈ 0.34 ms/fragment**，符合 USB 桥随机小 IO 延迟量级 |
| `candidate_ms(scalar)` | 19835 ~ 21117 ms | 与 Lance 几乎相等（0.85~0.96×），同一 IO 瓶颈 |
| `lance` 与 k、过滤组的关系 | 无单调性 | 与 cosine 计算量无关，是固定 IO 开销 |

**关键判据**：如果瓶颈是 cosine，`lance` 应随 k 变化、与候选数相关；实测 `k=10` 与 `k=10000` 的 Lance 耗时都在 22~26 秒区间，`candidate_ms` 也不随选择率变化（100% 候选与 0% 候选都是约 20 秒）。这只能是**扫描 64637 个文件的元数据开销**。

### 1.2 外置盘 + 5% 剩余空间放大了它

- **易驱线（USB–SATA 桥）**：吞吐受桥芯片/线材/UASP 影响，但更致命的是**随机小文件元数据 IO**——64637 次 open/stat/footer 读，每次约 0.3 ms，正是 20 秒的来源。直连 SATA/NVMe 上同样操作会快一个数量级。
- **剩余空间 5%**：SSD 接近满盘时 SLC 缓存不足、垃圾回收与写入放大加剧，写性能明显下降；而 `optimize()` 的 compaction **需要额外写入一份约等于表大小（≥458 MB，稳妥按 1~2 GB 起算）的临时空间**，5% 的绝对值必须先确认。
- **在建库持续写入**：IO 争抢 + 版本持续增加，任何单次测量都被打歪（`ids_only` 在 `none` 组出现 79569 ms，其他组约 20500 ms，4 倍噪声）。

### 1.3 碎片是怎么来的（源码核对）

| 位置 | 行为 |
|---|---|
| `app/infra/lancedb_client.py::upsert_rows` | `tbl.merge_insert("vector_id").execute(rows)` —— **每次调用 = 一次提交 = 一个新 version + 一个新 fragment** |
| `app/core/ingest.py:241`（单文件路径） | `upsert_rows(self.tbl, [row])` —— 逐行写 |
| `scripts/ingest.py:132` | `upsert_rows(tbl, [_row(...)])` —— 逐行写 |
| `app/core/ingest.py:676,678`（`_ingest_chunk_fast`） | 每批（默认 `--batch 16`）一次 `upsert_rows(media_rows)`；24 万 / 16 ≈ **15000 次提交** |
| `app/infra/lancedb_client.py::sync_projections` | 投影同步按 500 分块写，也会产生提交 |
| `scripts/ingest_all.py` | **只在脚本末尾** `maybe_optimize_tbl(...)` 一次，且 `maybe_optimize` 调用的是无参 `tbl.optimize()` |

`lancedb 0.42.1` 的 `Table.optimize(*, cleanup_older_than=None, ...)` 文档：默认 `cleanup_older_than=7 天`，覆盖 **Compaction（合并小文件）/ Prune（删旧版本）/ Index** 三操作；**7 天内的旧版本不会被 prune**。而这 223726 个版本几乎全是最近在建库期间写的，所以过去的 optimize **合并了部分 fragment，却基本没释放旧版本数据文件**，空间持续吃紧、manifest 持续膨胀。

这解释了 `fragments=64637` 与 `version_count=223726` 的差距：部分 fragment 已被历次 compaction 合并，但未 prune 的旧版本文件仍占空间。

---

## 二、正确性：阶段 0 门禁全部通过

这是本轮最有价值的正面结论，**与 IO 无关、不受环境干扰**：

| 门禁项 | 目标 | 实测 |
|---|---|---|
| 归一化后 `score_max_abs_diff` | < 1e-5 | **2.40e-07 ~ 1.01e-06** |
| `recall@k`（非退化） | 1.0 | **全部 1.00000**（`media_image/k=10000/B=4,8` 为 0.99999） |
| `rrf_set_agreement` | 1.0 | **全部 1.0000** |
| 空候选组 | 判 1.0 | `tags_*` 全部 `Recall=1.00000`，并标 `[k≥候选数,退化]` |
| 库向量范数 | 记录 | `min=0.999501 max=1.000507 max\|dev-1\|=0.000507`，快照已归一化 |

对比上一轮旧脚本的 `Δscore=4.22e-04`、`Recall=0.99xxx`：**归一化修复在 15 万行真机上完全生效**。至此"共用相似度定义、Top-K、结果协议、确定性排序"这条架构主张已被真机证明成立，**阶段 1 的正确性风险基本清零**。

### 2.1 仍成立的 B 收益与物化瓶颈

| 过滤组 / k | B=1 | B=8 | 倍数 |
|---|---:|---:|---:|
| none / 10 | 62.09 | 25.82 | 2.40× |
| none / 100 | 56.42 | 23.65 | 2.39× |
| media_image / 10 | 64.45 | 20.68 | **3.12×** |
| mosaic_false / 100 | 66.37 | 23.99 | 2.77× |
| duration_gte / 100 | 70.37 | 25.16 | 2.80× |
| none / 10000 | 308.91 | 308.74 | **1.00×** |
| mosaic_false / 10000 | 316.10 | 260.42 | 1.21× |

`k≤1000` 时 B=8 稳定 **1.3~3.1×**；`k=10000` 塌到约 1.0~1.2×，再次确认 `query_batch_size=8` 与"大 k 结果物化瓶颈"。另注意少数 k=1000 组出现 B=8 略慢于 B=1（none: 67.02→71.68），属于噪声，已给脚本加 `--repeat N`（计时字段取中位数）降噪。

### 2.2 候选为 0 仍跑全表 GEMM

`tags_all` / `tags_any` 候选 0，但 `gemm/query` 仍需 **20.05 ~ 63.20 ms**——确认第十一章 P1「选择率短路 / Gather」子项的必要性（基准脚本本身是原型，不含该优化，这是给阶段 1 的证据）。

---

## 三、口径正名：常驻缓存引擎不该按「每查询重建缓存」计价

上一版脚本的 `speedup_end_to_end_conservative` 在 GEMM 侧加了 `candidate_ms × 查询数`，隐含假设是**每条查询都重新扫 Lance 构建候选位图**。但真实的 `ScalarColumnCache` 设计（清单第十二章）是：

```
首次加载：标量列 + 位图常驻内存，付一次 candidate_cold_start_ms（当前 ≈ 20 秒）
热查询  ：位图内存操作 (≈0) + GEMM (20~30 ms)，不再碰 Lance
失效    ：table_version 变化 → 原子重建
```

所以对常驻缓存引擎，**热查询口径应等于内核口径**。脚本本轮新增三个字段把这件事说清：

| 字段 | 含义 |
|---|---|
| `candidate_cold_start_ms` | 冷启动一次性成本（= `candidate_ms`） |
| `candidate_hot_ms` | 热查询候选成本（0.0） |
| `speedup_resident_cache_hot` | 常驻缓存热查询口径（= `speedup_total`） |
| `repeat` | 该配置的重复测量次数（`--repeat N` 时计时字段取中位数） |

**但要立刻泼一盆冷水**：库仍在高频写入（223726 版本且继续增长），缓存会因 `table_version` 变化**频繁失效**，20 秒冷启动会反复支付。所以常驻缓存的真实收益 = 热查询收益 − 失效频率 × 20 秒。**这又一次指向同一个结论：先完成入库、整理碎片、停止高频写入，再谈引擎。**

---

## 四、最优决策

### P0 · 最高优先：整理 + 改善存储位置（运维动作，零代码风险）

**推荐路线 A（最稳妥，针对 5% 剩余空间）**：把 `data-a/lancedb` 复制到**内置盘或剩余空间 ≥20% 的盘**，用 `MS_DATA_DIR` 指向新位置，在副本上做 compaction 与基准；验证无误后再切换。这样不动原库、不怕空间不足，而且**换盘本身就是数量级收益**。

**路线 B（原地整理）**，严格按顺序：

1. **停服、停入库、停 watcher、停所有基准进程**——`cleanup_old_versions(older_than=0)` 会让仍在使用旧版本的 reader/writer 失败；
2. **查剩余空间绝对值**：5% 是比例，必须换算成 GB；compaction 至少需约 458 MB，稳妥按 **≥2~5 GB 可用**再动手，并先**备份** `lancedb` 目录；
3. **先释放空间**：`cleanup_old_versions(older_than=timedelta(days=0))` 清掉 223726 个旧版本的数据文件（默认 7 天参数对近期写入无效，必须显式 0）；
4. **再合并**：`tbl.optimize()`（或 `scripts/rebuild_indexes.py`，其末尾有 `maybe_optimize(min_interval=0)` 无条件整理），把 64637 个 fragment 合并成少量大文件；
5. **验证**：`count_rows()==149176`、抽样检索结果与整理前一致、`fragment_diagnostics` 中 `total_fragments` 骤降；
6. **重测**：`python tools/verification/stage0_lance_baseline.py --out stage0_after.json --full --repeat 2`，对比整理前后的 `lance_ms`、`candidate_ms`、端到端口径。

> 预期（需实测确认，不外推）：若 64637 → 数百个 fragment，20 秒的元数据 IO 可降到数百毫秒量级。届时 `speedup_resident_cache_hot`（GEMM 25 ms）相对新 Lance 基线约 **数倍到十几倍**，阶段 1 才真正有意义。

### P0.5 · 根因治理建议（**仅建议，等你审核，不动现有默认值**）

否则整理完后继续入库，碎片会立刻重新累积：

1. **写入批次与推理批次解耦**：`--batch 16` 是推理批，同时也决定了 Lance 提交次数。建议增加独立 `--write-batch`（如 256/512），把多个推理批的 `media_rows` 累积后一次 `merge_insert`，可将 24 万张的提交数从 ~15000 降到 ~1000 量级；
2. **定期 compaction**：入库长跑时每 N 批调用一次 `compact_files()`，而不是只在脚本末尾 optimize 一次；
3. **旧版本清理**：`maybe_optimize` 默认 `tbl.optimize()` 只 prune 7 天前版本；在建库期建议配一个显式的 `cleanup_old_versions` 周期（停写入窗口执行）；
4. 逐行写入点 `app/core/ingest.py:241`、`scripts/ingest.py:132` 在批量场景下应走 `_ingest_chunk_fast` 路径（`--batch` 默认 16 已满足）。

### P1 · 阶段 1 决策修订

- **正确性验收通过 → 技术立项保留**；但**当前环境端到端仅 1.05~1.25×，明确不上线、不开始核心编码**。
- 变更验收门禁的**前置条件**：必须在 P0 整理后的库上，以 `--repeat 2` 的端到端 P95 为准重新评估；只有 Lance 基线不再是 IO 主导时，内核优化才转化为用户可感知收益。
- 阶段 1 首发仍按清单第十三章捆绑三项：`ScalarColumnCache`（常驻 + `(table_version, where)` 位图缓存）、选择率分流、结果延迟物化。
- `ScalarColumnCache` 的冷启动成本必须作为 `/status` 指标上报；在建库期高频失效时引擎应自动回退 Lance 原路径（复用方案 9.4 的降级状态机）。

### P2 · 阶段 2（GPU）/ 阶段 3（Hybrid）：继续推迟，理由更充分

当前瓶颈是**64637 个文件的元数据 IO**，GPU 对此零帮助；把 458 MB 向量常驻显存只能省下已经在 25 ms 内完成的 GEMM。即便 compaction 后 Lance 降到数百毫秒，CPU GEMM 25 ms 也已足够，GPU 的 H2D/D2H、launch、CUDA 同步与 15% P95 启用门槛都难达成。**维持第十三章结论：入库完成、版本变化频率下降、且同一套指标重评达标后再启动。**

### P3 · 明确不做

不用 `×内核 250~1200` 汇报；不因 `Δscore ~1e-6`（已 <1e-5 门禁）引入 fp16/TF32/精度复核；不降低 `top_k_per_channel=10000`；当前阶段不做 Faiss/cuVS/CUDA Kernel 实验；不改任何业务代码。

---

## 五、本轮脚本改进与验证

| 文件 | 变更 |
|---|---|
| `tools/verification/stage0_lance_baseline.py` | 新增 `--repeat N`（默认 1，计时字段取中位数降噪，正确性取首轮）；新增 `candidate_cold_start_ms` / `candidate_hot_ms` / `speedup_resident_cache_hot` / `repeat`，为常驻缓存引擎正名 |
| `tools/verification/verify_similarity_stage0.py` | 新增重复测量、热查询口径、冷启动成本断言（**84/84**） |
| 本文档 + 清单第十四章 + 调研报告补记 | 环境归因、操作顺序、根因治理建议、决策修订 |

**未改动任何业务代码**。`pytest` 87 passed / 2 skipped，`verify_continue.py` 47/47（10 套串联），契约验证 84/84，GBK 模拟两个脚本退出码 0，176 个 `.py` 编译 0 失败；`--self-test`、`--self-test --repeat 2` 均通过。

---

## 六、给你的最短行动清单

```bat
:: 1. 停服 / 停入库 / 停 watcher
:: 2. 查剩余空间绝对值，备份 data-a\lancedb
:: 3. 建议把库复制到内置盘或剩余空间 ≥20% 的盘，MS_DATA_DIR 指向新路径
:: 4. 原地整理则按 P0 路线 B：cleanup_old_versions(0) → tbl.optimize()
:: 5. 验证行数与检索结果
python tools/verification/stage0_lance_baseline.py --out stage0_after.json --full --repeat 2
```

拿到 `stage0_after.json` 的 `fragments`、`lance_ms`、`candidate_ms`、`speedup_end_to_end_shared_candidates` 后，再决定是否启动阶段 1 编码。
