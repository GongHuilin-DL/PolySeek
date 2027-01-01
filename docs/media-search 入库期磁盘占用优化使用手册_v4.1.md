# media-search 入库期磁盘占用优化使用手册 v4.1

> 适用版本：v4.1（含「在线回收」能力）
> 配套文档：`PolySeek_v4.1_入库期磁盘占用优化_审查与修改报告.md`
> 三平台命令并列给出：**CMD** / **PowerShell** / **Linux·WSL bash**，按你所用终端取对应段。

---

## 0. 文档说明

### 0.1 这份手册解决什么

LanceDB 每次数据修改都会提交一个新 version，纯新增写入还会生成一个小 data file；
`tbl.optimize()` 默认只清理 **7 天前**的旧版本，因此**本次入库刚产生的旧文件一个都删不掉**。
在你「外置 SATA 易驱线 + 剩余 5% + 14 万张待入库图片」的环境下，这会让磁盘在入库途中被
冗余文件吃满。

v4.1 增加**可选在线回收**：在批边界把小文件合并并回收旧版本，把磁盘占用从「线性累积」
变成「按批收敛」。同时把逐条删除改成批量删除、no-op 投影同步跳过，从源头少产生 version。

### 0.2 最重要的一句话

> **所有新开关默认关闭。** 不带任何新参数运行，行为与 v4 逐字一致。
> 想让入库少占空间，必须显式加开关。

### 0.3 前置条件（启用在线回收前必须满足）

1. **停服、单一写入进程**：关掉 uvicorn、`run_watcher.py`、其它 `ingest_*.py`、
   `sweep.bat/sh`、`pytest` 等可能持有旧版本表句柄的进程。
   官方明确：`cleanup_older_than=0` 会让仍使用旧版本的 reader/writer 失败。
2. 磁盘至少有 **2 GB** 可用余量供 compaction 临时使用（路线 B 同口径）。
3. 不备份也可以：回收只删「当前版本不引用」的文件，不删任何行；全程 `rows_unchanged`
   护栏 + 原子 manifest。Ctrl+C / 点 X / 关机注销仍走 4 秒宽限与检查点。

### 0.4 参数总表

| 参数 | 默认值 | 含义 |
|---|---|---|
| `--reclaim-every N` | `0`（关闭） | 每 N 批在**批边界**做一次回收。**推荐 64** |
| `--reclaim-interval T` | `0`（关闭） | 每 T 秒做一次回收，与 `--reclaim-every` 取先到者 |
| `--final-reclaim` | 关 | 脚本末尾额外回收一次（替代「只 optimize 不释放空间」的现状） |
| `--reclaim-min-interval T` | `0`（关闭） | watchdog 周期回收的时间窗秒数，**推荐 1800** |
| `MS_RECLAIM_EVERY` | `0`（关闭） | `sweep.bat` / `sweep.sh` 的环境变量开关，**推荐 64** |

内部判据（无需设置）：`fragment < 32` 只删旧 transaction/版本文件（prune-only）；
`fragment >= 32` 做 `optimize(cleanup_older_than=0)` 完整 compact + prune。
阈值对齐 Lance 官方「约 20 次数据修改做一次 optimize」的建议。

### 0.5 新增/修改文件速览

| 文件 | 作用 |
|---|---|
| `app/infra/lancedb_client.py` | 新增 `delete_where_in` / `_fragment_count` / `reclaim_old_versions` / `maybe_reclaim`；`sync_projection` 加漂移检测 |
| `app/core/ingest.py` | 旧帧/旧人脸行批量删；`ingest_batch` 批边界在线回收 |
| `scripts/ingest_all.py` | 三个回收开关 + 回收统计 + 逐文件路径时间窗回收 |
| `scripts/ingest_faces.py` | 三个回收开关 + 批边界回收 |
| `scripts/approve_all_ai.py` / `resync_projection.py` | `--final-reclaim` |
| `scripts/cleanup_orphan_assets.py` / `dedup_assets.py` / `probe_media.py` / `cleanup_orphan_frames.py` | 清理时批量删 |
| `app/core/watcher.py` / `scripts/run_watcher.py` | watchdog 周期回收 + 与标注线程队列协调 |
| `scripts/sweep.bat` / `sweep.sh` | `MS_RECLAIM_EVERY` 环境变量透传 |
| `tools/verification/verify_ingest_disk.py` | 新增 72 项契约 + 真库验证 |

---

## 1. 场景 A：一次性大批量入库（你的主要场景）

> 14 万张图片 + 800 视频，整理完路线 B 之后、后续流程补齐之前。

### 1.1 停服核验

**CMD**
```bat
wmic process where "name='python.exe'" get processid,commandline
netstat -ano | findstr :8000
fsutil volume diskfree H:
```

**PowerShell**
```powershell
Get-CimInstance Win32_Process -Filter "name='python.exe'" | Select ProcessId, CommandLine
Get-NetTCPConnection -LocalPort 8000 -ErrorAction SilentlyContinue
Get-PSDrive H
```

**Linux / WSL bash**
```bash
ps -ef | grep -E "python|uvicorn" | grep -v grep
ss -ltnp 2>/dev/null | grep :8000
df -h "$MS_DATA_DIR"
```

### 1.2 图片 + 视频主入库（启用在线回收）

先设环境：

**CMD**
```bat
set MS_NODE_ID=node-A
set MS_DATA_DIR=H:\project\media-search\data-a
```

**PowerShell**
```powershell
$env:MS_NODE_ID = "node-A"
$env:MS_DATA_DIR = "H:\project\media-search\data-a"
```

**Linux / WSL bash**
```bash
export MS_NODE_ID=node-A
export MS_DATA_DIR=/mnt/h/project/media-search/data-a
```

再执行（三平台仅路径分隔符不同）：

