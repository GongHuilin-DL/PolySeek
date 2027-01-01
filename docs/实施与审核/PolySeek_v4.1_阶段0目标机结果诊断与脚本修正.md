# PolySeek v4.1 阶段 0：目标机结果诊断与基准脚本修正

> 针对用户在 `H:\project\media-search`（animatediff / Python 3.10.22 / numpy 1.26.4 / Windows AMD64）运行
> `stage0_lance_baseline.py --out stage0_baseline.json` 与 `--out stage0_full.json --full` 的两份输出。

## 结论先行

**这两份结果不能作为阶段 1 的立项依据，也不构成"CPU GEMM 已取得 8~55 倍加速"的证据。** 两个原因，各占一半：

1. **跑的不是 24 万级正式库**：`N=459`、`1.41 MB / 1.34 MiB`、`table_version=392`。这是个小规模/测试库，标量投影列大多未填充。459 行下内核、调度、Python 开销主导，任何加速比都不可外推。
2. **基准脚本有 3 个口径 bug，本轮已修复**：库向量未归一化（导致 `Δscore=3.76e-04`、`Recall@100=0.99875`）、空候选集指标退化（导致 `Recall=0.00000` 的假失败）、加速比未计入候选获取（导致 ×8~×55 的虚高）。

**但这份结果有一个不可替代的价值**：它把阶段 0 真正要找的瓶颈照出来了——**候选获取（`candidate_ms`）比相似度计算本身更贵**。计入候选获取后，真实收益从 `×8~×55` 降到 `×1.4~×4`（候选位图可复用）或 `×0.2~×0.65`（每次查询重新取候选）。这直接改变了阶段 1 `CandidateProvider` 的设计，详见第五节。

脚本已修正并交付；`MS_DATA_DIR` 指向正式库后重跑，才可判定阶段 0 验收。

---

## 一、数据规模：先确认你测的是哪张表

| 项 | 实测 | 应有（正式库） |
|---|---:|---:|
| 快照行数 N | **459** | ≈ 240000 图片向量 + 视频帧向量 |
| 数据量 | 1.41 MB / 1.34 MiB | ≈ 737.28 MB / 703.13 MiB（仅 24 万×768 FP32） |
| `table_version` | **392** | 取决于入库次数 |
| `media_image` 候选 | 288 / 459 (62.7%) | 应接近图片占比 |
| `mosaic_false` 候选 | 459 / 459 (100%) | 说明 `has_mosaic` 几乎全 false，投影列无区分度 |
| `tags_all` / `tags_any` 候选 | **0 / 459 (0%)** | 说明 `tags` 全空，标签体系未跑起来 |
| `duration_gte` 候选 | 171 / 459 (37.3%) | — |

`table_version=392` 说明这张表经历了 392 次写入版本，当前却只剩 459 行有效数据——符合"测试库 / 反复小批 upsert / 或入库中途"的特征，而不是 24 万张图片的正式索引。

修复后的脚本会打印 **`MS_DATA_DIR → <绝对路径>`** 并在 `N < 10000` 时输出醒目的规模告警，JSON 里也会写 `data_dir` 与 `data_scale_warning`，避免再出现"跑错库却拿到漂亮加速比"的情况。

**立刻要做的第一件事**：

```bat
:: 查看当前生效目录（修复后的脚本首部也会打印）
echo %MS_DATA_DIR%
:: 若为空则走默认 ./data；指向正式库后重跑
set MS_DATA_DIR=H:\project\media-search\data-a
python tools/verification/stage0_lance_baseline.py --out stage0_baseline.json
python tools/verification/stage0_lance_baseline.py --out stage0_full.json --full
```

同时在正式库上确认人脸表真实规模 `N_face × 512`（不能用图片数代替），并让 6 组过滤条件真正覆盖不同选择率。

---

## 二、Bug 1：库向量未归一化 → `Δscore=3.76e-04` 与 `Recall=0.99875`

### 根因

