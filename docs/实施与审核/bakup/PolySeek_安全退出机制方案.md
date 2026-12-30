# PolySeek 入库流程与看门狗：安全退出机制方案（**待审核，本轮不实施**）

> 诉求：用户强制 `CTRL+C`、直接点终端右上角「X」、电脑关机/注销时，**及时安全退出正在执行的脚本，保证数据的安全性和完整性**。
> 约束承接：不改既有向量数值/标量列/表结构/默认值/既有 API 与脚本参数含义；不影响已入库与未走完入库流程的数据；不影响搜索；不影响既有系统功能。
> 本轮只出方案与验证设计，你审核通过后我才正式改代码。

---

## 0. 结论摘要

1. **先把"保证"拆成两层**，否则容易给出过度承诺：
   - **L1 协作式优雅退出**（可捕获的中断）：完成当前原子单元 → 提交/回滚 → 释放资源 → 打印断点 → 正常退出；解决"及时、干净、不留半成品进程"。
   - **L2 崩溃安全**（不可捕获的硬杀/断电）：靠既有 **SQLite WAL + 事务原子性**、**LanceDB 多版本原子提交**、`embedding_model_version` 幂等标记、对账脚本自愈；解决"数据安全性与完整性"的底线。
   `taskkill /F`、`kill -9`、突然断电无法被任何 Python 代码"及时安全退出"，只能由 L2 兜底 —— 这点必须说清楚，方案不承诺做不到的部分。
2. **现状盘点**：7 个入库/索引脚本里只有 `run_watcher.py` 有 `except KeyboardInterrupt + finally stop()`；`ingest_faces.py` 只对 `cv2.VideoCapture` 有 `finally: cap.release()`；其余脚本没有信号处理、没有收尾钩子、没有中断检查点；`sweep.bat` 被 Ctrl+C 中断后还可能继续跑下一步。
3. **Windows 点「X」是难点**：它发的是 `CTRL_CLOSE_EVENT`，Python `signal` 模块不映射该事件，必须用 `kernel32.SetConsoleCtrlHandler`（ctypes）注册控制台控制回调；且系统只给约 **5 秒宽限**，因此回调里只能"设置停止标志 + 快速收尾"，不能等长任务。
4. 方案新增一个零侵入模块 `app/core/graceful_exit.py` 统一信号捕获与协作式停机；各脚本只在**循环边界 / 批边界 / 分片边界**插入检查点，**正常路径一行行为都不变**（无中断时完全等价于现状）。
5. 与批量化改造必须联动：`--batch 16` 后"当前原子单元"从一张图变成一批，停止请求只在**批边界**生效；视频批超过 Windows 5 秒宽限时，由 L2 兜底 + 下次幂等重跑。

---

## 1. 现状逐脚本盘点