**CMD**
```bat
python scripts\ingest_all.py "%MS_DATA_DIR%\samples" --tags NodeA ^
  --faces --faces-video --batch 16 ^
  --no-optimize --optimize-min-interval 1800 ^
  --reclaim-every 64 --final-reclaim
```

**PowerShell**
```powershell
python scripts/ingest_all.py "$env:MS_DATA_DIR\samples" --tags NodeA `
  --faces --faces-video --batch 16 `
  --no-optimize --optimize-min-interval 1800 `
  --reclaim-every 64 --final-reclaim
```

**Linux / WSL bash**
```bash
python scripts/ingest_all.py "$MS_DATA_DIR/samples" --tags NodeA \
  --faces --faces-video --batch 16 \
  --no-optimize --optimize-min-interval 1800 \
  --reclaim-every 64 --final-reclaim
```

**参数解释**
- `--batch 16`：图片凑批（不要改成 1，会退回逐文件提交）；视频固定批 1、不与图片混批。
- `--no-optimize`：跳过末尾 `tbl.optimize()`（它不释放空间、只加 version），
  由 `--final-reclaim` 与后续 `rebuild_indexes.py` 收尾。
  **注意**：`--no-optimize` 会跳过 `ensure_scalar_indexes`，索引由第 4 节补。
- `--reclaim-every 64`：每 64 批 ≈ 1024 张图回收一次，fragment 远超 32，走完整 compact+prune。
- `--final-reclaim`：末尾再收一次，避免最后不足 64 批的尾巴留下小文件。
- **不要加 `--force`**：会对已存在行重算并重删，制造大量 version。幂等快速路径会自动跳过已入库。

预期输出末尾：
```
[FINAL-RECLAIM] 回收当前版本之外的旧 data files ...
  media_vectors: OK optimize(cleanup_older_than=0)
  face_vectors:  OK optimize(cleanup_older_than=0)
在线回收: 调用 N 次，成功 N，跳过/失败 0（失败不影响入库结果）
完成: 新增 ..., 修复 ..., 跳过 ..., 缺失 ..., 失败 ...
```

### 1.3 视频单独跑（可选，便于观察）

视频固定批 1、`--faces-video` 较慢，建议独立执行：

**CMD**
```bat
python scripts\ingest_all.py "%MS_DATA_DIR%\samples\videos" --tags NodeA ^
  --skip-image --faces --faces-video --batch 16 ^
  --no-optimize --reclaim-every 32 --final-reclaim
```

**PowerShell**
```powershell
python scripts/ingest_all.py "$env:MS_DATA_DIR\samples\videos" --tags NodeA `
  --skip-image --faces --faces-video --batch 16 `
  --no-optimize --reclaim-every 32 --final-reclaim
```

**Linux / WSL bash**
```bash
python scripts/ingest_all.py "$MS_DATA_DIR/samples/videos" --tags NodeA \
  --skip-image --faces --faces-video --batch 16 \
  --no-optimize --reclaim-every 32 --final-reclaim
```

### 1.4 人脸增量（同样支持回收）

**CMD**
```bat
python scripts\ingest_faces.py "%MS_DATA_DIR%\samples" --video --batch 16 ^
  --no-optimize --reclaim-every 64 --final-reclaim
```

**PowerShell**
```powershell
python scripts/ingest_faces.py "$env:MS_DATA_DIR\samples" --video --batch 16 `
  --no-optimize --reclaim-every 64 --final-reclaim
```

**Linux / WSL bash**
```bash
python scripts/ingest_faces.py "$MS_DATA_DIR/samples" --video --batch 16 \
  --no-optimize --reclaim-every 64 --final-reclaim
```

---

## 2. 场景 B：长跑 watchdog

watcher 默认是实时事件逐条入库（`--batch 1`），增量碎片不多；但长期运行仍会累积。
启用周期回收：

**CMD**
```bat
python scripts\run_watcher.py "%MS_DATA_DIR%\samples" --tags NodeA ^
  --batch 16 --optimize-interval 1800 ^
  --reclaim-min-interval 1800
```

**PowerShell**
```powershell
python scripts/run_watcher.py "$env:MS_DATA_DIR\samples" --tags NodeA `
  --batch 16 --optimize-interval 1800 `
  --reclaim-min-interval 1800
```

**Linux / WSL bash**
```bash
python scripts/run_watcher.py "$MS_DATA_DIR/samples" --tags NodeA \
  --batch 16 --optimize-interval 1800 \
  --reclaim-min-interval 1800
```

> 说明：`--batch` 在 watcher 里是 **rescan 补扫聚合上限**，实时事件仍逐条。
> 回收挂在 `maybe_optimize()` 周期检查点内，因此**实际回收周期 =
> max(`--optimize-interval`, `--reclaim-min-interval`)**，两者都设 1800 即可；
> 若开启了 `--annotate`，标注队列非空时
> 本轮会跳过回收（日志 `在线回收本轮跳过（标注队列非空...）`），下个周期再试。
> **启用 watcher 回收时不要再另开 `ingest_all.py`，两进程无法互相协调。**

---

## 3. 场景 C：闭环巡检 sweep

`sweep.bat` / `sweep.sh` 通过环境变量透传，8 步流程、中断码 ≥130 透传、日志口径不变。

**CMD**
```bat
set MS_RECLAIM_EVERY=64
scripts\sweep.bat
```

**PowerShell**
```powershell
$env:MS_RECLAIM_EVERY = "64"
.\scripts\sweep.bat
```

**Linux / WSL bash**
```bash
MS_RECLAIM_EVERY=64 bash scripts/sweep.sh
```

不设或设 `0` 即回到 v4 原行为。开启后第 3 步 `ingest_all.py`、第 4 步
`ingest_faces.py` 都会带上 `--reclaim-every 64 --final-reclaim`。

---

## 4. 后续流程与最终收尾

在线回收压的是**过程中**的峰值，不能替代最终整理。按原有顺序跑完后续流程：

