# PolySeek LanceDB 原地整理（路线 B）：操作流程、脚本、命令与性能评估

> 适用环境：`MS_DATA_DIR = H:\project\media-search\data-a`，`data-a\lancedb` 约 **238 GB**，
> 外置 SATA SSD 经易驱线连接、剩余空间约 5%，`lancedb 0.41.0 + pylance 15.0.0`。
> 现状：`N=149176 / D=768`（有效向量约 458.27 MB），`version_count=223726`，
> `fragments=64637 / data_files=64637 / deletion_files=2`。
> 用户已明确：**不拷贝、不备份，接受原地整理**；库中大量数据只执行到
> `python scripts/ingest_all.py "%MS_DATA_DIR%\samples" --tags NodeB --faces --faces-video`，
> 后续流程待补，另有约 14 万张图片未入库。

---

## 一、结论与硬约束

**可以做，而且必须按 `cleanup → compact → reclaim → verify` 四步做。** 本轮新增的
`scripts/compact_lancedb.py` 把这条顺序固化成可中断、可恢复、可验证的脚本。

对你 4 条要求的逐条对应：

| 要求 | 保障机制 |
|---|---|
| ① 不影响已走完入库流程的数据 | 全程**不写任何行**：不改 vector、不改 5 个标量投影列、不改 SQLite 表、不改索引集合；只删"不被最新 manifest 引用"的文件并合并 fragment |
| ② 不影响未走完入库流程的数据 | 同上；`annotation_suggestions` / `asset_tags` / `tags` / `asset_relations` / `assets` 计数纳入前后指纹比对，标注审核流程完全不触碰 |
| ③ 不影响入库/检索/其它功能 | 表结构、schema、`vector_id` 稳定键、`merge_insert` 语义、触发器、API 一律不变；整理后继续用原脚本入库即可 |
| ④ Ctrl+C / 点 X / 关机注销异常中断不影响库 | 写操作全部是 Lance **原子 manifest 提交**；当前版本文件全程不动；`script_guard` 4 秒宽限 + 回调只 set 标志；`checkpoint` 在每步边界；每步幂等可重跑 |

**最重要的一个认知修正**（沙盒真实链路实测确认）：

```
cleanup 阶段  : data_files_removed = 0   （只删了 transaction files）
compact 阶段  : fragments 40 → 1，但旧 40 个 data files 仍在磁盘
reclaim 阶段  : data_files_removed = 40, bytes_removed = 485998  ← 大头在这里释放
```

也就是说 **238 GB 的大头是 64637 个当前版本仍在引用的小 data files，`cleanup` 删不掉，
必须等 `compact` 把它们合并到新 manifest 后，再跑一次 `cleanup` 才能删**。
只做「cleanup + optimize 一次」会以为整理完了，实际空间没释放、fragment 合并了但旧文件还在。
脚本的 `--step all` 已按四步硬顺序执行。

---

## 二、安全原理：为什么异常中断不会坏库

### 2.1 LanceDB 的原子版本模型

- 每次写操作生成**新 manifest（新 version）**，原子发布；任何时刻读者看到的是一个完整一致的 version。
- `cleanup_old_versions(older_than=0)`：只删除**不被最新 version 引用**的文件；**最新 version 永不删除**（`lancedb` 官方文档明确）。中断时已删的是旧版本文件，未删的下次继续。
- `compact_files()`：先写新的大文件，再原子提交引用它的新 manifest；中断时新文件成为孤儿，**当前 version 仍指向原来的 64637 个小文件**，可读可写。
- 脚本**绝不设置 `delete_unverified=True`**：Lance 默认跳过"未验证"的文件（可能是进行中的事务），这正是崩溃安全的护栏。
- 脚本**绝不** `checkout` 旧版本、绝不 `drop_table`、绝不 `delete` 行、绝不改 schema。

### 2.2 进程级安全退出

`app/core/graceful_exit.py`（上一轮统一模块，与 watcher/ingest 共用）提供：
- `SIGINT` / `SIGTERM` / `SIGHUP` 与 Windows `CTRL_CLOSE` / `CTRL_LOGOFF` / `CTRL_SHUTDOWN` 捕获；
- 控制台回调**只 set 标志并等待完成**，4 秒宽限，重活由主线程 `script_guard` / `checkpoint` 做；
- `checkpoint` 落在 `compact_lancedb:<step>:pre`、每张表之后、`post` 三处；
- 中断退出码 130 / 143 / 145，控制台编码已由 `configure_console()` 兜底（GBK 下 `✓/⚠` 不会崩）。

