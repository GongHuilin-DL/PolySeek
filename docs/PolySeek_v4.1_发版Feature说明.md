# PolySeek / media-search v4.1 发版 Feature 说明

> **对比基线**：本文所说「v4」，指《PolySeek_v4_发版Feature说明.md》描述的已发版版本——
> 批量化入库 + 45 家 LLM/VLM 服务配置体系 + 代理网络 + 安全退出 L1/L2 + ONNX GPU 自动选择 +
> 6 个前端 tab + 8 步闭环巡检 + 13 个验证脚本。v4.1 是在该基线上，经过多轮
> 「入库期磁盘占用优化 → 看门狗/整理模块深度审查 → 真机大批量入库复测 → 十问体验改进 →
> 全项目代码复核 → 文档审查 → UI 首次自动任务 → 节点标签规则化过滤」形成的增量发版版本。
>
> 本文只陈述**实际落在代码里**的改进，所有性能数字与验证结果均来自 `docs/实施与审核/`
> 下的历轮报告与 `tools/verification/` 下可重复运行的验证脚本。

---

## 0. 发版概览

| 项 | 内容 |
|---|---|
| 版本定位 | 大库（20 万+ 资产）入库期空间可控、标签检索体系完整、运维与 UI 体验收敛 |
| 兼容性 | **数据库 schema、向量表结构、触发器、既有 REST API、检索向量通道与 RRF 逐字未改**；不新增数据表/列。新增的运行态文件均为 `MS_DATA_DIR` 下的小 JSON：`node_tags.json`、`tag_stats.json`、`node_tag_rules.json`、`tag_vocab.json`、`path_check.json`、`compact_state.json`、`.optimize_state.json`、`compact_reports/` |
| 升级方式 | 覆盖代码文件即可，无需迁移数据、无需重建索引；旧数据、旧搜索行为、旧配置继续可用；新增参数默认全部关闭或保持原语义 |
| 主要风险面 | 在线回收 `--reclaim-every` / `--final-reclaim` 会调用 `cleanup_old_versions`，要求**入库期间无并发 reader 与其它入库进程**；`compact_lancedb.py --step all` 需显式 `--i-have-stopped-all-writers` |

**规模数字一览（v4 → v4.1）**：

| 指标 | v4 | v4.1 |
|---|---|---|
| 标签过滤表达力 | `--tags` 逗号 / `tags_any` 单组 | **任意布尔表达式**（AND / OR / NOT / 括号 / 符号 / 引号标签），前后端同一 AST 语义 |
| 节点标签识别 | 只按 `node_tags.json` 字面登记值精确匹配 | **命名规则 + 白名单**，自动覆盖历史变体与未来新节点 |
| 标签参考 | 无 | `tag_stats.json` 离线全库统计 + 页面触发扫描 + 频数 chips |
| 入库期空间 | 靠末尾 optimize，不释放本次刚产生的旧 data files | **在线回收**（按批 / 按间隔 / 末尾）+ 原地整理四步 + 效果评估基准 |
| 新增管理端 API | 12 个 `/api/admin/llm/*` | **+5 个**（tag-stats / tag-stats/refresh / tag-expr/validate / node-tag-rules GET&POST） |
| 新增运维脚本 | — | **5 个**（`compact_lancedb.py` / `tag_stats.py` / `node_tag_rules.py` / `check_paths.py` / `diagnose_coverage.py` 已有能力对齐） |
| 验证脚本 | 13 个（11 验证 + 2 只读基准） | **22 个验证 + 3 个只读基准/对比工具**（`tools/verification/` 共 25 个） |
| 串联回归 | `verify_continue.py` 47/47（10 套） | **58/58（19 套）** |
| 前端 tab 自动任务 | 人脸身份页仅此一页 | **4 个页面**统一「首次一次 / 切回不动作 / F5 复位」 |
| 项目 / 文档 | 176 个 py、20 份审核报告 | **191 个 py**、28 份审核报告、270 个文件完整包 |

---

## 1. 入库期磁盘占用优化（本版投入最大的部分）

