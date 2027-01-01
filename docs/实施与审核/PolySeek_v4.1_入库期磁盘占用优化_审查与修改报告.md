# PolySeek v4.1 入库期磁盘占用优化：全项目审查与修改报告

> 本轮目标：**优化入库流程（含 watchdog），尽量减少入库过程中产生的额外磁盘空间占用**。
> 前置约束（延续前几轮已确认口径）：不改数据库结构、不改既有 API、不改 CLI 默认行为、
> 不影响已完整入库与未完整入库的数据、不影响检索与其余功能、
> 「本地原文件缺失（删除/移动/重命名/外置盘掉线）的数据默认保留」策略一字不动、
> 安全退出（Ctrl+C / 窗口 X / 关机注销）语义不变。

---

## 一、全面审查：额外磁盘空间从哪里来

### 1.1 写入点与版本产生机制

逐文件走查了 177 个 `.py`，把所有 `upsert_rows` / `.delete(` / `merge_insert` /
`optimize()` / `create_scalar_index` / `drop_index` 调用点列成表。核心结论：

LanceDB 的 **每一次数据修改操作都会提交一个新 version**；纯新增写入时每个 version
还会新增一个独立的小 data file。`tbl.optimize()`（即 `maybe_optimize()` 默认调用的
那个）虽然会做 compaction，但 **prune 默认只清理 7 天前的旧版本**——本次入库刚产生
的旧 data files 一个都删不掉。实测（lancedb 0.42.1 / pylance 15.0.0）：

```
20 次小批 upsert: versions=21  disk .lance files=20
tbl.optimize() 后: versions=23  disk .lance files=21   ← 不降反增
```

这就是 "238 GB 外置盘只剩 5%" 的直接机制。

### 1.2 定位到的 6 类空间/版本放大点

| # | 位置 | 问题 | 影响量级 |
|---|---|---|---|
| A1 | `app/core/ingest.py::_ingest_chunk_fast` | 旧人脸行按 `for aid in set(face_asset_ids): ftbl.delete(...)` **逐资产删**，视频旧帧同样逐条删 | `--faces` 时每批 16 张图 ≈ 16 个额外 version，14 万图 ≈ 14 万 version |
| A2 | `app/infra/lancedb_client.py::sync_projection` | 4 个标量列已等于目标值时仍做 `upsert_rows`（no-op 写） | 幂等重跑、watcher 补扫、批量批准都会产生无意义 version + data file |
| A3 | 所有入库/后处理脚本 | 末尾 `maybe_optimize()` / `optimize()` 只合并引用、不回收旧文件 | 空间不释放，反而新增 1~2 version |
| A4 | `app/core/watcher.py` | 长跑 watchdog 只有 `optimize_interval` 周期合并，无回收动作 | 持续运行期间磁盘单调增长 |
| A5 | `scripts/cleanup_orphan_assets.py` / `dedup_assets.py` / `probe_media.py` / `cleanup_orphan_frames.py` | 清理时按 asset_id 逐条 delete | N 个孤儿 → N 个 version |
| A6 | `scripts/sweep.bat` / `sweep.sh` | 已用 `--no-optimize` 集中到 `rebuild_indexes.py` 收尾，但入库期间无回收 | 大批量补扫时中途堆积 |

### 1.3 两个决定性的实测发现

**发现 1：只做「清理旧版本」对纯新增入库无效。**

```
10 批写入后 reclaim_old_versions(仅 cleanup_old_versions(0)):
  bytes_removed=14951  old_versions=10  data_files_removed=0   ← 关键
  disk files 仍为 10
```

原因：所有小 fragment 都还被**当前版本**引用，不属于"旧版本"，清理器不会碰它们。
必须 **先 compaction 把它们合并进新 manifest**，之后它们才变成可回收的旧文件。

**发现 2：`optimize(cleanup_older_than=timedelta(0))` 一步完成 compact + prune。**

```
20 批: versions=21  rows=20  files=20
optimize(cleanup_older_than=0): versions=1  rows=20  files=1
再 10 批 + 二次 optimize(0): versions=1  rows=30  files=1
继续写入 OK rows=31
```

且官方 `optimize()` 文档明确 "Set to 0 days to remove all versions except the latest"、
"run optimize if you have ... run more than 20 data modification operations"。
这比 `compact_files()`（0.21.0 起 deprecated）+ `cleanup_old_versions()` 两步更干净。

