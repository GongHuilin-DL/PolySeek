# PolySeek v4.1 媒体移出/复原操作评估、新子数据集标注与全项目代码复核报告

> 本轮两个任务：
> ① 回答补充问题（大批量媒体移出 `data-a/samples` 再复原是否可行、有无负面影响；
>    新子数据集 `annotate_vlm.py` 如何打标签、如何结合库中已有标签）；
> ② 对前面十问的全部改动做全面审核，找 bug、修复、验证，给出最新项目包与文档。
>
> 依据：`app/core/fs_walk.py` / `app/core/ingest.py` / `app/core/watcher.py` /
> `scripts/run_watcher.py` / `scripts/ingest_all.py` / `scripts/reconcile.py` /
> `scripts/annotate_vlm.py` / `app/core/vlm_backends.py` /
> `app/modules/search/*` / `app/modules/admin/*` / `static/admin.html` 源码逐条核对。

---

## 第一部分：移出/复原操作的可行性与负面影响

### 1.1 结论先行

**可行，且有明确收益，但必须在"停服/停巡检"前提下按规程操作。**

- 收益：`ingest_all.py` 是**纯正向补入库**（`scan_tree` → 逐文件 `ingest`），
  与库内已有资产做路径/哈希幂等比对；把已入库文件移走后，扫描量等于新文件数，
  不需要为几十万旧文件逐个做 `resolve()` + `stat()` + DB 查询。
- 风险全部集中在**后台监控进程**：watcher 的实时删除事件会**真删库且默认连原文件一起删**。
  移出/复原期间不停 watcher，等于把"临时搬运"解释成"用户删除资产"。

### 1.2 代码依据（逐条）

| 环节 | 代码事实 | 对本操作的影响 |
|---|---|---|
| 补扫入库 | `ingest_all.py` 调 `scan_tree(...)` 后 `ing.ingest_batch(...)`；**无差集删除、无 `.remove()`、无 `rescan_delete`** | 移走旧文件不会触发任何删除，只扫到新文件 |
| 幂等键 | `ingest()` 用 `real = p.resolve()` → `path_posix = real.as_posix()`；`assets.file_path` 与 `file_hash` 均 UNIQUE | 复原必须回到**同一真实路径**；文件符号链接按目标路径去重 |
| 同哈希换位置 | `elif a.file_path != path_posix: a.file_path = path_posix` 只在**哈希被重算**的分支（新资产/版本失效/`--force`）执行 | 普通重跑走 "skip" 快速路径，**不会纠正路径漂移**，复原错位会长期表现为 `db_missing_file` |
| 扫描链接 | `scan_tree` 单次遍历收集真实目录/目录链接/文件（含文件符号链接），`real_key()` 环路保护、`max_depth=40` | 目录链接（junction）必须一起移走或保持指向；断链时该子树不进扫描 |
| watcher 实时事件 | `DebouncedEventHandler.on_deleted` → `_put("delete", ...)`；`WatchService` 里 `self.ing.remove(p, policy=self.delete_policy)` | **移出即视为删除**，且 `delete_policy` 默认 `index_file`（删索引 + 删原文件） |
| watcher 移动事件 | `on_moved` → `_put("move", src, dest)` → `self.ing.move(...)`；目录移动走 `rewrite_prefix` | 若"移出"发生在 watcher 监听范围内且被识别为 move，会**改写 DB 路径**到临时目录 |
| watcher 周期补扫 | 默认 `rescan_interval=300`；`_rescan()` 里 `gone = known - found`，但 `rescan_delete=False` 默认**一律保留**；显式开启时还要「差集 + 逐条 stat 确认 + 上限 200」三道护栏 | 补扫本身不会误删；但实时 delete 事件不受这些护栏约束 |
| 安全护栏 | `run_watcher.py` 明示「本地原文件缺失的数据默认保留（补扫只补入库）」 | 只保住"补扫差集"，保不住"实时删除事件" |
| 对账 | `reconcile.py` 产出 `db_missing_file.csv`；`resync_projection.py` 只报告「SQLite 有记录但无向量」，**不修路径** | 移出期间出现缺失报告属预期；复原后必须归零 |

### 1.3 负面影响清单

1. **最严重：watcher 未停 → 真删库 + 删原文件。**
   `delete_policy=index_file` 会 `media_tbl.delete(...)`、`s.delete(a)` 级联删
   `asset_tags / faces / annotation_suggestions`，并 `file_to_unlink.unlink()`。
   此时"移到暂存目录"的文件可能被直接删掉，且向量/标签/人脸全丢，只能重新入库。
