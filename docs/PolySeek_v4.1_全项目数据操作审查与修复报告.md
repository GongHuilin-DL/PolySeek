# PolySeek v4.1 全项目数据操作审查与修复报告

> 审查日期：2026-12-31　审查范围：`app/` 全部业务代码、`scripts/` 全部运维/入库/清理脚本、
> `tools/verification/` 验证体系，以及上一轮交付的**路线 B 原地整理**全套内容。
> 硬约束（用户本轮明确）：**整理时对于本地原文件缺失（可能删除、移动、重命名等）的数据默认保留**；
> 同时维持路线 B 的 4 条约束（不影响已走完/未走完入库流程的数据、不影响入库/检索/其它功能、
> Ctrl+C / 点 X / 关机注销等异常中断不影响数据库）。

---

## 一、结论摘要

审查覆盖 175 个 `.py`（本轮修复后 176 个），逐条走查所有写路径（SQLite 事务、LanceDB
`merge_insert/delete/optimize/cleanup_old_versions/compact_files/drop_table`、磁盘 `unlink/rmtree`、
触发器置位、投影同步、看门狗补扫、批量审批、入库替换语义），共确认 **13 个问题**，全部已修复：

| 类别 | 数量 | 代表问题 |
|---|---:|---|
| 数据丢失 / 事务顺序 | 4 | 视频重入库"先删旧帧后算"、删除时文件先于 commit、commit 失败无向量补偿、看门狗补扫默认自动删除 |
| 投影漂移（检索漏召回） | 3 | `approve_all_ai` 触发器读回失败、人脸表投影未同步、多处单表 propagator |
| 违反"原文件缺失默认保留" | 3 | `probe_media --purge`、`cleanup_orphan_assets` 交互即删、`reingest_videos` 缺失文件处理 |
| 大库内存/隔离/兼容性 | 3 | `to_pandas()` 全表拉 768 维向量、报告硬编码 `data/`、破坏性脚本无确认、旧 SDK `table_names()` |

**默认行为变化（重要，均已显式化）**：

| 命令 | 修复前 | 修复后 |
|---|---|---|
| `python scripts/run_watcher.py` | 补扫默认自动删除"疑似已删"资产 | **默认只补入库、原文件缺失一律保留**；需 `--rescan-delete` 显式开启，且仍需逐条 stat 复核 |
| `python scripts/cleanup_orphan_assets.py` | 交互输入 `yes` 即删 | **默认只读预览**；需显式 `--apply` |
| `python scripts/probe_media.py --purge` | 把"文件不存在"一并清除 | **只清理解码损坏但文件仍存在**的资产；需 `--purge-missing` 才碰缺失文件资产 |
| `python scripts/fix_face_vectors.py` | 直接 `drop_table` + `rmtree` | **默认预览**；需 `--apply` + 输入 `yes`，物理清理另需 `--purge-physical` |
| `python scripts/compact_lancedb.py --step inspect` | `ensure_*_table` 可能建表 | **只读 `open_table`**；绝不建表/改 schema；`--check-files` 只做只读统计 |

数据库 schema、向量表结构、触发器、既有 API、CLI 绝大多数默认参数一字未改；
新增运行态文件仅 `MS_DATA_DIR/compact_state.json` 与 `compact_reports/`（均在 `MS_DATA_DIR` 下、不进 `lancedb/`）。

---

## 二、逐项问题、根因与修复

### B1 `approve_all_ai.py`：批量批准后资产检索不到（严重，真实复现）

**复现**（真实 SQLite + 真 LanceDB）：`annotate_vlm.do_apply` 的建议写入顺序是
`description` 先、`tag` 后；`approve_all_ai` 循环处理时，`description` 分支先把 `Asset` 载入
identity map（此时 `is_searchable=0`），随后 `tag` 分支触发 `trg_asset_tags_ai` 在**数据库层**
把 `is_searchable` 置 1。`SessionLocal` 为 `expire_on_commit=False`，`s.commit()` 后 `s.get()`
命中旧缓存对象 → 投影目标值仍是 `False` → `media_vectors.is_searchable=False`，
而 SQLite 为 `True`。检索 `base_where` 恒含 `is_searchable = true`，资产永久漏召回。

实测输出：`CAPTURED {"a1": {"tags": ["cat"], ..., "is_searchable": false}}`，
最终 `sqlite=True, media=False, tags=['cat']`。