**CMD**
```bat
python scripts\cluster_faces.py --eps 0.6 --min-samples 2 --metric cosine --batch 500
python scripts\annotate_vlm.py --providers ollama --only-missing --concurrency 4 --model ollama=qwen2.5vl:7b --batch-size 1
python scripts\annotate_vlm.py --apply
python scripts\approve_all_ai.py --no-optimize --final-reclaim
python scripts\resync_projection.py --apply --no-optimize --final-reclaim
python scripts\rebuild_indexes.py
```

**PowerShell**
```powershell
python scripts/cluster_faces.py --eps 0.6 --min-samples 2 --metric cosine --batch 500
python scripts/annotate_vlm.py --providers ollama --only-missing --concurrency 4 --model ollama=qwen2.5vl:7b --batch-size 1
python scripts/annotate_vlm.py --apply
python scripts/approve_all_ai.py --no-optimize --final-reclaim
python scripts/resync_projection.py --apply --no-optimize --final-reclaim
python scripts/rebuild_indexes.py
```

**Linux / WSL bash**
```bash
python scripts/cluster_faces.py --eps 0.6 --min-samples 2 --metric cosine --batch 500
python scripts/annotate_vlm.py --providers ollama --only-missing --concurrency 4 --model ollama=qwen2.5vl:7b --batch-size 1
python scripts/annotate_vlm.py --apply
python scripts/approve_all_ai.py --no-optimize --final-reclaim
python scripts/resync_projection.py --apply --no-optimize --final-reclaim
python scripts/rebuild_indexes.py
```

> `rebuild_indexes.py` 是 Q5 的**无条件收尾点**，会补回 `--no-optimize` 跳过的标量索引，
> 并做一次 `maybe_optimize(min_interval=0)`。它保持原样，本轮未改。

### 4.1 最终路线 B 四步（推荐）

停掉所有写入进程后：

**CMD**
```bat
python scripts\compact_lancedb.py --step inspect --check-files
python scripts\compact_lancedb.py --step fingerprint
python scripts\compact_lancedb.py --step all --i-have-stopped-all-writers
python scripts\compact_lancedb.py --step verify
```

**PowerShell**
```powershell
python scripts/compact_lancedb.py --step inspect --check-files
python scripts/compact_lancedb.py --step fingerprint
python scripts/compact_lancedb.py --step all --i-have-stopped-all-writers
python scripts/compact_lancedb.py --step verify
```

**Linux / WSL bash**
```bash
python scripts/compact_lancedb.py --step inspect --check-files
python scripts/compact_lancedb.py --step fingerprint
python scripts/compact_lancedb.py --step all --i-have-stopped-all-writers
python scripts/compact_lancedb.py --step verify
```

`inspect --check-files` 的 `missing_file_stats` 只读统计本地原文件缺失的资产——
**一律保留**，不会被回收或整理删除。

---

## 5. 效果评估

### 5.1 碎片与空间体检

**CMD**
```bat
python scripts\compact_lancedb.py --step inspect --check-files
python scripts\doctor.py
```

**PowerShell**
```powershell
python scripts/compact_lancedb.py --step inspect --check-files
python scripts/doctor.py
```

**Linux / WSL bash**
```bash
python scripts/compact_lancedb.py --step inspect --check-files
python scripts/doctor.py
```

关注 `fragments` / `data_files` / `version_count` / `total_files_size`。
启用在线回收后，入库结束时的 `data_files` 应是**个位数到几十**，而不是成千上万。

### 5.2 阶段 0 基准对照（可选）

```bash
python tools/verification/stage0_lance_baseline.py --out stage0_after.json --full --repeat 2
python tools/verification/compare_compact.py --before stage0_full.json --after stage0_after.json --out compact_perf_report.md
```

### 5.3 全量验证

**CMD**
```bat
python tools\verification\verify_ingest_disk.py
python tools\verification\verify_ingest_review.py
python tools\verification\verify_ingest_bugs.py
python tools\verification\verify_compact_report.py
python tools\verification\verify_embed_diag.py
python tools\verification\verify_tag_features.py
python tools\verification\verify_shift_vocab_review.py
python tools\verification\verify_tab_auto.py
python tools\verification\verify_node_tag_rules.py
python tools\verification\verify_continue.py
pytest -q
```

**PowerShell / Linux**
```bash
python tools/verification/verify_ingest_disk.py
python tools/verification/verify_ingest_review.py
python tools/verification/verify_ingest_bugs.py
python tools/verification/verify_compact_report.py
python tools/verification/verify_embed_diag.py
python tools/verification/verify_tag_features.py
python tools/verification/verify_shift_vocab_review.py
python tools/verification/verify_tab_auto.py
python tools/verification/verify_node_tag_rules.py
python tools/verification/verify_continue.py
pytest -q
```

预期：`verify_ingest_disk.py` **81/81**、`verify_ingest_review.py` **53/53**、
`verify_ingest_bugs.py` **33/33**、`verify_compact_report.py` **38/38**、`verify_embed_diag.py` **44/44**、
`verify_tag_features.py` **60/60**、`verify_shift_vocab_review.py` **68/68**、
`verify_continue.py` **58/58**（19 套串联）、`pytest` **87 passed / 2 skipped**。

---

## 6. 异常处理

| 现象 | 原因 | 处理 |
|---|---|---|
| 日志 `在线回收未生效 ... 回收跳过: xxx` | 有其它 reader 持有旧版本 / IO 错误 / 表被占用 | 不影响入库，回收本轮跳过；下个批边界或周期会重试。检查是否还有 python 进程 |
| `在线回收: ... 跳过/失败 N` | 同上，或 fragment < 32 走了 prune-only（仍算 ok） | 看 `verify_ingest_disk.py` / `inspect` 的 fragments；持续失败再停服排查 |
| watcher 日志 `在线回收本轮跳过（标注队列非空）` | 与 `AnnotationWorker` 协调，避免旧版本句柄冲突 | 正常行为，下个周期再试 |
| 回收后检索报 "version not found" | 有并发 reader 用旧版本 | 停掉该 reader 重启；数据集本身未损坏（`count_rows` 与 `verify` 可证） |
| 磁盘满导致 compact 失败 | 临时空间不足 2 GB | 回收已吞异常，入库继续；先腾出 ≥2 GB 再手动跑路线 B |
| 想完全回到旧行为 | — | 去掉所有新开关 / `MS_RECLAIM_EVERY=0` |