2. **移出路径落在监听范围内 → DB 路径被改写。**
   `move` / `dirmove` 事件会把 `file_path` 改成暂存目录；复原后 DB 指向不存在的位置，
   而普通 `ingest_all` 的 skip 分支不会纠正（见 1.2），造成长期漂移。
3. **复原位置/链接不一致 → 预览与对账异常。**
   DB 存 `resolve()` 后的真实路径；若文件符号链接换了目标、或目录链接（junction）
   指向变化，`p.is_file()` 仍可能为假，Web 预览 404、`db_missing_file` 不归零。
4. **移出期间服务在线 → 检索到"有索引无原文件"的资产。**
   `is_searchable` / 向量行都还在，结果卡片能正常出，但预览取不到文件；
   `reconcile.py` 会报 `db_missing_file`，`doctor.py` 指标出现偏差。
5. **内容重复文件（相同 SHA-256）风险。**
   `assets.file_hash` UNIQUE + 批内同哈希去重：如果新文件与某个已移出的旧文件
   内容完全相同，会命中 `by_hash` 里那条旧资产并把它 `file_path` 改成新路径；
   复原旧文件后，旧路径反而变成"未入库"，需再跑一次补扫（此时走文件哈希命中、
   把路径改回去，仍然来回一次）。**建议按内容去重，或对重复文件单独处理。**
6. **搬运本身的 I/O 与中断风险**：大目录 move 到同一分区是元数据操作很快，
   跨分区则是完整复制；中途失败会留下"半移出"状态，必须记录清单、逐项复原。

### 1.4 推荐操作规程（把风险降到零）

```bat
REM 0) 停掉后台监控与定时巡检（任务计划程序里禁用 sweep / watcher），确认无 python 进程占用
REM 1) 记录已入库清单，供复原核对
python scripts\check_paths.py --show 0
REM 2) 把「已入库」文件移到 samples 之外的暂存目录（不要落在任何监听根内），保留相对目录结构
REM    目录链接(junction)与文件符号链接：要么整体不动，要么连链接一并迁出并原样复原
REM 3) 只入库新文件（可带 --tags；--tags 会自动登记 node_tags.json）
python scripts\ingest_all.py data-a\samples --tags node-A --faces --faces-video --batch 16

REM 4) 复原：严格回到原逻辑路径 / 原链接指向
REM 5) 复原后体检，必须为 0
python scripts\check_paths.py
python scripts\reconcile.py
python scripts\tag_stats.py

REM 6) 全部确认后再恢复 watcher / 定时巡检
```

**判定标准**：`check_paths.py` 输出 `路径缺失 0 | ✓ 全部回位`，
`reconcile.py` 的 `db_missing_file` 为 0，才恢复后台进程。

**异常处理**：

- 复原后 `check_paths.py` 报缺失 → 优先核对链接目标与大小写/分隔符，
  再核对是否落在 `DEFAULT_EXCLUDE_DIRS` 或超过 `max_depth=40`；
  `ingest_all` 的 skip 分支不会修路径，不要指望"再跑一次入库"自动修好。
- 若误开了 `--rescan-delete` 且已产生删除：立即停服，从暂存目录复原文件，
  重新 `ingest_all` 入库；向量/标签/人脸需重算，无法从 DB 侧回滚。
- 若新文件与旧文件内容重复导致路径来回：按内容去重后再操作，或接受一次额外补扫。

### 1.5 本轮新增：`scripts/check_paths.py`

只读体检：`select(Asset.file_path).yield_per(1000)` 流式扫描（24 万资产不拉全表），
逐条 `Path.is_file()`，统计 `missing_paths / missing_symlinks`，打印前 N 条样例，
原子写 `data_dir/path_check.json`。**不修任何行、不删任何文件、不重算向量**，
唯一写入是辅助 JSON；DB 不可读时退出码 1 并打印原因，落盘失败只告警不影响结论。
补齐了"复原后无法快速确认所有路径回位"的操作缺口。

---

## 第二部分：新子数据集的 `annotate_vlm.py` 打标签

### 2.1 用户观察属实