**修复**：`s.commit()` 后 `s.expire_all()`，让后续读取从数据库重新加载触发器置位后的真实值；
并补注释固化根因。验证：`CAPTURED ... is_searchable: true`，media/face 两表均 `True` + `tags=['cat']`。

### B2 人脸表投影长期漂移（严重）

`sync_projection` / `sync_projections` 只作用于 `media_vectors`。检索的 `base_where` 与
人脸 F 通道同样受 `is_searchable`/`tags` 约束：批准标签后 `face_vectors` 保持旧值
（漏召回），`soft` 隐藏后虽 `__sync_hidden_projection` 已处理两表，但其它路径仍单表。

**修复**：在 `app/infra/lancedb_client.py` 新增 `sync_projection_all(media_tbl, face_tbl, ...)` 与
`sync_projections_all(...)`（逐表复用原函数、独立分块与漂移检测，`face_tbl=None` 精确退化为原行为）；
接入 `approve_all_ai.py`、`app/core/ingest.py`（逐资产 skip 分支 + 批量 `proj_updates`）、
`app/modules/annotation/service.py::build_index_propagator`、`app/modules/admin/router.py`、
`app/core/watcher.py::AnnotationWorker`、`scripts/run_watcher.py`、
`app/workers/bootstrap.py`、`scripts/repair_searchable.py`、`scripts/resync_projection.py`。

### B3 投影回写全量对账只覆盖 media 表

`resync_projection.py` 原本只对 `media_vectors` 做漂移检测/回写，且末尾 `optimize` 只做一张表。
**修复**：抽出 `_resync_table(tbl, label, ...)` 对两张表分别跑（只读 6 个标量列，向量原样回写），
`--apply` 后对两张表分别 `maybe_optimize`。**脚本不 stat 本地原文件、不删任何行**。

### B4 `delete_asset`：不可逆文件删除早于 SQLite commit，且无向量补偿（严重）

原实现顺序：`media_tbl.delete` → `face_tbl.delete` → `p.unlink()`（删磁盘文件）→ `s.delete(a)` →
`s.commit()`。一旦 commit 失败（FK、磁盘、锁），SQLite 回滚而向量与磁盘文件已永久消失。

**修复**：① 向量删除前 `_backup_vector_rows()` 备份两表完整行；② commit 失败
`_restore_vector_rows()` 补偿写回后再抛异常；③ `file_to_unlink` 只登记路径，**在
`s.commit()` 成功之后**才 `unlink()`；删不掉只留孤儿文件，不破坏 DB/向量一致性。
`pytest tests/test_admin.py` 4 项全绿（含 `test_index_file_removes_all_and_audits`）。

### B5 看门狗补扫默认自动删除，违反"原文件缺失默认保留"（严重）

`WatchService(rescan_delete=True)` 默认开启；`rescan()` 把"扫描差集 `known-found`"直接
提交 `delete` 事件。移动/重命名过程中、junction 未覆盖、扫描 `max_depth`/扩展名限制、
外置盘临时掉线都会造成"扫不到但文件仍在" → 误删资产（还可能连带删磁盘文件，默认
`delete_policy="index_file"`）。

**修复**：默认改为 `rescan_delete=False`；`run_watcher.py` 改为需显式 `--rescan-delete`
（`--no-rescan-delete` 保留为兼容参数）；即便显式开启，也新增 **`stat_confirmed` 逐条
`Path(...).is_file()` 复核**，只有"扫描差集 ∩ stat 确认不存在"才提交删除；stat 本身异常按保留处理；
原有"空扫描不删 / 数量上限"护栏保留并对 `stat_confirmed` 生效。

### B6 `probe_media.py --purge` 把"文件不存在"当成损坏资产清除

**修复**：定义 `MISSING_REASON="文件不存在"`；`--purge` 候选默认排除该原因，仅清理
"文件仍存在但解码损坏"的资产；需 `--purge-missing` 才纳入。同时：报告输出改为
`<MS_DATA_DIR>/eval/bad_media.json`（隔离目录，不再硬编码 `data/`）、双表向量清理、
先提交 SQLite 级联删除再删向量、走 `script_guard()`、磁盘文件永不删除。