`Snapshot` 原先直接把 Lance 的 FixedSizeList 列 reshape 成 `V`，**只归一化了查询 `Q`，没有归一化库向量 `V`**。于是：

```
Lance cosine distance : 1 - dot(q, v_raw) / (|q| · |v_raw|)
阶段 0 GEMM          : dot(q_unit, v_raw)          ← 缺了除以 |v_raw|
```

只有当库向量本身已是单位向量时两者才相等。真实 SigLIP2 输出存进 Lance 后范数并不严格为 1（约 3.5e-4 量级偏差），于是分数被 `|v|` 缩放，边界名次发生漂移。`Recall@100 = 0.99875` 恰好对应 8 条查询 × 100 = 800 个位置里**有 1 个 ID 换了位**——不是 GEMM 不精确，是口径没对齐。

对比沙盒自检的 `Δscore=2.4e-07`：那里我用 `norm()` 生成了库向量，所以掩盖了这个 bug。目标机真实数据把它暴露出来，这是这轮实测最有用的收获。

### 修复

`Snapshot.__init__` 显式复制一份再**原地归一化**（Arrow 的 zero-copy 视图通常只读），并记录原始范数统计：

```python
self.V = np.array(col.values.to_numpy(), dtype=np.float32, copy=True).reshape(n, d)
raw_norms = np.linalg.norm(self.V, axis=1)
self.norm_stats = {... "raw_max_dev_from_1": ...}
safe = np.where(raw_norms == 0, 1.0, raw_norms).astype(np.float32)
self.V /= safe[:, None]
```

这也正是方案 3.3 节要求的"常驻内存的**归一化** FP32 向量矩阵 / 加载时完成归一化，后续直接算内积"——阶段 1 `VectorStore.load_snapshot()` 必须照此实现，不能只做 reshape。

### 实证复现（沙盒，400×768，人为让范数偏离 1 约 3.5e-4）

| 行为 | `score_max_abs_diff` | `Recall@100` | `rank_shift_p95` |
|---|---:|---:|---:|
| 旧行为（未归一化 V） | **0.00031942** | 1.0 | 0.0 |
| 修复后（归一化 V） | **4.8e-07** | 1.0 | 0.0 |

`0.00031942` 与用户观察到的 `3.46e-04 ~ 3.76e-04` 同量级，因果链确认。用户真实 embedding 的边界更密，所以同样的偏差表现成了 `Recall@100=0.99875`；归一化后应回到 1.0。

---

## 三、Bug 2：空候选集 / k ≥ 候选数的指标退化

`tags_all`、`tags_any` 两组候选为 0，两边都返回空集，却被报成 `Recall=0.00000`、`RRF=0.0000`——看起来像后端全面失败，实际是**完全一致**。原因：

```
recall = len(set(A) & set(B)) / max(1, len(A))   # A 空 → 0/1 = 0
rrf    = len(set(ka) & set(kb)) / max(1, |union|) # 两边空 → 0/1 = 0
```

另外 `--full` 时 `ks = [10, 100, 1000, min(10000, N)]`，而 `N=459`，所以 `k=1000` 与 `k=459` **都 ≥ 候选数**，Top-K 退化为"把全部候选按分数返回"，`Recall=1.00000` 没有正确性含义。

### 修复

- 两边都空 → `recall=1.0`，并新增 `empty_ground_truth_queries` 计数标记；
- `rrf_set_agreement` 并集为空时直接判 1.0；
- 新增 `degenerate_k_ge_candidates` 布尔标记，日志行尾显示 `[k≥候选数,退化]`；
- 重跑后这两组应显示 `Recall=1.00000`、`RRF=1.0000`、`empty_ground_truth_queries=8`。

---

## 四、Bug 3：加速比没算候选获取（最关键）

`speedup_total` 原定义 `lance_total / gemm_total`，其中 `lance_total` 是 Lance 逐查询耗时（**已含 prefilter**），而 `gemm_total` 只含 `Q@V.T + Top-K + 重建 VectorHit`，**不含 `candidate_ms`**。这不公平：GEMM 路径的候选位图也是要花时间拿的。

