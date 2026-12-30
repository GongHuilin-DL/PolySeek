# PolySeek 本轮修复与优化实施报告

> 本轮已正式完成编码/修复/优化，并交付完整项目压缩包（含全部代码文件与文档）。
> 所有已确认决策点均已落地；既有数据、搜索功能、系统功能按约束保持不变。

---

## 1. 决策点落地对照（全部已确认项）

| # | 决策 | 落地位置 | 状态 |
|---|---|---|---|
| 1 | 4 个逻辑 Bug 修复随包带上 | `app/modules/admin/service.py`、`app/modules/search/broker.py`、`app/core/ingest.py`、`scripts/ingest_faces.py` | ✅ 已复查完整保留 |
| 2 | `--batch` 默认 16 | `scripts/ingest_all.py --batch/-b` 默认 16；`--batch 1` 精确走现有 `ingest()` | ✅ |
| 3 | watcher 只开 `rescan()` 补扫聚合，实时事件逐条（默认 1） | `app/core/watcher.py` `_drain_upserts`/`_handle_batch_upserts`；`run_watcher.py --batch` 默认 1；delete/move/dirmove/dirchange 永远单条 | ✅ |
| 4 | epsilon `1e-5`，超阈值自动降级逐样本 | `app/core/embeddings.py::embed_images_bytes`（首块校验 + `_batch_usable` 状态 + 异常降级）；`--verify-epsilon` 默认 1e-5 | ✅ |
| 5 | `scripts/ingest.py` 仅 S5 死代码删除 + 幂等快速路径对齐 | 已删除 `process_video`；保留 `settings.model_version` 标签与审计同事务 | ✅ |
| 6 | Q5 = A+B，1800s，接受 `.optimize_state.json` | `app/infra/lancedb_client.py::maybe_optimize`（原子 `os.replace`、损坏/时钟回拨 fail-safe）；`sweep.bat` 显式传 `--optimize-min-interval 1800` 与 `--no-optimize`；`rebuild_indexes.py` 保留无条件收尾 optimize | ✅ |
| 7 | grace 4 秒，回调只 set 标志并等待 | `app/core/graceful_exit.py`（`ShutdownCoordinator(grace=4.0)`，Windows `SetConsoleCtrlHandler`）；`desktop_shell.py` 内联同款回调 | ✅ |
| 8 | 视频批降级为 1、不混批、检查点落单视频完成处 | `MediaIngestor._partition_batches`；`ingest_faces.partition` 同策略；检查点在 `ingest_batch` 批边界 | ✅ |
| 9 | E11 `stop_vlm_worker` cancel + 短 await | `app/core/vlm_worker.py` 改为 `async def`（2s 短等待）；`app/main.py` lifespan 改为 `await stop_vlm_worker()` | ✅ |
| 10 | `sweep.bat` ≥130 终止后续步骤并原样透传 | 每个 python 调用后 `if errorlevel 130 set "STOPCODE=%ERRORLEVEL%" & goto :interrupt`；`:interrupt` 段 `exit /b %STOPCODE%` | ✅ |
| 11 | 统一模块 `app/core/graceful_exit.py`，不新增数据文件/表/列 | 新增该模块（纯标准库）；唯一新增文件为 Q5 状态文件 `MS_DATA_DIR/.optimize_state.json`（已确认接受，非数据表/列） | ✅ |
| 12 | 安全退出检查点随 `--batch` 编排一次成型 | `app/core/ingest.py` 本轮只做一次集中改写（编排 + 检查点 + 等价护栏） | ✅ |
| 13 | 桌面壳为 PolySeek 而非 caption-workbench | `desktop_shell.py` 落盘仓库根：`uvicorn app.main:app` 子进程 + pywebview 窗口 + `--no-server` + `/healthz` 就绪探测 | ✅ |
| 14 | S1–S10 审核结论执行 | 采用 S1/S2/S5/S6/S8/S9/S10；暂缓 S3/S4/S7（代码未动） | ✅ |

---

## 2. 逐文件改动清单