| 脚本 / 模块 | 现有退出处理 | 中断时的风险窗口 |
|---|---|---|
| `scripts/ingest_all.py` | 无 `try/finally`、无 signal；直接 `for` 调 `ing.ingest()`；末尾 `ensure_scalar_indexes` + `optimize` | 中断落在 `MediaIngestor.ingest()` 内部时：可能已 `upsert_rows`（Lance）而 SQLite 未 `commit`；`embedder` 未 `unload`；末尾索引/optimize 被跳过；无断点统计 |
| `app/core/ingest.py::MediaIngestor` | 主事务有 `except: s.rollback()`；`_video_rows` / `_faces_video` 有 `finally: cap.release()`；`_audit` 独立事务 | 单文件内"Lance 写与 SQLite commit"非同一事务；被硬杀时留下"有向量、版本标记未置位"的中间态（既有设计已靠幂等自愈） |
| `scripts/ingest.py`（legacy） | `with SessionLocal() as s` 包住整个循环；循环内两次 `s.commit()` | `with` 退出会 close/回滚未提交事务，比 `ingest_all.py` 稍好；但长时间持有 session、无中断检查点 |
| `scripts/ingest_faces.py` | `with SessionLocal()`；`faces_of_video` 有 `finally: cap.release()`；末尾 `face_tbl.optimize()` | 与 `ingest_all.py` 同：无 signal、无收尾、无断点统计 |
| `scripts/cluster_faces.py` / `app/core/face_cluster.py` | 无；`save_clusters` 内一次 `s.commit()` + 一次全表 `upsert_rows` | DBSCAN 全表读入后、写回一半被中断 → `faces.person_id` 与 `face_vectors.person_id` 可能不一致（既有行为：下一轮 sweep 会全量重算覆盖，可自愈） |
| `scripts/resync_projection.py` | 无；`--apply` 按 `--batch 500` 分块 `upsert_rows`，末尾 `tbl.optimize()` + `to_pandas()` | 分块之间被中断 → 部分漂移已修、部分未修；下次 `--apply` 幂等续修，无数据损坏风险 |
| `scripts/rebuild_indexes.py` | 无；先 `drop_index` 全部、再 `ensure_scalar_indexes` 重建、`tbl.optimize()` | **最敏感**：删索引与重建之间被中断 → 索引集合暂时不完整；`ensure_scalar_indexes` 幂等，下次运行可补齐；不影响数据行与检索正确性（标量索引只影响 prefilter 速度） |
| `scripts/run_watcher.py` + `app/core/watcher.py` | `WatchService.run()` 有 `except KeyboardInterrupt` + `finally stop()`；`stop()` 会 `observer.stop/join(5)`、`annotator.stop()`（线程 join 5s）；`maybe_optimize()` 周期执行 | 主循环 `q.get(timeout=0.5)` 只捕获 `KeyboardInterrupt`；**CTRL_CLOSE / SIGHUP / SIGTERM 捕获不到**；`_handle` 正在 `ingest()` 时被杀仍走 L2；`AnnotationWorker._loop` 是 daemon 线程，硬退时可能丢队列里未提交的标注建议（proposed，幂等可重做） |
| `scripts/sweep.bat` | 无中断判断；`if errorlevel` 只在步骤 0 用；所有步骤 `>> "%LOG%"` | Ctrl+C 时 cmd 与子进程同控制台组都会收到中断，但 bat 可能**继续执行后续步骤**，在"刚被中断、状态未收尾"的库上接着写 |
| `app/main.py` / `app/core/vlm_worker.py` | uvicorn 自带信号捕获 → `lifespan` 关闭段：`rc.aclose()`、`stop_vlm_worker()`（Task.cancel）、`embedder.unload()` | 服务侧相对完善；`stop_vlm_worker()` 只 cancel 不 await，正在 `asyncio.to_thread` 的标注可能中断（写 suggested 是单事务，安全） |
| `desktop_shell.py`（本轮已落盘） | `finally: shutdown_server()`：CTRL_BREAK → 8s → `taskkill /F /T` | 窗口 X 关闭走 pywebview 的 `start()` 返回，正常收尾；终端 X 关闭（CTRL_CLOSE）尚未覆盖 |

**底层已有的安全底座（不改、只依赖）**：`app/infra/db.py` 的 `journal_mode=WAL`、`synchronous=NORMAL`、`foreign_keys=ON`、`busy_timeout=5000`；SQLAlchemy Session 上下文；LanceDB `merge_insert` 单次原子提交；`version_ok()` + `embedding_model_version` 幂等标记；`cleanup_orphan_frames.py`、`resync_projection.py`、`reconcile.py`、`doctor.py` 对账自愈链路。

---

## 2. 中断场景 → 信号映射（方案的事实基础）

| 用户动作 | Windows（控制台进程） | POSIX | 可捕获？ | 宽限 |
|---|---|---|---|---|
| `Ctrl+C` | `CTRL_C_EVENT` → Python `KeyboardInterrupt` / `signal.SIGINT` | `SIGINT` → `KeyboardInterrupt` | ✅ | 由程序控制 |
| 点终端右上角「X」 | `CTRL_CLOSE_EVENT`（`signal` 模块**不映射**） | 终端关闭 → `SIGHUP` | Windows 需 `SetConsoleCtrlHandler`；POSIX 可 `signal.signal(SIGHUP)` | **约 5 秒**（超时系统强杀） |
| 关机 / 注销 | `CTRL_SHUTDOWN_EVENT` / `CTRL_LOGOFF_EVENT`（同样需控制台回调） | systemd / init 发 `SIGTERM`，超时后 `SIGKILL` | 同上需回调；`SIGTERM` 可捕获 | 关机流程通常很短 |
| 桌面壳窗口 X（pywebview） | `webview.start()` 返回 → `finally` 清理 | 同 | ✅ | 程序控制 |
| `taskkill /F`、`kill -9`、断电 | 无信号 | 无信号 | ❌ | 0（只能靠 L2） |

