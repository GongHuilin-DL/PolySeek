# 常用命令（修订版）_v4

# 常用命令

> 默认在项目根目录 `H:\project\media-search` 的 CMD 中执行。
> 切换节点时，先执行对应「一、设置环境变量」块，再执行后续命令。

---

## 一、设置环境变量

```bat
REM node-A
set "MS_NODE_ID=node-A"
set "MS_DATA_DIR=data-a"
set "MS_EMBED_DEVICE=cuda"
set "VLM_PROVIDERS=ollama"
set "TAGS=NodeA"
set "PORT=8000"
set "MODEL=qwen2.5vl:7b"
```

```bat
REM node-B
set "MS_NODE_ID=node-B"
set "MS_DATA_DIR=data-b"
set "MS_EMBED_DEVICE=cuda"
set "VLM_PROVIDERS=ollama"
set "TAGS=NodeB"
set "PORT=8001"
set "MODEL=qwen2.5vl:7b"
```

```bat
REM node-C
set "MS_NODE_ID=node-C"
set "MS_DATA_DIR=data-c"
set "MS_EMBED_DEVICE=cuda"
set "VLM_PROVIDERS=ollama"
set "TAGS=NodeC"
set "PORT=8002"
set "MODEL=qwen2.5vl:7b"
```

```bat
REM node-standalone
set "MS_NODE_ID=node-standalone"
set "MS_DATA_DIR=data"
set "MS_EMBED_DEVICE=cuda"
set "VLM_PROVIDERS=ollama"
set "TAGS=NodeS"
set "PORT=8003"
set "MODEL=qwen2.5vl:7b"
```

`--tags` 在 `ingest_all.py` / `run_watcher.py` 是**逗号分隔字符串**（`"NodeA,新批次"`），
在 `ingest_faces.py` 是 `nargs="+"` **空格分隔**（`--tags NodeA 新批次`）——
同名不同用法，混用会被当成多个位置参数而报错。

---

## 二、拿到新版代码后先跑测试

> `doctor.py` 会读当前 `MS_DATA_DIR`，建议先设置目标节点环境变量。
> 前两条 `f:\package\*.py` 是目标机上的外部体检脚本，**不在项目内**，缺失可跳过。

```bat
python f:\package\check_onnx.py
python f:\package\env_check.py
python scripts\doctor.py
python tools\verification\verify_continue.py
pytest -v
```
或
```bat
python f:\package\check_onnx.py
python f:\package\env_check.py
python scripts\doctor.py

python tools\verification\verify_tab_auto.py
python tools\verification\verify_llm_frontend.py
python tools\verification\verify_audit_round.py
python tools\verification\verify_proxy.py
python tools\verification\verify_similarity_stage0.py
python tools\verification\verify_round.py
python tools\verification\verify_e2e.py
python tools\verification\verify_providers.py
python tools\verification\verify_ort_gpu.py
python tools\verification\verify_compact_plan.py
python tools\verification\verify_data_safety.py
python tools\verification\verify_ingest_disk.py
python tools\verification\verify_ingest_review.py
python tools\verification\verify_ingest_bugs.py
python tools\verification\verify_compact_report.py
python tools\verification\verify_embed_diag.py
python tools\verification\verify_tag_features.py
python tools\verification\verify_shift_vocab_review.py

pytest -v
```

`verify_continue.py` 已是 **17 套串联**的总入口（56 项），单独跑它 + `pytest -v`
即可覆盖大部分回归；上面逐条列出便于定位失败项。
当前基线：`pytest` 87 passed / 2 skipped，`verify_tag_features` 60/60、
`verify_shift_vocab_review` 58/58、`verify_compact_report` 38/38。

---

## 三、媒体数据入库

### 3.1 一体化入库（推荐）

```bat
python scripts\ingest_all.py "%MS_DATA_DIR%\samples" --tags "%TAGS%" ^
  --faces --faces-video --batch 16 ^
  --no-optimize ^
  --reclaim-every 64 --final-reclaim
```

说明：

- `--faces --faces-video` 已包含 `scripts\ingest_faces.py` 的功能，**后续不用再执行** `ingest_faces.py`；
- **`--no-optimize` 与 `--optimize-min-interval` 不要同时给**：前者会整块跳过
  `maybe_optimize_tbl`，后者因此**完全无效**；现在代码会打印
  `⚠ ... --optimize-min-interval 1800 本次不生效（可省略该参数）`。
  二者是「跳过 optimize」与「跨进程 optimize 时间窗」的**二选一**关系；
- `--no-optimize` 仍会执行幂等的 `ensure_scalar_indexes(tbl)`（5 个标量索引，
  含 `tags` LABEL_LIST，是标签表达式谓词的性能前提）；
- `--reclaim-every 64` / `--final-reclaim` 走批边界回调与末尾的 `maybe_reclaim`，
  前提：**先停服、单一写入进程、无并发 reader、磁盘空闲 ≥2 GB**；
  回收不删任何行、不改行值，失败只告警不影响入库结果；