---

## 7. 命令一致性检查表

- [ ] 启用回收前已停服、单一写入进程、磁盘余量 ≥2 GB
- [ ] `MS_NODE_ID` / `MS_DATA_DIR` 已设且与 `doctor.py` 显示一致
- [ ] 大批量入库用 `--batch 16`，**不是** `--batch 1`
- [ ] **没有** `--force`（已入库数据走幂等快速路径）
- [ ] 主入库带 `--reclaim-every 64 --final-reclaim`
- [ ] `--no-optimize` 时后续有 `rebuild_indexes.py` 补标量索引
- [ ] watcher 与手动入库不同时启用回收
- [ ] 后续流程跑完后再做路线 B 四步 + `verify`
- [ ] `inspect --check-files` 的 `missing_file_stats` 只作统计，未做删除
- [ ] `verify_ingest_disk.py` / `verify_ingest_review.py` / `verify_ingest_bugs.py` /
  `verify_compact_report.py` / `verify_embed_diag.py` / `verify_tag_features.py` /
  `verify_shift_vocab_review.py` / `verify_continue.py` / `pytest` 全绿

---

## 修订说明（v4.1 相对 v4）

1. 新增 `--reclaim-every` / `--reclaim-interval` / `--final-reclaim` 三个入库开关（默认关闭）。
2. 新增 watchdog `--reclaim-min-interval`（默认 0），带标注线程队列协调。
3. 新增 sweep 环境变量 `MS_RECLAIM_EVERY`（默认 0），8 步与中断码语义不变。
4. 逐资产 delete 改批量 IN 删；`sync_projection` 增加 no-op 漂移跳过（唯一默认生效的变化）。
5. 新增 `verify_ingest_disk.py`（81 项），纳入 `verify_continue.py` 串联回归。
6. 深度审查修复（见《PolySeek_v4.1_入库看门狗整理模块深度审查与修复报告.md》）：
   在线回收 fragment 判据改 O(1)、watchdog 审计来源归一化、清理脚本统一
   「备份→删向量→commit→失败补偿」协议、去重保留标注成果、删旧行失败即中断、
   人脸聚类子集不再清空历史身份。新增 `verify_ingest_review.py`（53 项）。
7. 目标机真实入库日志诊断（第十一节）：同批同内容文件 UNIQUE 冲突、1x1 极小图 processor 通道维歧义、`--tags` 全量续跑 skip 分支批量化、Ctrl+C 进度展示；新增 `verify_ingest_bugs.py`（33 项）。
8. 整理后性能评估报告护栏分级（第十二节）：`recall@k=1.0` 边界同分换位
   误报修复、旧 JSON 字段兜底、报告口径；新增 `verify_compact_report.py`（33 项）。
9. 真机 `[embedder] 批量差异 0.000748` 与 GPU 传感器图判读（第十三节）：
   分级诊断 + 可选等价性复检（默认关闭）、明确禁止放宽阈值；新增
   `verify_embed_diag.py`（现 44 项）与 `--embed-batch-recheck`。
10. 十问分析与标签检索体验改进（第十四节）：抽样校验、`--no-optimize` 解耦、
    标注独立链路说明、节点显示开关、标签统计、标签布尔表达式引擎；新增
    `verify_tag_features.py`（现 60 项）与《入库疑惑与标签检索体验改进_问题分析与实现报告》。
11. 媒体移出/复原操作评估、新子数据集标注词表、全项目代码复核（第十五节）：
    新增 `scripts/check_paths.py` 只读路径体检、`--path-prefix` / `--skip-tagged` /
    `--tag-vocab*`、修出 12 处问题；新增 `verify_shift_vocab_review.py`（现 68 项）与
    《媒体移出复原操作与全项目代码复核报告》。
12. 验证脚本 GBK 崩溃修复与《常用命令.md》审查（第十六节）：node 子进程
    显式 UTF-8 + 文件兜底；`--path-prefix` 相对路径支持；`compare_compact.py`
    快照可比性校验；4 个脚本冲突参数告警；交付修订版《常用命令.md》与
    《验证脚本GBK崩溃修复与常用命令文档审查报告》。
13. schema 实质内容 / 向量表 / 触发器 / API / 检索路径 / RRF / 安全退出 /
   「原文件缺失默认保留」/ `compact_lancedb.py` 路线 B 四步 / 阶段 0 基准口径 **均未改动**。

---

## 附：22 万版本真机体检的诊断结论（重要）

`--step inspect` 在 `data-a`（`254.67 GB` / `223726` versions / `64637` fragments）
上跑了数小时，原因是**整理脚本自身的元数据风暴**，不是数据库损坏或死循环：
`_dir_bytes()` 被调两遍、`_frag()` 用 `list_versions()` 枚举全部 223726 个版本，
且 `_one_table()` 每个写步骤都会重复这套动作——不修的话四步整理会慢十几小时。

已修（新版 `scripts/compact_lancedb.py`，输出字段逐字不变）：
`_frag()` 改走 `LanceDataset.get_version()` + `count_versions()`（O(1)）、
`_dir_bytes()` 只调一次并改用 `os.scandir` 单次遍历；旧 SDK 自动回退。
安全护栏一字未动。

**接下来这样操作：**