**Windows 控制台回调的正确姿势**：用 `ctypes.WinDLL("kernel32").SetConsoleCtrlHandler` 注册 `HandlerRoutine`（回调运行在系统创建的独立线程，不在主线程），回调里**只做**：
1. `stop_event.set()`（协作式停机标志）；
2. 记录一条"收到 X 事件"的日志/标志；
3. 等待 `finished_event` 最多 `grace`（建议 3~4 秒，留 1 秒余量给 Python 解释器退出），然后返回。
绝不在回调里跑 `s.commit()`、`upsert_rows`、模型 `unload` 等重活（回调线程与主线程并发访问 SQLAlchemy/LanceDB/模型会有竞态，且会吃掉宽限）。

---

## 3. 统一基础设施设计：新增 `app/core/graceful_exit.py`

**零侵入**：新增文件，不改任何既有模块 API、参数、默认值；正常路径（无中断）行为与现在完全一致。

```
ShutdownCoordinator
  ├─ install()                       # 幂等；POSIX: SIGINT/SIGTERM/SIGHUP → stop_event.set()
  │                                  # Windows: SIGINT/SIGBREAK + ctypes SetConsoleCtrlHandler
  │                                  #          捕获 CTRL_C/CLOSE/LOGOFF/SHUTDOWN
  │                                  # 另注册 atexit 兜底 cleanup
  ├─ checkpoint(label)               # 边界检查：stop 已置位 → 抛 ShutdownRequested
  ├─ is_stopping() -> bool
  ├─ register_cleanup(fn)            # 收尾钩子，LIFO，幂等，异常只记日志
  └─ finish(exit_code)               # 执行 cleanup → 打印断点 → sys.exit(exit_code)
```

配套：
- `ShutdownRequested(BaseException)`（继承 `BaseException` 而非 `Exception`，避免被各脚本现有的 `except Exception` 吞掉 —— 这是关键细节；`app/core/ingest.py` 与 `ingest_faces.py` 都有宽泛的 `except Exception`，若用 `Exception` 子类，停止请求会被当成"单文件错误"继续跑完整批）；
- `script_guard()` 上下文管理器：给 `main()` 套一层 `try/except (KeyboardInterrupt, ShutdownRequested)` + `finally: cleanup`，统一退出码与日志；
- `run_batch_with_shutdown(...)`：批循环里先 `checkpoint()` 再进入下一批，批内不检查（保证原子单元不被撕开）；
- 日志统一前缀 `[SHUTDOWN]`，打印「已处理 X / 共 N，安全停止；下次运行自动续跑」；
- 退出码：正常 0；中断 130（Ctrl+C）/ 143（TERM）/ 自定义 145（CTRL_CLOSE），便于 `sweep.bat` 判断。

**收尾钩子登记内容（各脚本按自身资源注册）**：`s.rollback()/s.commit()` 完成当前原子单元、`cap.release()`、`embedder.unload()`（GPU 显存）、`ThreadPoolExecutor.shutdown(wait=True)`、`observer.stop()/join()`、`annotator.stop()`、日志 flush。

---

## 4. 原子提交契约（与崩溃安全同构）

现状的写入顺序（**不改**）：

```
① 读文件 / 推理 → 算出全部新行（不写任何存储）
② 需要替换时：tbl.delete(asset_id)、ftbl.delete(asset_id)   # 先算完再删旧行
③ upsert_rows(media_rows)、upsert_rows(face_rows)            # Lance 单次 merge_insert 原子
④ 一次 SQLite commit（assets / asset_tags / embedding_model_version）
⑤ 审计 commit
⑥ 末尾 ensure_scalar_indexes + optimize
```

**安全退出契约**：停止请求只在 **③~⑤ 全部完成后**（即一个完整原子单元）才允许生效；`checkpoint()` 放在单元边界。这样 L1 退出后库永远处于"完整或完全未开始"两种状态之一。

**L2 兜底（不可捕获中断）**：若硬杀落在 ③ 与 ④ 之间 → Lance 有新行、SQLite 版本标记未置位 → 下次 `ingest()` 的 `version_ok()` 判定为需修复，按 `vector_id` 幂等覆盖，配合 `cleanup_orphan_frames.py` / `resync_projection.py` / `reconcile.py` 自愈；SQLite WAL 保证已提交事务不丢、未提交事务回滚。这是系统既有机制，本方案**不新增 checkpoint 文件、不新增表/列、不改触发器**，符合"不改表结构/默认值"约束。

---

## 5. 逐脚本改造清单

