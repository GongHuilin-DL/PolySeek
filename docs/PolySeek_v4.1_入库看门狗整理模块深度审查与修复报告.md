# PolySeek v4.1 入库全流程 / 看门狗 / 数据库整理清理模块深度审查与修复报告

> 本轮要求：仔细审查项目所有代码逻辑，特别是与数据操作相关的功能与逻辑，必须非常严谨；
> 重点覆盖**入库全流程、看门狗、数据库整理/清理**三大块；
> **整理时对于本地原文件缺失（可能删除、移动、重命名等）的数据默认保留**；
> 发现 bug 就修复，最后给出修复报告和打包项目。

---

## 一、审查范围与方法

### 1.1 范围

全项目 **178 个 `.py`**，逐文件定位所有写路径与破坏性调用
（`upsert_rows` / `merge_insert` / `.delete(` / `unlink` / `shutil.rmtree` /
`drop_table` / `drop_index` / `cleanup_old_versions` / `compact_files` /
`optimize(` / `delete_unverified` / SQLite `s.delete` / `s.commit` /
`query(...).delete()` / FK 级联 / 触发器置位 / 投影同步）。

重点模块与规模：

| 模块 | 文件 | 行数 |
|---|---|---|
| 入库核心 | `app/core/ingest.py` | 881 |
| 看门狗 | `app/core/watcher.py` / `scripts/run_watcher.py` | 568 / 155 |
| 文件发现与对账 | `app/core/fs_walk.py` / `app/core/fs_reconcile.py` / `scripts/reconcile.py` | 208 / 202 / 328 |
| LanceDB 客户端 | `app/infra/lancedb_client.py` | 530 |
| 原地整理 | `scripts/compact_lancedb.py` | 652 |
| 入库脚本 | `scripts/ingest_all.py` / `ingest_faces.py` / `ingest_videos.py` / `reingest_videos.py` / `ingest.py` | 244 / 389 / 222 / 175 / 149 |
| 清理运维 | `cleanup_orphan_assets.py` / `cleanup_orphan_frames.py` / `dedup_assets.py` / `probe_media.py` / `purge_assets_by_path.py` / `repair_searchable.py` / `resync_projection.py` / `rebuild_indexes.py` / `approve_all_ai.py` / `cluster_faces.py` / `app/core/face_cluster.py` | — |
| 管理端删除 | `app/modules/admin/service.py` | 141 |
| 事务与约束 | `app/infra/db.py` / `models.py` / `triggers.py` / `app/core/graceful_exit.py` | 15 / 100 / 37 / 266 |

### 1.2 方法

1. **静态走查**：所有写路径画成「SQLite 事务 / Lance 版本 / 磁盘文件」三系统时序图，
   找跨系统不一致窗口与静默吞异常点；
2. **真库复现**：临时 SQLite + 真 LanceDB（lancedb 0.42.1 / pylance 15.0.0）构造
   故障场景，先证明旧行为有问题，再证明修复生效；
3. **契约固化**：每个修复点写成 AST / 源码级契约检查，防止后续重构回退；
4. **全量回归**：`pytest`、`verify_continue.py` 串联 12 套、GBK 模拟、全量编译。

---

## 二、发现并修复的 6 个 bug

### Bug 1：在线回收的 fragment 判据会枚举全部版本（性能＋可用性）

**位置**：`app/infra/lancedb_client.py::_fragment_count`

**根因**：用 `tbl.list_versions()` 枚举**全部版本**后取 `[-1]` 的 metadata。
在 `data-a` 的 `223726` 个版本上，这等于把上一轮 `compact_lancedb.py::inspect`
「跑几小时的元数据风暴」搬进了**每个批边界、每张表**——启用
`--reclaim-every` 反而会让入库彻底卡死，且两张表 × 每批触发。

**修复**：与 `scripts/compact_lancedb.py::_frag` 同口径，改用
`LanceDataset.get_version()`（无参，只读当前 manifest，O(1)）；
旧 SDK 无该方法时回退 `list_versions()`。兼容 metadata 值为字符串
（`'3'`）与数值两种形态。真库实测
`get_version()["metadata"] == list_versions()[-1]["metadata"]` 逐字一致。

**验证**：`verify_ingest_review.py` 契约 2 项 + 真库 `FRAG_EQUAL True 12`；
`verify_ingest_disk.py` 81 项全绿。

---

### Bug 2：看门狗的全部审计日志被静默丢弃

**位置**：`app/core/ingest.py::_audit` / `audit_many`，
`app/core/watcher.py` 构造 `MediaIngestor(..., source="watcher")`

**根因**：`AuditLog.__table_args__` 有硬约束
`CHECK(source IN ('web','api','cli','worker'))`，而 watchdog 传的 source 是
`"watcher"`。每条审计都 `IntegrityError`，又被 `_audit()` 的
`try/except → logger.debug` 吞掉——**看门狗的入库/移动/删除审计一条都不落库**，
且不留任何可见错误。真 SQLite 复现：

```
source='cli': OK
source='watcher': FAIL IntegrityError: CHECK constraint failed: source IN ('web','api','cli','worker')
```

**修复**（`app/infra/models.py`）：新增 `AUDIT_SOURCES` 常量与
`normalize_audit_source(v)`；CHECK 约束改由同一常量生成（**生成的 schema 字符串
与原值逐字相同**，不改表结构）；`_audit` 与 `audit_many` 写入前归一化，
未知/缺省来源收敛为 `worker`。不改任何既有合法值。

**验证**：真库子进程写 4 条（`watcher` ×3 + `cli` ×1）→ **4 条全部落库**，
`watcher` 归一化为 `worker`，`cli` 保持 `cli`。

---

### Bug 3：清理脚本「先 commit 再删向量且吞掉失败」，留下不可自愈的单向漂移

**位置**：`scripts/cleanup_orphan_assets.py`、`scripts/probe_media.py`、
`scripts/dedup_assets.py`

**根因**：三处都是
```
s.delete(...) ; s.commit()          # SQLite 记录已不可恢复地删掉
for t in (tbl, ftbl):
    try: delete_where_in(...)
    except Exception: 逐条 delete，内层再 except → print [WARN] 吞掉
```
一旦 Lance 删除失败（磁盘满 / 表被占用 / 旧 SDK 能力缺失），
**SQLite 已删、向量仍在**——`face_vectors` 的 `is_searchable`/`tags` 会继续让
F 通道召回幽灵人脸，且因为 DB 记录没了，重跑脚本无法自愈。
`compact_lancedb.py` 的 `verify` 也会把它当成"本来就该有的行"。

**修复**：在 `lancedb_client.py` 新增公共一致性协议
`purge_vectors_for_assets(tbls, asset_ids)` + `restore_purged_vectors(backup)`：

```
备份两表完整行（含向量）→ 分块 IN 删 → SQLite 级联删并 commit
                                  ↘ commit 失败 → restore_purged_vectors 补偿写回
```
- 删向量**在 commit 之前**，失败即上抛、绝不静默吞掉，SQLite 不提交；
- 分块删除中途失败时，护栏内部先把**已删的行**全部写回再上抛，杜绝"删了一半"；
- 只按 `asset_id` 匹配，**不 stat 本地原文件、不删任何 SQLite 行、不动磁盘文件**。

三个脚本全部改为该协议。与 `app/modules/admin/service.py::delete_asset`
已有的"备份→删向量→commit→补偿"口径统一。

**验证**：真库 `purge` 后两表各 9 行、备份含两表各 3 行、`restore` 后各 12 行
且 768 维向量字节完整；`cleanup_orphan_assets.py --apply` 端到端：
默认预览 6 个资产 / 两表各 6 行不动，apply 后 DB 4 个 / 两表各 4 行同步下降，
**磁盘文件一个没删**。

---

### Bug 4：`dedup_assets.py` 会丢掉重复资产上的标注成果

**位置**：`scripts/dedup_assets.py`

**根因**：重复组按「有向量 > 有 file_hash > 创建最早」保留一条，其余直接
级联删 `asset_tags` / `faces` / `annotation_suggestions` / `asset_relations`。
但重复资产**常常正是"未走完入库流程"的标注成果载体**：已批准的标签、
描述建议、关系可能全在被删的那条上。用户环境大量数据只执行到
`ingest_all.py ... --faces --faces-video`，后续流程还没补，这个风险尤其高。

**修复**：新增 `merge_asset_metadata(s, keep_id, rest_ids)`，在删之前迁移：

| 数据 | 处理 |
|---|---|
| `asset_tags` | keep 已有同 `tag_id` 跳过，否则原样插入（保留 `source`/`confidence`） |
| `annotation_suggestions` | 直接改 `asset_id`（主键独立，无冲突），proposed/approved 状态原样保留 |
| `asset_relations` | `from_id`/`to_id` 中的 rest 改指向 keep；跳过自环与主键冲突（先删后插 + flush） |
| `faces` | **不迁移**：`face_id` 即 `vector_id`，对应将被删的 `face_vectors` 行，迁过去反而制造双系统不一致 |

commit 后再对保留资产做 `sync_projections_all` 投影同步
（迁移标签会触发 `is_searchable` 置 1，必须同步到两张向量表）。

**验证**：构造「keep 有向量无标注 / dup 无向量但有标签 + 建议」的重复组，
`--apply` 后：只剩 `keep`、`important` 标签迁到 keep、`s1` 建议迁到 keep、
`keep.is_searchable=True`、`media_vectors` 仍 1 行。

---

### Bug 5：删旧行失败被吞掉后仍写新行 → 重复/幽灵向量

**位置**：`app/core/ingest.py`

| 函数 | 旧行为 |
|---|---|
| `_video_rows` | `try: tbl.delete(...) except Exception: pass` 后直接 `upsert_rows(rows)` |
| `_replace_face_rows` | `except: logger.warning` 后仍 `upsert_rows` |
| `_ingest_chunk_fast::_del_old` | 批量删失败回退逐条，逐条再失败只 `logger.warning`，继续写 `media_rows`/`face_rows` |

**后果**：旧帧/旧人脸行还在时写入新行 → 同一资产两套帧、F 通道重复召回幽灵人脸；
随后 SQLite 事务回滚，重跑因幂等快速路径 skip，**不可自愈**。