```bat
:: 1. 不要重跑 inspect，inspect.json 已经落盘
:: 2. 换上新版 scripts\compact_lancedb.py（或直接解压最新完整项目包）
:: 3. 停掉所有写入进程，确认空闲 ≥2 GB（当前 64.5 GB 完全够）
:: 4. 生成校验指纹 —— 这一步仍会慢，预计几十分钟到 1~2 小时，
::    因为要在 64637 个小文件上读全表并做 8 次真实检索。必须做，不能跳。
python scripts\compact_lancedb.py --step fingerprint

:: 5. 四步整理（首次 cleanup 是释放 ~250 GB 的关键一步）
python scripts\compact_lancedb.py --step all --i-have-stopped-all-writers

:: 6. 整理后 fragment 降到个位数，verify 只需几分钟
python scripts\compact_lancedb.py --step verify
```

> 有效向量数据只有约 0.63 GB，磁盘却占 254.67 GB —— 大头是**历史版本遗留、
> 当前 manifest 不再引用的 data files**，首次 cleanup 就能直接删掉。
> 按 1 TB 盘推算，整理后空闲可从 64.5 GB 回到约 314 GB（31%）。
> **只有 `fingerprint` 需要慢一次**，之后的 `verify` 会很快。

---

## 附 B：整理后首次真实大批量入库的实操与日志判读

### B.1 推荐命令

```bat
:: CMD
python scripts\ingest_all.py "%MS_DATA_DIR%\samples" --tags NodeA ^
  --faces --faces-video --batch 16 ^
  --no-optimize --reclaim-every 64 --final-reclaim
```

`--no-optimize` 已让末尾 `maybe_optimize` 整段跳过，`--optimize-min-interval`
可省略（同时给是冗余）。**别加 `--force`**：已入库资产靠
`embedding_model_version` 幂等跳过，强制重算会重写全部向量。

### B.2 哪些日志要看，哪些可以忽略

| 日志 | 处理 |
|---|---|
| `目录链接 N 个` / `检测到 N 处环路，已跳过` | 正常，`fs_walk` 跟随 junction 并去重 |
| `IntegrityError: UNIQUE constraint failed: assets.file_hash` | **旧版 bug**，新版已修（同批同内容文件去重） |
| `The channel dimension is ambiguous` / `mean must have 1 elements` | **旧版 bug**，新版已修（1x1 极小图安全放大） |
| `[embedder] 批量推理失败，降级逐样本` | 旧版连锁后果，新版不会再因极小图触发 |
| `torch_dtype is deprecated` / `slow image processor` / `flash attention` / `albumentations ... urlopen` | 无害版本/联网警告，忽略 |
| `[face] ORT ... CUDA session 冒烟通过` / `Applied providers: [...]` | 正常，InsightFace 走 GPU |
| `UserWarning: optimize(cleanup_older_than=0) removes every version ...` | 在线回收的官方提示；单进程已停服时安全（已实测旧句柄可继续写） |
| `[SHUTDOWN] 收到 console:0 ... (exit=130)` | Ctrl+C 的 L1 优雅退出，正确；进度数字现在是真实值 |

### B.3 中断后续跑

直接重跑同一命令即可。检查点落在批边界（SQLite commit 之后），
已处理文件走幂等快速路径 skip，不需要任何清理动作。
新版 `on_progress` 会在每批边界上报真实进度，Ctrl+C 提示不再停在 `0/N`。

### B.4 更快的可选做法

全量 `--src` 会对已入库资产做逐资产 `refresh`/`asset_tags` 对账。若想省掉
这部分，把新增图片物理隔离到独立目录/junction，`--src` 指向它并保留
`--tags NodeA`；skip 分支的标签写入本轮已批量化，正常全量续跑也不会再产生
约 46 万次 SQL 往返。

### B.5 全流程收尾不变

cluster → annotate → approve → resync → `rebuild_indexes.py` 全部跑完后，
停服，再走路线 B 四步 `cleanup → compact → reclaim → verify`，
最后 `stage0 --full --repeat 2` 做性能评估。

---

## 附 C：整理结果复核、性能判读与阶段 1 立项

### C.1 整理已验证成功

路线 B 四步真机结果：`254.67 GB → 0.66 GB`、空闲 `63.99 → 319.22 GB (31.91%)`、
`fragments 64637 → 2`、`verify 29/29`、单独重跑 `verify` 同样 29/29。

| 步骤 | 作用 | 实测 |
|---|---|---|
| `cleanup` | 释放 223725 个旧版本遗留文件 | `254.67 → 1.01 GB`（250.73 GB） |
| `compact` | 合并当前版本的小 fragment | `64637 → 2`，临时 `1.01 → 1.50 GB` |
| `reclaim` | 回收 compact 产生的旧 data files | `1.50 → 0.66 GB` |
| `verify` | 全量等价性 | 29 / 29 |

`DeprecatedWarning`（0.21.0 起建议用 `Table.optimize`）是官方弃用提示，
四步刻意使用原子分步操作，功能正常，**不需要改脚本**。
`cleanup` 耗时 3.7 小时是外置盘真实删除 25 万+ 文件的 IO 成本，不是脚本缺陷。

### C.2 性能数字怎么读

| 指标 | 前 → 后 | 判读 |
|---|---|---|
| `lance_ms.p50` | 23131.7 → 406.4 ms | **约 56.9× 提升**，整理有效 |
| `candidate_ms` | 20391 → 75.84 ms | 约 269× |
| `speedup_end_to_end_conservative` | 1.138 → **2.612** | **立项看的口径**，2.3× |
| `speedup_total` / `shared_candidates` | 561→9.24 / 8.85→6.16 | **下降正常**：Lance 恢复后相对优势收窄 |
| `speedup_resident_cache_hot` | 旧版 JSON 无此字段 → 9.238 | 整理前 JSON 由旧版脚本生成，非异常 |

`k=100, B=8` 端到端保守加速比：`none 5.39`、`mosaic_false 6.14`、
`duration_gte 2.10`、`media_image 1.49`，全部 >1。

### C.3 正确性护栏的边界同分（重要）

