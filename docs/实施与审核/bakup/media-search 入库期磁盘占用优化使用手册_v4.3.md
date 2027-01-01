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
python tools\verification\verify_continue.py
pytest -q
```

**PowerShell / Linux**
```bash
python tools/verification/verify_ingest_disk.py
python tools/verification/verify_ingest_review.py
python tools/verification/verify_ingest_bugs.py
python tools/verification/verify_compact_report.py
python tools/verification/verify_continue.py
pytest -q
```

预期：`verify_ingest_disk.py` **81/81**、`verify_ingest_review.py` **53/53**、
`verify_ingest_bugs.py` **33/33**、`verify_compact_report.py` **33/33**、
`verify_continue.py` **53/53**（14 套串联）、`pytest` **87 passed / 2 skipped**。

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
  `verify_compact_report.py` / `verify_continue.py` / `pytest` 全绿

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
9. schema 实质内容 / 向量表 / 触发器 / API / 检索路径 / RRF / 安全退出 /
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