**修复**：
- 三处删除失败一律抛 `RuntimeError("...（已保留旧数据）...")`，绝不继续写新行；
- `_del_old` 改用带备份补偿的 `purge_vectors_for_assets`，回退逐条路径也带
  局部备份，失败时 `restore_purged_vectors` 再抛，杜绝"删了一半"；
- 异常冒泡到 `ingest()` 的 `except Exception → s.rollback()`（返回 `Outcome("error")`），
  或 `_ingest_chunk` 回退现有逐文件 `ingest()`；此时新行尚未写入，**旧数据原样保留**，
  下次重跑覆盖。

**验证**：注入 `BadTbl.delete()` 抛 `OSError("disk full")` → 抛 RuntimeError
且 `merge_insert` 从未被调用（`AssertionError("不应写新行")` 未触发）。

---

### Bug 6：人脸身份聚类在子集调用时会清空历史 `person_id` 并重写整表

**位置**：`app/core/face_cluster.py::save_clusters`

**根因**：
```
ids = [r["vector_id"] for r in tbl.to_lance().to_table(columns=["vector_id"]).to_pylist()]
for r in rows:
    r["person_id"] = face_to_person.get(r["vector_id"])   # 表内其余行 → None
upsert_rows(tbl, rows)                                    # 无条件全表写
```
遍历的是**表内全部** vector_id，对每行取 `face_to_person.get(...)`。
一旦传入聚类子集（增量/限定范围），未参与聚类的历史身份被写成 `None`，
SQLite `faces.person_id` 与 Lance 投影分叉；8 万行会无条件重写整表（含 512 维向量），
每批一个新 version/fragment，额外磁盘占用巨大。

**修复**：
- `ids = [v for v in face_to_person if v in existing]`，只处理本次映射覆盖
  且确实存在于表中的行，绝不碰无关行；
- 加漂移检测 `if r.get("person_id") == want: continue`，只回写变更行。

**验证**：4 行历史 `person_old`，只传 `{"f0": "person_new"}` →
仅 **1 行变更**，`f1..f3` 全部保持 `person_old`。
（验证脚本同时修正了一处认知点：`LanceTable` 句柄缓存版本，必须重新
`connect()/open_table` 才能读到写回结果——与 `compact_lancedb._one_table`
"重新打开表确保拿到新 manifest" 是同一已知点。）

---

## 三、额外加固（非 bug，但属"非常严谨"要求）

1. **`purge_vectors_for_assets` 删除阶段原子性**：分块 `IN` 删除可能前几批成功、
   后一批失败；现在异常时先 `restore_purged_vectors(backup)` 恢复本表及之前各表
   已删的行，再上抛。
2. **`delete_where_in` 列名白名单**（既有）：只允许 `asset_id`/`vector_id`，
   杜绝谓词注入；`sql_lit` 单引号加倍；IN 不支持时先探测再回退，
   避免把"磁盘满"误判成语法问题后重试 500 次。
3. **`_fragment_count` O(1)**（Bug 1）同时惠及 `reclaim_old_versions` 的
   分级判据与 `maybe_reclaim` 的时间窗节流，整套在线回收在 22 万版本库上
   不再有元数据风暴。
4. **验证脚本 stub 同步**：`verify_round.py` / `verify_e2e.py` 的
   `app.infra.models` stub 补 `normalize_audit_source` / `AUDIT_SOURCES`，
   与真实模块逐字同行为，保证 stub 驱动的等价性验证仍覆盖真实代码路径。

---

## 四、硬约束复查（一字未动）

| 约束 | 复查结果 |
|---|---|
| 整理/清理时**本地原文件缺失（删除/移动/重命名/掉线）的数据默认保留** | `WatchService.rescan_delete=False` 默认；`rescan` 逐条 stat 复核 + 空扫描不删 + stat 失败按保留；`cleanup_orphan_assets.py` 默认预览需 `--apply`；`probe_media --purge` 默认排除 `MISSING_REASON`，需 `--purge-missing`；`compact_lancedb.py --check-files` 只统计不删除 |
| 不影响已完整 / 未完整走完入库流程的数据 | Bug 4 专门保护未走完流程的标注成果；所有修复不删任何行值、不改向量数值、不改 `annotation_suggestions` 状态 |
| 不影响入库流程 / 检索功能 / 其它所有功能 | 检索路径、RRF、Top-K、六通道、API、CLI 参数默认值全部未改 |
| Ctrl+C / 终端 X / 关机注销异常安全 | `graceful_exit` 4 秒宽限、检查点、130/143/145 退出码、L2 崩溃安全（WAL + 多版本 + 幂等标记 + 对账）全部未改；回收/清理仍挂在既有批边界或事务边界 |
| 原地整理脚本 | 绝不建表、不改 schema、绝不 `delete_unverified=True`、不删任何行；`cleanup → compact → reclaim → verify` 四步硬顺序未改 |
| 数据库 schema 实质内容 | `AuditLog` CHECK 由常量生成，生成的约束字符串与原来逐字相同；无新增表/列/索引 |

---

## 五、修改文件清单（12 个）

### 5.1 产品代码（7 个）

| 文件 | 改动 |
|---|---|
| `app/infra/lancedb_client.py` | `_fragment_count` 改 O(1) `get_version`；新增 `purge_vectors_for_assets` / `restore_purged_vectors`；护栏删除阶段失败恢复 |
| `app/infra/models.py` | 新增 `AUDIT_SOURCES` / `normalize_audit_source`；CHECK 由同源常量生成（schema 字符串不变） |
| `app/core/ingest.py` | `_audit` / `audit_many` 归一化来源；`_video_rows` / `_replace_face_rows` / `_del_old` 删除失败即抛并保留旧数据；`_del_old` 复用带备份补偿的护栏 |
| `app/core/face_cluster.py` | `save_clusters` 限定范围 + 漂移检测，子集不清空历史身份 |
| `scripts/cleanup_orphan_assets.py` | 改为一致性协议 |
| `scripts/probe_media.py` | 改为一致性协议 |
| `scripts/dedup_assets.py` | 新增 `merge_asset_metadata` + 一致性协议 + commit 后投影同步 |

### 5.2 验证代码（5 个）

| 文件 | 改动 |
|---|---|
| `tools/verification/verify_ingest_review.py` | **新增**，53 项（契约 + 真 SQLite/真 LanceDB 功能验证） |
| `tools/verification/verify_data_safety.py` | 契约更新 + 9 项新增检查（97 → 106 项） |
| `tools/verification/verify_ingest_disk.py` | 契约更新 + 3 项新增（79 → 81 项） |
| `tools/verification/verify_round.py` / `verify_e2e.py` | stub 补归一化函数 |
| `tools/verification/verify_continue.py` | 纳入第 12 套串联回归 |

### 5.3 文档

- 本报告；
- `media-search 入库期磁盘占用优化使用手册_v4.1.md` 第 5.3 节、检查表、修订说明同步。

---

## 六、验证结果

| 验证 | 结果 |
|---|---|
| `tools/verification/verify_ingest_review.py`（新增） | **53 / 53** |
| `tools/verification/verify_data_safety.py` | **106 / 106** |
| `tools/verification/verify_ingest_disk.py` | **81 / 81** |
| `tools/verification/verify_compact_plan.py` | **42 / 42** |
| `tools/verification/verify_round.py` | **50 / 50** |
| `tools/verification/verify_e2e.py` | 端到端等价性：全部通过 |
| `tools/verification/verify_continue.py`（12 套串联） | **51 / 51** |
| `pytest -q` | 87 passed / 2 skipped |
| 178 个 `.py` 编译 | 0 失败 |
| `bash -n scripts/sweep.sh` | 通过 |
| `PYTHONIOENCODING=gbk` 模拟 | `verify_continue.py` 退出码 0 |

真库功能验证覆盖：审计落库、O(1) fragment 判据等价、清理护栏备份/恢复、
`cleanup_orphan_assets --apply` 端到端、`dedup_assets --apply` 标注合并、
`save_clusters` 子集、删除失败注入。

**沙盒限制**：Linux 环境缺 torch/transformers/insightface，无法跑真实 SigLIP2
与 InsightFace 推理；真库验证使用随机 FP32 向量，覆盖的是 Lance 写入/删除/
回收语义与 SQLite 事务/约束，不是模型推理结果。请在目标 Windows + Conda +
外置盘环境补跑一次真实入库对照。

---

## 七、行为变化与兼容性

| 项 | 变化 |
|---|---|
| watchdog 审计 `source` | `"watcher"` → `"worker"`（CHECK 合法），**从"全部丢失"变为"全部落库"**；`cli`/`web`/`api` 不变 |
| 清理脚本执行顺序 | 删向量移到 SQLite commit **之前**，失败即抛不吞异常；正常路径的最终结果逐字相同 |
| `dedup_assets --apply` | 新增标注成果迁移与保留资产投影同步；正常路径删除的资产集合不变 |
| 删旧行失败 | 从"警告后继续写新行"变为"抛异常、保留旧数据、本次入库报错可重跑" |
| `save_clusters` | 子集调用不再清空历史 `person_id`；全量调用结果相同但只写变更行 |
| 在线回收 fragment 判据 | 从 O(版本数) 变 O(1)，输出字段与分级结果不变 |
| **CLI 参数 / 默认值 / schema / API / 检索 / 安全退出 / 原文件缺失默认保留** | **全部不变** |

---

## 八、残余风险与限制（务必阅读）

1. **SQLite 与 LanceDB 是两套系统，无法做到跨系统原子事务**。本轮把
   「删向量 → commit → 失败补偿」做成协议，但**删除成功、写新行/commit 失败**
   的窗口仍由 L2 兜底：`embedding_model_version` 幂等标记 + 重跑覆盖 +
   `reconcile.py` / `doctor.py` 对账。这是架构级取舍，不是本轮可消除的 bug。
2. **`cleanup_older_than=0` 要求期间无其它 reader/writer 持有旧版本句柄**
   （官方明确警告）。启用在线回收/路线 B 前必须停服、单一写入进程；
   watcher 内部已与标注线程队列协调，跨进程无法协调。
3. **句柄缓存版本**：`LanceTable` 对象绑定打开时的版本，写后需重新
   `connect()/open_table` 才能读到新 manifest；`compact_lancedb._one_table`
   已处理，业务脚本各自 `connect()`，不影响功能。