原实现里 `PROMPT` 是固定文本「请描述这张图片的内容，并给出 6-12 个中文标签…」，
**完全不读取库中已有标签**；`pick_assets()` 只按 `media_type` / `asset_id` /
`--only-missing` 过滤，没有按目录范围圈定新数据集的能力。
结果就是：每来一批新数据，VLM 自由造词，`室内`/`屋子`/`室内场景` 这类同义词
不断进入 `tags` 表，标签参考面板越来越散、表达式也越来越难写。

### 2.2 断点续跑语义（先澄清"每次重新生成"）

并非每次全量重推：缓存 `MS_DATA_DIR/annot/vlm_cache.jsonl` 是**追加写**，
`do_annotate()` 用 `done_status = {"ok"} | skip_status` 跳过已有 `status=ok` 的 asset_id，
失败/被拦截下次自动重试；`--only-missing` 再按已写入的 AI 建议（`source=ai`）二次过滤。
所以**新子数据集天然只推理新增资产**，旧数据不会被重新生成标签。
真正的缺口是「新标签不与旧标签词表对齐」。

### 2.3 本轮实现

**（A）范围圈定**：新增 `--path-prefix`（可重复 / 逗号分隔），
`pick_assets()` 用 `canon()` 归一化后精确到目录边界（`.../newset` 不误命中
`.../newset2`）；另加 `--skip-tagged` 跳过已有 `asset_tags` 的资产，
与 `--only-missing`（按建议表）口径互补。

**（B）受控标签词表**：新增 `--tag-vocab {none,sqlite,stats,cache,file}`
（默认 `none`），由 `app/modules/admin/tag_stats.py` 提供数据源：

| 值 | 数据源 | 适用 |
|---|---|---|
| `sqlite`（推荐） | `tags LEFT JOIN asset_tags` 按资产频数 | 库内已批准标签，权威口径 |
| `stats` | `tag_stats.json`（上一轮新增的统计文件） | 已有统计、想免查库 |
| `cache` | `vlm_cache.jsonl` 里 `status=ok` 的标签 | 还没批准、但缓存已有大量结果 |
| `file` | 自定义 JSON（数组或 `{tags:[...]}`） | 人工审定的词表 |

`build_vocab()` 按频数降序 + 名称升序取 Top N（默认 120、总字符上限 1200），
`_clean_vocab()` 过滤空/超长/换行/控制字符；任何数据源损坏都返回空词表 +
来源说明，**绝不阻断标注**。`--tag-vocab-save` 另存 `annot/tag_vocab.json` 供审查复用。

**（C）prompt 注入**：`app/core/vlm_backends.py` 新增 `with_tag_vocab(prompt, vocab)`，
只在词表非空时追加一段「库内已有标签词表，请优先从中选用语义相符的词（原样使用，
不要造同义词）；确有新概念再补充新标签：…」。
`HttpVlmBackend` 新增可选 `tag_vocabulary`，`self.prompt = with_tag_vocab(PROMPT, ...)`；
`_request()` 四个分支与 `_request_batch()` 全部改用 `self.prompt`。
**默认不传 → PROMPT 与历史版本逐字一致**，`annotate_vlm.py` 仅在词表非空时才把
`tag_vocabulary` 作为 kwarg 传给 `build_pool`，兼容所有既有调用与验证桩。

**（D）完整链路**（新子数据集，无需重跑旧数据）：

```bat
python scripts\annotate_vlm.py --providers ollama --only-missing ^
    --path-prefix data-a\samples\newset --tag-vocab sqlite --tag-vocab-save ^
    --concurrency 4 --model ollama=qwen2.5vl:7b --batch-size 1
python scripts\annotate_vlm.py --apply
python scripts\approve_all_ai.py
python scripts\resync_projection.py --apply
python scripts\tag_stats.py
```

`--apply` 仍**不需要** provider/model/词表参数，默认读同一个
`MS_DATA_DIR/annot/vlm_cache.jsonl`；产出 `proposed` 后必须批准 + 投影同步才生效。

### 2.4 异常处理

- 词表模块不可用（stub 注入加载、部署缺包）→ 打印提示并返回空词表，标注继续；
- 词表为空（新库/数据源空）→ prompt 保持原样，不追加空列表；
- 标签名含引号 / 单引号 → 由 `_clean_vocab` 与 JSON 字面量处理，不进 SQL；
- `--tag-vocab-save` 落盘失败只告警，不影响本轮标注；
- `--path-prefix` 传了不存在的目录 → `pick_assets` 返回空，打印「本次待标 0」后正常结束。

---