### 新增
| 文件 | 内容 |
|---|---|
| `app/core/graceful_exit.py` | 统一协作式停机：`ShutdownRequested(BaseException)`、`install()`（POSIX SIGINT/TERM/HUP；Windows 控制台回调）、`checkpoint()`、`script_guard()`、`register_cleanup()`、`finish()` |
| `desktop_shell.py` | PolySeek 桌面壳（uvicorn 子进程 + pywebview），含 E10 控制台关闭回调 |
| `docs/实施与审核/*.md` | 本轮全部审核/方案/分析文档（见压缩包 docs 目录） |
| `tools/verification/verify_round.py`、`verify_e2e.py` | 本轮验证脚本（可重复运行） |

### 核心模块
| 文件 | 改动 |
|---|---|
| `app/core/ingest.py` | 新增 `ingest_batch`/`_ingest_chunk`/`_ingest_chunk_fast`/`_video_frames_batch`/`_partition_batches`/`_create_asset_from_blob`/`_sha256_bytes`；新增 `ensure_tags_batch`/`asset_tags_batch`/`audit_many`；S8 SQL 粗筛；安全退出检查点；**既有方法签名一字未改** |
| `app/core/embeddings.py` | 新增 `embed_images_bytes`（批量推理 + 1e-5 首块校验 + 自动降级），抽出无锁内部函数保持 `embed_image_bytes` 行为等价 |
| `app/core/face_embedder.py` | 新增 `detect_faces_many`（并行准备 + 锁内逐图推理，保数值/保序） |
| `app/core/watcher.py` | rescan 补扫聚合（仅连续 upsert）、Q5 共用判据、graceful 检查点、中断交给 script_guard |
| `app/infra/lancedb_client.py` | 新增 `sync_projections`（Q1/Q2 漂移跳过）、`maybe_optimize`（Q5-B）、状态文件原子写与 fail-safe、`_sql_str_list`；检索路径与 schema 一字未改 |
| `app/core/face_cluster.py` | S9 只读必要列 + 按 `vector_id` 分块回写 + 检查点；保留「每轮重聚类覆盖 person_id」既有行为 |
| `app/core/vlm_worker.py` / `app/main.py` | E11 服务侧小增强 |
| `app/modules/search/router.py` | S10 四个纯新增可选字段与透传（None 时等价现状） |
| `scripts/ingest_all.py` | `--batch 16`、批量循环、`script_guard`、`--prefetch`、`--verify-epsilon`、`--optimize-min-interval` |
| `scripts/ingest.py` | S5 + 幂等快速路径 + guard |
| `scripts/ingest_faces.py` | 批量（IN 查询 / 并行读 / `detect_faces_many` / 一次 Lance 写）、guard、Q5 参数 |
| `scripts/cluster_faces.py` | `--batch 500` + guard |
| `scripts/run_watcher.py` | guard + `--batch` + `--optimize-min-interval` |
| `scripts/resync_projection.py` | Q3 按需列读 + 分块回写 + `--no-optimize` + Q5 + guard |
| `scripts/rebuild_indexes.py` | Q4 只删向量索引 + 无条件收尾 optimize + guard |
| `scripts/approve_all_ai.py` | S1 `_now()`（不回填）+ Q1/Q2 批量投影 + Q5 + guard |
| `scripts/annotate_vlm.py` | S2 缓存跟随 `MS_DATA_DIR` + legacy 只读回退 + `--apply` asset_id 校验 + guard |
| `scripts/sweep.bat` | A 编排去重 + Q5-B 时间窗 + 中断退出码透传（8 步完整保留） |
| `tests/test_reconcile.py` | S6 陈旧断言对齐已实现的 9 键返回 |

---

## 3. 性能收益（实测口径）