**发现 3（本轮自查抓到的代码 bug）**：`list_versions()[-1]["metadata"]["total_fragments"]`
是**字符串** `'3'` 而非整数。第一版 `_fragment_count` 只接受 `int/float`，恒返回 `None`，
导致分级判据失效（永远走完整 compact）。已修为兼容字符串数字，并加契约检查。

---

## 二、优化方案与设计取舍

### 2.1 总体思路：共用一套协议，只替换"版本/文件管理"环节

不新建表、不新建列、不改向量维度、不改相似度定义、不改 Top-K / RRF / 检索路径、
不引入 Faiss/cuVS/自定义 Kernel。只在**批边界**这个已有原子检查点上挂一个可选的
「在线回收」环节，与既有 `graceful_exit` 检查点、`Q5-B` 时间窗节流、
`compact_lancedb.py` 的离线四步整理共用同一套安全口径。

### 2.2 三级手段

1. **减少产生**：批量删除（A1/A5）、no-op 投影跳过（A2）。
2. **及时回收**：批边界 / 周期检查点做 `compact + prune`（A3/A4/A6）。
3. **默认关闭**：所有新能力通过显式开关启用，不开时行为逐字不变。

### 2.3 分级回收判据（避免写放大）

`reclaim_old_versions(tbl, min_fragments=32)`：

- `fragment < min_fragments` → **prune-only**：`cleanup_old_versions(older_than=0)`，
  只删旧 transaction / 版本文件，成本极低；
- `fragment >= min_fragments`（或探测失败）→ **compact+prune**：
  `optimize(cleanup_older_than=timedelta(0))`，合并小文件并回收旧 data files；
  旧 SDK 回退 `compact_files()` + `cleanup_old_versions(0)`。

阈值 32 对齐 Lance 官方"约 20 次数据修改做一次 optimize"的建议并留有余量；
推荐 `--reclaim-every 64` 时每 64 批 ≈ 1024 张图的 fragment 数远超 32，自然走完整回收。

### 2.4 安全护栏（与 `compact_lancedb.py` 同口径且更保守）

- **绝不设置 `delete_unverified=True`**：官方明确警告它会把在途 transaction 文件当作垃圾删除，
  可能损坏数据集；
- 不删除任何行、不合并业务数据、不重建索引、不触碰 SQLite、不 stat 本地原文件；
- 回收结果强制带 `rows_before/rows_after/rows_unchanged`，行数不变是硬护栏；
- **任何异常都吞掉并登记 `ok=False`**，绝不抛给调用方中断入库——回收是优化，失败必须让入库继续；
- `delete_unverified` 禁用与「不建表/不改 schema」都写成了 AST 级契约检查。

### 2.5 与已有安全退出/数据保留策略的关系

- `graceful.checkpoint("ingest_batch:batch-end")` 之后才回收：此时该批 SQLite 已 commit、
  Lance 写已完成、无在途写；中断仍走 `script_guard` 4 秒宽限 + 130/143/145 退出码；
- watcher 的回收放在 `maybe_optimize()` 周期检查点（主循环未处理事件时）；
  且当 `AnnotationWorker`（独立线程，可能持有旧版本表句柄）队列非空时**本轮跳过**，
  下个周期再试，避免 `cleanup_older_than=0` 让并发 reader 失败；
- 「本地原文件缺失默认保留」：`rescan_delete=False`、`cleanup_orphan_assets` 默认预览、
  `probe_media --purge` 排除 missing、watcher 逐条 stat 复核——全部未改，并写成契约检查。

---

## 三、具体修改文件清单（14 个文件）

### 3.1 核心能力层

**`app/infra/lancedb_client.py`**（新增 4 个函数 + 1 处增强）
- `delete_where_in(tbl, column, values, batch=500)`：N 次逐值 delete → `ceil(N/batch)` 次
  `column IN (...)` delete；列白名单 `asset_id/vector_id` 杜绝谓词注入；
  `_sql_str_list` 转义单引号；IN 不被支持时先探测再回退逐条（避免把"磁盘满"误判成语法问题
  后重试 500 次）；返回实际语句数便于诊断。
- `_fragment_count(tbl)`：读 `list_versions()[-1].metadata.total_fragments`，兼容 str/int。
- `reclaim_old_versions(tbl, key, min_fragments=32)`：分级回收，返回结构化诊断 dict。
- `maybe_reclaim(tbl, min_interval, key, print_skip, min_fragments)`：复用
  `.optimize_state.json`（key 前缀 `reclaim:` 与 optimize 时间窗隔离）、原子写、
  损坏/时钟回拨 fail-safe。