### 1.1 在线回收：`--reclaim-every` / `--reclaim-interval` / `--final-reclaim`

v4 的 `tbl.optimize()` 只合并引用、默认清理 7 天前版本，**本次入库刚产生的旧 data files
不会释放**，一轮 23 万文件入库会在 `data_files/` 堆出成千上万碎片。v4.1 在
`scripts/ingest_all.py` 与 `app/infra/lancedb_client.py` 增加批边界回收通道：

```
批边界（reclaim_every=64）或时间窗（reclaim_interval）→ maybe_reclaim(tbl, min_interval=0)
→ cleanup_old_versions(0)：不改任何行值，只删当前版本之外的旧 data/index/transaction 文件
末尾 --final-reclaim：再收一次，打印 CleanupStats
```

- 三个参数默认全关闭（`0` / `False`），**不给就与 v4 逐字一致**；
- `--reclaim-every` 与 `--reclaim-interval` 取先到者，批边界执行、视频不与图片混批；
- 回收统计独立计数（`调用 / 成功 / 跳过失败`），失败只告警，**不影响入库结果**；
- `cleanup_older_than=0` 的并发 reader 风险在 `UserWarning` 与命令说明中显式提示。

**真机实证**（data-a，238330 个媒体文件、`--batch 16 --reclaim-every 64 --final-reclaim`）：
在线回收 `调用 488 次，成功 488，跳过/失败 0`；末尾 `media_vectors: old_versions: 1,
data_files_removed: 0, transaction_files_removed: 1, index_files_removed: 6`——
`data_files_removed: 0` 恰恰说明批边界已把旧 data files 全部收走，末尾只剩少量元数据文件；
`135427 新增 + 102898 跳过 + 5 失败 = 238330` 与扫描数逐字吻合。

### 1.2 原地整理 `scripts/compact_lancedb.py`（路线 B 四步）

面向已碎片化的存量库，四步硬顺序、每步可独立执行、状态原子落 `compact_state.json`：

| 步骤 | 作用 |
|---|---|
| `inspect --check-files` | 只读体检：`fragments / data_files / version_count / total_files_size` |
| `fingerprint` | 记录整理前指纹（行数、快照） |
| `all --i-have-stopped-all-writers` | 四步执行，**显式停写入开关**为硬前提，含 checkpoint 与能力回退 |
| `verify` | 正确性护栏：`recall@k`、行数、快照一致性；`all` 已包含 |

配套 `tools/verification/stage0_lance_baseline.py`（真实 Lance Ground Truth vs CPU GEMM，
`--self-test` / `--full` / `--repeat`）与 `compare_compact.py`（前后对比报告）。
`compare_compact.py` 新增**同表校验**：比对 `snapshot.n / snapshot.d / snapshot.table`，
行数不一致时明确标注「⚠ 快照不可比，不能直接归因于 compact」，避免 149176 vs 162761
这类不同数据快照被误读成 compact 收益。

### 1.3 optimize 时间窗与参数冲突治理

- `--optimize-min-interval`（跨进程 1800s 时间窗，`maybe_optimize_tbl`）与
  `--no-optimize` 关系澄清：后者整块跳过 `maybe_optimize_tbl`，前者**完全无效**；
  `ingest_all.py` / `ingest_faces.py` / `approve_all_ai.py` / `resync_projection.py`
  同时给两参数时打印「本次不生效（可省略该参数）」告警。
- **修复真 bug**：`--no-optimize` 原本把幂等的 `ensure_scalar_indexes` 一起跳过了，
  而含 `tags` LABEL_LIST 在内的 5 个标量索引正是标签谓词的性能前提。已解耦，
  `sweep.bat` / `sweep.sh` 第 3、6 步的无效参数被清除，第 4 步 `ingest_faces.py` 的
  **有效**时间窗保留并加注释防误删。

### 1.4 看门狗与巡检

- `run_watcher.py` 新增 `--optimize-interval` / `--reclaim-min-interval`（与
  `ingest_all` 的 `--optimize-min-interval` 命名不同，文档已标注）；