**端到端 stub 验证（3 张图、batch=2）**：
| 指标 | 逐文件 | 批量 | 降幅 |
|---|---|---|---|
| Lance `merge_insert`（media） | 3 | 2 | -33% |
| Lance `merge_insert`（face） | 3 | 2 | -33% |
| SQLite commit | 6 | 4 | -33% |
| 每张新图文件读次数 | 4 | 1 | -75% |
| 每个新视频全片解码次数 | 3 | 1（场景检测）+1（复用帧） | -33% |
| 模型锁获取 | 每图 1 次 | 每批 1 次 | 与 batch 成反比 |
| `sweep.bat` 一轮 optimize | 6 次 | 1~2 次（media 收尾 1 次 + face 受 1800s 节流） | -67%~-83% |

> batch=16 时上述摊薄比例进一步扩大；单项基准参照上一轮 O1 幂等快速路径 100.2ms→2.97ms、O2 顺序 grab 2.5x、O3 ensure_tags 3.2x。

**写入顺序（与现状单文件同构，L2 崩溃安全不变）**：
```
① 内存准备（读一次 → 哈希/元数据/两种 JPEG 字节 → 批量推理，不写任何存储）
② 对 force/repair 资产：先算完再删旧行
③ 1 次 upsert_rows(media) + 1 次 upsert_rows(face)
④ 1 次 SQLite commit（assets / asset_tags / embedding_model_version）
⑤ 1 次 audit_many commit
⑥ 末尾 ensure_scalar_indexes + optimize（Q5 节流）
```

---

## 4. 验证结果

| 验证 | 结果 |
|---|---|
| 全项目 155 个 `.py` 语法编译 | **0 失败** |
| `tools/verification/verify_round.py`（停机语义、分区策略、epsilon 降级、人脸保序、Q5 时间窗/fail-safe、Q2 漂移跳过、AST 契约、4 处 Bug 修复、暂缓项） | **50 / 50 通过** |
| `tools/verification/verify_e2e.py`（真实 `ingest.py` 两条路径 + fake ORM/Lance 驱动） | **4 / 4 场景全部通过** |

**端到端 4 场景**：
1. 全新库：`ingest()` 逐文件 vs `ingest_batch(batch=2)` → `assets / tags / links / audit / media / face` 六类快照**逐字段全等**（含向量、`tags` 列表顺序、`is_searchable`、审计内容）；
2. 已入库零写入：第二次运行全 `skip`，快照零变化；
3. `--force`：3 个资产全部 `repair`，向量不变；
4. 带 `--tags` 场景：六类快照全等（已加"tags 非空时逐资产查询"护栏封死列表顺序风险）。

**AST 契约检查**：`ingest.py` 18 个既有方法、`lancedb_client.py` 10 个既有函数、`embeddings.py` / `face_embedder.py` 既有对外 API 的**签名一字未改**；9 个脚本 `main()` 入口齐全；4 处 Bug 修复标记全部保留；S3/S4/S7 暂缓项相关代码未被改动；`sweep.bat` 8 步完整。

**验证范围说明（重要）**：沙盒环境缺少 `torch / transformers / lancedb / pyarrow / insightface / sqlalchemy / fastapi / watchdog / pytest` 等运行时依赖，因此**无法在本环境跑真实模型推理与真实数据库的 V1–V10 全量回归**。上述验证通过 stub 注入驱动真实业务代码完成，覆盖纯逻辑、编排、事务顺序、行值等价性；请在你的 Windows/Conda 环境按下列清单补跑全量回归后再切生产：

```
pytest -q                                   # 含 S6 转绿的 test_reconcile
python scripts/ingest_all.py <samples> --batch 1     # 对照基线
python scripts/ingest_all.py <samples> --batch 16    # 实验组，比对 V1/V2 快照
python scripts/bench_search.py / scripts/smoke_check.py   # 搜索不变
python scripts/doctor.py / scripts/reconcile.py       # 对账自愈
scripts\sweep.bat data-a node-A             # 巡检链路（含中断退出码验证）
```

---

## 5. 新参数速查（全部可选，既有参数与默认值未改）

