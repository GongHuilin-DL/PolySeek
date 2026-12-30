# Q5：`optimize()` 节流判据分析（**待你审核与选择，本轮不实施**）

> 你已确认的另外 4 个决策点：默认 `--batch 16`；watcher 只开 `rescan()` 补扫聚合（`--batch N`）、实时事件默认逐条（默认 1）；`--verify-batch` epsilon `1e-5` 且超阈值自动降级逐样本推理；`scripts/ingest.py` 仅 S5 死代码删除 + 幂等快速路径对齐、不做批量编排。
> 本文只解决剩下的 **Q5：optimize 节流判据怎么选**，并顺带修正上一轮方案里对调用次数的一处低估。

---

## 1. 先修正一个数字：一轮 `sweep.bat` 是 6 次 optimize，不是 3~4 次

逐行核对 `scripts/sweep.bat`（默认每 10 分钟由任务计划调用）：

| 步骤 | 命令 | optimize 调用 |
|---|---|---|
| 2/8 | `resync_projection.py --apply` | `tbl.optimize()` ×1（即使 `fixed` 为空也执行，异常吞掉） |
| 3/8 | `ingest_all.py ... --faces --faces-video` | `tbl.optimize()` + `ftbl.optimize()` ×2（未传 `--no-optimize`） |
| 4/8 | `ingest_faces.py "%SAMPLES%" --video` | `face_tbl.optimize()` ×1 |
| 7/8 | `resync_projection.py --apply` | `tbl.optimize()` ×1 |
| 7/8 | `rebuild_indexes.py` | `tbl.optimize()` ×1 |
| 并行 | `run_watcher.py` 的 `maybe_optimize()`（`optimize_interval=1800`） | `tbl` + `ftbl` ×2 / 30 分钟 |

→ **每轮 sweep 6 次、每小时约 36 次，再加 watcher 每 30 分钟 2 次**。上一轮文档写「3~4 次」是漏算了 `resync_projection.py` 的两次和 `ingest_faces.py` 的一次，这里更正。结论不变，但**收益比预想更大**。

同时 `ensure_scalar_indexes` 每轮也被 `ingest_all.py`、`rebuild_indexes.py`、watcher `maybe_optimize()` 各调一次（幂等，代价小）。

---

## 2. `optimize()` 到底做什么、会影响什么

LanceDB 的 `Table.optimize()` 做的是**物理层整理**：合并小碎片（compaction）、清理旧版本数据、并在需要时刷新依附于数据的索引元数据。它：

- **不改任何一行向量数值、不改任何标量列、不改表结构、不改默认值、不改 API**；
- **不改检索结果**：`LanceVectorIndex.search/scan` 走暴力检索 + 标量 prefilter，读的是逻辑上全部行，合并碎片只改变"从哪里读"，不改变"读到什么"；`rrf_score`、召回集合、排序都不变；
- **代价是 I/O**：读 + 重写数据文件、临时磁盘空间、与并发写（`merge_insert`）的锁/版本竞争；表越大、碎片越多，单次越重；
- **正面作用**：碎片少 → 扫描更快、磁盘占用更可控；旧版本被清理 → 空间回收。

所以「节流」的本质取舍只有一句话：**少做几次物理整理，换取更少的 I/O 与写冲突；代价是碎片在两次整理之间多存在一会儿，检索会稍慢、磁盘占用稍高，但结果一字不变**。

你的硬约束（不动既有数据、不动搜索功能）在这一点上天然满足：optimize 时机变化不触碰数据行。真正需要判断的是 **"少到什么程度"** 和 **"用什么信号判断该做"**。

---

## 3. 四种判据（可组合）

### 选项 A：编排层去重（零 Python 默认值改动）

**做法**：只动 `sweep.bat` 与给 2~3 个脚本加**默认关闭**的可选参数：
- 步骤 3 的 `ingest_all.py` 追加已有的 `--no-optimize`（参数已存在、语义不变）；
- 给 `resync_projection.py`、`ingest_faces.py` 各加 `--no-optimize`（默认 `False` = 现状，只有巡检链路显式传）；
- 把"无条件 optimize 的收尾点"保留在 `rebuild_indexes.py`（media）与 `ingest_faces.py`（face，只在需要时）。