- `sync_projection()` 增加 **Q2 漂移检测**：4 个标量列（含 tags 顺序）全等于目标值时
  跳过 upsert；与 `sync_projections()` 批量版的判据完全一致。

**`app/core/ingest.py`**（3 处）
- 导入 `delete_where_in / maybe_reclaim` 与 `time`；
- `_ingest_chunk_fast` 的旧视频帧/旧人脸行删除改为 `_del_old()` 统一批量删，
  失败**回退原逐条语义**（保证功能等价）；
- `ingest_batch()` 新增 `reclaim_every / reclaim_interval / on_reclaim`（默认 0/0/None），
  在批边界按"计数或时间先到者"对 `media_vectors` 与 `face_vectors` 调用 `maybe_reclaim`。

### 3.2 入库/后处理脚本

| 文件 | 改动 |
|---|---|
| `scripts/ingest_all.py` | 新增 `--reclaim-every` / `--reclaim-interval` / `--final-reclaim`；打印回收统计；逐文件（`--batch 1`）路径也支持按时间窗回收；末尾显式回收替代"只 optimize 不释放空间" |
| `scripts/ingest_faces.py` | 同上三个开关；批边界 `do_reclaim()`；`--final-reclaim` |
| `scripts/approve_all_ai.py` | 新增 `--final-reclaim` |
| `scripts/resync_projection.py` | 新增 `--final-reclaim` |
| `scripts/cleanup_orphan_assets.py` | 两表向量删除改 `delete_where_in`，失败回退逐条 |
| `scripts/dedup_assets.py` | 同上 |
| `scripts/probe_media.py` | 同上 |
| `scripts/cleanup_orphan_frames.py` | 同上，checkpoint 落在删前/删后 |

### 3.3 watchdog

**`app/core/watcher.py`**
- `WatchService` 新增 `reclaim_min_interval: float = 0`（默认关闭）；
- `maybe_optimize()` 末尾按跨进程时间窗调用 `_reclaim_once()`；
- 与 `AnnotationWorker` 队列协调（非空时跳过本轮）；异常只告警。

**`scripts/run_watcher.py`**
- 新增 `--reclaim-min-interval`（默认 0，推荐 1800），打印并透传。

### 3.4 巡检编排

**`scripts/sweep.bat` / `scripts/sweep.sh`**
- 新增可选环境变量 `MS_RECLAIM_EVERY`（默认 `0` = 关闭，行为逐字不变）；
- 非 0 时向第 3 步 `ingest_all.py`、第 4 步 `ingest_faces.py` 透传
  `--reclaim-every <N> --final-reclaim`；
- 8 步流程、中断码 ≥130 透传、日志口径全部不变。

### 3.5 验证

**`tools/verification/verify_ingest_disk.py`**（新增，72 项）
**`tools/verification/verify_continue.py`**：把新脚本纳入第 6 节串联回归（第 11 套）。

---

## 四、验证结果

| 验证 | 结果 |
|---|---|
| `tools/verification/verify_ingest_disk.py` | **72 / 72**（静态契约 + 真库功能） |
| `tools/verification/verify_continue.py` | **47 / 47**（11 套串联回归全 OK） |
| `pytest -q` | 87 passed / 2 skipped |
| 177 个 `.py` 编译 | 0 失败 |
| `bash -n scripts/sweep.sh` | 通过 |
| `PYTHONIOENCODING=gbk` 模拟 | 47 / 47 |

### 4.1 真库功能验证要点（`lancedb 0.42.1 / pylance 15.0.0`）

- `delete_where_in`：20 个值 / batch 7 → 3 条 delete 语句；剩余行集合与逐条删除
  **精确一致**；version 增量 ≤ 5（逐条应为 20）；`sql_lit("x'y") == "'x''y'"`；
  非法列名抛 `ValueError`。
- `sync_projection`：no-op 不产生新 version；真实漂移仍正确写回 `["t1","t2"]`。
- `reclaim_old_versions`：低碎片 → `prune-only` 且行数不变；高碎片 →
  `compact+prune`，`data files 43 → 1`、`version ≤ 3`、`rows_unchanged=True`，
  **回收后继续写入成功且行数正确**。
- `maybe_reclaim`：时间窗内返回 `None`；状态文件 key 带 `reclaim:` 前缀。
- **端到端峰值模拟**（40 批小写入，每 20 批回收、阈值 16）：
  不回收 `files 40 / versions 41`；周期回收 `峰值 21（降 47.5%）`、
  `最终 files 1`、`versions 1`，**两种模式最终行数都是 40**（零数据差异）。

### 4.2 沙盒限制