- `sweep.bat` / `sweep.sh` 通过 `MS_RECLAIM_EVERY` 环境变量透传，8 步顺序、
  中断码 ≥130 透传、日志口径不变。

---

## 2. 数据一致性与真机大批量入库修复

### 2.1 看门狗 / 整理模块深度审查：6 个 bug

| Bug | 现象 | 修复 |
|---|---|---|
| 在线回收 fragment 判据枚举全部版本 | 版本多时性能与可用性恶化 | 只读当前版本之外，避免全版本枚举 |
| 看门狗全部审计日志被静默丢弃 | 删改操作无痕 | 审计写入链路补齐 |
| 清理脚本「先 commit 再删向量且吞掉失败」 | 留下不可自愈的单向漂移 | 事务顺序 + 失败上抛 |
| `dedup_assets.py` 丢掉重复资产上的标注成果 | 标注数据丢失 | 合并时迁移标注 |
| 删旧行失败被吞掉后仍写新行 | 重复 / 幽灵向量 | 失败即中止该资产 |
| 人脸身份聚类子集调用清空历史 `person_id` 并重写整表 | 聚类成果被抹掉 | 只更新涉及子集 |

另加 6 项非 bug 加固（原子状态、checkpoint、行数护栏、能力回退等）。

### 2.2 整理后首次真实大批量入库：2 个真 bug + 2 项优化

- **BUG-A**：同批同内容文件触发 `UNIQUE constraint failed: assets.file_hash` →
  `app/core/ingest.py` 增加批内重复检测 `intra_dup` 与确定性归并；
- **BUG-B**：1×1 极小图触发 SigLIP processor 通道维歧义 → 预处理尺寸护栏；
- `--tags` 下 skip 快速路径批量化（23 万 skip 不再逐条查库）；
- 安全退出进度展示修复（`[SHUTDOWN]` 断点与 `done/total` 口径）。

### 2.3 批量嵌入等价性护栏的诊断与复检

真机降级日志 `[embedder] 批量差异 0.000748 > 1e-05` 经量化：L2 归一化 `[N,768]`
下 cosine 偏差约 7e-5，比护栏大一个数量级；检索 query 走单样本 `embed_image_bytes`，
放宽 `--verify-epsilon` 或 `--no-verify-batch` 会让**入库向量与检索 query 系统性不同口径**。
因此降级是正确行为（不是「回退到 CPU」，代码中无 CPU 回退路径，准确说法是
**回退到逐样本推理**）。本版改进：

| 改动 | 说明 |
|---|---|
| `_batch_delta` / `_batch_diag` | 降级时打印 cosine、dtype、device、N、sampled，明确「同口径、数据正确但吞吐下降」，并警告不要放宽阈值提速 |
| `VERIFY_SAMPLES = 8` 抽样校验 | 首块参考前向从 N 次（真机 N=727 曾约 1455 次）降到 ≤16 次；`cosine=1.000013` 这类 fp16→fp32 点积越界已裁剪 |
| `recheck_every` + `--embed-batch-recheck` | 降级后每 N 次调用做一次**实测等价性复检**（不是放宽阈值），通过才恢复批量；默认 0 关闭，>0 时才向 embedder 追加 kwarg，保证 stub / 第三方 embedder 兼容 |

### 2.4 其余链路修复

- `pull_model` 流式拉取 10053 二次失败：补齐断流时序的双保险（在 `httpx.stream`
  上下文内读完再判状态码），可读错误信息；
- 正确性护栏误报：`recall@k = 1.0` 被误判为失败、阻断阶段 1 立项，只改两个**只读**
  验证脚本，产品代码零改动；
- 在线回收后「旧句柄能否继续写」已实测排除，无需停服重开句柄。

---

## 3. 标签体系：从标量筛选到完整参考与检索

> 标签属于**标量检索 / 条件筛选**，与文本、图像、人脸的向量相似性检索是两套机制；
> 标签表达式经受控谓词参与 prefilter 与独立标签通道，不进入 RRF 的向量融合。

### 3.1 `app/modules/search/tag_expr.py`：布尔表达式引擎