**结果**：一轮 sweep 从 6 次降到 **1~2 次**（media 由步骤 7 的 `rebuild_indexes.py` 收尾，face 由 `ingest_faces.py` 或步骤 3 之一负责），且大批量入库后**一定有一次无条件整理**兜底。

| 项 | 评价 |
|---|---|
| 改默认值 / 改 API | **否**（只加默认 False 的可选参数） |
| 新增状态文件 | 否 |
| 依赖 LanceDB 内部 API | 否 |
| 收益 | 中高（每小时省约 30 次整表整理） |
| 风险 | 极低；手工单独跑脚本时行为完全不变 |
| 对既有数据/搜索 | 零影响 |

**局限**：只治理巡检链路；手工反复跑 `ingest_all.py`、watcher 的 `maybe_optimize()` 仍各自 optimize。

### 选项 B：跨进程时间窗节流（`--optimize-min-interval`）

**做法**：在 `app/infra/lancedb_client.py` 新增 `maybe_optimize(tbl, *, min_interval)`，各调用点改为经它判断；判据是「该表距上次成功 optimize ≥ T 秒才执行，否则打印 `[SKIP] optimize` 后返回」。跨进程/跨轮次共享状态用一个轻量文件 `settings.data_dir/.optimize_state.json`（记录 `{"media_vectors": <epoch>, "face_vectors": <epoch>}`），原子写 `os.replace`；文件缺失/损坏/时钟回拨一律**回退为执行 optimize**（fail-safe，绝不会因为状态问题而漏整理）。

- 新增可选参数 `--optimize-min-interval`（默认 **0 = 现状**），只有显式传或配置才生效；
- 建议 `T = 1800`（与 watcher 现有 `optimize_interval` 一致，语义最自然）；
- **保留 `rebuild_indexes.py` 的无条件 optimize**作为"大批量入库后收尾兜底"，避免长期不整理。

| 项 | 评价 |
|---|---|
| 改默认值 / 改 API | 否（默认 0 = 现状） |
| 新增状态文件 | **是**（一个 JSON，非数据表、非向量行；不改表结构） |
| 依赖 LanceDB 内部 API | 否 |
| 收益 | 高（覆盖 sweep + watcher + 手工全链路） |
| 风险 | 状态文件并发写、时钟回拨、多节点 `MS_DATA_DIR` 隔离各自一份；均可用原子写 + fail-safe 兜住 |
| 对既有数据/搜索 | 零影响 |

### 选项 C：片段数阈值 + 时间窗（双条件，最"聪明"）

**做法**：在 B 的基础上加一个"是否真有碎片"的信号：`len(tbl.to_lance().get_fragments()) >= K` 才考虑 optimize（K 建议 32，或相对阈值 `max(16, 2*ceil(count_rows()/10000))`），且距上次 ≥ `T_min`（建议 600s）。`get_fragments()` 是 Lance 数据集的半公开接口，**必须 try/except，失败自动回退到选项 B 的时间窗判据**。

| 项 | 评价 |
|---|---|
| 改默认值 / 改 API | 否 |
| 新增状态文件 | 是（同 B） |
| 依赖 LanceDB 内部 API | **是**（半公开，跨版本可能变）；已用回退兜住 |
| 收益 | 最高（碎片少时一次都不做；碎片多时及时做） |
| 风险 | 需要实测 K；SDK 版本差异；阈值调错会"该整理时没整理" |
| 对既有数据/搜索 | 零影响（只影响物理布局时机） |

### 选项 D：完全不动 optimize 时机

只靠已规划的 **Q2（漂移检测跳过 no-op upsert）** 与 **Q4（不再删光标量索引）** 从源头减少碎片产生，`optimize()` 调用点、时机、次数全部保持现状。