旧版 `compare_compact.py` 第 4 节报 `非退化配置 recall@k = 1.0: ✗ 15 组`，
会误触发"三条护栏全部通过"的立项门禁。新版已改为分级判定：

```
- `score_max_abs_diff < 1e-5`: ✓
- `rrf_set_agreement = 1.0`: ✓
- 非退化配置召回：✓ 无真失败；15 组为边界同分换位（可接受，需 global_id tie-break 复核）
```

判据证据：15 组 = 5 个 `(过滤组,k)` × 3 个 B，且 `B=1/4/8` 的 Recall 完全相同
（排除批量计算差异）；每组恰好换 1 个 ID；`Δscore ~3.5e-07`（两边对同一
vector_id 的 cosine 一致）；RRF 全 1.0（换位向量同属一个 asset，折叠后集合不变）。
这是方案 7.4/10.2 的已知 tie-break 问题，**不是数据损坏**。

### C.4 阶段 1 可以立项

端到端 P95 有稳定收益、三条护栏无真失败。实现时仍须落实
「先定 top-k 边界 → fp32 统一精度复核 → `global_id` 稳定次级键」，
并保留 top-1 / RRF 护栏。

`tags_all` / `tags_any` 空候选组 `×端到端 0.35~0.9` 属阶段 1 的
选择率分流（`s=0` 短路 / 低 s gather / 高 s bitmap），不是整理的问题，
且已带 `[k≥候选数,退化]` 标记不参与护栏。

### C.5 无需重新整理，只重跑报告

```bat
python tools\verification\compare_compact.py --before stage0_full.json ^
  --after stage0_after.json ^
  --compact-report data-a\compact_reports\verify_report.json ^
  --out compact_perf_report.md
```

已有的 `stage0_after.json` 无需重跑 `--full --repeat 2`；新版对旧 JSON
缺的边界字段用 `1-recall` 反推兜底，可直接得到完整明细。

---

## 附 D：批量嵌入降级（`批量差异 0.000748`）怎么读、怎么处理

### D.1 一句话结论

**数据正确、整理成果不受影响、无需重新整理、无需重跑 `verify`。**
这是嵌入器等价性护栏按设计生效，不是 GPU 故障，也不是磁盘/碎片问题。

### D.2 为什么不能"放宽阈值提速"

首块校验比的是「批量 `get_image_features`」与「逐样本
`get_image_features`」。`_processor(images=imgs)`（图列表）与
`_processor(images=img)`（单图）在 SigLIP2 NaFlex 下的 patch padding / attention
mask 口径不同，加上 fp16 批量 kernel 累加顺序差异，真机得到 `max|Δ|=7.48e-4`。

两边都是 L2 归一化 fp32，按 `768 × (delta/√3)² / 2` 估算，
**cosine 偏差约 7e-5（1e-4 量级）**，比 `score_max_abs_diff < 1e-5` 护栏
大一个数量级。检索 query 走 `embed_image_bytes`（单样本），所以放宽
`--verify-epsilon` 或用 `--no-verify-batch` 会让**入库向量与检索 query 系统性
不同口径**，在 24 万库上造成边界换位与召回漂移。

**禁止**：`--no-verify-batch`、`--verify-epsilon 1e-3`、改 `dtype=torch.float32`
（会改变既有 16 万行向量口径，需全量重算）。

### D.3 GPU 传感器图怎么读

| 读数 | 判读 |
|---|---|
| `PerfCap Reason: Idle`、`GPU Voltage 0.6200 V`、`Board Power 10.0 W`、`46.8 °C` | 没有功耗/温度/电压限频 |
| `GPU Clock` 细密红竖条、`Board Power`/`16-Pin Power` 周期尖峰 | 短 kernel 脉冲 + 长空闲，逐样本推理典型形态 |
| `Memory Used 2401 MB` | 模型常驻显存，正常 |
| `Video Engine 0%`、`Bus Interface 1%` | 不是硬解 / PCIe 瓶颈 |
| `CPU 72 °C`、`System Memory 26390 MB` | CPU 解码、processor、SQLite、外置盘 IO 是长尾 |

**升级 GPU、调功耗墙、开 flash attention 都无用**；
`Torch was not compiled with flash attention` 只是警告。
逐样本降级**不改变写库路径**（仍 batch=16 一次 upsert、`--reclaim-every 64`
仍在批边界回收），因此不产生额外 version / data file / 磁盘占用。

### D.4 新版会打印什么

```
[embedder] 批量等价性校验未通过: max|Δ|=0.000748 > 1e-05,
           batch-vs-single cosine=..., N=16, dtype=torch.float16, device=cuda
[embedder] 判定: 批量 processor 口径与逐样本不一致（或 fp16 批量 kernel 数值噪声）；
           已按设计回退逐样本，即与 embed_image_bytes / 检索 query 完全同口径，
           入库向量数值正确，但本次进程吞吐下降。
[embedder] 注意: 不要用 --no-verify-batch 或放大 --verify-epsilon 来提速……
```

### D.5 可选开关

```bat
python scripts\ingest_all.py "%MS_DATA_DIR%\samples" --tags NodeA ^
  --faces --faces-video --batch 16 ^
  --no-optimize --reclaim-every 64 --final-reclaim ^
  --embed-batch-recheck 64
```

`--embed-batch-recheck N`（默认 0=关闭）：降级后每 N 次调用做一次**实测
等价性复检**，通过才恢复批量；复检是完整比较而非放宽阈值，异常只告警。
若差异是首块特殊内容导致，可自动拿回批量吞吐；若是系统性口径差异，
复检持续失败、保持逐样本，每 64 次调用仅多一次探测开销。

**当前进程可继续跑完或中断后重跑**（幂等，不加 `--force`）。
真正要拿回批量吞吐需单独立项：让批量 processor 按单图口径组装，
并用首块校验与 stage0 护栏实测通过后才启用——本轮不改核心模型口径。

---