### 2.3 不备份情况下的风险边界（诚实说明）

不备份 = **删除旧版本文件不可逆**。但由于删的是"最新 manifest 不引用"的文件，对当前数据无影响。
真实残余风险只有两类，操作顺序已针对性规避：

| 风险 | 规避 |
|---|---|
| 其它 reader/writer 仍持有旧版本句柄 → `cleanup_old_versions(0)` 会让它们失败 | **停服是硬前提**；脚本要求 `--i-have-stopped-all-writers`，并用 psutil 扫描命令行疑似进程，报疑似即拒跑（误报用 `--force`） |
| USB–SATA 易驱线掉线 / 断电 / 满盘写入失败 | 原子 manifest；每步前后 `count_rows` + 行数不变才继续；`compact` 前检查空闲 ≥2 GB；保留全部只读报告便于事后核对 |

**仍建议**（不违背"不备份"）：先把 `fingerprint_before.json`、三份 step report 复制一份到内置盘——
它们总共几十 KB，不是数据备份，只是校验清单。

---

## 三、硬前置：彻底停写入

> `cleanup_old_versions(0)` 的唯一真实杀伤面是"还在用旧版本的进程"。这一节必须做完。

### 3.1 停掉的服务/脚本清单

- `uvicorn app.main:app ...`（含桌面壳 `desktop_shell.py` 启动的子进程）
- `scripts/ingest_all.py`、`scripts/ingest.py`、`scripts/ingest_faces.py`
- `scripts/run_watcher.py`（看门狗会持续入库 + 周期 optimize）
- `sweep.bat` / `sweep.sh`、任何计划任务里的巡检
- `scripts/annotate_vlm*.py`、`resync_projection.py`、`rebuild_indexes.py`、`approve_all_ai.py`
- 正在跑的 `stage0_lance_baseline.py` / `verify_continue.py` 等基准脚本

### 3.2 核验命令

**CMD：**

```bat
:: 列出所有 python 进程命令行，确认无上述脚本
wmic process where "name='python.exe'" get processid,commandline
:: 或
tasklist /fi "imagename eq python.exe" /v

:: 确认 8000 端口已无人监听
netstat -ano | findstr :8000

:: 查磁盘剩余（把 5% 换算成绝对值！这一步必做）
fsutil volume diskfree <盘符>:
```

**PowerShell：**

```powershell
Get-CimInstance Win32_Process -Filter "name='python.exe'" |
    Select-Object ProcessId, CommandLine | Format-List
Get-NetTCPConnection -LocalPort 8000 -ErrorAction SilentlyContinue
Get-PSDrive <盘符> | Select-Object Name, Used, Free
```

**规划任务也别漏**：`schtasks /query /fo LIST | findstr /i "polyseek\|sweep\|media-search"`，
或任务计划程序 GUI 里确认巡检任务已禁用。

> ⚠️ 整理期间**不要启动任何入库或检索**。后续补流程、14 万张图片入库，全部在 `verify` 通过之后。

---

## 四、完整操作流程（命令逐条可复制）

以下全部在 `H:\project\media-search`、Conda 环境 `animatediff` 下执行。
`<...>` 处按实际替换；`<盘符>` 是外置盘盘符。

### 步骤 0 · 只读体检（不写数据库）

**CMD：**

```bat
set MS_DATA_DIR=H:\project\media-search\data-a
python scripts\compact_lancedb.py --step inspect
```

**PowerShell：**

```powershell
$env:MS_DATA_DIR = "H:\project\media-search\data-a"
python scripts/compact_lancedb.py --step inspect
```

预期输出：`data_dir`、`lancedb 目录 ... 占用 ≈238 GB`、`磁盘 空闲 ... GB (≈5%)`、
`media: rows=149176 version=223726 versions=223726 fragments=64637 ...`、
`API: cleanup_old_versions=True compact_files=True optimize=True`。

报告位置：`%MS_DATA_DIR%\compact_reports\inspect.json`。
**若 `cleanup_old_versions` 或 `compact_files` 为 False，停手并反馈**，脚本会用
`optimize(cleanup_older_than=...)` 回退，但需要确认能力。

### 步骤 1 · 生成只读校验指纹（不是备份，几十 KB）

```bat
python scripts\compact_lancedb.py --step fingerprint
```