| 项 | 评价 |
|---|---|
| 改默认值 / 改 API / 新增文件 | 否 / 否 / 否 |
| 收益 | 低（6 次/轮的空转仍在，但每次无碎片时很快） |
| 风险 | **最低**，最大程度贴合"不要影响之前的系统功能和数据" |
| 对既有数据/搜索 | 零影响 |

---

## 4. 组合建议与"少 optimize"的边界

**推荐组合：A + B（可选 C 作为增强）**，理由：

1. **A 打底**：把巡检链路里明显重复的 4~5 次整理收掉，零新增状态、零 SDK 依赖，收益立即可验证；
2. **B 补齐**：用一个默认关闭的 `--optimize-min-interval 1800` 把 watcher、手工运行也纳入统一判据，且"每 30 分钟至少一次"与系统既有节奏一致，不会出现长期不整理；
3. **C 作为可选增强**：先实测 `get_fragments()` 在你的 LanceDB 版本是否可用、K 取多少合理，再决定要不要上；不上也不影响 A+B 的收益；
4. **无条件收尾点必须保留**：`rebuild_indexes.py` 的 optimize 不节流 —— 它本来就是"每次大批量入库后建议运行一次"的脚本（其 docstring 就是这个定位），让它承担"强制整理"的职责，这样节流的下限可控。

**"少 optimize"的风险边界（明确写给你看）**：
- 碎片多存在一会儿 → `search`/`scan` 需扫描更多片段，**延迟可能略升，但结果完全不变**；
- 旧版本未及时清理 → 磁盘占用略升；
- 因此节流上限建议 **不超过 30 分钟**，且大批量入库后必有一次无条件整理；
- 绝不节流到"永不 optimize"或"只看时间不看是否刚入库"。

---

## 5. 验证方式（选好后按此验收）

| 编号 | 验证 | 判据 |
|---|---|---|
| Q5-V1 | 一轮 `sweep.bat` 日志统计 | optimize 实际执行次数 = 所选方案预期（A+B 预期 1~2 次），每次 `[SKIP]` 有记录 |
| Q5-V2 | 行值快照 | 节流前后 `media_vectors`/`face_vectors` 全行逐字段一致（`vector` 位级一致）、SQLite 各表行数与聚合一致 |
| Q5-V3 | 搜索快照 | 同一组查询的 `items` 顺序、`rrf_score`、`channels`、`sources` 完全一致 |
| Q5-V4 | 碎片与延迟基准 | `bench_search.py` 前后对比 P50/P95 延迟；记录 `count_rows()`、磁盘占用与 fragment 数，确认"少 optimize 不劣化到不可接受" |
| Q5-V5 | fail-safe | 删除/损坏状态文件、时钟回拨 1 小时 → 回退为执行 optimize，不漏整理 |
| Q5-V6 | 并发 | watcher 与 sweep 同时运行，状态文件原子写无异常、无 `merge_insert` 冲突升级 |

---

## 6. 请你选择的 3 个问题

**问题 1（主判据，单选，推荐 A+B）**
- ① **A+B**：编排层去重 + 跨进程时间窗（`--optimize-min-interval 1800`，默认 0=现状）（推荐）
- ② **A+B+C**：再加片段数阈值双条件（K=32 / T_min=600s，SDK 不支持时自动回退 B）
- ③ **仅 A**：只动巡检编排，不新增状态文件、不加新参数（最保守的收益）
- ④ **仅 D**：完全不动 optimize 时机，只靠 Q2/Q4 源头减碎片

**问题 2（若选 B/C，时间窗 T）**
- `1800s`（与 watcher 现有节奏一致，推荐） / `600s` / `3600s` / 其它

**问题 3（是否接受新增 `data_dir/.optimize_state.json`）**
- 接受（在 `MS_DATA_DIR` 内，每节点一份；原子写 + 损坏回退）
- 不接受 → 自动降级为选项 ③ 仅 A

> 你回复「问题 1 选 X、问题 2 选 Y、问题 3 选 Z」即可，我按选择更新方案文档后再进入正式修复阶段。