4. **外置盘剩余空间**：compact 需 ≥2 GB 临时空间；路线 B 首次 cleanup 是
   释放约 250 GB 的关键一步，现有 64.5 GB 空闲远超要求。
5. **沙盒无法验证真实模型推理**，见第六节。

---

## 九、结论与建议操作

本轮共修复 **6 个真实 bug**、完成 **4 项加固**，全部集中在
「入库 / 看门狗 / 整理清理」的数据操作链路，且**没有改动任何默认行为、
schema 实质内容、检索路径或安全退出机制**。「本地原文件缺失的数据默认保留」
在 4 个入口逐一复查并写成契约检查。

**建议操作顺序**（与上一轮一致，不因本轮改动改变）：

```bat
:: 1. 换上最新包（含本轮 12 个修改文件）
:: 2. 不要重跑 inspect；inspect.json 已落盘
:: 3. 停服，确认空闲 ≥2 GB
python scripts\compact_lancedb.py --step fingerprint
python scripts\compact_lancedb.py --step all --i-have-stopped-all-writers
python scripts\compact_lancedb.py --step verify
:: 4. 全量验证
python tools\verification\verify_continue.py
pytest -q
```

之后的一次性入库建议仍为
`--batch 16 --no-optimize --reclaim-every 64 --final-reclaim`（**别加 `--force`**），
watchdog 用 `--reclaim-min-interval 1800`，全流程结束后再走路线 B 四步收尾。

> 本轮修复不改变「会减少冗余但不会归零」的结论；
> 改变的是**过程中不再因为脚本自身缺陷丢数据、留幽灵向量或卡死在元数据风暴里**。

---

## 十、目标机复测反馈：`pull_model` 10053 二次失败的根因与双保险修复

### 10.1 现象

用户在目标 Windows 环境跑 `python tools/verification/verify_continue.py`，
47 项中仅 1 项失败：

```
=== 3. pull_model 错误可读 / 成功路径 ===
  OK 404 不再被 ResponseNotRead 掩盖
  FAIL 404 错误含 HTTP 状态与响应体 --
      {'ok': False, 'error': '拉取失败（ollama-native/no-such-model @
        http://127.0.0.1:7157）：ReadError: [WinError 10053] 你的主机中的软件中止了一个已建立的连接。'}
  OK 200 成功路径不受影响
  OK 连接中止时错误可读（不暴露裸 ReadError 堆栈）
  OK 连接中止且响应头已到时仍保留 HTTP 404
  OK pull_model 保留 HTTPError 状态码兜底
=== 汇总 ===
通过 47 / 失败 1
```

注意 `404 不再被 ResponseNotRead 掩盖` 是**假通过**：它只断言输出里不含
`ResponseNotRead`，而当前错误串里确实没有；真实 404 与响应体其实全被吞了。

### 10.2 根因：上一轮只覆盖了「断流的一半时序」

上一轮（见《全项目数据操作审查与修复报告》第八节）修的是
`iter_bytes()` **读 body 中途**抛 `ReadError` 的时序，加了
`except httpx.HTTPError` + `getattr(resp, "status_code", None)` 兜底，并把测试桩
改成 `HTTP/1.1 + Content-Length + Connection: close`。这在 Linux 沙盒与部分
Windows 时序下成立，但**没覆盖 `httpx.stream()` 自身在响应头到达前就抛错的时序**：

| 时序 | `resp` | 上一轮兜底 | 本轮用户实测 |
|---|---|---|---|
| `with` 进入后 `iter_bytes()` 抛 10053 | 有对象、`status_code=404` | 返回 `HTTP 404: 已读片段` ✓ | 对应 mock 用例通过 |
| **`httpx.stream()` 进入 `with` 时就抛 10053** | **始终为 `None`** | 只能返回 `拉取失败（...）：ReadError: [WinError 10053]` ✗ | **本次失败** |

**测试桩的真凶**：`BaseHTTPRequestHandler.do_POST` 完全**不读请求体**
（`httpx` 发的 `json={"model":...,"stream":False}` 带 Content-Length）就回 404
并置 `close_connection=True`。Windows 关闭"接收缓冲区还有未读数据"的 socket
会发 **RST**，客户端在拿到响应头之前就撞上 `WSAECONNABORTED(10053)`；
Linux 通常是干净 FIN，所以沙盒过、目标机挂。

### 10.3 双保险修复

**（A）测试桩**（`tools/verification/verify_continue.py`）：`do_POST` 先按
`Content-Length` 把请求体读完再回响应，服务端 close 变成干净 FIN，从源头消除
Windows RST；成功路径用例后恢复 `H.code = 404`，避免用例互相污染。

**（B）产品代码**（`app/core/llm_manager.py`）：新增 `_probe_pull_error(...)`，
仅当 `resp is None`（连响应头都没拿到）时调用一次：

- 用**一条新连接**做**非流式** `httpx.post(..., timeout=10.0)`；
  `/api/pull` 的 `stream=False` 本来就是一次性响应，非流式读取按
  `Content-Length` 精确定界、不依赖 EOF，跨平台都能拿到完整状态码与响应体；
- 代理口径复用 `ps.client_kwargs(proxy_for(cfg, provider, base))`，不改配置语义；
- **只在 `status_code >= 400` 时回传真实 HTTP 错误**；服务其实正常（2xx）时
  返回 `None`，绝不把成功响应伪装成错误；
- 探测本身失败一律返回 `None`，由调用方给出原来的可读兜底
  `拉取失败（provider/model @ base）：...`，绝不把探测异常抛给上层；
- 只在异常路径触发一次短超时探测，**正常 404 / 200 路径零变化**，不重试可能
  已开始的长任务。

### 10.4 验证用例调整与新增

| 用例 | 作用 |
|---|---|
| `连接中止时错误可读（不暴露裸 ReadError 堆栈）` | 同时 mock `stream` 与探测 `post` 抛错，稳定覆盖「可读兜底」分支 |
| `连接中止且响应头已到时仍保留 HTTP 404` | 保留，覆盖 `iter_bytes` 中途断流 |
| **新增** `stream 阶段即中止时探测取回 HTTP 404` | mock `stream` 抛 10053、探测返回 404，覆盖本次失败的时序 |
| **新增** `pull_model 保留 stream 阶段中止的非流式探测` | 契约检查，防止重构删掉 `_probe_pull_error` |
| **新增** `测试桩先读完请求体再回响应（Windows RST 根因）` | 契约检查，防止桩被改回不读请求体 |

顺带修 `verify_data_safety.py` 尾部自测对全局 `env` 的隐式依赖
（缺依赖降级时会 `NameError`），改用独立 `_probe_env`。

### 10.5 复测结果

| 验证 | 结果 |
|---|---|
| `verify_continue.py`（含本次失败项） | **51 / 51**，第 3 节 8 项全 OK |
| `PYTHONIOENCODING=gbk` 模拟 | 退出码 0 |
| `verify_data_safety.py` / `verify_ingest_disk.py` / `verify_ingest_review.py` | **106 / 106**、**81 / 81**、**53 / 53** |
| `verify_compact_plan.py` / `verify_round.py` / `verify_e2e.py` | 42 / 42、50 / 50、端到端等价性全部通过 |
| `pytest -q` | 87 passed / 2 skipped |
| 178 个 `.py` 编译 / `bash -n scripts/sweep.sh` | 0 失败 / 通过 |

> 本轮沙盒环境重置后重新补齐依赖，版本与之前一致
> （lancedb 0.42.1 / pylance 15.0.0 / imagehash 5.0.3），上述真库验证均在同一套版本上完成。

### 10.6 对整理流程的影响

**无**。本轮只动 `app/core/llm_manager.py`（LLM 模型管理）与验证脚本，
不碰入库、看门狗、LanceDB、SQLite、整理脚本、检索路径、安全退出，
路线 B 四步与「本地原文件缺失默认保留」策略一字未改。
用户可按原计划继续 `fingerprint → all → verify → 全量验证`。

---

## 十一、整理后首次真实大批量入库的日志诊断与修复（目标机复测）

### 11.1 背景与日志逐条判读

用户报告「Compact/整理结果：非常成功，问题彻底解决」后，紧接着执行：

```bat
python scripts\ingest_all.py "%MS_DATA_DIR%\samples" --tags NodeA ^
  --faces --faces-video --batch 16 ^
  --no-optimize --optimize-min-interval 1800 ^
  --reclaim-every 64 --final-reclaim
```

日志关键内容判读：

| 日志 | 判定 | 说明 |
|---|---|---|
| `目录链接 95 个` / `⚠ 检测到 2 处环路，已跳过` | **正常** | `fs_walk.scan_tree` 跟随 junction、按 realpath 去重防环，扫描结果正确 |
| `找到 238330 个媒体文件（真实目录 99 个）` | **正常** | 全量 src 扫描；已入库的 15 万走幂等快速路径 skip |
| `IntegrityError: UNIQUE constraint failed: assets.file_hash` + `整批回退逐文件 ingest()` | **BUG-A，真 bug** | 见 11.2 |
| `The channel dimension is ambiguous. Got image shape (1, 1, 3)` + `ValueError: mean must have 1 elements if it is an iterable, got 3` | **BUG-B，真 bug** | 见 11.3 |
| `[embedder] 批量推理失败，降级逐样本` | BUG-B 的连锁后果 | `_batch_usable` 被永久置 False，后续十几万张图全部退化为单样本推理 |
| 多次 `批量路径异常，整批回退逐文件 ingest(): ValueError: ...` | BUG-B 的连锁后果 | 降级后的逐样本 `_embed_one_unlocked` 对 1x1 图同样抛错 |
| `torch_dtype is deprecated` / `Using a slow image processor` / `Torch was not compiled with flash attention` | **无害警告** | transformers / torch / onnxruntime 版本提示，不影响结果 |
| `albumentations ... Error fetching version info <urlopen error _ssl.c:1002 ...>` | **无害警告** | 联网检查版本超时，离线环境正常，不影响人脸检测 |
| `[face] ORT 1.20.0 | CUDA session 冒烟通过 ... Applied providers: [...]` | **正常** | InsightFace 走 CUDAExecutionProvider，DLL 与 EP 配置正确 |
| `UserWarning: optimize(cleanup_older_than=0) removes every version except the latest` | **预期的在线回收警告** | `--reclaim-every 64` 在批边界触发 `reclaim_old_versions`；单进程已停服，符合护栏（见 11.6 实测排除句柄风险） |
| `[SHUTDOWN] 收到 console:0，已安全停止（exit=130）；已处理 0/238330` | **用户 Ctrl+C + 展示 bug** | `console:0`=CTRL_C_EVENT，130 退出码正确、L1 优雅退出生效；但 `0/238330` 是误导（见 11.5） |