## 第三部分：全面代码审核 —— 发现的问题与修复

对前面十问涉及的全部模块做逐文件复核，共修出 **12 处**问题：

| # | 模块 | 问题 | 修复 |
|---|---|---|---|
| 1 | `compiler.py` | `has_tag_signal` 把**纯 NOT 表达式**（如 `!mosaic`）也算相关性信号 → 挂独立 `filter` 通道，但命中行必然不含该标签，命中率全体同分 1.0 → 按 `asset_id` 定序，正是 `compiler.py` 自己注释禁止的等权 RRF 噪声 | 新增 `tag_expr.positive_tags()` 只收集正极性标签（NOT 子树取反）；`has_tag_signal` 改用 `expr_signal`；纯 NOT 仍进 `base_where` 硬约束，语义不丢 |
| 2 | `channels/text_filter.py` | 打分集合用 `node.tags`（含 NOT 子树），`cat AND !mosaic` 时 mosaic 被计入命中率，分数反向 | 改用 `positive_tags(node)` |
| 3 | `compiler.py` | 兜底分支抛 `ValueError`，router 的 `CLIENT_ERRORS` 不含它 → 防御路径会变 500 | 统一抛 `TagExprError`，归 400 `invalid_tag_expr` |
| 4 | `admin/tag_stats.py` | `--include-lance` 调 `ensure_media_table` / `ensure_face_table`，这两函数在表不存在时 **`create_table`** → 一次"只读统计"会凭空建空表 | 改为 `connect()` + `list_table_names()` + `db.open_table()`，纯只读；表名兼容对象/字符串 |
| 5 | `admin/router.py` / `admin.html` | 统计文件未生成时 `GET /tag-stats` 只返回 `available=false`，`node_tags` 丢失 → 「显示节点信息」开关在首次扫描标签前完全失效 | 端点在未生成时也返回 `read_node_tags()`；前端 `loadTagStats` 保留 `{node_tags:...}`，`renderTagStats` 单独处理无 `tags` 的分支 |
| 6 | `admin.html` | `doSearch` 与异步 `loadTagStats(false)` 竞态：首次搜索早于统计返回 → 节点开关不生效 | `doSearch` 开头 `if(!tagState.loaded) await loadTagStats(false)` |
| 7 | `admin.html` | 标签 chip 的 `onclick="appendTagExpr('${...}')"` 直接拼单引号：标签名含 `'` 时经 `escHtml` 解码后破坏 JS 语法、可注入 | 改用 `escHtml(JSON.stringify(...))` 生成 JS 字符串字面量 |
| 8 | `admin.html` | 智能模式 `reqBody` 未透传 `filters` → `tag_expr` 只在结果层生效，「仅参与检索」档静默失效，RAG 总结看到未收窄结果 | 透传 `filters` 与 `per_asset_limit` |
| 9 | `admin.html` | 「仅过滤结果」(`post`) 档只传表达式时 `/api/search` 因无通道 422，用户只看到后端校验错误 | 提前给出可读弹窗，引导补通道或改用 `both` |
| 10 | `cognitive/service.py` | `build_search_request` 把 AI 提取标签**无条件并进 `tags_any`**，用户写了 `cat OR dog` 时会被 `compile_filters` 以 AND 追加意外收窄；且「至少一个有效输入」判定只看 `tags_any`/`media_type`，纯 `tag_expr`/`tags_all`/属性过滤会误报"无有效输入" | 表达式优先时不合并 AI 标签；判定纳入 `tag_expr`/`tags_all`/`has_mosaic`/`duration_*` |
| 11 | `search/router.py` | 智能模式 `filters` 是裸 dict，经 `CognitiveService` 构 `Filters` 时非法 `tag_expr` 抛 `ValidationError`，`CLIENT_ERRORS` 不含 → 500 | 纳入 `CLIENT_ERRORS`，`_client_error_response` 返回 `invalid_filters` + 截断的 500 字详情 |
| 12 | `annotate_vlm.py` | 新增词表/前缀若用顶层导入，会破坏 `verify_llm_frontend.py` 的 stub 注入加载（该脚本只注册部分真模块） | 词表模块与 `canon` 全部**延迟导入** + 降级实现；词表不可用只提示不中断 |

另外补齐 **3 项能力缺口**：

- `app/modules/search/tag_expr.py::positive_tags()`（正极性标签收集，供 1/2 复用）；
- `app/modules/admin/tag_stats.py` 的 `vocab_counts()` / `build_vocab()` / `write_vocab()`
  （受控词表，见第二部分）；