指纹覆盖：
- `media_vectors` / `face_vectors` 的**全量 `vector_id` 排序哈希**（任何一行丢失/新增都能发现）；
- 抽样 128 行的**向量字节哈希** + 6 个标量列（`asset_id / media_type / has_mosaic / is_searchable / duration / tags`）哈希；
- 8 个真实查询向量的 `LanceVectorIndex.search(..., limit=100)` **top-100 ID 序列哈希**；
- SQLite `assets / asset_tags / tags / annotation_suggestions / asset_relations` 计数（覆盖"未走完入库流程"的数据）。

报告：`compact_reports\fingerprint_before.json`。**建议把它复制到内置盘**（几 KB，非数据备份）。

### 步骤 2 · 首次 cleanup（删旧版本 transaction / 已不被引用文件，腾空间）

```bat
python scripts\compact_lancedb.py --step cleanup --i-have-stopped-all-writers
```

- 若 psutil 报"疑似仍占用"且你确认是误报，加 `--force`；
- 缺 `--i-have-stopped-all-writers` 会**直接拒绝**（脚本实测验证）；
- 报告含 `CleanupStats`：`bytes_removed / old_versions / data_files_removed / transaction_files_removed`；
- 每张表前后 `count_rows()`，行数变化立刻 `return 5` 中止。

**预期耗时**：223726 个 version 的元数据/文件删除，在 USB 外置盘上可能**几十分钟到数小时**。
这期间可以 Ctrl+C / 点 X / 关机——已删的是旧版本文件，当前版本不动；下次重跑同命令继续（状态文件会登记完成，重跑跳过；强制重跑加 `--resume-force`）。

记录 `cleanup_report.json` 里的 `after.disk.free_gb`，确认 **空闲 ≥2 GB** 再进下一步。

### 步骤 3 · compact（合并 64637 个小 fragment）

```bat
python scripts\compact_lancedb.py --step compact --i-have-stopped-all-writers
```

- 脚本内置护栏：空闲 <2 GB 直接拒跑（`return 4`），提示先完成 cleanup；
- 预期 `fragments 64637 → 个位数/数十`、`CompactionMetrics(fragments_removed=..., fragments_added=...)`；
- **此时磁盘占用不会下降**（旧 64637 个文件还在），这是正常的，不要以为失败。

### 步骤 4 · reclaim（回收 compact 后的旧 data files，238GB 大头在这里释放）

```bat
python scripts\compact_lancedb.py --step reclaim --i-have-stopped-all-writers
```

预期 `CleanupStats` 出现 **`data_files_removed` 接近 64637**、`bytes_removed` 达百 GB 量级；
`after.disk.free_pct` 从 5% 大幅回升。

> 沙盒 40-fragment 实测对照：cleanup `data_files_removed=0`；reclaim `data_files_removed=40`、
> `bytes_removed=485998`。顺序不能省。

### 步骤 5 · 等价性验证（只读）

```bat
python scripts\compact_lancedb.py --step verify
```

逐项比对指纹并打印 `OK/FAIL`，至少 17 项（两张表时更多），只有 **0 失败**才继续。
报告：`compact_reports\verify_report.json`。

### 一键等价命令（仍需显式确认，按四步硬顺序）

```bat
python scripts\compact_lancedb.py --step all --i-have-stopped-all-writers
```

`all` = `cleanup → compact → reclaim → verify`，任一步非零即停。
但**238GB 场景建议逐步手动执行**，每步看一眼报告更稳妥。

---

## 五、异常中断处理与恢复

| 中断发生在 | 状态 | 恢复动作 |
|---|---|---|
| `inspect` / `fingerprint` | 纯只读，数据库零改动 | 直接重跑 |
| `cleanup` 中途 | 已删旧版本文件；当前版本不变 | 重跑 `--step cleanup --i-have-stopped-all-writers`（状态未完成会重做；已完成会跳过，强制用 `--resume-force`） |
| `compact` 中途 | 可能留下孤儿新文件；当前 manifest 仍指旧 fragment | 重跑 `--step compact ...`；`delete_unverified` 默认 False 会跳过未验证文件 |
| `reclaim` 中途 | 已删部分旧 data files | 重跑 `--step reclaim ...` |
| `verify` 中途 | 纯只读 | 重跑 |
| 关机/注销/易驱线掉线 | 同上；先重新确认外置盘正常挂载、盘符不变 | 先 `--step inspect` 看 `rows / fragments / 空闲`，再从未完成的步骤续做 |