### 11.2 BUG-A：同批同内容文件触发 `UNIQUE constraint failed: assets.file_hash`

**真库复现**（临时 SQLite + 真 LanceDB，16 张图里 2 张内容相同的 1x1 占位图）：

```
批量路径异常，整批回退逐文件 ingest(): IntegrityError:
(sqlite3.IntegrityError) UNIQUE constraint failed: assets.file_hash
[parameters: ('...', 'H:/.../0b9a4550-....png', '93ae7d...', '1x1', ...)]
```

SQLAlchemy 把驱动层的约束冲突包装为 `IntegrityError`，属于 DBAPI Error，
消息由 sqlite3 驱动产生而非 SQLAlchemy 自身缺陷 [citation:2]。

**根因**：`_ingest_chunk_fast` 的 `by_hash` 只索引「数据库中已存在」的哈希
（`select(Asset).where(Asset.file_hash.in_(hashes))`），**没有本批内新建资产的
哈希视图**。逐文件 `ingest()` 靠 OR 查询 `(file_hash = h) OR (file_path = pp)`
命中「同哈希换位置」，因此只建一次资产；批量路径对同批两个同内容文件各自
`_create_asset_from_blob()` → 第二次 `flush()` 违反 UNIQUE → 整批异常 →
`_ingest_chunk` 回退逐文件。结果虽正确，但**该批退化成 batch=1 语义**
（version/data file 暴涨），且日志刷屏。外置盘上大量同内容 1x1 占位图会反复触发。

**修复**（`app/core/ingest.py`）：
1. 第 3 步新增 `seen_hash` / `intra_dup`：本批内后续同哈希项按逐文件
   「命中 OR 查询 → skip」语义直接跳过，不进 `work`；
2. 第 5 步之后用 `owner_by_hash` 补 skip 的 `Outcome` 与标签投影
   （`--tags` 时 `ensure_tags` + `s.refresh` + `asset_tags`，顺序与逐文件一致）；
3. 二级防御 `by_hash_new`：即使 intra_dup 判定被绕过，也不允许本批出现
   两个 `file_hash` 相同的新建 Asset；
4. 新增 `_dedup_rows_by_vid`：按 `vector_id` 去重、保留最后一次出现的行，
   与逐文件「后写覆盖前写」一致（正常路径 vector_id 全不同，是 no-op）。

**等价性实测**：修复后同一场景 `15 new / 1 skip`、`assets=15`、
`media_vectors=15`、唯一 `vector_id=15`，**无 IntegrityError、无整批回退**，
与修复前逐文件回退的结果逐字一致；`--tags NodeA` 下
`asset_tags=15`、`is_searchable=15`、`embedding_model_version=15` 全部一致。
跨批同哈希场景 `new → skip → [skip, skip]`，1 资产 / 1 行，幂等。

### 11.3 BUG-B：1x1 极小图触发 processor 通道维歧义

**根因**：transformers 的通道维推断在 `(1,1,3)` 这类形状上无法判定格式，
打印 `The channel dimension is ambiguous ... Assuming channels are the first
dimension`（日志里的警告指向 `input_data_format` 参数），随后 normalize 用
3 元素 RGB mean 去匹配被误判成 1 通道的图，抛
`ValueError: mean must have 1 elements if it is an iterable, got 3`。
**批量与逐样本两条 processor 路径都中招**：批量失败 → `_batch_usable=False`
→ 降级逐样本也抛 → `_ingest_chunk_fast` 异常 → 整批回退 → 逐文件 `ingest()`
仍抛 → `Outcome("error")`。更糟的是 `_batch_usable` 一旦置 False，本次进程
后续所有批次都退化成单样本推理。

**修复**（`app/core/embeddings.py`）：新增 `_MIN_SAFE_SIDE = 4` 与
`_prepare_image(data)`；只在「任一边 < 4」时用 BILINEAR 放大到至少 4×4，
`_embed_one_unlocked` 与 `embed_images_bytes` 统一改走它。

选 4 的依据：RGB 通道数为 3，让首维 ≥4（≠3）后
`infer_channel_dimension_format` 会明确判定 `channels_last`，歧义消失。
**正常图片像素逐字不变、processor 调用签名一字不改**，因此兼容所有
transformers 版本、既有向量数值不变、首块批量等价性校验语义不变。

**实测**：`(1,1)/(1,3)/(3,3)/(2,2)` → `(4,4)`；`(64,48)`/`(256,256)` 像素
逐字不变；真跑 `embed_images_bytes` 主逻辑，processor 收到 `[(4,4),(16,16)]`，
输出 `(2,768)` 且 `_batch_usable=True`（未降级）。

### 11.4 全量续跑性能：`--tags` 下 skip 分支批量化

`--src` 指向全量 samples（238330 文件）时，已入库的约 15 万资产走 skip 分支。
原实现对每个 skip 资产 `ensure_tags`（2 次 SQL）+ `s.flush()` + `s.refresh()`
+ `asset_tags`（1 次），约 46 万次 SQL 往返，续跑极慢。

**修复**：skip 项先汇总成 `skip_assets`，标签写入改为**一次**
`ensure_tags_batch`；`s.refresh(a)` 与 `asset_tags(s, a.asset_id)` 仍逐资产，
保证触发器读回值与 `tags` 列顺序与逐文件 `ingest()` 逐字一致
（顺序不同会让 `sync_projections` 的严格比较误判漂移、多写一次 upsert，
反而制造额外 data file）。

**等价性实测**：逐资产版（3 资产）与批量版（3 资产）在真库上
`tags={'NodeA','X'}`、`asset_tags=12` 条关联、6 个资产 `is_searchable=True`
由触发器置位，两版完全一致。

### 11.5 安全退出进度展示修复

`[SHUTDOWN] ... 已处理 0/238330` 是**展示 bug**：旧版
`state["done"]` 只在 `ingest_batch` 整体返回后赋值，中途 Ctrl+C 时仍是 0，
容易误以为完全没进展（实际已按批 commit 并处理了若干批）。

**修复**：`ingest_batch` 新增 `on_progress` 回调，在批边界
`out.extend(...)` 之后、`batch-end` checkpoint 之前上报 `len(out)`；
`ingest_all.py` 传 `lambda n: state.__setitem__("done", n)`。
实测 7 文件 / batch=3 → 上报 `[3, 6, 7]`。
数据语义与安全退出机制一字未动。

### 11.6 已实测排除的疑虑：在线回收后旧句柄能否继续写

日志里 `optimize(cleanup_older_than=0)` 的官方警告提示"仍持有旧版本的
reader/writer 会失败"。担心 `--reclaim-every 64` 回收后，
`ingest_all` 开头 `ensure_media_table(db)` 打开的 `LanceTable` 句柄
失效、后续 `upsert_rows` 写丢。

**真库实测**：写入 40 批 → `optimize(cleanup_older_than=0)` → `versions=1`
→ **用同一个旧句柄再写 1 行成功**，旧句柄与新开句柄均见 41 行、
`version` 同步到 44。结论：LanceTable 的写操作每次读最新 manifest，
只有 `to_lance()` 返回的 `LanceDataset` 缓存版本（与第十轮
`save_clusters` 的已知点同源）。在线回收在批边界、单进程、已停服条件下
安全，无需改句柄管理。**warning 是官方提示，不是本项目的错误**。

### 11.7 命令参数判读与操作建议

1. **`--no-optimize` 与 `--optimize-min-interval 1800` 同时给是冗余**：
   `--no-optimize` 直接跳过末尾 `maybe_optimize` 整段，`--optimize-min-interval`
   在这次运行里不生效。无害，但可去掉后者。注意 `--no-optimize` 也会跳过
   `ensure_scalar_indexes(tbl)`，全流程结束后需由 `rebuild_indexes.py` 补
   （与既有手册一致）。
2. **`已处理 0/238330` 不代表没进展**：本轮已修进度展示；重跑新版后
   Ctrl+C 会显示真实批数。
3. **续跑不需要任何清理动作**：L1 优雅退出保证检查点落在批边界
   （SQLite commit 之后），`embedding_model_version` 幂等标记让已处理文件
   skip；直接重跑同一命令即可，**别加 `--force`**。
4. **全量 `--src` + `--tags` 的开销**：本轮已把 skip 分支批量化，
   但 23 万文件的扫描、逐资产 `refresh`/`asset_tags` 仍在。若要更快，
   建议把新增的约 14 万张图物理隔离到独立目录/junction，`--src` 指向它
   并保留 `--tags NodeA`，避免对已入库资产做全量对账。
5. **`--reclaim-every 64 --final-reclaim` 保持不变**：在线回收压低峰值，
   全流程结束后仍需路线 B 四步最终收尾。

### 11.8 修改文件与验证

**产品代码**：`app/core/ingest.py`（批内去重、二级防御、行去重、skip 批量化、
进度回调）、`app/core/embeddings.py`（`_prepare_image`）、
`scripts/ingest_all.py`（接进度回调）。
**验证代码**：新增 `tools/verification/verify_ingest_bugs.py`（33 项），
`verify_continue.py` 纳入第 13 套串联。

| 验证 | 结果 |
|---|---|
| `verify_ingest_bugs.py`（新增） | **33 / 33** |
| `verify_continue.py`（13 套串联） | **52 / 52** |
| `verify_ingest_review.py` / `verify_data_safety.py` / `verify_ingest_disk.py` | 53/53、106/106、81/81 |
| `verify_round.py` / `verify_e2e.py` / `verify_compact_plan.py` | 50/50、端到端等价性全通过、42/42 |
| `pytest -q` | 87 passed / 2 skipped |
| 179 个 `.py` 编译 / GBK 模拟 / `sweep.sh` 语法 | 0 失败 / 退出码 0 / 通过 |