### B7 `cleanup_orphan_assets.py` 交互即删、且漏删向量行

**修复**：默认只读预览（打印前 10 条 + "默认保留"声明），需显式 `--apply`；
`--apply` 时同步删 `media_vectors` 与 `face_vectors`，避免 F 通道幽灵人脸；先 SQLite commit
再做不可逆向量删除；走 `script_guard()`。

### B8 `reingest_videos.py` 先删旧帧后抽帧（数据丢失）

原 `process_video` 第 3 步就 `tbl.delete(f"asset_id = ...")`，第 4 步 `cv2.VideoCapture`
打不开（或文件在处理间被移走）直接 `return 0` → **已有向量被清空**。

**修复**：开头 `is_file()` 检查，缺失直接跳过且保留已有向量；删除旧行移到 `rows` 全部算完
且非空之后（与 `app/core/ingest.py::_video_rows` 同款"先算完再删旧行"）；无帧则保留原行；
`main` 走 `script_guard()`，视频边界 `checkpoint`。

### B9 清理类脚本只删 media 表 / 整表拉向量

- `dedup_assets.py`：原 `tbl.to_pandas().groupby("asset_id")` 把 768 维向量全表读入内存；
  改为只读 `["asset_id"]` 列 `Counter` 计数；双表删除、先 commit 再删向量、`script_guard()`。
- `cleanup_orphan_frames.py`：原 `to_pandas()` 全表 + 每个孤儿一次全表 `df[...]`；
  改为只读 1 列计数、逐孤儿 1 次 `tbl.delete`、交互确认容错、`script_guard()`。
- `cleanup_orphan_frames.py` / `dedup_assets.py` / `probe_media.py` / `cleanup_orphan_assets.py`
  统一补齐两表向量清理，避免只删一半留下可召回的幽灵数据。

### B10 破坏性"重置"工具缺确认、API 不兼容

- `fix_face_vectors.py`：`db.table_names()` 在 0.41.0 系列可能不可用 → 改用项目兼容
  `list_table_names(db)`；默认预览、需 `--apply` + 输入 `yes`；`shutil.rmtree` 改为仅在
  `--purge-physical` 且严格限定 `<data_dir>/lancedb/face_vectors.lance` 直接子目录时执行；
  走 `script_guard()` / checkpoint。
- `force_reset_face_vectors.py`：路径收敛到 `settings.lancedb_dir`，只删该目录直接子目录、
  名字含 `face` 的项；确认输入容错；`script_guard()` + checkpoint。
- 两者均明确声明：不触碰 `assets`/标签/建议/`media_vectors`，本地原文件缺失数据默认保留。

### B11 worker / 管理端 propagator 单表

`app/workers/bootstrap.py` 原 `build_index_propagator(SessionLocal, tbl)`，
**修复**为传入 `ftbl`；`app/modules/admin/router.py::get_annotation_service`、
`app/core/watcher.py::AnnotationWorker`、`scripts/run_watcher.py` 同步注入。
`AnnotationService` 的 propagator 用**新 session** 读取，天然拿到触发器置位后的真实值，无 B1 缓存问题。

### B12 `repair_searchable.py` 只同步 media 表

**修复**：`sync_projection_all(tbl, ftbl, ...)`；保留"只处理文件真实存在的资产"（缺失跳过即保留）
语义；补 `script_guard()`。

### B13 原地整理脚本自身复核与加固（含上一轮交付物）

上一轮四步顺序 `cleanup → compact → reclaim → verify` 经真实链路复测仍成立
（首次 cleanup `data_files_removed=0`，reclaim 才回收 compact 后的旧 data files）。本轮针对
"原文件缺失默认保留"与"不影响数据库"再做加固：

- **只读打开表**：`ensure_media_table/ensure_face_table` 会从 import 中移除，改为
  `_open_table(db, name)`（`list_table_names` + `db.open_table`），**整理脚本绝不建表/改 schema**；
- **绝不删除任何行**：AST 校验脚本内无任何 `.delete()` 调用；只做 `cleanup_old_versions(0)`
  与 `compact_files()`，仍不设 `delete_unverified=True`；
- **新增 `missing_file_stats()`**：只读统计本地原文件缺失的资产数与样例，写进 `inspect.json`
  的 `missing_file_stats`；`local_file_policy` 明确声明"一律保留、绝不用于删除"；
  `--check-files` 才做该只读统计（默认连 stat 都不做）；