**状态文件**：`%MS_DATA_DIR%\compact_state.json`（原子写、损坏回退到"未做"），
与上一轮 Q5 的 `.optimize_state.json` 同类，是个几 KB 的运维状态，不是数据库文件、不新增表/列。
查看：`type "%MS_DATA_DIR%\compact_state.json"`。

**中断退出码**：130（SIGINT/Ctrl+C）、143（SIGTERM）、145（Windows CTRL_CLOSE/LOGOFF/SHUTDOWN）。
`sweep.bat` 的 `≥130 即终止后续步骤并原样透传退出码` 规则不受影响——本次是独立脚本，不走 sweep。

---

## 六、整理后性能评估

### 6.1 基准重跑（同一套指标，加 `--repeat 2` 降噪）

```bat
set MS_DATA_DIR=H:\project\media-search\data-a
python tools\verification\stage0_lance_baseline.py --out stage0_after.json --full --repeat 2
```

用**整理前的 `stage0_full.json`**（你上一轮新版脚本跑出的那份，含 `fragment_diagnostics`）作对照：

```bat
python tools\verification\compare_compact.py ^
    --before stage0_full.json --after stage0_after.json ^
    --compact-report "%MS_DATA_DIR%\compact_reports\verify_report.json" ^
    --out compact_perf_report.md
```

`compare_compact.py` 输出六节报告：碎片与规模、全配置均值对比、`k=100/B=8` 代表性配置、
正确性护栏、磁盘与空间、判读要点。

### 6.2 判读门槛（决定是否进入阶段 1）

| 指标 | 期望 |
|---|---|
| `total_fragments` | 从 64637 骤降到数十/数百 |
| `lance_ms.p50` | 从 22~26 秒降到**数百毫秒量级**（需实测，不外推） |
| `candidate_ms(scalar)` / `ids_only_ms` | 同数量级下降；与 `lance_ms` 的比值不再接近 1 |
| `score_max_abs_diff` | < 1e-5（整理不应改变任何行值） |
| `recall@k` / `rrf_set_agreement` | 1.0（非退化配置） |
| `speedup_end_to_end_shared_candidates` / `conservative` | 相对整理前明显改善，且端到端 P95 稳定优于 Lance 原路径 |
| `lancedb` 占用 | 从 238 GB 降到 GB 量级，空闲率从 5% 回升 |

**只有以上全部成立，才启动阶段 1（CPU GEMM 后端 + ScalarColumnCache + 选择率分流 + 延迟物化）编码**；
否则继续按《外置盘碎片环境归因与最优决策》的 P0 排查。

### 6.3 全系统功能回归（确认第 3 条约束）

```bat
python -m pytest -q
python scripts\doctor.py
python tools\verification\verify_continue.py
python tools\verification\verify_similarity_stage0.py
```

页面侧重点：检索结果与整理前一致（可用 `verify` 里的 `search_top100` 指纹佐证）、
标注审核页的 proposed 建议条数不变、资产列表/人脸页翻页正常、快捷键正常。

### 6.4 继续入库 14 万张前，先做一次小批试跑

```bat
:: 先小批确认写入链路与整理后表完全兼容
python scripts\ingest_all.py "%MS_DATA_DIR%\samples" --tags NodeB --faces --faces-video --batch 16

python scripts\compact_lancedb.py --step verify
```

`verify` 会重新计算指纹——此时因为新入库了数据，`rows` 与 `ids_sha` 会变化，属**预期**，
所以这一步只看脚本能否正常跑完、检索是否可用；等价性比对请以整理完成当次的结果为准。

---

## 七、后续入库的防再碎片化建议（**仅建议，待你审核，本轮不改任何默认值**）

现状根因：每次 `upsert_rows` → 一次 `merge_insert` 提交 → 新 version + 新 fragment；
`--batch 16` 时 14 万张还会产生约 8750 次提交，若不干预，碎片会重新累积。

| 建议 | 影响面 | 审核点 |
|---|---|---|
| **A. 分批入库 + 每批后整理**：把 14 万张拆成若干批，每批跑完执行 `python scripts\rebuild_indexes.py`（末尾已有无条件 `maybe_optimize(min_interval=0)`） | 零代码改动，纯运维策略 | 是否接受增加整理步骤 |
| **B. 新增 `--write-batch`**：把 Lance 写入批次与推理批次解耦，累积 256/512 行再 `merge_insert`，提交数从 ~8750 降到 ~300 | 改 `app/core/ingest.py`（你要求别重复改核心文件，建议与阶段 1 一起做） | 是否批准改核心文件、目标值 |
| **C. 长跑入库期间周期 `compact_files()`**：每 N 批一次，避免只在脚本末尾整理一次 | 改 `ingest_all.py` 编排 | 周期 N、是否影响安全退出检查点 |
| **D. 在建库期显式周期 `cleanup_old_versions(0)`**：因为 `tbl.optimize()` 默认只 prune 7 天前版本，近期写入的版本不会被释放 | 需在**停写入窗口**执行，与本次路线 B 同款护栏 | 是否接受定期停写入 |