**兼容性**：CLI 参数与默认值、schema、API、检索路径、安全退出机制、
「本地原文件缺失默认保留」、`compact_lancedb.py` 路线 B 四步 **全部未改**；
正常图片的解码与 processor 调用逐字不变，既有向量数值不变。

---

## 十二、原地整理结果与性能评估复核：整理成功，但正确性护栏存在误报（已修）

> 用户反馈"Compact/整理结果：非常成功，问题彻底解决"，并给出整理、验证、
> `stage0 --full --repeat 2` 与 `compare_compact.py` 的完整日志。
> **整理本身与全部验证无问题**；发现的唯一真问题在性能评估报告的判定逻辑，
> 它会误阻断阶段 1 立项，已修复。

### 12.1 整理结果确认（四步硬顺序得到真机实证）

| 步骤 | 实测 | 结论 |
|---|---|---|
| `fingerprint` | media 149176 / face 83221 / assets 85144 | 只读校验清单落盘 ✓ |
| `cleanup` | `254.67 GB → 1.01 GB`，空闲 `63.99 → 318.68 GB`；media `bytes_removed=250729209887`（250.73 GB）、223725 旧版本、158523 data files、223725 transaction files；耗时 13267.57s | **首次 cleanup 即释放大头**，与第九节判断一致；3.7 小时是外置盘真实删除 25 万+ 文件的 IO 成本，非脚本缺陷 |
| `compact` | `1.01 → 1.50 GB`（临时 +0.49 GB），`fragments 64637 → 2`，91.1s | 只合并引用、**不释放空间**，临时空间峰值符合 ≥2 GB 要求的相对量级 |
| `reclaim` | `1.50 → 0.66 GB`，删除 64637 data files，85.59s | **第二次 cleanup 才回收 compact 产生的旧文件**，四步顺序不可省 |
| `verify` | **29 / 29**（两表行数/维度/全量 vector_id 集合/抽样向量字节/6 个标量列/真实检索 top-100/5 张 SQLite 表计数） | 数据等价性通过 |
| 单独重跑 `verify` | 29 / 29 | 幂等 ✓ |
| `inspect --check-files` | `本地原文件缺失资产: 0/90936 → 一律保留` | 「原文件缺失默认保留」护栏生效 |

`DeprecatedWarning: cleanup_old_versions / compact_files is deprecated as of 0.21.0`
是 lancedb 官方弃用提示，**不是错误**：路线 B 四步刻意用这两个原子操作实现
"先释放 → 再合并 → 再回收"的分步安全语义，一步式 `Table.optimize` 无法等价替换
（`optimize(cleanup_older_than=0)` 用于入库期在线回收，场景不同）。功能与输出均正常。

`python scripts\doctor.pypython scripts\doctor.py` 是两条命令粘连的输入手误，
python 报 `can't open file ...doctor.pypython`；下一行重跑 `doctor.py` 全绿。非项目问题。

**期间数据增长是正常的**：`fingerprint` 后到 `inspect` 之间发生了一次入库，
media `149176 → 162761`(+13585)、face `83221 → 93067`(+9846)、
assets `85144 → 90936`(+5792)、`fragments 2 → 31`、`version_count 48`。
正是此前"会减少但不会归零、入库仍产生碎片"结论的实测印证；
`doctor.py` 显示 `assets=90936 / searchable=90936 / embedded=90936 / triggers=6`，
一致性完好。

### 12.2 性能评估结论（整理效果数量级成立）

| 指标 | 整理前 | 整理后 | 变化 |
|---|---:|---:|---:|
| `lance_ms.p50` | 23131.7 ms | 406.425 ms | **约 56.9× 提升**（0.018×） |
| `candidate_ms(scalar)` | 20391 ms | 75.84 ms | **约 269×** |
| `ids_only_ms` | 30500.3 ms | 365.131 ms | 约 83× |
| `speedup_end_to_end_conservative` | 1.138 | **2.612** | **2.295×** |
| `speedup_total`（内核） | 561.289 | 9.238 | 0.016× |
| `speedup_end_to_end_shared_candidates` | 8.852 | 6.157 | 0.696× |
| `rrf_set_agreement` | 1 | 1 | 不变 |
| `score_max_abs_diff` | 3.80e-07 | 3.54e-07 | 远小于 1e-5 |

`k=100, B=8` 代表性配置的端到端保守加速比：`none 5.39`、
`mosaic_false 6.14`、`duration_gte 2.10`、`media_image 1.49`，**全部 >1**。

**两个"加速比下降"不是问题**：整理后 `speedup_total` 561→9.24、
`speedup_end_to_end_shared_candidates` 8.85→6.16，是因为 Lance 原路径
从"64637 个 fragment 拖死 22 秒"恢复到正常 400 ms，GEMM 的相对优势自然收窄；
真正该看的是含候选获取的端到端口径从 1.138 升到 2.612。

`speedup_resident_cache_hot` 显示 `?` 是**整理前 `stage0_full.json` 由旧版基准
脚本生成、无该字段**，不是异常；已改为明确标注"旧版 JSON 无此字段"。

### 12.3 发现的真问题：`recall@k = 1.0` 护栏误报，误阻断阶段 1 立项

报告第 4 节：
```
- `score_max_abs_diff < 1e-5`: ✓
- 非退化配置 `recall@k = 1.0`: ✗ 15 组
- `rrf_set_agreement = 1.0`: ✓
```
第 6 节判读要点第 4 条要求"第 4 节三条护栏全部通过；否则继续推迟"，
因此这 15 组 ✗ 会直接把阶段 1 挡住。**但它是误报。**

**证据链（决定性）**：

1. **与 B 无关**：15 组恰好是 5 个 `(过滤组, k)` 组合 × 3 个 B 值
   （`none/k=10`、`none/k=100`、`mosaic_false/k=10`、`mosaic_false/k=100`、
   `duration_gte/k=10000`），且同组合下 `B=1/4/8` 的 Recall **完全相同**。
   若是批量 GEMM 的计算差异，B 不同结果必不同 → 排除后端计算错误。
2. **每组恰好 1 个 ID 换位**：`0.98750 = 1 - 1/80`（8 查询 × 10）、
   `0.99875 = 1 - 1/800`（8 × 100）、`0.99999 ≈ 1 - 1/80000`（8 × 10000）。
3. **两边分数一致**：`Δscore = 3.5e-07 ~ 9.5e-07`，比 1e-5 阈值小 2 个数量级，
   即 Lance 与 GEMM 对**同一 vector_id** 算出的 cosine 逐字同值。
4. **RRF 全 1.0**：换位的两个向量属于**同一个 asset**（同视频不同帧 / 同图多人脸），
   `fold_channel` 按 `(node_id, asset_id, segment_key)` 折叠后融合集合不变。
5. **沙盒复现**：构造同 asset 的两个向量在 top-k 边界换位，得到
   `recall@k=0.9 / Δscore=3e-07 / top1=0 / rank_shift_p95=0 / rrf=1.0`
   的**完全相同指标特征**。

根因是方案 7.4 / 10.2 节早已预警的已知点：Lance Rust 暴力扫描与 GEMM 的
`np.lexsort(score 降序 + global_id 升序)` 对**近似同分**候选的 tie-break 顺序
不同，只在 top-k 边界换 1 个 ID。`gemm_search` 侧的确定性排序本身没错，
旧护栏把"边界同分换位"与"真实正确性回退"混为一谈，且未使用
`top1_change_rate` / `rank_shift_p95` / `score_max_abs_diff` 等已有的分级判据。

### 12.4 修复内容（只动两个只读验证脚本，产品代码零改动）

**`tools/verification/stage0_lance_baseline.py::metrics`** 新增三个字段：
`boundary_swap_ids`（丢位 ID 总数）、`topk_slots`（nq × k 位置数）、
`boundary_tie_suspect`（判据：`Δscore<1e-5` 且 `top1_change_rate=0` 且
`rank_shift_p95≤1` 且 `rrf_set_agreement=1.0` 且有换位且 `recall<1`）。
判定放在 RRF 计算之后，确保纳入融合集合一致性。

**`tools/verification/compare_compact.py`**：
- 护栏改为**分级判定** `_hard_failure(c)`：Δscore≥1e-5 / top-1 变化 /
  RRF<1.0 / 位次差>1 / 退化组 → 真失败；否则归为边界同分换位；
- 新增「边界换位合计」与「4.1 边界换位明细」表；
- 对旧版 JSON 无 `boundary_tie_suspect` / `boundary_swap_ids` 做**数值兜底**
  （用 `1-recall` 反推换位数），保证对现有 `stage0_after.json` 重跑即得完整明细；
- `_median` 改名 `_mean`（实现一直是算术平均，名实相符，数值不变）；
- 缺字段不再显示裸 `?`；未传 `--compact-report` 也输出第 5 节（不再跳号）；
- 判读要点增加"加速比下降是正常的"、"阶段 1 仍需边界复核 + global_id 稳定键"，
  立项门禁改为"**无真失败**（边界换位可接受）"。

**修复后对同构数据重跑**：
```
- `score_max_abs_diff < 1e-5`: ✓
- `rrf_set_agreement = 1.0`: ✓
- 非退化配置召回：✓ 无真失败；15 组为边界同分换位（可接受，需 global_id tie-break 复核）
边界换位合计 15 个 ID / 245280 个 top-k 位置（6.12e-05），最大 Δscore=3.54e-07
```
反例验证：人为注入 1 组 Δscore=0.02 / top-1 变化 → 报告正确标
`✗ 1 组真失败`、`14 组为边界同分换位`，**分级不放水**。

### 12.5 阶段 1 立项结论

| 门禁 | 结果 |
|---|---|
| 整理后端到端 P95 相对 Lance 原路径有稳定收益 | ✓ 保守口径 2.61×；k=100/B=8 四组 1.49~6.14× |
| `score_max_abs_diff < 1e-5` | ✓ 3.54e-07 |
| `rrf_set_agreement = 1.0` | ✓ |
| 无真正确性失败 | ✓（15 组边界换位，可接受） |