```
cat AND (dog OR "white cat") && !mosaic
NOT (NodeA | NodeB)
卧室, 吊带            ← 逗号=OR，兼容旧「标签过滤 (逗号分隔)」
```

- **安全**：只输出固定模板 `array_has_any(tags, [...])` 与 AND/OR/NOT 组合，
  标签名 `_lit` 单引号加倍转义，**绝不拼接任意 SQL**；词法白名单式；
- **硬上限**：表达式 2000 字符 / 400 token / 200 节点 / 深度 32 / 标签名 64；
- **同一 AST** 同时用于后端 prefilter 谓词（`compile_filters`）与前端结果层复核
  （`evalTagExpr`），130 组前后端交叉验证 0 不一致；
- `positive_tags()` 只收集正极性标签：纯 NOT 表达式不挂独立召回通道，
  避免 compiler 明令禁止的**等权 RRF 噪声**；
- `Filters.tag_expr` 在 Pydantic DSL 入口即校验（非法 → 422 / 400 + 可读 code），
  `GET /api/admin/tag-expr/validate` 供 UI 即时反馈。

### 3.2 离线标签统计与标签参考

- `app/modules/admin/tag_stats.py` + `scripts/tag_stats.py`：SQLite `tags LEFT JOIN
  asset_tags` 主表、`pending_tags`（proposed 建议，不计入主集合）、`node_tags`、
  `--include-lance` 可选投影漂移核对（只读打开、绝不 `create_table`）；
  原子写 `tag_stats.json`，坏 JSON / 库不可用一律容错；
- 端点 `GET /api/admin/tag-stats` / `POST /api/admin/tag-stats/refresh`，
  页面「🏷️ 标签参考」「🔄 扫描标签」直接加载；频数 chips 点击即 AND 加入表达式；
- **`--no-optimize` 解耦后 `ensure_scalar_indexes` 必建**，标签谓词性能前提恢复。

### 3.3 节点标签规则化过滤（多库 `--tags` 口径不一致）

同一库多次入库用了 `NodeA` / `NodeB` / `node-B` / `node-B ` / `NodeC ` /
`NodeS` / `NodeS--faces` 等变体，旧开关只按 `node_tags.json` 字面登记值精确隐藏。
v4.1 新增 `app/modules/admin/node_tag_rules.py`：

```
默认规则（fullmatch + IGNORECASE，作用于空白规范化后的标签名）：
  node[-_][a-z0-9]+(?:--[a-z0-9_-]+)*
  node[a-z](?:--[a-z0-9_-]+)*
隐藏 = 登记值 ∪ 规则命中 − 白名单
```

- 白名单**只折叠空白、大小写精确**、优先级最高：避免内容标签 `nodes` 误保护节点标签
  `NodeS`（真库复测抓到并修正）；`enabled=False` 精确退回旧行为；
- 硬上限 32 条规则 / 200 字符 / 256 白名单；非法正则保存前拒绝且**不落盘**
  （API 400 / CLI 退出码 1），坏文件回退默认，空目录不创建 `meta.db`；
- `GET/POST /api/admin/node-tag-rules`、`scripts/node_tag_rules.py --show /
  --add-pattern / --add-whitelist / --enable / --disable / --reset`，
  页面「标签参考 → 节点标签规则」可编辑并查看命中 / 保护明细；
- `tag_stats.build_stats()` 与 `/tag-stats` 实时叠加规则视图，**统计文件过期或未生成也生效**。

> **关键设计边界**：规则只作用于**标签显示与参考**，绝不组装成 `NOT (...)` 送进检索谓词——
> 那会变成「排除带节点标签的资产」，把结果清空。

### 3.4 标签作用方式三档与节点信息开关

- `检索 + 结果复核（推荐）` / `仅参与检索（服务端谓词）` / `仅过滤结果（客户端）`，
  三模式与 browse / 无过滤路径逐字保持；post 档缺检索通道时提前给可读提示；
- 「显示节点信息」开关由 `ingest_all.py --tags` 自动登记 `node_tags.json` 驱动，
  只影响展示不影响判定；统计未生成时服务端仍返回 `node_tags`。