| # | 对象 | 改造点（正常路径零变化） | 中断时的保证 |
|---|---|---|---|
| E1 | `scripts/ingest_all.py` | `script_guard()` 包 `main()`；`install()`；在 `for` 循环**每个文件/批边界** `checkpoint()`；注册 `embedder.unload()` 与统计打印；`--batch 16` 时检查点落在批边界 | 完成当前文件/批的 Lance 写 + commit 后退出；打印已处理数；不执行半截 optimize |
| E2 | `app/core/ingest.py` | 在 `ingest_batch()` 批边界复用同一 `checkpoint()`；`except ShutdownRequested: raise` 放在所有 `except Exception` **之前**；`_video_rows`/`_faces_video` 的 `finally: cap.release()` 保持 | 批不被撕开；正在解码的视频 `cap.release()` 必达 |
| E3 | `scripts/ingest.py` | `script_guard()` + `install()` + 循环边界检查点；保留 `with SessionLocal()`；S5/幂等快速路径改造同时进行 | `with` 回滚未提交事务；无信号时行为不变 |
| E4 | `scripts/ingest_faces.py` | 同 E1；注册 `fe.unload()`（若可用）；检查点在文件/批边界；`faces_of_video` 的 `cap.release()` 保持 | 视频解码中途退出仍释放句柄；`face_tbl.optimize()` 只在正常收尾执行 |
| E5 | `scripts/cluster_faces.py` + `app/core/face_cluster.py` | `script_guard()` + `install()`；`save_clusters` 的 SQLite commit 与 Lance 回写之间不设检查点（视为一个单元）；分块回写（`--batch 500`）时检查点在分块边界 | 中断后下一轮 sweep 全量重聚类覆盖，既有自愈语义不变 |
| E6 | `scripts/resync_projection.py` | `script_guard()` + 分块边界检查点（`--batch 500` 循环内）；末尾 `optimize`/`to_pandas()` 仅在正常路径 | 已修的漂移块保留，未修的下次 `--apply` 续修（幂等） |
| E7 | `scripts/rebuild_indexes.py` | `script_guard()`；**把"删索引 → 重建 → optimize"整体视为一个不可中断单元**（本脚本耗时短）；收尾钩子在异常/中断时调用 `ensure_scalar_indexes(tbl)` 补齐，避免留下索引缺失 | 索引集合最终完整；不触碰数据行 |
| E8 | `scripts/run_watcher.py` + `app/core/watcher.py` | `install()` 后 `WatchService.run()` 的 `except KeyboardInterrupt` 扩为 `(KeyboardInterrupt, ShutdownRequested)`；`q.get()` 循环与 `rescan()` / `maybe_optimize()` 边界加 `checkpoint()`；`stop()` 已有清理保留并纳入 `register_cleanup` | CTRL_CLOSE/SIGHUP/SIGTERM 也能走 `observer.stop()` + `annotator.stop()`；实时事件逐条语义不变（默认 `--batch 1`） |
| E9 | `scripts/sweep.bat` | 每个 `python ...` 调用后判断退出码：>=130 视为中断 → `call :log "[SHUTDOWN] 巡检被中断，终止后续步骤"` → `popd & exit /b <code>`；正常路径完全不变 | 中断后不再在"未收尾"的库上继续跑后续步骤 |
| E10 | `desktop_shell.py`（已落盘） | 增加 `install()` 捕获 CTRL_CLOSE/LOGOFF/SHUTDOWN：回调只 `set()` 停止标志，`finally: shutdown_server(proc)` 把 CTRL_BREAK → 8s → `taskkill` 的链路执行完；`--no-server` 模式不碰服务进程 | 终端 X / 关机时也能优雅关掉 uvicorn 子进程，走 lifespan 清理 |
| E11 | `app/main.py` / `app/core/vlm_worker.py` | **不改行为**，仅在统一收尾规范里说明：uvicorn 的信号 → `lifespan` 关闭段已覆盖 `stop_vlm_worker()` 与 `unload()`；可选把 `stop_vlm_worker()` 的 `cancel()` 改为"cancel + 短 await"，避免正在 `to_thread` 的标注任务被硬断（属服务侧增强，需单独审核） | 服务侧已有优雅退出，桌面壳复用它 |

---

## 6. 与批量化 / Q5 的交互（必须联动，否则会削弱安全性）