- 可选 `--embed-batch-recheck 64`：批量嵌入降级后每 64 次调用做一次等价性复检，
  通过才恢复批量（默认 0=关闭）。**不要**用 `--no-verify-batch` 或放大
  `--verify-epsilon` 提速，那会把与检索 query 不同口径的向量写入库。

### 3.2 后续流程

```bat
python scripts\cluster_faces.py --eps 0.6 --min-samples 2 --metric cosine --batch 500

python scripts\annotate_vlm.py --providers ollama --only-missing ^
  --concurrency 4 --model "ollama=%MODEL%" --batch-size 1

python scripts\annotate_vlm.py --apply

python scripts\approve_all_ai.py --no-optimize --final-reclaim
python scripts\resync_projection.py --apply --no-optimize --final-reclaim
python scripts\rebuild_indexes.py
```

> `--cache "%MS_DATA_DIR%\annot\vlm_cache.jsonl"` 可省略，
> `annotate_vlm.py --cache` 默认即 `MS_DATA_DIR\annot\vlm_cache.jsonl`。
>
> **顺序不能乱**：`annotate_vlm --apply` → `approve_all_ai` → `resync_projection`
> → `rebuild_indexes`。`--apply` **不需要** provider/model/词表参数。

### 3.3 分两步走（视频独立）

第一步，视频独立执行：

```bat
python scripts\ingest_all.py "%MS_DATA_DIR%\samples\videos" --tags "%TAGS%" ^
  --skip-image --faces-video --batch 16 ^
  --no-optimize ^
  --reclaim-every 32 --final-reclaim
```

第二步，人脸增量：

```bat
python scripts\ingest_faces.py "%MS_DATA_DIR%\samples" --video --batch 16 ^
  --no-optimize ^
  --reclaim-every 64 --final-reclaim
```

> 已去掉无效的 `--optimize-min-interval 1800`。

### 3.4 annotate_vlm 可独立跑

**打标签可以完全后置，不需要重新入库、不需要 `--force`。**
缓存 `vlm_cache.jsonl` 追加写，只跳过 `status=ok` 的 asset_id，
`--only-missing` 再按 AI 建议二次过滤，旧数据不会被重推。

```bat
python scripts\cluster_faces.py --eps 0.6 --min-samples 2 --metric cosine --batch 500
python scripts\approve_all_ai.py --no-optimize --final-reclaim
python scripts\resync_projection.py --apply --no-optimize --final-reclaim
python scripts\rebuild_indexes.py
```

后期想补标注时，随时单独跑：

```bat
python scripts\annotate_vlm.py --providers ollama --only-missing ^
  --concurrency 4 --model "ollama=%MODEL%" --batch-size 1

python scripts\annotate_vlm.py --apply

python scripts\approve_all_ai.py --no-optimize --final-reclaim
python scripts\resync_projection.py --apply --no-optimize --final-reclaim
python scripts\rebuild_indexes.py
```

> `--apply` 只产出 `proposed`，**必须**批准 + 投影同步后标签才真正生效并可被检索。
> Ollama 不在线时 `sweep.bat` 会探测并打印 `[SKIP] Ollama 未就绪，跳过标注`，
> 属于设计内降级，不影响已入库数据。

---

## 四、整理 / 清理数据库

```bat
python scripts\compact_lancedb.py --step inspect --check-files
python scripts\compact_lancedb.py --step fingerprint
python scripts\compact_lancedb.py --step all --i-have-stopped-all-writers

REM all 已包含 verify；如需复核可再跑：
python scripts\compact_lancedb.py --step verify
```

`--step all` 是**四步硬顺序** cleanup → compact → reclaim → verify。
**单步 optimize / compact 不释放空间**。写操作前必须停服并显式确认。

---

## 五、效果评估

### 5.1 碎片与空间体检

```bat
python scripts\compact_lancedb.py --step inspect --check-files
python scripts\doctor.py
```

关注：`fragments / data_files / version_count / total_files_size`、`lancedb 目录占用`、`磁盘空闲`。

### 5.2 阶段 0 基准对照

```bat
python tools\verification\stage0_lance_baseline.py --out stage0_after.json --full --repeat 2
python tools\verification\compare_compact.py --before stage0_full.json --after stage0_after.json --out compact_perf_report.md
```

> `compare_compact.py` 会做**同表/同快照校验**：
> - 一致 → `✓ 快照可比`，加速比可直接归因于整理；
> - 不一致 → `⚠ 快照不可比`，加速比只作趋势参考，**不得作为 compact 收益的正式结论**。

---

## 六、全量验证

```bat
python tools\verification\verify_continue.py
pytest -v
```

或逐条：