**阶段 1（CPU GEMM 后端）可以立项**。但实现时必须落实
「先定 top-k 边界 → fp32 统一精度复核 → `global_id` 稳定次级键」，
并保留 top-1 / RRF 护栏；这正是方案 7.4 节"不能只靠 `abs(a-b)<eps`
判相等、torch.topk 同分索引不保证稳定"的要求。

**仍属阶段 1 范畴、不是本次整理问题**：`tags_all` / `tags_any` 空候选组
`×端到端 0.35~0.9`（GEMM 比 Lance 慢），即此前诊断的"候选为 0 仍跑全表
GEMM"，需在阶段 1 做选择率分流（`s=0` 短路 / 低 s gather / 高 s bitmap）。
这些组已带 `[k≥候选数,退化]` 标记，不参与护栏判定。

### 12.6 修改文件与验证

| 文件 | 改动 |
|---|---|
| `tools/verification/stage0_lance_baseline.py` | `metrics` 新增 3 个边界判据字段 |
| `tools/verification/compare_compact.py` | 分级护栏 + 明细 + 旧 JSON 兜底 + 报告口径 |
| `tools/verification/verify_compact_report.py` | **新增**，33 项（契约 + 真函数 + 同构 JSON 端到端 + 反例） |
| `tools/verification/verify_continue.py` | 纳入第 14 套串联回归 |
| 本报告 / 使用手册附 C | 记录结论与重跑命令 |

| 验证 | 结果 |
|---|---|
| `verify_compact_report.py`（新增） | **33 / 33** |
| `verify_continue.py`（14 套串联） | **53 / 53** |
| `verify_ingest_bugs` / `verify_ingest_review` / `verify_data_safety` / `verify_ingest_disk` | 33/33、53/53、106/106、81/81 |
| `verify_compact_plan` / `verify_round` / `verify_e2e` | 42/42、50/50、端到端等价性全通过 |
| `pytest -q` | 87 passed / 2 skipped |
| 180 个 `.py` 编译 / GBK 模拟 / `sweep.sh` 语法 | 0 失败 / 退出码 0 / 通过 |

**兼容性**：CLI 参数与默认值、schema、API、检索路径、安全退出、
「原文件缺失默认保留」、`compact_lancedb.py` 路线 B 四步 **全部未改**；
阶段 0 基准的计时与正确性口径不变，仅新增诊断字段。

### 12.7 重跑命令（无需重新整理）

```bat
python tools\verification\compare_compact.py --before stage0_full.json ^
  --after stage0_after.json ^
  --compact-report data-a\compact_reports\verify_report.json ^
  --out compact_perf_report.md
```
第 4 节应显示「✓ 无真失败；15 组为边界同分换位」，第 5 节带磁盘与
`verify` 数据，第 6 节立项门禁为「无真失败」。已有的 `stage0_after.json`
无需重跑 `--full --repeat 2`。

---

## 十三、真机 `[embedder] 批量差异 0.000748` 与 GPU 传感器图判读

> 用户给出整理后再次入库的日志与 GPU-Z 传感器历史图。
> **结论先行：数据正确、整理成果不受影响、无需重新整理；这不是 GPU 故障、
> 不是磁盘/碎片问题，而是嵌入器等价性护栏按设计生效。**
> 但护栏的诊断信息不足、且"一次失败永久降级"缺少可控复检路径，已做最小修复。

### 13.1 日志逐条判读

| 日志 | 判定 |
|---|---|
| `找到 238330 个媒体文件（真实目录 99 个）` / `批量模式 batch=16` / `在线回收: every=64 批` | 正常，与上一轮命令一致 |
| `torch_dtype is deprecated` / `Using a slow image processor` / `Torch was not compiled with flash attention` | 无害版本警告，与检索口径无关 |
| **`[embedder] 批量差异 0.000748 > 1e-05，降级逐样本推理`** | **本轮核心事件：护栏按设计生效** |
| `[face] ORT 1.20.0 \| CUDA session 冒烟通过` / `Applied providers: [...]` | 正常，InsightFace 走 CUDAExecutionProvider |
| `model ignore: ... 1k3d68.onnx / 2d106det.onnx / genderage.onnx` | 正常，FaceAnalysis 只加载 detection + recognition 两个模型 |
| `find model: det_10g.onnx` / `w600k_r50.onnx` / `set det-size: (640, 640)` | 正常 |

注意：**上一轮修复的两个真 bug 全部消失**——没有 `UNIQUE constraint failed`、
没有 `The channel dimension is ambiguous`、没有 `mean must have 1 elements`、
没有 `整批回退逐文件 ingest()`。说明同批同哈希去重与 1x1 极小图放大在真机生效。

### 13.2 为什么 7.48e-4 不能当作"fp16 噪声"放过

`embed_images_bytes` 首块会做「批量 `get_image_features` vs 逐样本
`get_image_features`」的 `max|Δ|` 校验，阈值 `epsilon=1e-5`；超阈值即
`_batch_usable=False`，**本次进程后续所有批次都走逐样本**。

两条路径的真实差异来源：
- `_image_inputs_batch` 调 `self._processor(images=imgs, ...)`（**图列表**）；
  `_image_inputs` 调 `self._processor(images=img, ...)`（**单图**）。
  SigLIP2 是 NaFlex 变体，processor 对图列表会按 batch 内 patch 数做 padding
  并产出 attention mask / spatial shapes，与单图各自取 patch 的口径不同；
- `self.dtype = torch.float16`（cuda），不同 batch shape 的 fp16 kernel
  累加顺序不同，本身也有 1e-4~1e-3 量级差异。

**量化后果（决定性）**：两边都是 `[N,768]` 的 L2 归一化 fp32 输出，
`delta=7.48e-4` 按均匀噪声近似 `RMS ≈ delta/√3`，则

```
cosine 偏差 ≈ ||Δ||²/2 = 768 × (7.48e-4/√3)² / 2 ≈ 7.2e-5
```

即**约 1e-4 量级的系统性 cosine 偏差**，比 stage0 的
`score_max_abs_diff < 1e-5` 分数护栏大一个数量级。若放宽 epsilon 或直接
`--no-verify-batch`，入库向量会与检索 query（走 `embed_image_bytes` 单样本
processor）**系统性不同口径**，在 24 万库 top-10000 上造成边界换位与召回漂移——
这正是方案 7.4/10.2 要求「fp32 统一精度复核 + global_id 稳定键」所防的问题。

**所以降级是护栏救了一次口径事故，不是缺陷。** 逐样本结果与
`embed_image_bytes` / 检索 query 完全同口径，入库向量数值正确；代价只是
本次 23.8 万文件全部逐样本推理，吞吐下降、时间拉长。

### 13.3 GPU 传感器图判读：瓶颈不在 GPU

| 读数 | 判读 |
|---|---|
| `PerfCap Reason: Idle`（灰条为主） | **没有**功耗/温度/电压限频 |
| `GPU Voltage 0.6200 V`、`Board Power Draw 10.0 W`、`GPU Chip Power 2.6 W` | 低电压/低功耗态，未跑到性能墙 |
| `GPU Temperature 46.8 °C` / `HotSpot 52.3 °C` / `Memory Temp 58.0 °C` | 温度宽裕 |
| `GPU Clock 990.0 MHz` + 细密红竖条；`Board Power Draw` / `16-Pin Power` 周期尖峰 | **短促 kernel 脉冲 + 长时间空闲**，逐样本推理的典型形态 |
| `Memory Used 2401 MB` | SigLIP2(fp16) + ORT CUDA 人脸模型 + workspace 常驻显存，正常 |
| `GPU Load 52%`（历史均值）、`Memory Controller Load 29%` | 脉冲式占用，非持续满载 |
| `Video Engine Load 0%`、`Bus Interface Load 1%` | 不是视频硬解 / PCIe 带宽瓶颈 |
| `CPU Temperature 72.0 °C`、`System Memory Used 26390 MB` | CPU 侧解码、processor、SQLite、外置盘 IO 是长尾 |

与"外置 SATA SSD 经易驱线、IO 慢"的环境一致：**升级 GPU、调功耗墙、
开 flash attention 都不会有帮助**；`Torch was not compiled with flash attention`
只是警告，不是这里的瓶颈。

同时确认：**推理口径与写库路径无关**。`--batch 16` 仍按 16 张一次
`upsert_rows`、`--reclaim-every 64` 仍在批边界回收，因此逐样本降级
**不会制造额外 version / data file / 磁盘占用**，前几轮的空间优化成果完好。

### 13.4 本轮修复（默认行为逐字不变）

发现的可改进点有两个，都不是数据正确性问题，但会直接影响用户对大批量入库的判断：

1. **诊断信息不足**：旧实现只打一行"批量差异 ... 降级逐样本推理"，
   没有 cosine、dtype、device、N，也没有说明"数据正确但吞吐下降"，
   更没有警告"不要靠放宽阈值提速"——这正是用户带着日志和 GPU 图来确认的原因。
2. **一次失败永久降级、无可控复检**：`_batch_verified=True` +
   `_batch_usable=False` 后，即使首块只是特殊内容导致，后续 23 万文件也再无
   恢复批量的机会。

**修改（4 个文件，全部可选/诊断性质）**：

| 文件 | 改动 |
|---|---|
| `app/core/embeddings.py` | 新增 `_batch_delta`（元素偏差 + L2 归一化后 cosine）、`_batch_diag`（分级诊断）；`embed_images_bytes` 增 `recheck_every=0` |
| `app/core/ingest.py` | `ingest_batch` / `_ingest_chunk` / `_ingest_chunk_fast` / `_video_frames_batch` 增 `embed_recheck_every=0` 透传 |
| `scripts/ingest_all.py` | 新增 `--embed-batch-recheck`（默认 0）；`--verify-epsilon` 帮助文本加口径风险警告 |
| `tools/verification/verify_embed_diag.py` | **新增**，39 项验证 |

**关键设计**：
- 默认 `epsilon=1e-5` 与降级逻辑**一字未改**；
- 只在 `embed_recheck_every > 0` 时才向 embedder 追加 `recheck_every` kwarg
  → 默认调用形式与旧版逐字相同，stub / 第三方 embedder 兼容；