---

## 4. UI 体验改进

### 4.1 四个面板统一「首次自动任务」

人脸身份页原有 `personsLoaded` 范式扩展到**资产列表 / 标注审核 / LLM 配置**：
本次页面生命周期内首次进入面板自动执行一次初始化，之后切走再切回**不自动执行任何操作**，
由页面按钮手动触发或 F5 / Ctrl+F5 复位。

| 面板 | 改前 | 改后 |
|---|---|---|
| 标注审核 | 每次切回 `loadSuggestions(1)`，页码与勾选被重置 | `suggestionsAutoLoaded` 严格单次 |
| LLM 配置 | 每次切回完整 `initLlmConfig()`（≥5 个接口且重写表单） | `llmAutoLoaded` + `llm-config.js` 的 `inited` 二次护栏 |
| 资产列表 | `total===0` 时每次切回重试 | `assetsAutoLoaded` 严格单次 |

状态**只放内存、不写 localStorage**，刷新后首次自动任务照常执行；脚本未加载完成不消耗
首次机会；失败不在切回时偷偷重试；用户动作后的内部刷新（删除 / 批准 / 批量 / 保存配置）
保持原状。

### 4.2 其它前端加固

- `escHtml(JSON.stringify(...))` 生成 onclick 字面量，标签名含引号不会破坏 JS；
- 智能模式透传 `filters` 与 `per_asset_limit`、`ValidationError` 归 400；
- `doSearch` 等待标签统计加载完成，避免「显示节点信息」开关竞态失效；
- `cognitive` 通道判定纳入 `tag_expr` / `tags_all`，表达式优先时不再把 AI 标签并进 `tags_any`。

---

## 5. 标注、移出/复原与新子数据集运维

### 5.1 标注可完全独立后置

`annotate_vlm.py` 断点续跑（缓存只跳过 `status=ok`），`--apply` 默认与推理共用
`MS_DATA_DIR/annot/vlm_cache.jsonl`（`--cache` 可省略），`META_TAGS` / `VISUAL` 只服务
`--fill-queries` 评测文本、推理与 `--apply` 都不引用。**标注可在入库完成后任意时刻单独跑**；
`--apply` 只产出 `proposed`，后续仍需批准 + 投影同步才生效。

### 5.2 新子数据集：参考库内已有标签

| 参数 | 说明 |
|---|---|
| `--path-prefix` | 精确到目录边界（`newset` 不误命中 `newset2`）；**双口径** resolved + literal，兼容 Windows 8.3 短名展开与 junction 目标侧 |
| `--skip-tagged` | 跳过已有标签资产 |
| `--tag-vocab {none,sqlite,stats,cache,file}` | 高频词表注入 prompt，默认 `none` 时 PROMPT 与历史逐字一致 |
| `--tag-vocab-save` | 原子保存词表到 `tag_vocab.json` |

词表只是软约束，任何数据源不可用都只提示不中断；`build_vocab` 有 1200 字符 / 64 字符
标签长 / 控制字符清洗上限。

### 5.3 移出/复原与路径体检

`ingest_all.py` 是纯正向补入库，移走已入库媒体只留新文件可减少扫描量，但**必须先停
watcher 与定时巡检**（实时 delete 事件会真删库且默认 `delete_policy=index_file` 连原文件一起删，
move 事件会改写 DB 路径）。复原必须回到原逻辑路径与链接指向（DB 存 `resolve()` 真实路径）。
新增 `scripts/check_paths.py` 只读流式核对全部 `file_path`、原子写 `path_check.json`，
不修行 / 不删文件 / 不重算向量，输出「路径缺失 0」后才可恢复后台进程。

---

## 6. 工程化、文档与验证脚本加固