1. **`--batch 16` 的原子单元变大**：批内 16 张图的"准备 → 推理 → 1 次 Lance 写 → 1 次 SQLite commit"是一个单元，停止请求只在批边界生效。图片批通常 < 5 秒，Windows CTRL_CLOSE 宽限内可完成；
2. **视频批是例外**：一个视频 `--faces-video` 可能几十秒~数分钟，超过 5 秒宽限。方案约定：**视频不与其他文件混批**（`ingest_batch` 按媒体类型自然分块，视频批 `batch_size` 降级为 1），并让 `checkpoint()` 落在"单个视频完成"处；若宽限内完不成，系统强杀后由 L2 + 幂等重跑兜底，不承诺"及时完成当前视频"；
3. **`ThreadPoolExecutor` 并行准备**：退出时 `shutdown(wait=True, cancel_futures=False)` 等已提交任务收尾，避免回调线程与推理锁竞态；`embedder.unload()` 必须等所有推理任务结束后调用；
4. **Q5 节流的收尾点**：`rebuild_indexes.py` 的无条件 optimize 是"大批量入库后必有一次整理"的兜底，安全退出**不能把它节流掉或中断在半途**（中断时由 E7 的收尾钩子保证索引完整，optimize 本身不改行值）；
5. **崩溃安全文档中的 V6 崩溃模拟**与安全退出的验证矩阵合并执行，避免两套回归重复。

---

## 7. 验证矩阵（审核通过后按此验收）

| 编号 | 场景 | 判据 |
|---|---|---|
| S-V1 | `Ctrl+C`（Windows + Linux）在批边界 / 文件边界 / 视频解码中 / `optimize()` 中注入 | 走 L1：完成当前原子单元、`[SHUTDOWN]` 日志、退出码 130、资源释放（无残留 `VideoCapture` / 线程 / 显存）、无孤儿进程 |
| S-V2 | Windows 点「X」（用 `GenerateConsoleCtrlEvent(CTRL_CLOSE_EVENT, 0)` 或真实关闭窗口模拟） | 5 秒宽限内完成收尾；uvicorn 子进程收到 CTRL_BREAK 走 lifespan；无 `python.exe` 残留 |
| S-V3 | 关机/注销（`CTRL_SHUTDOWN/LOGOFF` 回调；POSIX 发 `SIGTERM`/`SIGHUP`） | 同 S-V1；退出码 143/145；`sweep.bat` 不再继续后续步骤 |
| S-V4 | 硬杀：`taskkill /F /T`、`kill -9` | 只验证 L2：`meta.db` WAL 可恢复、Lance 表可打开、`doctor.py` / `reconcile.py` 无不可修复项 |
| S-V5 | 中断后重跑（同参数、`--batch 16`） | 与一次性跑完的库做行值/检索结果快照对比（V1/V2/V3 口径）；已入库全 skip、`--force` 语义不变 |
| S-V6 | 幂等与自愈 | `resync_projection.py --apply`、`cleanup_orphan_frames.py`、`probe_media.py` 能收敛中间态；`embedding_model_version` 与向量存在性一致 |
| S-V7 | 搜索不变 | `tests/test_api.py`、`tests/test_search_step2.py`、`bench_search.py` 前后同组查询的 items/rrf_score/channels 一致 |
| S-V8 | 正常路径零变化 | 无中断信号时，各脚本 stdout、统计口径、退出码、耗时与现状一致（`--batch 1` 对照） |
| S-V9 | 桌面壳 | 窗口 X、终端 X、`--no-server` 三种退出路径，服务进程树均干净回收；`--no-server` 不误杀用户已有服务 |

---

## 8. 待你审核的决策点

1. **Windows 宽限 `grace`**：建议 **4 秒**（系统约 5 秒），回调只 set 标志并等待完成；超时后系统强杀由 L2 兜底。可选 2 / 4 / 自定义。
2. **视频批策略**：建议"视频批降级为 1、检查点落在单视频完成处"（推荐）；或"允许视频混批，但明确只靠 L2 兜底"。
3. **是否允许 E11 的服务侧小增强**（`stop_vlm_worker` cancel + 短 await）：建议单独审核，本轮不动服务代码。
4. **`sweep.bat` 中断退出码**：建议 ≥130 即终止后续步骤并原样透传退出码。
5. **统一模块位置**：建议 `app/core/graceful_exit.py`（与 `watcher.py`/`ingest.py` 同级，脚本与 watcher 共用），不新增任何数据文件/表/列。

> 另：本文与性能方案是**同一批修复的两个切面**，安全退出机制的检查点要随 `--batch` 编排一起实现，不建议分两次改 `app/core/ingest.py`，以免重复改动核心文件。