```bat
python tools\verification\verify_tab_auto.py
python tools\verification\verify_llm_frontend.py
python tools\verification\verify_audit_round.py
python tools\verification\verify_proxy.py
python tools\verification\verify_similarity_stage0.py
python tools\verification\verify_round.py
python tools\verification\verify_e2e.py
python tools\verification\verify_providers.py
python tools\verification\verify_ort_gpu.py
python tools\verification\verify_compact_plan.py
python tools\verification\verify_data_safety.py
python tools\verification\verify_ingest_disk.py
python tools\verification\verify_ingest_review.py
python tools\verification\verify_ingest_bugs.py
python tools\verification\verify_compact_report.py
python tools\verification\verify_embed_diag.py
python tools\verification\verify_tag_features.py
python tools\verification\verify_shift_vocab_review.py
pytest -v
```

---

## 七、启动服务器

```bat
uvicorn app.main:app --host 127.0.0.1 --port "%PORT%"
```

---

## 八、watchdog

```bat
python scripts\run_watcher.py "%MS_DATA_DIR%\samples" --tags "%TAGS%" ^
  --batch 16 --optimize-interval 1800 ^
  --reclaim-min-interval 1800
```

> watcher 上**两个不同的 optimize 参数**，别与 `ingest_all` 的混淆：
> - `--optimize-interval 1800`：`WatchService.maybe_optimize()` 的**检查周期**（默认 1800 秒）；
> - `--optimize-min-interval`：传给 `maybe_optimize_tbl` 的**跨进程时间窗**（默认 0=现状）；
> - `--reclaim-min-interval 1800`：在线回收旧 data files 的时间窗（默认 0=关闭，推荐 1800）。
>
> 「本地原文件缺失默认保留」是硬约束：补扫默认只补入库，
> 需显式 `--rescan-delete` 且逐条 stat 复核 + 单次上限 200 才会删。

---

## 九、闭环巡检 sweep

```bat
set "MS_RECLAIM_EVERY=64"
scripts\sweep.bat
```

`sweep.bat / sweep.sh` 通过环境变量透传，8 步流程、中断码 ≥130 透传、日志口径不变。

**已清理无效参数**：第 3 步 `ingest_all.py` 与第 6 步 `approve_all_ai.py`
原先与 `--no-optimize` 同给的 `--optimize-min-interval 1800` 已从 `.bat`/`.sh` 一并移除。
第 4 步 `ingest_faces.py` 的 `--optimize-min-interval 1800` **保留**——
该步没给 `--no-optimize`，它是有效的跨进程 optimize 时间窗。

---

## 十、媒体入库提效路径

移出/复原操作可行且有收益，但必须在"停服 / 停巡检"前提下按规程操作。

```bat
REM 0) 停掉后台监控与定时巡检

REM 1) 记录已入库清单，供复原核对
python scripts\check_paths.py --show 0

REM 2) 把"已入库"文件移到 samples 之外的暂存目录

REM 3) 只入库新文件
python scripts\ingest_all.py "%MS_DATA_DIR%\samples" --tags "%TAGS%" ^
  --faces --faces-video --batch 16

REM 4) 复原：严格回到原逻辑路径 / 原链接指向

REM 5) 复原后体检，必须为 0
python scripts\check_paths.py
python scripts\reconcile.py
python scripts\tag_stats.py

REM 6) 全部确认后再恢复 watcher / 定时巡检
```

> **判定标准**：`check_paths.py` 输出 `路径缺失 0 | ✓ 全部回位`，
> `reconcile.py` 的 `db_missing_file` 为 0，才恢复后台进程。

---

## 十一、新子数据集 annotate_vlm 打标签

断点续跑：`MS_DATA_DIR/annot/vlm_cache.jsonl` 追加写，`status=ok` 的 `asset_id` 会跳过。
新标签与旧词表对齐用 `--tag-vocab sqlite --tag-vocab-save`。

```bat
python scripts\annotate_vlm.py --providers ollama --only-missing ^
  --path-prefix "%MS_DATA_DIR%\samples\newset" ^
  --tag-vocab sqlite --tag-vocab-save ^
  --concurrency 4 --model "ollama=%MODEL%" --batch-size 1

python scripts\annotate_vlm.py --apply

python scripts\approve_all_ai.py --no-optimize --final-reclaim
python scripts\resync_projection.py --apply --no-optimize --final-reclaim
python scripts\tag_stats.py
```

> - `--path-prefix` **相对路径与绝对路径都可以**：内部会 `Path(...).resolve()`
>   成与 DB 一致的绝对真实路径（DB 存的是 `p.resolve().as_posix()`）。
>   可重复、可逗号分隔，精确到目录边界（`newset` 不会误命中 `newset2`）。
> - `--tag-vocab sqlite` 取**库内已批准标签**的高频词表注入 VLM prompt；
>   还有 `stats` / `cache` / `file`。默认 `none` 时 prompt 与历史逐字一致。
> - `--skip-tagged` 可跳过已有 `asset_tags` 的资产。
> - `--apply` 不需要 provider/model/词表/缓存参数，默认读同一个 `vlm_cache.jsonl`。
> - 词表数据源损坏或模块不可用时只打印提示并返回空词表，**不阻断标注**。