沙盒为 Linux，缺 torch / transformers / insightface，无法跑真实 SigLIP2 与
InsightFace 推理；真库验证使用随机 FP32 向量构造，覆盖的是 **Lance 写入/删除/回收
语义与版本收敛**，不是模型推理结果。请在目标 Windows + Conda + 外置盘环境按
手册第七节补跑一次真实入库对照。

---

## 五、行为变化与兼容性

| 项 | 变化 |
|---|---|
| 所有新 CLI 参数 | **默认关闭**，不带参数时行为逐字不变 |
| `sync_projection` no-op 跳过 | 唯一默认生效的变化：不再产生"行值完全相同"的 upsert；结果语义不变 |
| 批量删除 | 目标行集合与逐条 delete 一致；失败回退逐条；version 数下降 |
| schema / 向量表 / 触发器 / API / 检索路径 / RRF | **一字未改** |
| 「原文件缺失默认保留」 | **一字未改**，另有 4 项契约检查 |
| 安全退出（4 秒宽限、检查点、退出码 130/143/145） | 未改，回收挂在既有批边界检查点之后 |
| `compact_lancedb.py` 路线 B 四步 | 未改，仍是入库结束后的最终收尾手段 |
| `.optimize_state.json` | 新增 `reclaim:<table>` 键，与既有 `<table>` 键互不干扰；损坏回退不变 |

---

## 六、风险与限制（务必阅读）

1. **`cleanup_older_than=0` 要求期间无其它 reader/writer 持有旧版本句柄。**
   官方明确警告：设 0 会删除除最新版本外所有版本的 data files，其它仍用旧版本的
   reader/writer 会失败（不是数据集损坏）。因此启用在线回收的**前提是停服、单一写入进程**；
   watcher 内部已与标注线程做队列协调，但跨进程无法协调，请勿同时开 uvicorn/watchdog/
   多个 ingest 脚本再启用回收。回收失败只会让本轮不生效，不中断入库。
2. **回收有写放大**：每次 `compact+prune` 会重写当前所有 fragment。阈值 32 与
   `--reclaim-every 64` 是为"大批量入库"设计的；小批量增量场景不必启用，
   或只用 `--final-reclaim`。
3. **外置盘/剩余 5% 空间**：compact 需要临时空间（路线 B 要求 ≥2 GB）。
   启用在线回收反而能持续腾出空间，但首次回收前请确认有少量余量。
4. **在线回收不替代路线 B**：它压的是**过程中**的峰值与 version 数；
   全流程结束后的 `cleanup → compact → reclaim → verify` 四步仍建议做一次，
   尤其是 `rebuild_indexes.py` 之后的最终一致性收尾。
5. **GPU/混合相似度后端不受影响**：本轮只动 Lance 版本/文件管理，阶段 1/2/3 的
   SimilarityEngine 设计、阶段 0 基准口径、`stage0_lance_baseline.py` 均未改。

---

## 七、总结

本轮把"入库期间额外磁盘空间"从**线性累积且无法自动释放**，改成了
**可配置的、按批边界收敛的**：减少产生（批量删除 + no-op 跳过）、
及时回收（分级 compact+prune）、默认关闭（零兼容风险）。
所有改动共用同一份数据/过滤/投影/检查点协议，未碰检索链路与数据安全策略。

> 推荐落地配置：一次性大批量入库用 `--batch 16 --reclaim-every 64 --final-reclaim`
> （或巡检 `set MS_RECLAIM_EVERY=64`）；长跑 watchdog 用
> `--reclaim-min-interval 1800`；全流程结束后仍走路线 B 四步 + `verify`。

---

## 九、真机反馈补记：22 万版本下 `inspect` 数小时的归因与修复

用户在 `data-a` 上跑 `--step inspect` 耗时数小时，输出：

```
lancedb 目录 占用 254.67 GB | 磁盘 空闲 64.5 GB (6.45%)
media : rows=149176 version=223726 versions=223726
        fragments=64637 data_files=64637 deletion_files=2
face  : rows=83221 version=35499 versions=35499
        fragments=1 data_files=1 deletion_files=0
```

### 9.1 数值层面的重大修正：254.67 GB 主要是历史版本文件

有效向量数据只有 media `149176×768×4 ≈ 458 MB` + face `83221×512×4 ≈ 170 MB`
≈ **0.63 GB**，磁盘却占了 **254.67 GB**，约 **400 倍冗余**。