- `inspect` 打印保留声明；`fingerprint/verify/one_table/write_step` 全部改用只读打开；
- 原 4 条安全保证不变：原子 manifest、`script_guard` 4 秒宽限、三处 checkpoint、显式
  `--i-have-stopped-all-writers`、psutil 进程扫描、compact 前空闲 ≥2 GB 护栏、幂等状态文件。

---

## 三、全局数据操作约定（已固化到代码与验证）

1. **本地原文件缺失默认保留**：删除/移动/重命名/外置盘临时掉线都不构成删除依据；
   任何自动删除必须同时满足「显式开关」+「逐条 stat 复核」+「数量上限」+「空扫描保护」。
2. **双表一致性**：`media_vectors` 与 `face_vectors` 共享同一份 SQLite 权威投影
   （`tags / duration / has_mosaic / is_searchable`），任何投影写入/删除都作用于两张表。
3. **事务顺序**：SQLite commit → 不可逆磁盘文件删除；向量删除备份 + commit 失败补偿；
   重算类替换一律"新数据全部算完再删旧行"。
4. **原地整理只做物理整理**：不写行值、不 stat 原文件用于删除、不建表、不改索引集合、
   不动 `MS_DATA_DIR` 之外的任何文件。

---

## 四、验证记录（全部可重复运行）

| 验证 | 结果 |
|---|---|
| `python -m pytest -q` | **87 passed, 2 skipped** |
| `tools/verification/verify_continue.py` | **47 / 47**（串联 10 套回归，含新增 `verify_compact_plan.py`、`verify_data_safety.py`） |
| `tools/verification/verify_data_safety.py`（本轮新增） | **97 / 97**（静态契约 + 真 SQLite/真 LanceDB 功能验证） |
| `tools/verification/verify_compact_plan.py` | **42 / 42** |
| `tools/verification/verify_similarity_stage0.py` | **84 / 84** |
| `compact_lancedb.py --step all --i-have-stopped-all-writers` 端到端 | `fragments 30 → 1`；`verify` **29 / 29**（含 face_vectors 指纹） |
| 幂等重跑 | `cleanup/compact/reclaim` 全部登记跳过，`verify` 仍 29/29 |
| 中断模拟（SIGTERM） | `rows=120, versions=1, fragments=1`，检索接口可用 |
| 未确认停写入 | 写操作被拒绝（退出码 2） |
| 原文件缺失保留真库验证 | `cleanup_orphan_assets` 预览 → 2 资产/1 建议/两表各 2 行全保留；`probe_media --purge` → 仅清理解码损坏资产，"gone" 资产及其建议/两表向量行全部保留，磁盘损坏文件未删 |
| `approve_all_ai` 真库验证 | `sqlite=media=face=True, tags=['cat']`（B1/B2 修复生效） |
| GBK 模拟（`PYTHONIOENCODING=gbk`） | `verify_llm_frontend.py` / `verify_audit_round.py` / `verify_data_safety.py` 退出码 0 |
| Windows `stdout=None` 环境模拟 | `verify_data_safety.py` **97 / 97**（见第七节）；`verify_continue.py` 中该套退出码 0 |
| Windows `ReadError 10053`（用户实测复现 + mock 模拟） | `verify_continue.py` **47 / 47**，含「404 错误含 HTTP 状态与响应体」（见第八节） |
| 全项目 `.py` 编译 / SyntaxWarning 扫描 | 176 个，0 失败、0 告警（附带清理 `scripts/mine_visual_tags_v2.py` 模块注释中的 `H:\project` 非法转义） |

---

## 五、行为变化与操作提示

1. 若你确实需要看门狗自动清理已删除资产，命令改为
   `python scripts/run_watcher.py ... --rescan-delete`（仍会逐条 stat 复核，且受
   `--rescan-delete-limit` 限制）；其它场景一律保留。
2. 清理僵尸资产：`python scripts/cleanup_orphan_assets.py --apply`；
   只预览用不带参数的版本。`probe_media.py` 需显式 `--purge-missing` 才会清理缺失文件路径的记录。
3. 原地整理新增只读统计：`python scripts/compact_lancedb.py --step inspect --check-files`，
   结果在 `%MS_DATA_DIR%\compact_reports\inspect.json` 的 `missing_file_stats`，**仅报告不删除**。