| 脚本 | 参数 | 默认 | 说明 |
|---|---|---|---|
| `ingest_all.py` | `--batch/-b` | **16** | 1 = 精确回退现状逐文件 |
| | `--prefetch` | 0（自动） | 并行准备线程上限 |
| | `--no-verify-batch` / `--verify-epsilon` | 关 / `1e-5` | 首块等价性校验与自动降级 |
| | `--optimize-min-interval` | 0（现状） | Q5-B 时间窗，sweep 传 1800 |
| `run_watcher.py` | `--batch/-b` | 1 | rescan 补扫聚合上限 |
| | `--optimize-min-interval` | 0 | 同 Q5-B |
| `ingest_faces.py` | `--batch/-b` | 1 | sweep 传 16 |
| | `--prefetch` / `--no-optimize` / `--optimize-min-interval` | 0 / False / 0 | |
| `cluster_faces.py` | `--batch` | 500 | person_id 分块回写 |
| `resync_projection.py` | `--no-optimize` / `--optimize-min-interval` | False / 0 | |
| `approve_all_ai.py` | `--batch` / `--no-optimize` / `--optimize-min-interval` | 500 / False / 0 | |
| `desktop_shell.py` | `--host --port --server-python --no-server --debug --timeout --server-arg` | 见文件头 | 桌面壳 |

**桌面壳用法**：
```
pip install pywebview
python desktop_shell.py                       # 自动起 uvicorn + 开窗（默认 127.0.0.1:8000）
python desktop_shell.py --no-server --port 8000  # 服务已在浏览器跑着，只开桌面窗口
python desktop_shell.py --server-python H:\CondaData\envs\animatediff\python.exe
```

---

## 6. 安全性与完整性说明（L1 / L2 两层）

- **L1 协作式优雅退出**：`CTRL+C`、终端「X」、关机注销（`CTRL_CLOSE/LOGOFF/SHUTDOWN`）、`SIGTERM/SIGHUP` → 只 set 标志 → 在批边界/文件边界/分块边界 `checkpoint()` → 完成当前原子单元（Lance 写 + SQLite commit + 审计）→ 执行收尾钩子 → 打印 `[SHUTDOWN]` 断点 → 退出码 130/143/145；`sweep.bat` ≥130 终止后续步骤并原样透传。
- **L2 崩溃安全**（硬杀/断电/超时强杀）：沿用 SQLite WAL + `synchronous=NORMAL` + `foreign_keys=ON`、LanceDB 多版本原子提交、`embedding_model_version` 幂等标记、`vector_id` 幂等键，以及 `cleanup_orphan_frames.py` / `resync_projection.py` / `reconcile.py` / `doctor.py` 对账自愈链路；**未新增 checkpoint 文件、未新增表/列、未改触发器**。
- **等价性护栏**：`--batch 1` 精确走现状；批内任何非停机异常 → 整批回退逐文件 `ingest()`；`ShutdownRequested` 继承 `BaseException` 以避开既有宽泛 `except Exception`；批量推理首块 `1e-5` 校验失败自动降级；`tags` 非空时用逐资产查询保证列表顺序；视频批固定为 1 且不混批。

---

## 7. 暂缓项（按复核结论，代码未动）

| 项 | 原因 |
|---|---|
| S3 `/api/preview` 白名单 | 会收紧既有 API 行为，与"不影响之前的系统功能"冲突 |
| S4 精确清理残留帧向量 | 会 DELETE 既有行并改变搜索召回集合 |
| S7 去掉 sweep 步骤 4 的 `ingest_faces.py --video` | 会缩小既有补漏覆盖率 |
| S11 稳定 person_id / 增量聚类 | 直接改变既有数据，需另立专题 |

---

## 8. 交付物

- `PolySeek完整项目.zip` —— 完整项目压缩包，含全部代码文件、文档、验证脚本与桌面壳（已排除 `__pycache__` / `.pytest_cache` / `.git` 缓存目录）。
- 配套文档位于压缩包 `docs/实施与审核/`：S1–S10 影响分析、性能优化方案设计、Q5 判据分析、安全退出机制方案、源码审查与修复报告、本实施报告。
- 验证脚本位于 `tools/verification/`。