### 修复：三种口径并列

| 字段 | 定义 | 含义 |
|---|---|---|
| `speedup_total` | `lance_total / gemm_total` | 纯内核形状对照（保留兼容） |
| `speedup_end_to_end_shared_candidates` | `lance_total / (gemm_total + candidate_ms)` | 同一 where 下候选位图复用 |
| `speedup_end_to_end_conservative` | `lance_total / (gemm_total + candidate_ms × 查询数)` | 每条查询各自取候选（最保守） |

日志同时打印内核值与端到端保守值；JSON 额外记录 `candidate_total_conservative_ms`。

### 用你贴的数字重算（基于日志 p50 近似，`lance_total ≈ p50 × 8`）

| 过滤组 / k / B | 内核口径 | 端到端·位图复用 | 端到端·每次取候选 |
|---|---:|---:|---:|
| none / 100 / 1 | ×12.24 | **≈ ×1.37** | ≈ ×0.19 |
| none / 100 / 8 | ×15.82 | **≈ ×3.03** | ≈ ×0.46 |
| media_image / 100 / 8 | ×14.96 | **≈ ×3.95** | ≈ ×0.65 |
| duration_gte / 100 / 8 | ×12.97 | **≈ ×1.74** | ≈ ×0.25 |
| none / 10 / 8 | ×55.38 | ≈ ×3.3 | ≈ ×0.4 |

**结论：真实收益在 1.4~4 倍（且必须复用候选位图），而不是 8~55 倍；若每次查询都重新扫 Lance 取候选，GEMM 路径反而更慢。** 精确值请重跑修好的脚本读 JSON。

---

## 五、阶段 0 真正的归因：候选获取是新瓶颈

| 环节 | 目标机实测 | 说明 |
|---|---:|---|
| `candidate_ms`（一次全表 `search().where(prefilter).to_list()`） | **3.9 ~ 41.5 ms** | 与 where 复杂度、Lance 首次调用开销相关 |
| Lance 原路径单次查询 | 3.4 ~ 20.4 ms | 已含 prefilter + cosine + Top-K + Python 物化 |
| GEMM 内核（每查询摊薄） | 0.06 ~ 4.45 ms | 459 行小表，噪声主导 |

在 459 行上 `candidate_ms` 主要是固定的 Lance 调用开销，但这个信号对 24 万行依然成立且更重要：**若阶段 1 的 `CandidateProvider` 每次检索都走 `tbl.search().where(...).to_list()` 拿候选 ID，10~40 ms 会吞掉 GEMM 的全部收益**。方案 6.3 说"高选择率走全量计算 + Bitmap"，但没有回答**位图从哪来**——这正是本轮实测补上的设计缺口。

### 对阶段 1 清单的实质性修订

上一版《阶段 0 源码核对与逐文件改造清单》把"过滤系统不用重写"列为好消息，结论仍然成立（**语义**层面复用 `compile_query` + `scan` 谓词），但**性能路径必须重写**：

| 原设计 | 修订后 |
|---|---|
| `CandidateProvider` 第一版只做"复用 + 选择率判定"，每次查 Lance 取候选 | **`ScalarColumnCache`**：与 `VectorStore` 同一快照、同一行号，把 `is_searchable / media_type / has_mosaic / duration / tags` 常驻为 numpy 数组；位图在进程内由受限谓词直接求值，不触发 Lance 查询 |
| 位图按请求现算 | 按 `(table_version, where)` 缓存位图，写库成功后随 `cache_generation` 失效 |
| `candidate_ms` 只作诊断指标 | `candidate_ms` 纳入阶段 1 **验收门禁**：端到端 P95 必须优于 Lance 原路径，否则不切换后端 |
| 无法映射的谓词 → 回退 Lance 原路径 | 不变（语义护栏），但需在 `/status` 里上报 `fallback_reason` 与回退率 |