4. 路线 B 四步命令不变（见《PolySeek_v4.1_原地整理路线B_操作流程与性能评估.md》），
   整理前后仍用 `--step fingerprint` / `--step verify` 做等价性比对，
   性能评估仍用 `stage0_lance_baseline.py --full --repeat 2` + `compare_compact.py`。

---

## 六、交付物

- `PolySeek完整项目.zip`：修复后的完整项目（含 `docs/实施与审核/` 归档文档、
  `scripts/compact_lancedb.py`、`tools/verification/verify_data_safety.py` 等全部新增/修改文件）；
- `PolySeek_v4_补充交付物.zip`：三份 v4 操作手册 + 全部阶段 0/路线 B/本报告文档 + 调研附件；
- 本报告 `PolySeek_v4.1_全项目数据操作审查与修复报告.md`（已归档到 `docs/实施与审核/`）。

**风险边界（诚实说明）**：本轮未做数据备份，所有修复都遵循"默认保留、显式删除、
原子提交、可中断恢复"；`cleanup_old_versions(0)` 仍要求整理期间彻底停写入
（`--i-have-stopped-all-writers` 护栏不变）。已删除的旧版本文件不可逆，但当前版本数据
在任意中断点都可读可写，这与路线 B 的安全保证一致。

---

## 七、复测反馈修复：验证脚本在 Windows 上的 `stdout=None` 崩溃

**反馈**：在 `H:\project\media-search` Windows 环境跑 `verify_continue.py` 时，
`verify_data_safety.py` 第 187 行报
`TypeError: unsupported operand type(s) for +: 'NoneType' and 'str'`，
由 `(r.stdout + r.stderr)[-300:]` 触发 —— `CompletedProcess.stdout` 在该环境下为 `None`。
这是**验证脚本自身**的跨平台缺陷，产品代码与数据安全逻辑未受影响；
但会导致门禁跑不完，因此一并修掉。

**根因**：脚本假设 `subprocess.run(capture_output=True, text=True)` 必定返回 `str` 类型的
`stdout`/`stderr`。Windows 中文系统（cp936/GBK 控制台、conda 激活、
`PYTHONIOENCODING` 继承、子进程被 `script_guard` 接管控制台等）下，
捕获可能未生效而得到 `None`，或 `text=True` 未生效而得到 `bytes`，甚至因 locale 解码
中文输出触发 `UnicodeDecodeError`。脚本里有 6 处裸拼接、2 处直接对 `r.stdout` 做
`in` / `.strip()` 判断。

**修复**（`tools/verification/verify_data_safety.py`）：

1. 新增 `_as_text(x)`：`None` → `""`、`bytes` → UTF-8 `errors="replace"` 解码、其余 `str(x)`；
2. 新增 `run_sub(argv, env)`：统一显式 `stdout=subprocess.PIPE, stderr=subprocess.PIPE` +
   `text=True, encoding="utf-8", errors="replace"`，返回 `(returncode, out)`，
   `out` 永远保证是 `str`；对 `TypeError` 做两级降级（去掉 `encoding/errors` → 去掉
   `stdout/stderr`），保证命令至少能执行、绝不崩溃；
3. 全部 9 处子进程调用改用 `run_sub`，detail 一律用 `out[-N:]`；
4. "预览含『默认保留』声明"在捕获不到输出时**不跳过、不误报**，改为检查脚本源码确实
   包含该文案；真实保留语义仍由紧随其后的 `state()` 全量数据断言保证；
5. `d2` 场景的探针结果改由子进程写入 `_probe_result.json`、父进程读文件，
   彻底摆脱对 stdout 捕获的依赖（这是最关键的：即使捕获完全失效，
   BUG-A/BUG-B 的双表投影功能验证依然真实执行）；
6. 新增第 7 节 8 项回归检查：契约上禁止再次出现裸拼接 / 直接 `in r.stdout`，
   并自测 `_as_text(None/bytes/str)` 与 `run_sub` 返回类型，验证项 89 → **97**。

**验证**：正常环境、GBK 模拟、以及用 `sitecustomize` 注入"所有 `subprocess.run`
返回 `stdout=None`"的极端模拟，三种情况下 `verify_data_safety.py` 均 **97 / 97**、退出码 0；
`verify_continue.py` 在正常 / GBK 环境 **47 / 47**，在 `stdout=None` 模拟下
`verify_data_safety.py 退出码 0` 一项亦为 OK。