这修正了此前"每个小 data file 约 7 KB"的估算：那只是把 458 MB 有效数据均摊到
64637 个当前 fragment 的结果。254.67 GB 的大头**不是当前版本的 64637 个小文件，
而是 223726 个历史版本遗留下、已不被当前 manifest 引用的 data files 与版本文件**
——正是 `cleanup_old_versions(older_than=0)`（路线 B 首次 cleanup）能直接删掉的。

按 `64.5 / 0.0645 ≈ 1000 GB` 磁盘容量推算，整理释放约 250 GB 后空闲将回到
~314 GB（31%），5% 剩余空间的困境一次性解决。**首次 cleanup 是整个流程中
收益最大的一步**，不需要先 compact 就能腾出空间。

另一处：`face` 表 `fragments=1` 已经很干净，但 `version=35499` 说明仍有大量
历史 manifest / transaction 文件，cleanup 同样会清掉。

### 9.2 耗时归因：不是数据库损坏、不是死循环，是整理脚本自身的元数据风暴

| 位置 | 问题 |
|---|---|
| `step_inspect` | `_dir_bytes(ldir)` 被调 **两遍**（`lancedb_bytes` 与 `lancedb_gb`），每遍 `rglob` + `is_file()` + `stat()` 遍历几十万文件（64637 当前 data files + 223726 manifest + 历史 data files + face 35499），USB–SATA 易驱线上是几十万次随机小 IO |
| `_frag()` | 用 `tbl.list_versions()` 枚举 **223726 个版本**并构造 223726 个 dict（每个含 datetime + metadata），而实际只需要最后一个 manifest 的 metadata |
| `_one_table()` | 每个写步骤调 `_frag()` 2~3 次（before / after / fallback），两张表 × 四步 → **同样的风暴会在 cleanup / compact / reclaim / verify 里反复出现** |

也就是说，若不修，慢的不会只有 `inspect` 一次，整套四步会是**十几小时级别**。

### 9.3 三处等价修复（输出字段逐字不变）

1. `_frag()` 改用 `LanceDataset.get_version()`（无参，只读当前 manifest）+
   `count_versions()`（O(1)）；实测
   `tbl.version == ds.count_versions() == len(tbl.list_versions())`、
   `ds.get_version()["metadata"] == tbl.list_versions()[-1]["metadata"]`。
   旧 SDK 无这两个方法时自动回退原 `list_versions()` 路径，兼容性不变。
2. `step_inspect` 的 `_dir_bytes()` 只调用一次，结果复用。
3. `_dir_bytes()` 改成 `os.scandir` 单次遍历：Windows 上目录枚举已返回文件大小，
   `DirEntry.stat()` 几乎零成本，比 `rglob + is_file() + stat()` 少一半系统调用；
   显式栈避免递归深度问题。

真库对照：新旧 `_frag` 输出字典逐字相同、新旧目录字节数相同；
`step_inspect` 端到端跑通，输出格式与 `inspect.json` 字段集合完全一致。

### 9.4 安全护栏复查

`delete_unverified` 禁用、必须 `--i-have-stopped-all-writers`、`rows_unchanged`、
「绝不建表 / 不改 schema」、「原文件缺失默认保留」一字未动，并新增 7 项契约检查。

### 9.5 后续操作与预期耗时

- **不要重跑 `inspect`**：`data-a\compact_reports\inspect.json` 已落盘，
  后续步骤不依赖重跑。换上新版 `scripts/compact_lancedb.py` 即可。
- **`--step fingerprint` 仍会慢，且这是唯一必须忍的一次**：它会
  `tbl.to_arrow()` 全表读（要在 64637 个小文件上打开并读 458 MB），并做 8 次
  真实 top-100 检索（阶段 0 实测 Lance 原路径约 22 秒/查询）。预计几十分钟到
  1~2 小时。这一步的开销来自 64637 个 fragment，**不是 bug，不应跳过**——
  它是整理后 `verify` 的校验基准。
- **整理后的 `--step verify` 会很快**：fragment 从 64637 降到个位数后，
  `to_arrow()` 变成顺序读 458 MB（几秒），8 次检索变成 8 × 几十毫秒，
  且 `_frag` / `_dir_bytes` 已修为 O(1)。
- 停服后按 `cleanup → compact → reclaim → verify` 四步执行；
  现有 64.5 GB 空闲远超 compact 的 ≥2 GB 临时空间要求。

验证：`verify_ingest_disk.py` **79/79**、`verify_compact_plan.py` **42/42**、
`verify_continue.py` **47/47**、`pytest` 87 passed / 2 skipped、177 个 `.py` 编译 0 失败。