## 附 E：标签表达式、标签参考与常见疑惑速查

### E.1 标签表达式怎么用

搜索页「标签表达式」框支持 `AND` `OR` `NOT`、符号 `&` `|` `!` `~`、括号、
引号包裹含空格标签；**逗号等价于 OR**（旧输入「卧室, 吊带」无需改写）。

```
cat AND (dog OR 室内) AND !mosaic
"white cat" | (NodeA & !NodeB)
!NodeA & 卧室
```

「标签作用方式」三档：

| 值 | 服务端谓词 | 结果层复核 |
|---|---|---|
| both（默认，推荐） | ✓ | ✓ |
| retrieval | ✓ | — |
| post | — | ✓ |

非法表达式会在提交前提示，并可点「🏷️ 标签参考」查看全库标签与频数。
表达式是**精确标签匹配**，不支持同义词/模糊扩展；`NOT` 建议与正向条件一起用
（`cat AND !mosaic`），不要单独写 `!mosaic`（大库可能扫很多行）。

### E.2 标签统计 / 节点信息

```bat
python scripts\tag_stats.py                    :: 离线扫描 + 落盘 + Top20
python scripts\tag_stats.py --top 50 --include-lance
```

结果写在 `MS_DATA_DIR/tag_stats.json`，页面「🏷️ 标签参考」读取、
「🔄 扫描标签」触发重扫（`POST /api/admin/tag-stats/refresh`）。
`--include-lance` 会额外核对两张 Lance 表 tags 投影列，大库较慢，默认关闭。

`ingest_all.py --tags NodeA` 会自动把 `NodeA` 登记到 `node_tags.json`。
关闭「显示节点信息」后，结果卡片与大图查看器不再展示它，
**但标签表达式的判定始终使用完整标签集合**，结果集不会因此变化。

### E.3 常见疑惑速答

| 疑惑 | 答案 |
|---|---|
| `--no-optimize` 同时给 `--optimize-min-interval 1800` | 后者无效，新版会打印告警；二选一即可（新版 `--no-optimize` 仍会执行幂等标量索引） |
| 联网前 `hf-mirror.com` 解析失败 | 断网/DNS 未就绪；联网后重跑即可，模型缓存可复用，库无半成品 |
| 日志说"回退到cpu" | 实际是回退到**逐样本**推理，仍 cuda/fp16，无 CPU 回退路径 |
| `cosine=1.000013` | fp16→fp32 归一化点积浮点越界，新版裁剪到 1.0 |
| 后期单独打标签 | 可以。见下方 E.4 完整链路 |
| `--apply` 要指定 `vlm_cache.jsonl` 路径吗 | 不用，默认 `MS_DATA_DIR/annot/vlm_cache.jsonl`，与推理同路径；只有推理时自定义过 `--cache` 才需要传相同的 |
| 要改 META_TAGS / VISUAL 吗 | 不用。它们只服务 `--fill-queries`（P1 评测查询文本），推理与 `--apply` 都不引用 |
| 想放宽每条建议的标签数 | `--apply --max-tags 10`（默认 6） |

### E.4 后置打标签完整链路

```bat
python scripts\annotate_vlm.py --providers ollama --only-missing --concurrency 4 --model ollama=qwen2.5vl:7b --batch-size 1
python scripts\annotate_vlm.py --apply
python scripts\approve_all_ai.py
python scripts\resync_projection.py --apply
python scripts\tag_stats.py
```

`--apply` 只把缓存里 `status=ok` 的记录写成 `proposed` 建议（按
`(asset_id,kind,value)` 去重、分块查询）；**必须批准**才会写 `asset_tags`，
由 SQLite 触发器把 `is_searchable` 置 1，再同步投影到两张 Lance 表。

### E.5 人脸身份页与相关开关

人脸身份页现在**首次进入自动加载一次**，之后只有点「🔄 刷新（重新扫描）」
才重新请求 `GET /api/admin/persons`；加载失败不置标志、下次切换自动重试；
合并/拆分后会强制刷新。

### E.6 仍需注意

- 抽样校验只砍掉「校验开销」，降级后仍整批逐样本推理；要拿回批量吞吐需
  单独立项改 `_image_inputs_batch` 的 processor 口径，本轮未动核心模型口径。
- `tag_stats.json` / `node_tags.json` 只是 `data_dir` 下辅助 JSON，删除只影响
  UI 参考与节点显示开关，不影响检索正确性。

---

## 附 F：媒体移出/复原与新子数据集标注

### F.1 大批量移出已入库文件、只入库新文件、再复原

**可行且能省扫描量，但必须先停 watcher 与定时巡检。**

```bat
REM 0) 停掉 watcher 与任务计划里的 sweep；确认无 python 进程占用
python scripts\check_paths.py --show 0
REM 1) 把已入库文件移到 samples 之外、任何监听根之外的暂存目录，保留目录结构
REM    目录链接(junction)/文件符号链接：要么不动，要么连链接一起原样迁出与复原
REM 2) 只入库新文件
python scripts\ingest_all.py data-a\samples --tags node-A --faces --faces-video --batch 16
REM 3) 原样复原（必须回到原逻辑路径 / 原链接指向）
python scripts\check_paths.py                 :: 必须输出「路径缺失 0 | ✓ 全部回位」
python scripts\reconcile.py
python scripts\tag_stats.py
REM 4) 全部确认后再恢复 watcher / 定时巡检
```

**为什么必须停服**：watcher 实时 `delete` 事件会真删库，且 `delete_policy` 默认
`index_file`（连原文件一起删）；`move`/`dirmove` 事件还会改写 DB `file_path`。
周期补扫默认 `rescan_delete=False`，有「差集 + 逐条 stat 确认 + 上限 200」护栏，
但**实时事件不受这些护栏约束**。