> 说明：极端"全局 stdout=None"模拟下 `verify_continue.py` 里 `verify_audit_round.py` 的
> `node` 真实执行 `escHtml` 检查会因拿不到 node 输出而失败——该模拟超出了本次反馈的
> 实际现象（反馈中其它 9 套均通过），且属验证工具依赖外部 `node` 输出的固有限制，
> 不是产品代码缺陷，故未弱化该项真实功能检查。

---

## 八、复测反馈修复：Windows 上 `ReadError [WinError 10053]` 吞掉 404

**反馈**：用户在 `H:\project\media-search`（animatediff 环境）跑 `verify_continue.py`，
42 通过 / 1 失败：

```
FAIL 404 错误含 HTTP 状态与响应体 --
{'ok': False, 'error': 'ReadError: [WinError 10053] 你的主机中的软件中止了一个已建立的连接。'}
```

其余第 1、2、4、5、6 节（含 10 套串联回归）全部 OK。

**根因**：`verify_continue.py` 第 3 节的测试桩 `http.server.BaseHTTPRequestHandler`
沿用默认 `HTTP/1.0`，`do_POST` 只 `send_response(404)` + `end_headers()` 就写 body，
**没有 `Content-Length`**，服务端写完立刻关闭 socket。httpx 的 `pull_model` 用
`httpx.stream(...).iter_bytes()` 按 EOF 判定响应结束：Linux 上是干净 EOF（沙盒全绿），
Windows 上尚未读完就遇到本机 TCP 中止 → `WSAECONNABORTED (10053)` → `httpx.ReadError`，
真实的 `HTTP 404` 与响应体 `{"error":"model not found"}` 一起被吞掉。
这是**测试桩的跨平台缺陷 + 产品侧对连接异常缺少可读兜底**，与数据库/数据整理逻辑无关。

**修复（双保险）**：

1. 测试桩改为规范响应：`protocol_version = "HTTP/1.1"` + `Content-Type` +
   `Content-Length` + `Connection: close`，显式 `wfile.flush()`、`close_connection=True`；
   TCPServer 加 `allow_reuse_address` / `daemon_threads`。客户端按长度精确读取，
   不再依赖 EOF，Windows 上能完整拿到 404 与响应体。
2. 产品代码 `app/core/llm_manager.py::pull_model` 增加 `except httpx.HTTPError` 兜底：
   把 `body`、`resp` 提到 `try` 外；连接被中止时若响应头已读到，用
   `HTTP {status}: {已读片段}` 返回（**状态码与响应片段都不丢**）；若完全没读到
   响应头，返回 `拉取失败（provider/model @ base）：{异常类型}: {异常}`，
   不再把裸 `ReadError: [WinError 10053]` 当作唯一产物。其余异常分支不变。
3. 第 3 节新增 3 项验证：mock `httpx.stream` 直接抛 `ReadError` 时错误可读且不含裸堆栈；
   构造"响应头 404 已到、读 body 途中 10053"的 `_BrokenStream`，断言仍返回 `HTTP 404`
   与已读片段；契约检查确保兜底分支与 `getattr(resp, "status_code", None)` 留在源码里。
   `verify_continue.py` 验证项 43 → **46**。

**验证**：正常环境 / GBK 模拟 `verify_continue.py` 均 **47 / 47**（第 3 节 7 项全 OK，
含原先失败的「404 错误含 HTTP 状态与响应体」）；`verify_data_safety.py` **97 / 97**
（含 `stdout=None` 极端模拟）；`pytest` 87 passed / 2 skipped；176 个 `.py` 编译 0 失败。

> 说明：沙盒为 Linux，无法自然产生 Windows 的 10053，故用 mock 精确复现
> 「响应头已到、读 body 途中连接中止」的时序来验证产品侧兜底；而测试桩的
> HTTP/1.1 + Content-Length 修复则保证用户 Windows 环境走的是正常 404 路径，
> 两者叠加后该失败项不会再出现。**本次改动不涉及任何数据库、向量表、整理脚本或
> "原文件缺失默认保留"策略**，数据安全护栏一字未动。