- 复检是**完整等价性比较**（批量前向 + 逐样本参考 + `delta<=epsilon` 才恢复），
  **不是放宽阈值**；复检通过时返回的就是已验证的那份批量结果；
- 复检异常只告警、保持逐样本，绝不中断入库；
- `_batch_calls` / dtype / device 用 `getattr` 容错，兼容验证脚本手动注入属性
  构造的 embedder。

**修复后的降级日志**会多出：
```
[embedder] 批量等价性校验未通过: max|Δ|=0.000748 > 1e-05,
           batch-vs-single cosine=0.999928, N=16, dtype=torch.float16, device=cuda
[embedder] 判定: 批量 processor 口径与逐样本不一致（或 fp16 批量 kernel 数值噪声）；
           已按设计回退逐样本，即与 embed_image_bytes / 检索 query 完全同口径，
           入库向量数值正确，但本次进程吞吐下降。
[embedder] 注意: 不要用 --no-verify-batch 或放大 --verify-epsilon 来提速——
           那会把与检索 query 不同口径的向量写入库，造成系统性 cosine 偏差。
```

### 13.5 操作建议

1. **不用重新整理、不用换数据库、不用重跑 `verify`**：本轮与 LanceDB /
   SQLite / 整理脚本 / 检索路径全部无关，`compact_lancedb.py` 四步成果完好。
2. **当前进程可继续跑完**：逐样本结果正确、幂等标记与检查点不变；中断后直接
   重跑同一命令即可（不加 `--force`）。
3. **换上新版后加 `--embed-batch-recheck 64`（可选）**：若首块差异来自特殊
   内容，后续按间隔实测等价即可自动恢复批量吞吐；若是 SigLIP2 NaFlex
   的系统性口径差异，复检会持续失败、保持逐样本，每 64 次调用只多一次探测
   开销，无风险。
4. **明确不要做**：`--no-verify-batch`、`--verify-epsilon 1e-3`、调 GPU 功耗墙、
   开 flash attention、改 `dtype=torch.float32`（会改变既有 16 万行向量的口径，
   需全量重算，属独立专项）。
5. **真正想拿回批量吞吐的正确方向**（单独立项，本轮不擅改核心模型口径）：
   让 `_image_inputs_batch` 按**逐图调用 processor** 再合并成 batch tensor，
   使 `pixel_values` 与单图逐字一致；若 NaFlex 变长 patch 数无法合并则显式
   回退。改完必须用首块等价性校验与 stage0 正确性护栏实测通过才能启用。

### 13.6 验证

| 验证 | 结果 |
|---|---|
| `verify_embed_diag.py`（新增，含真机 7.48e-4 同量级复现、诊断、复检三路径、量化判据） | **39 / 39** |
| `verify_continue.py`（15 套串联） | **54 / 54** |
| `verify_round` / `verify_ingest_disk` / `verify_ingest_bugs` / `verify_ingest_review` | 50/50、81/81、33/33、53/53 |
| `verify_data_safety` / `verify_compact_plan` / `verify_compact_report` / `verify_e2e` | 106/106、42/42、33/33、端到端等价性全通过 |
| `pytest -q` | 87 passed / 2 skipped |
| 181 个 `.py` 编译 / GBK 模拟 / `sweep.sh` 语法 | 0 失败 / 退出码 0 / 通过 |

**兼容性**：CLI 已有参数默认值、schema、API、检索路径、RRF、安全退出、
「原文件缺失默认保留」、`compact_lancedb.py` 路线 B 四步、阶段 0 基准口径
**全部未改**；新增开关默认关闭，不带参数时行为逐字不变。

---

## 十四、入库疑惑与标签检索体验改进（十问）

> 用户提交 `data-a` 入库日志、HF-Mirror 说明与 10 条疑惑/体验需求。
> 完整逐条分析、代码依据、实现方案与异常边界见
> 《PolySeek_v4.1_入库疑惑与标签检索体验改进_问题分析与实现报告.md》。
> 本节只记结论与本轮改动摘要。

### 14.1 定性结论

1. `hf-mirror.com` `[Errno 11001] getaddrinfo failed` 是断网/DNS 未就绪，
   联网后自动补下模型，数据库无半成品（`_load()` 懒加载带锁 + 批内错误隔离）。
2. `max|Δ|=0.000977, cosine=1.000013, N=727` 与第十三节同源：**护栏按设计生效，
   数据正确**。`cosine>1` 是 fp16→fp32 归一化点积浮点越界，已 `np.clip(-1,1)`。
3. **"回退到cpu执行"是误解**：代码无 CPU 回退，`MS_EMBED_DEVICE=cuda`、
   `dtype=torch.float16`；唯一的 `.cpu()` 是 `feats.float().cpu().numpy()` 转 numpy。
   准确说法是「回退到**逐样本**推理（仍 cuda/fp16）」。
4. 慢的真因：旧版首块校验对 N=727 整批做 727 次逐样本参考前向，降级后又重算
   727 次，约 1455 次前向。已改**抽样校验**（前 8 + 均匀 8 行，≤16 次），
   首块 ≤744 次（约 −49%），诊断新增 `sampled=` 字段。
   **降级后整批逐样本重算不能省**（口径正确性前提），所以批量吞吐根因仍在，
   需单独立项改 `_image_inputs_batch` 的 processor 口径，本轮不擅动核心模型口径。
5. Q2 用户判断属实，且发现**连带 bug**：`--no-optimize` 把幂等的
   `ensure_scalar_indexes` 也跳过了 —— 5 个标量索引（含 `tags` LABEL_LIST）
   正是标签谓词的性能前提，`sweep.bat` 第 3 步每次都没建。已解耦 + 冲突告警。
6. Q3/Q4：标注可完全后置独立执行；`--apply` 默认读
   `MS_DATA_DIR/annot/vlm_cache.jsonl`（与推理同一路径），**无需指定 `--cache`**；
   `META_TAGS`/`VISUAL` 只服务 `phrase_of()` → `--fill-queries`（P1 评测查询文本），
   推理与 `--apply` 都不引用，**不需要改**。`--apply` 产出 `proposed`，
   还需 `approve_all_ai.py` 批准 + `resync_projection.py` 同步投影才生效。
7. Q10 判断正确：标签属 T-s 标量侧，四通道为 visual/semantic/face（向量 cosine）
   + filter（标量 scan，命中率打分），RRF 融合；本轮未新增任何向量通道、
   未改 RRF 权重、未改 schema。

### 14.2 新增能力

| 需求 | 实现 |
|---|---|
| Q5 persons 重复加载 | `personsLoaded` 首次自动加载；刷新按钮 `loadPersons(true)`；失败不置位下次重试；合并/拆分同步改强制刷新（否则会被标志吞掉） |
| Q6 节点信息开关 | `merge_node_tags` 把 `--tags` 登记到 `node_tags.json`；UI `visibleTags()` 只影响展示，**表达式判定始终用完整 tags** |
| Q7 标签统计 | `app/modules/admin/tag_stats.py` + `scripts/tag_stats.py` + `GET /tag-stats`、`POST /tag-stats/refresh`；原子写 `tag_stats.json`；`--include-lance` 可选投影漂移核对 |
| Q8/Q9 复杂表达式 | `app/modules/search/tag_expr.py`（词法/解析/AST/受控谓词/求值）；`Filters.tag_expr`；compiler 接入；前端同语法解析器；三档作用方式；**修 filter 通道命中率打分**（否则全体同分 1.0 → 等权 RRF 噪声） |

**安全护栏**：表达式只输出固定 `array_has_any(tags, [...])` 模板 + AND/OR/NOT，
绝不拼接任意 SQL；标签名单引号加倍转义（`O'Brien` → `'O''Brien'`）；
长度/token/节点/深度/标签长度五重上限；非法表达式 DSL 层 422、
`/tag-expr/validate` 返回可读 `invalid_tag_expr`；前后端 130 组交叉验证 0 不一致。

**语法**：`AND OR NOT` / `& | ! ~` / 括号 / 引号标签；**逗号=OR** 兼容旧输入；
例如 `cat AND (dog OR 室内) AND !mosaic`。

**异常处理**：坏 `node_tags.json` / `tag_stats.json` 容错；统计未生成返回
`available=false` + 可执行 hint 而非 500；`--include-lance` 列缺失自动退化、
异常不阻断主统计；原子写失败明确提示；只读数据库不写业务表。

### 14.3 验证

| 验证 | 结果 |
|---|---|
| `verify_tag_features.py`（新增，含 130 组前后端语义交叉） | **55 / 55** |
| `verify_embed_diag.py`（含 N=727 抽样开销） | **44 / 44** |
| `verify_continue.py`（16 套串联） | **55 / 55** |
| 其余 8 套既有脚本 + `pytest -q` | 全绿、87 passed / 2 skipped |
| 185 个 `.py` 编译 / `admin.html` 3 个 JS 块 `node --check` / GBK 模拟 | 0 失败 / 全通过 / 退出码 0 |

**兼容性**：CLI 已有默认值、schema、API、检索路径、RRF、安全退出、
「原文件缺失默认保留」、路线 B 四步、阶段 0 基准口径全部未改。

---

## 十五、媒体移出/复原操作评估、新子数据集标注与全项目代码复核

> 完整逐条分析、代码依据、操作规程、异常边界与 bug 清单见
> 《PolySeek_v4.1_媒体移出复原操作与全项目代码复核报告.md》。本节只记结论摘要。

### 15.1 移出/复原：可行，但必须先停服

`ingest_all.py` 是纯正向补入库（无差集删除 / 无 `.remove()`），移走已入库文件后
扫描量只等于新文件数，收益明确。**唯一硬风险在 watcher**：实时 `delete` 事件会
真删库且 `delete_policy` 默认 `index_file`（连原文件一起删）；`move`/`dirmove`
事件还会改写 DB `file_path`。周期补扫默认 `rescan_delete=False`（差集 + 逐条 stat
确认 + 上限 200 三道护栏），不会误删，但**实时事件不受这些护栏约束**。

DB 存 `p.resolve()` 的真实路径且 `file_path` / `file_hash` UNIQUE；普通 `ingest_all`
的 skip 快速路径**不纠正路径漂移**，所以复原必须回到原逻辑路径/原链接指向。
按内容重复的文件会命中 `by_hash` 把旧资产路径改到新文件，复原后需再补扫一次。