`VectorStore` 的快照因此从"向量矩阵 + 元数据列"升级为"**向量矩阵 + 标量列 + 位图缓存 + 版本绑定**"，`Snapshot` 的 `meta` 字段已有雏形，阶段 1 直接扩展即可。

### 对阶段 2 的提醒

`table_version=392` 而当前只有 459 行，说明表被高频小批 upsert。GPU 缓存的 `cache_generation` / `table_version` 绑定必须能应对**频繁版本变化**，不能假定"偶尔 append 一次"；`invalidate()` 与原子快照替换是硬要求，不是可选项。

---

## 六、其他观察

- **B 的收益在 459 行上完全不可信**：`none/100/8` 第一份是 4.00 ms（比 B=1 的 0.64 ms 更慢），第二份是 0.53 ms；`duration_gte/459/8` 出现 4.45 ms 的异常点。小表下 GEMM 太小，线程/调度/Python 开销主导。**`query_batch_size` 的校准必须在正式库上做**，现在不要据此定任何默认值。
- **`Δscore` 不能当成"精度损失"解读**：3.76e-04 是口径 bug，不是 FP32 GEMM 与 Lance 的数值差异。归一化后应 < 1e-6；若正式库上仍 > 1e-5，才需要查 fp16/TF32/BLAS 差异并触发边界 fp32 复核。
- **`mosaic_false` 100%、`tags_*` 0%**：正式库重跑时这两组才有意义，否则 6 组过滤矩阵实际只覆盖 `none / media_image / duration_gte` 三种选择率形态。

---

## 七、修正后的阶段 0 验收门禁（重跑后逐条核对）

1. `N` 达到正式库规模，`data_scale_warning` 为 `null`，`data_dir` 指向正式数据目录；
2. `raw_norm_stats.raw_max_dev_from_1` 已记录；修复后 `score_max_abs_diff < 1e-5`；
3. 非空候选组 `recall@k = 1.0`、`rrf_set_agreement = 1.0`、`rank_shift_p95 = 0`；
4. 空候选组 `recall@k = 1.0` 且 `empty_ground_truth_queries = 查询数`（不再是假 0）；
5. `degenerate_k_ge_candidates=true` 的行不参与正确性判定；
6. **以 `speedup_end_to_end_*` 而非 `speedup_total` 作为性能结论**；报告 `candidate_ms` 占端到端比例，据此决定 `ScalarColumnCache` 是否必须在阶段 1 首发；
7. 记录 `OMP_NUM_THREADS` / `OPENBLAS_NUM_THREADS` / `MKL_NUM_THREADS` 与物理核数，作为线程预算校准输入；
8. 人脸表按 `N_face × 512` 单独跑一遍，记录真实探针数（1/2/4/8）下的重复扫描成本；
9. 结果 JSON 存档，与下次同机同版本对比，不跨机外推。

**在上述 1~6 未通过前，不进入阶段 1 的 CPU GEMM 后端实现。** 阶段 0 的产物是"瓶颈归因结论 + 可信的真值基线"，不是加速比数字。

---

## 八、本轮交付

| 文件 | 变更 |
|---|---|
| `tools/verification/stage0_lance_baseline.py` | 归一化 V + 范数统计；空集/退化 k 指标修正；三种加速比口径；`data_dir` / `data_scale_warning` / `raw_norm_stats` 入 JSON；可读的"表打不开"错误 |
| `tools/verification/verify_similarity_stage0.py` | 新增对上述修复项的契约断言与全链路自检字段校验 |
| `PolySeek_v4.1_阶段0目标机结果诊断与脚本修正.md` | 本文档 |
| 《PolySeek_v4.1_阶段0源码核对与逐文件改造清单.md》 | 增补第十二章：候选获取性能路径修订（`ScalarColumnCache`）与阶段 0 门禁 |
| 《PolySeek_检索相似度CPU-GPU混合加速方案调研.md》 | 第十一章补充目标机实测诊断结论 |

**未改动任何业务代码**；v4 既定发版边界与现有检索路径保持不变。