**为什么必须原样复原**：DB 存 `p.resolve()` 的真实路径，且 `file_path` / `file_hash`
UNIQUE；普通 `ingest_all` 的 skip 快速路径**不会纠正路径漂移**，
`resync_projection.py` 也不改路径。复原错位会长期表现为预览 404 与
`db_missing_file` 不归零。内容重复（相同 SHA-256）的新文件会命中旧资产的哈希并把
路径改到新位置，复原后需再补扫一次；建议按内容去重。

`scripts/check_paths.py` 是只读体检：流式核对全部 `file_path`、统计缺失与链接缺失、
原子写 `data_dir/path_check.json`，不修行/不删文件/不重算向量。
`--show N` 控制样例条数，`--no-save` 只打印不落盘。

### F.2 新子数据集打标签（复用库内已有标签）

`annotate_vlm.py` 本来就是断点续跑：`vlm_cache.jsonl` 追加写，只跳过 `status=ok`
的资产，`--only-missing` 再按 AI 建议二次过滤 —— **新数据集天然只推理新增资产**，
不会重推旧数据。缺的是「新标签向库内词表收敛」，用下面的参数补齐：

```bat
python scripts\annotate_vlm.py --providers ollama --only-missing ^
    --path-prefix data-a\samples\newset --tag-vocab sqlite --tag-vocab-save ^
    --concurrency 4 --model ollama=qwen2.5vl:7b --batch-size 1
python scripts\annotate_vlm.py --apply
python scripts\approve_all_ai.py
python scripts\resync_projection.py --apply
python scripts\tag_stats.py
```

| 参数 | 作用 |
|---|---|
| `--path-prefix` | 只标注该目录前缀下的资产，可重复/逗号分隔，精确到目录边界 |
| `--skip-tagged` | 跳过已有 `asset_tags` 的资产（与 `--only-missing` 口径互补） |
| `--tag-vocab sqlite` | 取库内已批准标签的**高频词表**注入 prompt（推荐） |
| `--tag-vocab stats/cache/file` | 分别读 `tag_stats.json` / 缓存 / 自定义 JSON |
| `--tag-vocab-limit` | 词表最多取多少个（默认 120，总字符上限 1200） |
| `--tag-vocab-file` | `file` 源的词表路径，或 `stats` 源的统计文件路径 |
| `--tag-vocab-save` | 另存 `annot/tag_vocab.json` 供审查复用 |

默认 `--tag-vocab none` → VLM prompt 与历史版本**逐字不变**；词表是软约束
（建议优先复用、允许补充新概念），不强制归一化任何已批准标签。
词表数据源损坏/模块不可用时只提示并返回空词表，绝不阻断标注。
`--apply` 依旧不需要 provider/model/词表参数，默认读同一份缓存。

### F.3 本轮复核修出的常见问题速记

- 纯 `!mosaic` 这类纯 NOT 表达式**不做独立召回通道**（避免等权 RRF 噪声），
  但仍作为硬约束生效；建议与正向条件一起写，如 `cat AND !mosaic`。
- 「仅过滤结果」档必须搭配文本/图片/媒体类型，否则会提前弹窗提示。
- 智能搜索现在会透传标签表达式；写了表达式时 AI 提取标签不再并进 `tags_any`
  把结果意外收窄。
- 标签统计文件尚未生成时，节点标签开关依然可用（端点与前端都已兜底）。

---

## 附 G：UI 面板「首次自动任务」（本轮新增，仅前端）

资产列表 / 标注审核 / LLM 配置三个面板现与人脸身份页一致：**本次页面生命周期内
首次进入面板自动执行一次初始化，之后切走再切回不自动执行任何操作**。
需要刷新时点面板内已有按钮（查询 / 加载列表 / 🔄 刷新状态），或按 F5 / Ctrl+F5。
状态只放内存，刷新页面后首次自动任务照常执行；LLM 配置页还启用 `inited` 二次护栏，
避免每次切回串行请求 5 个接口。验证：`verify_tab_auto.py` **29/29**，
`verify_continue.py`（18 套串联）**57/57**。详见
《PolySeek_v4.1_UI面板首次自动任务改进_需求分析与实现报告.md》。


---

## 附 H：节点标签规则化过滤（本轮新增）

现象：同一库多次入库 `--tags` 口径不一致，出现 `NodeS` / `NodeS--faces` /
`NodeB` / `node-B` / `node-B ` / `NodeA` / `NodeC ` 等变体，旧的「显示节点信息」
开关只按 `node_tags.json` 的登记值精确隐藏，其余变体仍显示且会混进标签参考 chips。

方案：默认两条 Python 正则（`node[-_][a-z0-9]+(?:--[a-z0-9_-]+)*` 与
`node[a-z](?:--[a-z0-9_-]+)*`），对规范化标签名做 `fullmatch + IGNORECASE`；
`隐藏 = 登记值 ∪ 规则命中 − 白名单`。白名单按「折叠空白、大小写精确」比对，
优先级最高，用于防止 `nodes` 这类内容标签被误过滤（也避免 `nodes` 误保护 `NodeS`）。

- 页面：「🏷️ 标签参考 → 节点标签规则」，可启用/编辑规则与白名单、保存、恢复默认；
- 端点：`GET/POST /api/admin/node-tag-rules`，`/api/admin/tag-stats` 实时叠加视图；
- CLI：`python scripts/node_tag_rules.py --show`（详见《常用命令.md》四之二）；
- 规则文件：`MS_DATA_DIR/node_tag_rules.json`，每库独立，原子写，坏文件回退默认。

异常：非法正则 400 / 退出码 1 且不落盘；规则模块异常时 `/tag-stats` 退回原登记值语义；
`enabled=False` 精确退回旧行为。规则**不组装成检索谓词**——那会变成「排除带节点
标签的资产」，把结果清空；只影响结果卡片显示与标签参考。

验证：`verify_node_tag_rules.py` **39/39**，`verify_continue.py` **58/58**（19 套）。
详见《PolySeek_v4.1_节点标签规则化过滤_需求分析与实现报告.md》。