**在 A 未落实前**，至少保持 `--batch 16`（默认已是 16），不要用 `--batch 1` 跑 14 万张。

---

## 八、本轮交付物与验证记录

| 文件 | 说明 |
|---|---|
| `scripts/compact_lancedb.py` | 原地整理脚本：`inspect / fingerprint / cleanup / compact / reclaim / verify / all`；显式停写入确认、psutil 进程扫描、原子状态文件、三处 checkpoint、能力探测与回退 |
| `tools/verification/compare_compact.py` | 整理前后 stage0 基准对比报告生成器 |
| 本文档 | 操作流程、命令、异常恢复、性能评估、防再碎片化建议 |

**沙盒真实链路验证**（`lancedb 0.42.1 + pylance 15.0.0`，与你的 0.41.0+pylance 15.0.0 同系列）：
- 构造 40 次小批提交 → 120 行 / 40 fragments；`--step all` 后 `fragments 40 → 1`；
- **reclaim 阶段实测 `data_files_removed=40, bytes_removed=485998`**，首次 cleanup 为 `data_files_removed=0`，证实四步顺序必要；
- `verify` **17 通过 / 0 失败**：行数、全量 `vector_id` 哈希、抽样向量字节、6 个标量列、真实检索 top-100 序列逐字一致；
- 幂等重跑：`all` 第二次全部跳过已完成步骤，`verify` 仍 17/0；
- 中断模拟：SIGTERM 后 `count_rows=120`、`fragments=1`、检索接口可用；
- 未确认 `--i-have-stopped-all-writers` 时写操作被拒绝；
- `compare_compact.py` 用整理前后两份真实 `--full --repeat 2` JSON 跑通，含正确性护栏与代表性配置表。

**业务代码零改动**：`pytest` 87 passed / 2 skipped、`verify_continue.py` 47/47、
`verify_similarity_stage0.py` 84/84、`verify_compact_plan.py` 42/42、GBK 模拟两脚本退出码 0。
新增的 `compact_state.json` / `compact_reports/` 位于 `MS_DATA_DIR` 下、不进入 `lancedb/`，
不新增数据库表/列，不影响入库、检索与标注审核流程。

---

## 九、全项目数据操作审查后的加固（补记）

详见《PolySeek_v4.1_全项目数据操作审查与修复报告.md》。与本文档直接相关的变化：

- **本地原文件缺失（删除/移动/重命名/掉线）的数据一律默认保留**：看门狗补扫默认
  `rescan_delete=False`，需显式 `--rescan-delete` 且逐条 stat 复核才允许删除；
  `cleanup_orphan_assets.py` 默认预览需 `--apply`；`probe_media.py --purge` 默认排除
  "文件不存在"原因，需 `--purge-missing`；`reingest_videos.py` 缺失文件直接跳过且保留已有向量。
- **原地整理脚本只读打开表**：`compact_lancedb.py` 改为 `_open_table()`（`list_table_names` +
  `open_table`），**绝不建表/改 schema**；AST 校验无任何 `.delete()` 行删除调用；
  `inspect.json` 新增 `local_file_policy` 声明与可选 `missing_file_stats` 只读统计
  （`--check-files` 开启，仅报告不删除）。
- **双表投影同步**：`media_vectors` / `face_vectors` 共用同一份 SQLite 权威投影，
  `resync_projection.py` 对两表都做全量对账；`approve_all_ai.py` 的触发器读回缓存 bug 已修复。
- 四步顺序、停服确认、原子 manifest、script_guard、checkpoint、幂等状态、性能评估命令**均不变**。
- 端到端复测：`fragments 30 → 1`、`verify` 29/29（含 face_vectors 指纹）、幂等重跑全跳过、
  SIGTERM 后 `rows=120 / versions=1 / fragments=1` 且检索可用；
  `verify_data_safety.py` 97/97、`verify_continue.py` 47/47、`pytest` 87 passed / 2 skipped。