| 项 | 修复 / 改进 |
|---|---|
| 验证脚本 GBK 崩溃 | `verify_tag_features.py` 第 4 节 `subprocess.run(text=True)` 未指定编码，Windows 中文控制台按 cp936 解码含中文标签的 UTF-8 输出 → `_readerthread` 抛 `UnicodeDecodeError`、`stdout=None` → `json.loads(None)` 崩。改为显式 `encoding="utf-8"` + node 同时写 `expr_cross.json` 由父进程兜底；丢弃全部 stdout 的极端模拟下 88 组交叉验证仍真实执行 |
| `--path-prefix` 静默漏标 | 相对路径前缀 vs DB 绝对 `resolve()` 路径 → 匹配 0 个资产却「跑成功」；`_prefixes()` 同时保留 resolved 与 literal 两种 canon 前缀 |
| `compare_compact.py` | 新增同表校验，不同行数快照标注「不能直接归因于 compact」 |
| 《常用命令.md》审查 | 逐条与 `argparse` 核对：命令参数全部存在；修正「`--no-optimize` 与 `--optimize-min-interval` 已兼容」的错误描述（实为二选一、后者无效）；补齐 watcher 参数命名差异、`--batch` 语义、在线回收前提、`--cache` 可省略、`ingest_faces.py --tags` 空格分隔等口径 |
| 巡检脚本清理 | `sweep.bat` / `sweep.sh` 第 3、6 步删掉与 `--no-optimize` 同给的无效参数并加注释；`bash -n` 通过 |
| 控制台编码 | 沿用 v4 `configure_console()` + 子进程 `PYTHONIOENCODING=utf-8`，新增验证脚本统一显式 UTF-8 捕获 |

---

## 7. Bug 修复清单（按轮次汇总）

| 轮次 | 数量 | 代表问题 |
|---|---|---|
| 看门狗 / 整理深度审查 | 6 | 审计日志丢弃、清理脚本单向漂移、`dedup_assets` 丢标注、聚类清空 `person_id` |
| 真机大批量入库复测 | 2 + 2 | `UNIQUE file_hash` 批内冲突、1×1 图通道维歧义、skip 批量化、进度展示 |
| 十问体验改进 | — | 标签表达式引擎、统计、开关、参数解耦与冲突告警 |
| 全项目代码复核 | **12** | 纯 NOT 误挂召回通道、filter 打分计入 NOT 子树、compiler 兜底 500、Lance 只读统计意外 `create_table`、chip onclick 注入、智能模式漏传 filters、新增导入破坏 stub 加载等 |
| 文档审查延伸 | 3 | GBK 解码崩溃、相对 `--path-prefix` 静默漏标、对比基准口径 |
| Windows 短名复测 | 1 | `_prefixes()` 只 resolved 导致目标机静默返回 0 资产，改双口径 |
| 节点标签规则复测 | 1 | 白名单大小写不敏感导致 `nodes` 误保护 `NodeS`，改大小写精确 |

---

## 8. 验证体系与发版门禁

### 8.1 本版新增验证脚本（9 个）

| 脚本 | 覆盖 | 结果 |
|---|---|---|
| `verify_node_tag_rules.py` | 真 SQLite 11 种节点标签变体 / 白名单 / 端点 / 前后端语义交叉 / CLI 端到端 | **39/39** |
| `verify_tab_auto.py` | 抽出真实 `switchTab` 用 node 跑面板切换 / F5 重载 / 脚本延迟加载三场景 | **29/29** |
| `verify_tag_features.py` | 标签表达式引擎、三模式集成、前后端 130 组交叉、统计与端点 | **60/60** |
| `verify_shift_vocab_review.py` | 移出/复原依据、受控词表、prompt 不变、审核修复 12 项、巡检参数清理 | **68/68** |
| `verify_embed_diag.py` | 批量降级诊断、抽样校验、复检开关、stub 兼容 | **44/44** |
| `verify_ingest_bugs.py` | 真库批内重复 / 极小图 / 批量等价 | **33/33** |
| `verify_compact_report.py` | 整理报告与同表快照校验 | **38/38** |
| `verify_ingest_review.py` | 入库审计链路 | **53/53** |
| `verify_ingest_disk.py` | 在线回收、sweep 透传、真库投影 | **81/81** |

### 8.2 门禁结果（最终态）