- `scripts/check_paths.py`（移出/复原后的只读体检，见第一部分）。

### 3.1 兼容性复查

CLI 已有参数默认值、schema、API、检索路径、RRF 权重、安全退出、
「原文件缺失默认保留」、`compact_lancedb.py` 路线 B 四步、阶段 0 基准口径全部未改；
`PROMPT` 默认逐字不变；所有新增开关默认走原路径。

### 3.2 仍需注意 / 未做的事

1. `check_paths.py` 只**报告**路径缺失，不自动修 DB 路径 —— 修路径涉及
   `file_path` UNIQUE 与同哈希归属判定，自动改写风险高，建议人工核对后按需补扫。
2. 词表是**软约束**（prompt 建议），不强制 VLM 只从词表选词；要硬约束需在
   `do_apply()` 做标签归一化映射，那会改变已批准标签语义，本轮不擅动。
3. `--tag-vocab sqlite` 只取**已批准**标签；若希望把 `proposed` 建议也纳入词表，
   用 `--tag-vocab cache`（缓存口径）或先批准。
4. 纯 NOT 表达式现在不做独立召回通道，但仍作为 `base_where` 硬约束；
   超大库上 `NOT (array_has_any(...))` 可能扫较多行，建议与正向条件一起用。
5. 移出/复原操作本身没有做成一键脚本 —— 它涉及停服、跨分区搬运、链接处理，
   自动化风险高于收益，本轮只给规程 + 体检工具。

---

## 第四部分：验证结果

| 验证 | 结果 |
|---|---|
| `verify_shift_vocab_review.py`（本轮新增，49 项） | **49 / 49** |
| `verify_tag_features.py` | **55 / 55** |
| `verify_embed_diag.py` | **44 / 44** |
| `verify_continue.py`（**17 套**串联） | **56 / 56** |
| `verify_round` / `verify_e2e` | 50/50、端到端等价性全通过 |
| `verify_ingest_bugs` / `verify_ingest_disk` / `verify_ingest_review` | 33/33、81/81、53/53 |
| `verify_data_safety` / `verify_compact_plan` / `verify_compact_report` | 106/106、42/42、33/33 |
| `verify_llm_frontend` / `verify_providers` / `verify_proxy` | 88/88、31/31、64/64 |
| `pytest -q` | 87 passed / 2 skipped |
| 187 个 `.py` 编译 / `admin.html` 内联 JS `node --check` | 0 失败 / 全通过 |

新增验证覆盖：真 `scan_tree` 的「移出→只剩新文件→复原后路径集合不变」、
真 SQLite/JSON/缓存的四种词表数据源、prompt 默认逐字不变、
真 `pick_assets` 的目录边界与 `--skip-tagged`/`--only-missing` 组合、
纯 NOT 表达式的三模式与命中率打分、真端点的「统计未生成时 node_tags 可读」
与「智能模式非法表达式不再 500」。

---

## 第五部分：修改文件清单

| 文件 | 改动 |
|---|---|
| `app/modules/search/tag_expr.py` | 新增 `positive_tags()` |
| `app/modules/search/compiler.py` | 纯 NOT 不作相关性信号；兜底异常类型统一 |
| `app/modules/search/channels/text_filter.py` | 打分改用正极性标签 |
| `app/modules/search/router.py` | `ValidationError` 归 400 `invalid_filters` |
| `app/modules/cognitive/service.py` | 表达式优先不合并 AI 标签；通道判定补全 |
| `app/modules/admin/tag_stats.py` | Lance 统计改只读；新增词表构建/保存 |
| `app/modules/admin/router.py` | 统计未生成仍返回 `node_tags` |
| `app/core/vlm_backends.py` | 新增 `with_tag_vocab()` / `tag_vocabulary`；单图与多图 prompt 注入 |
| `scripts/annotate_vlm.py` | `--path-prefix` / `--skip-tagged` / `--tag-vocab*`；延迟导入兼容 |
| `scripts/check_paths.py` | **新增**：复原后只读路径体检 |
| `static/admin.html` | chip 注入防护、智能模式透传、post 提示、统计竞态与 node_tags 兜底 |
| `tools/verification/verify_shift_vocab_review.py` | **新增**：49 项验证 |
| `tools/verification/verify_continue.py` | 纳入第 17 套串联 |