推荐规程：停 watcher / 定时巡检 → 移出到监听根之外 → 只入库新文件 →
原样复原 → `python scripts/check_paths.py` 必须输出「路径缺失 0」→ 再跑
`reconcile.py` / `tag_stats.py` → 确认无误才恢复后台进程。
新增 `scripts/check_paths.py`：只读流式核对全部 `file_path`（`yield_per(1000)`），
原子写 `path_check.json`，不修行/不删文件/不重算向量。

### 15.2 新子数据集标注：断点续跑已在，缺的是词表对齐

`annotate_vlm.py` 并非每次全量重推：`vlm_cache.jsonl` 追加写，
`done_status={"ok"}|skip_status` 跳过已成功资产，`--only-missing` 按 AI 建议二次过滤。
真正缺口是固定 `PROMPT` **不读取库中已有标签**，导致同义词泛滥。

本轮新增 `--path-prefix`（可重复/逗号分隔，精确到目录边界）、`--skip-tagged`，
与 `--tag-vocab {none,sqlite,stats,cache,file}`（默认 none）+ `build_vocab()` 高频词表，
由 `with_tag_vocab()` 追加「优先复用库内标签」提示；单图与多图 prompt 都覆盖。
**默认不传 → PROMPT 与历史逐字一致**；词表模块延迟导入，任何不可用都只提示不中断。
`--apply` 仍不需要 provider/model/词表参数。

### 15.3 全面审核修出的 12 处问题

纯 NOT 表达式误挂独立通道（等权 RRF 噪声）、filter 打分把 NOT 子树标签计入、
compiler 兜底异常类型导致 500、Lance 只读统计意外 `create_table`、
统计未生成时 `node_tags` 丢失、前端统计加载竞态、chip 的 `onclick` 单引号注入、
智能模式漏传 `filters`、`post` 档空通道无可读提示、cognitive 无条件合并 AI 标签
且通道判定不全、智能模式 `ValidationError` 变 500、新增导入破坏 stub 注入加载 ——
全部修复，详见复核报告第三部分。

### 15.4 验证

`verify_shift_vocab_review.py`（新增）**49/49**、`verify_tag_features.py` **55/55**、
`verify_continue.py`（**17 套**串联）**56/56**、`pytest` **87 passed / 2 skipped**、
187 个 py 编译与 `admin.html` 内联 JS 语法全通过；其余既有脚本全绿。

**兼容性**：CLI 已有默认值、schema、API、检索路径、RRF、安全退出、
「原文件缺失默认保留」、路线 B 四步、阶段 0 基准口径全部未改。

---

## 十六、验证脚本 GBK 崩溃修复与《常用命令.md》审查

> 完整分析、文档审查清单与验证结果见
> 《PolySeek_v4.1_验证脚本GBK崩溃修复与常用命令文档审查报告.md》。本节记结论摘要。

**测试失败根因**：`verify_tag_features.py` 第 4 节是唯一调用外部 `node` 的地方，
`subprocess.run(..., text=True)` 未指定 encoding → 按 Windows locale(cp936/gbk)
解码含中文标签的 UTF-8 输出 → `_readerthread` 抛 `UnicodeDecodeError`、
`r.stdout` 变 `None` → `json.loads(None)` TypeError。与产品代码无关。
双保险修复：显式 `encoding="utf-8"` + node 同时写 `expr_cross.json`、父进程文件兜底；
两条路都失败才优雅 skip；新增第 10 节 4 项自检契约。
**包装 node 丢弃全部 stdout 的极端模拟下，88 组前后端语义交叉验证仍真实执行**，60/60。

**文档审查**：命令参数逐条与源码 argparse 核对全部存在，但发现 1 处关键描述错误 ——
「`--no-optimize` 与 `--optimize-min-interval` 已修正为兼容语义」与代码不符：
前者整块跳过 `maybe_optimize_tbl`，后者完全无效，新版会打印"本次不生效"告警；
二者是二选一。修订版已从推荐命令删掉该无效参数。
另补齐三个脚本缺失的同类告警（`ingest_faces` / `approve_all_ai` / `resync_projection`）。

**审查中发现并实现的两个改进点**：
① `--path-prefix "%MS_DATA_DIR%\samples\newset"` 是相对路径，而 DB 存
`p.resolve().as_posix()` 绝对路径，旧 `_prefixes()` 会静默匹配 0 个资产 →
改为先 `Path.resolve()` 再 canon，并加真库验证；
② 文档 5.2 建议的 `compare_compact.py` 同表校验已落地：比对
`snapshot.n` / `snapshot.d` / `snapshot.table`，不一致时明确警告
「不能直接归因于 compact」，判读要点新增第 7 条。

其余精确化：`--cache` 可省略、`--tags` 在 `ingest_faces.py` 是空格分隔、
watcher 两个 optimize 参数区别、`--batch` 是 rescan 聚合上限、在线回收前提、
`total_files_size` 字段位置、词表是软约束等，均已写入修订版《常用命令.md》。

验证：`verify_tag_features` **60/60**、`verify_shift_vocab_review` **68/68**、
`verify_compact_report` **38/38**、`verify_continue`（17 套）**56/56**、
`pytest` 87 passed / 2 skipped、187 个 py 编译与 JS 语法全通过、
GBK 模拟两个脚本退出码 0。

**兼容性**：CLI 已有默认值、schema、API、检索路径、RRF、安全退出、
「原文件缺失默认保留」、路线 B 四步、阶段 0 基准口径全部未改。

**收尾补充**：`sweep.bat` / `sweep.sh` 第 3、6 步与 `--no-optimize` 同给的无效
`--optimize-min-interval 1800` 已从源码移除（第 4 步 `ingest_faces.py` 的有效
时间窗保留并加注释）；`verify_shift_vocab_review.py` 增至 **66/66**，
`verify_ingest_disk` 81/81 与 `verify_llm_frontend` 88/88 复核通过。

**目标机复测补充**：Windows `Path.resolve()` 经 `_getfinalpathname` 展开 8.3
短名，`--path-prefix` 只保留 resolved 前缀会静默漏标历史/外部写入的短名 DB 行；
`_prefixes()` 已同时保留 resolved 与字面两个 canon 口径，并新增 Linux 上可复现的
短名展开模拟验证（`verify_shift_vocab_review` 68/68、`verify_continue` 56/56）。


---

## 十七、UI 面板「首次自动任务」改进

> 完整需求分析、异常取舍与验证见
> 《PolySeek_v4.1_UI面板首次自动任务改进_需求分析与实现报告.md》。

需求：资产列表 / 标注审核 / LLM 配置三个面板像人脸身份页一样，首次进入自动执行
一次初始化，之后切到其它面板再切回来不自动执行任何操作，由用户手动触发或
F5 / Ctrl+F5。

改前 `switchTab` 中 `suggestions` 每次切回都 `loadSuggestions(1)`（重置页码与勾选）、
`llm` 每次切回都跑完整 `initLlmConfig()`（≥5 个接口且会重写表单）、
`assets` 在 total=0 时每次切回重试；`llm-config.js` 里 `inited` 变量预留未接。

实现：新增 3 个只放内存的标志 `assetsAutoLoaded / suggestionsAutoLoaded /
llmAutoLoaded`，`switchTab` 四行分派改为「触发即置位」的严格单次；
`initLlmConfig` 启用 `if (inited) return;` 二次护栏，`refreshLlmStatus()` 不受限制。
persons 行、4 个手动按钮、用户动作后的内部刷新、启动序列、首屏 `search` 全部逐字未动。
状态刻意不写 localStorage，F5 / Ctrl+F5 会复位并重新获得一次首次自动任务；
`window.initLlmConfig` 未就绪时不消耗首次机会。

新增 `verify_tab_auto.py` **29/29**（静态契约 + 抽出真实 switchTab 用 node 跑
面板切换 / F5 重载 / 脚本延迟加载三种场景），纳入串联后 `verify_continue.py`
**57/57**（18 套），`pytest` 87 passed / 2 skipped，188 个 py 编译与
admin.html 内联 JS 语法全通过。后端、API、schema、检索、入库 / 整理 / 看门狗零改动。


---

## 十八、节点标签规则化过滤

> 完整分析见《PolySeek_v4.1_节点标签规则化过滤_需求分析与实现报告.md》。

第一段入库收尾日志经核对为健康：`135427+102898+5=238330` 与扫描文件数吻合，
在线回收 `488/488` 成功，末尾 `data_files_removed: 0` 说明批边界已回收全部旧
data files，`index_files_removed: 6` 是旧版本标量索引文件；`失败 5` 有 `[ERR]`
逐条记录，重跑同一命令幂等重试即可。该部分无代码改动。

需求：同一库多次 `--tags` 口径不一致造成 `NodeS / NodeS--faces / NodeB /
node-B / node-B  / NodeA / NodeC ` 等变体，旧开关只按 `node_tags.json` 登记值
精确隐藏。改为默认两条命名规则（fullmatch + IGNORECASE + 空白规范化）
识别全部变体，`隐藏 = 登记值 ∪ 规则命中 − 白名单`；白名单大小写精确、优先级
最高，避免内容标签 `nodes` 误伤 / 误保护 `NodeS`（真库复测抓到并修正）。

新增 `app/modules/admin/node_tag_rules.py`、`scripts/node_tag_rules.py`、
`GET/POST /api/admin/node-tag-rules`、`/tag-stats` 实时叠加、UI「标签参考 →
节点标签规则」表单与预览；`tag_stats.build_stats()` 输出规则化 `node_tags`。
规则只作用于标签显示与参考，**不拼进检索谓词、不改 RRF**（否则会把带节点
标签的资产全部排除）。硬上限、非法正则不落盘、坏文件容错、空目录不建库、
`enabled=False` 退回旧行为均已覆盖。

新增 `verify_node_tag_rules.py` **39/39**（真 SQLite 11 种变体 / 白名单 /
端点 / 前后端语义交叉 / CLI），串联后 `verify_continue.py` **58/58**（19 套），
`pytest` 87 passed / 2 skipped，191 个 py 编译与 admin.html 内联 JS 全通过。
数据、schema、检索、入库 / 整理 / 看门狗、安全退出零改动。