```
pytest -q                          → 87 passed, 2 skipped
verify_continue.py                  → 58 / 58，19 套串联回归全 OK
全项目 191 个 .py 编译              → 0 失败
node --check（admin.html 内联 JS + llm-config.js）→ 通过
bash -n scripts/sweep.sh            → 通过
GBK 模拟（PYTHONIOENCODING=gbk）    → 验证脚本退出码 0，不降级验证力度
```

其余既有脚本：`verify_llm_frontend` 88/88、`verify_data_safety` 106/106、
`verify_proxy` 64/64、`verify_round` 50/50、`verify_compact_plan` 42/42、
`verify_providers` 31/31、`verify_e2e` 逐字段等价、`verify_similarity_stage0` 84/84 全绿。
`tools/verification/` 共 25 个 py：22 个验证脚本 + 3 个只读基准 / 对比工具
（`bench_similarity.py`、`stage0_lance_baseline.py`、`compare_compact.py`）。

---

## 9. 命令与参数变化速查（升级时最需要看的）

| 场景 | v4 写法 | v4.1 推荐写法 |
|---|---|---|
| 大批量入库 | `--batch 16 --no-optimize --optimize-min-interval 1800` | `--batch 16 --no-optimize --reclaim-every 64 --final-reclaim`（删掉无效的 `--optimize-min-interval`） |
| 碎片体检 | — | `compact_lancedb.py --step inspect --check-files` → `fingerprint` → `all --i-have-stopped-all-writers` |
| 前后对照 | — | `stage0_lance_baseline.py --out ... --full --repeat 2` + `compare_compact.py`（须同表同快照） |
| 全库标签统计 | — | `python scripts\tag_stats.py` 或页面「🔄 扫描标签」 |
| 标签过滤 | `tags_any` 单组 / 逗号 | 直接输入 `卧室 AND (吊带 OR 睡衣) AND !NodeB`，选作用方式 |
| 节点标签变体 | 逐个登记 | `python scripts\node_tag_rules.py --show` / `--add-whitelist` |
| 新子数据集标注 | 全量 `--only-missing` | 追加 `--path-prefix "<newset>" --tag-vocab sqlite --tag-vocab-save` |
| 移出/复原后自检 | — | `python scripts\check_paths.py` + `reconcile.py` + `tag_stats.py` |
| 巡检 | `scripts\sweep.bat` | `set "MS_RECLAIM_EVERY=64"` 再跑；8 步与中断码不变 |
| 批量嵌入降级 | 永久降级 | 可选 `--embed-batch-recheck 64` 实测复检（默认仍 0，不改行为） |
| 回归自检 | `verify_continue.py` + `pytest -v` | 仍为总入口（19 套串联），或按《常用命令.md》二节逐脚本跑 |

**不变的部分**：`MS_NODE_ID` / `MS_DATA_DIR` / `MS_EMBED_DEVICE` / `VLM_PROVIDERS` /
`MS_REMOTE_NODES` 语义与端口规划；45 家 LLM provider / 12 个 `/api/admin/llm/*` 端点；
`--batch` 默认 16、`--batch 1` 精确回退；`annotate_vlm.py --apply` / `approve_all_ai.py` /
`resync_projection.py --apply` / `rebuild_indexes.py` 调用方式；数据库、向量表、触发器、
既有 REST API 与 6 个前端 tab；安全退出退出码 130/143/145；「本地原文件缺失默认保留」。

---

## 10. 升级指引

1. **覆盖代码**：解压新版到项目根，保留原有 `MS_DATA_DIR` 各目录（数据库、LanceDB、缓存、日志、配置）。
2. **无需数据迁移**：schema / 触发器 / 向量表 / 索引均不变；新 JSON 文件（`node_tags.json`、
   `tag_stats.json`、`node_tag_rules.json` 等）在首次使用对应功能时自动原子生成，缺失一律走容错默认。
3. **想启用在线回收**：确认入库期间已停服且无其它入库进程，再加
   `--reclaim-every 64 --final-reclaim`；不加则行为与 v4 完全一致。
4. **已有碎片化存量库**：按路线 B 四步整理，先 `inspect --check-files` 与 `fingerprint`，
   再 `all --i-have-stopped-all-writers`，最后 `verify`；前后对比必须同一数据快照。
5. **多库 `--tags` 口径不一致**：先 `python scripts\node_tag_rules.py --show` 看命中，
   把误伤的内容标签加白名单；不要靠改检索表达式去「排除节点标签」。
6. **回归自检**：`python tools\verification\verify_continue.py` + `pytest -v`；
   Windows 建议 `PYTHONUTF8=1` / `PYTHONIOENCODING=utf-8`（v4 已建议，沿用即可）。
7. **批量嵌入若再次降级**：不要 `--no-verify-batch`、不要放大 `--verify-epsilon`、
   不要改 `torch.float32`；可加 `--embed-batch-recheck 64` 让它实测复检。

---

## 11. 已知取舍与边界（发版须知）

- 在线回收 `cleanup_older_than=0` 会删除当前版本之外的全部旧版本，**任何仍持有旧版本的
  并发 reader / writer 会失败**；必须停服且停其它入库进程。
- 批量嵌入降级是**逐样本推理**而非 CPU 回退（无 CPU 路径，`MS_EMBED_DEVICE=cuda` +
  `torch.float16` 不变）；降级后整批逐样本重算不能省（同口径正确性的前提）。
  彻底拿回批量吞吐需单独立项改 processor 口径并经首块校验与 stage0 护栏实测。
- 标签规则只收敛**标签显示与参考**，不改变任何资产、标签、向量、schema 或检索谓词；
  白名单按「折叠空白、大小写精确」比对，规则本身忽略大小写。
- `tag_stats.json` 是离线快照，需要最新频数请点「🔄 扫描标签」或跑 `tag_stats.py`；
  规则视图则是实时的，统计文件过期不影响节点开关。
- `--include-lance` 与 `stage0_lance_baseline.py --full` 在大库 / 外置盘上较慢，
  默认关闭；阶段 0 实测显示外置盘 64637 fragment 环境下瓶颈是小文件元数据 IO，
  端到端收益仅 1.05~1.25×，**须先 compaction + 旧版本清理并重评**才可进入阶段 1。
- `pick_assets` 启动时仍对每个文件做一次 `is_file()` stat，只影响启动耗时。
- API Key 明文存 `MS_DATA_DIR/llm_config.json`（页面 `***` 脱敏），可用环境变量替代；
  缓存键仍为 `asset_id`，换模型重算需 `--force`。
- 检索向量通道、RRF、路线 B 四步、安全退出、「原文件缺失默认保留」逐字未动；
  硬杀（`taskkill /F`、`kill -9`、断电）仍由 L2 崩溃安全链路兜底。
- 暂缓项（刻意未改）：S3 `/api/preview` 白名单、S4 精确清理残留帧向量、
  S11 稳定 `person_id` / 增量聚类、检索相似度 CPU/GPU/混合加速阶段 1——
  均会改变既有 API 行为、既有数据或核心检索路径。

---

## 12. 发版结论

v4.1 在**不改动数据库结构、既有 API、检索向量通道与 CLI 默认行为**的前提下，把
20 万+ 资产入库从「末尾 optimize 不释放本次碎片」升级为带在线回收与时间窗的可控流水线，
补齐了看门狗 / 整理 / 大批量入库链路的 20 余处真 bug，把标签从单组标量筛选项升级为
「任意布尔表达式 + 全库统计 + 规则化节点标签 + 白名单」的完整体系，统一了 4 个前端面板的
首次自动任务语义，并为新子数据集标注、移出/复原、发版文档提供了可重复的运维与验证闭环。
最终门禁 `pytest` 87 passed / 2 skipped、`verify_continue.py` 58/58（19 套串联）、
191 个 py 编译 0 失败、内联 JS 与 `sweep.sh` 语法全通过。

> 历轮 28 份审核 / 方案 / 性能 / 修复报告见 `docs/实施与审核/`，手册见
> 《media-search 入库期磁盘占用优化使用手册_v4.1.md》（附 A–H）与《常用命令.md》。
