# PolySeek v4.1 节点标签「命名规则 + 白名单」过滤：需求分析与实现报告

> 本轮只做一件事：让 UI 能按**命名规则**识别并过滤掉同一个库里因多次
> `--tags` 口径不一致而堆积的多种 node tags 变体，并提供白名单防误过滤。
> 后端数据、检索谓词、RRF、入库 / 整理 / 看门狗、schema、安全退出全部不动。

---

## 一、先读第一段日志（不改代码，仅结论）

```
[FINAL-RECLAIM] media_vectors: OK cleanup_old_versions(0): ... old_versions: 1,
  data_files_removed: 0, transaction_files_removed: 1, index_files_removed: 6 ...
在线回收: 调用 488 次，成功 488，跳过/失败 0
完成: 新增 135427, 修复 0, 跳过 102898, 缺失 0, 失败 5
本次写入 media 行 143080，face 行 217221
media_vectors 总计 313064 行 / face_vectors 总计 315018 行
```

**这是健康的收尾日志，在线回收确实生效了**：

| 证据 | 判读 |
|---|---|
| `135427 + 102898 + 5 = 238330` | 与「找到 238330 个媒体文件」逐字对得上，没有文件被静默丢掉；`缺失 0` |
| 在线回收 `488/488` 成功、跳过/失败 0 | `--reclaim-every 64` 在批边界生效；约 2 张表 × 244 个批边界（238330/16/64 ≈ 233，加视频批与末尾两次），量级吻合 |
| 末尾 `data_files_removed: 0` | **关键**：本次入库新产生的旧 data files 已在批边界全部回收，末尾只需清 1 个 transaction 文件 |
| `index_files_removed: 6` | 旧版本的标量索引文件；`ensure_scalar_indexes` 已与 `--no-optimize` 解耦，当前版本索引完好，不影响 prefilter |
| `bytes_removed: 2556836`（≈2.4MB） | 末尾回收量很小，正说明没有堆积到整理阶段才释放 |
| `失败 5` | 入库循环会逐条打印 `[ERR] 文件名: 原因`（`scripts/ingest_all.py` 217–218 行）。在完整日志里搜 `[ERR]` 即可定位；直接重跑同一条命令会幂等跳过已入库文件并重试这 5 个，**不要加 `--force`** |
| `media 313064 / face 315018` | 新增 143080 条 media 行含视频帧，face 行含多帧/多探针；与之前整理后的 162761/93067 之间的差额包含期间其它入库运行，不做精确归因 |
| `failed_deletes:` 后面被截断 | 控制台换行截断，不是报错；`OK` 前缀与 `跳过/失败 0` 已说明成功 |

本段没有需要修复的问题，按用户要求不动这一部分。

---

## 二、需求分析：为什么「只过滤一个 tags」不够

### 2.1 变体从哪来

对照源码，节点标签的唯一来源是 `scripts/ingest_all.py --tags`（逗号分隔），
它把字面值经 `merge_node_tags()` 累积写进 `data_dir/node_tags.json`，
同时把该标签打到资产上并投影到 Lance 的 `tags` 列。
但不同入口的口径并不一致：

- 《常用命令.md》用 `--tags "%TAGS%"` → `NodeA` / `NodeB` / `NodeC` / `NodeS`；
- `scripts/sweep.bat` 用 `--tags %NODE_ID%`，默认 `node-A`，也可能是 `node-B`；
- `scripts/ingest_faces.py --tags` 是 **空格分隔**的 `nargs="+"`，手工补人脸时容易写出
  `NodeS--faces` 这类带后缀的标记；
- 命令行引号 / 尾空格、历史版本脚本、跨库合并留下 `NodeB ` / `node-B ` / `NodeC `。

于是同一个库里出现：`NodeS`、`NodeS--faces`、`NodeB`、`node-B`、
`NodeB `、`node-B `、`NodeA`、`NodeC `、`node-A`、`node-standalone` 等。

### 2.2 旧实现的真实缺口

`static/admin.html::visibleTags()` 是：

```js
const nt=new Set(tagState.stats.node_tags||[]);
return arr.filter(t=>!nt.has(String(t)));
```

即只按 `node_tags.json` 里的**登记值精确匹配**隐藏。历史变体只要没被某次
`--tags` 以完全相同字面值登记过，就会继续出现在：
① 智能搜索结果卡片；②「标签参考」的标签 chips（还会被当成内容标签点进表达式）。
逐个把这些变体补登记到 `node_tags.json` 是穷举，覆盖不了未来新节点和新后缀。

### 2.3 需求口径确认

| 要求 | 实现口径 |
|---|---|
| 发掘命名规律、正则类过滤、避免穷举 | 默认两条 Python 正则，对规范化标签名做 `fullmatch + IGNORECASE` |
| 过滤掉这些标签 | 过滤的是**标签本身的显示与参考**，不是「排除带这些标签的资产」 |
| 白名单防误过滤 | 白名单优先级高于登记值与规则，命中即不隐藏 |
| 与之前风格对齐 | 复用 `tag_stats.py` 的原子 JSON / 只读库 / 容错 / 页面触发扫描 / 静态契约验证 + 真库功能验证 |

**特别说明一个容易走错的岔路**：如果把规则命中的节点标签自动拼成
`NOT (NodeA | NodeB | ...)` 送进检索谓词，等于「排除所有带节点标签的资产」——
几乎每个资产都有节点标签，会把结果清空。所以本轮**不碰检索谓词、
不改标签表达式 AST、不动 RRF**，只在结果卡片显示与标签参考两处收敛标签元数据。

---

## 三、实现

### 3.1 新模块 `app/modules/admin/node_tag_rules.py`

```python
DEFAULT_PATTERNS = [
    r"node[-_][a-z0-9]+(?:--[a-z0-9_-]+)*",   # node-A / node-B / node-standalone / node-B--faces
    r"node[a-z](?:--[a-z0-9_-]+)*",            # NodeA / NodeB / NodeS / NodeS--faces
]
```

- `norm()` 去首尾空白 + 折叠内部空白，`re.fullmatch(..., re.IGNORECASE)` →
  `NodeB `、`node-B `、`NodeC ` 一并命中；`node` / `nodebook` / `nodelist` 不命中。
- `classify(names)`：候选 = SQLite `tags` 表 + `node_tags.json` 登记值 +
  `tag_stats.json` 的 `tags` / `pending_tags` / `lance.only_in_lance`；
  `隐藏 = (登记值 ∪ 规则命中) − 白名单`，并输出 `rule_matched_detail`、
  `whitelisted_protected`、`registered`、`total_tags` 等可解释明细。
- 白名单 `key()` **只折叠空白、大小写敏感**：大小写不敏感会把内容标签
  `nodes` 与节点标签 `NodeS` 混为一谈，误把节点标签保护下来（真库复测抓到并修正）。
- 硬上限：`MAX_PATTERNS=32`、`MAX_PATTERN_LEN=200`、`MAX_WHITELIST=256`、
  `MAX_WHITELIST_LEN=64`、`MAX_TAG_LEN=128`、`MAX_COLLECT=20000`；
  非法正则保存前拒绝（`NodeTagRuleError`），读取时忽略并给出 `invalid_patterns`。
- 唯一写入 `MS_DATA_DIR/node_tag_rules.json`（tmp + `os.replace` 原子替换）；
  SQLite 文件不存在时**不连接**（避免 SQLAlchemy 顺手创建空库）；坏 JSON 回退默认。
- `enabled=False` 精确退回旧行为：只隐藏 `node_tags.json` 登记值。

### 3.2 与既有统计 / API 的接入

- `tag_stats.build_stats()`：`"node_tags"` 改为规则化结果，新增 `"node_tag_rules"` 视图
  （延迟导入，保持 stub 注入加载兼容）；`scripts/tag_stats.py` 输出同步。
- `GET /api/admin/tag-stats`：用 `_node_rule_overlay()` 实时叠加 `node_tags` 与
  `node_tag_rules`，**即使统计文件是规则启用前生成的、或尚未生成**，开关与规则也即刻生效；
  任何异常退回原「只读 node_tags.json」语义，绝不 500。
- 新增 `GET /api/admin/node-tag-rules`（只读视图）、
  `POST /api/admin/node-tag-rules`（`enabled / patterns / whitelist / reset`）；
  非法正则 → 400 `invalid_node_tag_rule` 且**不写文件**，IO 失败 → 500 可读错误。
- `POST /tag-stats/refresh` 返回体自然带上 `node_tag_rules`。

### 3.3 UI（`static/admin.html`）

- 结果卡片 `visibleTags()` 与标签参考 chips 共用 `isHiddenNodeTag()`：
  先查白名单（最高优先），再查登记值，最后用**同一份规则**在前端即时判定
  （覆盖「投影漂移里出现但 SQLite tags 表没有」的变体）；复杂 Python 专有正则
  在 JS 侧无法编译一律跳过，不误隐藏，以服务端预览为准。
- 「🏷️ 标签参考」面板新增「节点标签规则」区：启用开关、规则 textarea、
  白名单 textarea、「💾 保存规则」「↩ 恢复默认」，以及命中 / 保护 / 隐藏明细预览；
  保存后立即刷新 `tagState.stats.node_tags` 与 chips，无需重新扫描全库。
- 「显示节点信息」开关语义不变，只是隐藏集合从「1 个登记值」扩到「登记值 + 规则命中 − 白名单」。
- 前端首次自动任务、安全退出、原文件缺失默认保留等既有逻辑逐字未动。

### 3.4 CLI `scripts/node_tag_rules.py`

与 `scripts/tag_stats.py` 同风格：

```bat
python scripts\node_tag_rules.py --show
python scripts\node_tag_rules.py --add-whitelist "nodebook,nodes" --show
python scripts\node_tag_rules.py --add-pattern "node[-_][a-z0-9]+" --show
python scripts\node_tag_rules.py --set-patterns "..." / --remove-pattern "..."
python scripts\node_tag_rules.py --remove-whitelist nodes
python scripts\node_tag_rules.py --disable / --enable
python scripts\node_tag_rules.py --reset --show
```

`--show` 打印规则、登记值、库内标签总数、规则命中明细、白名单保护、最终隐藏集合；
非法正则报错退出码 1 且不写文件。

---

## 四、异常情况与边界

| 场景 | 行为 |
|---|---|
| 坏 / 非 dict 规则 JSON | 回退默认规则，绝不阻塞检索与统计 |
| 非法正则 / 超长规则 / 规则过多 | 保存前 400 或 CLI 退出码 1，**不落盘**；读取时忽略并列 `invalid_patterns` |
| 白名单含尾空格 / 大小写变体 | 按「折叠空白、大小写精确」比对；`nodes` 不会误保护 `NodeS` |
| 新节点 / 新后缀出现 | 规则自动命中，无需改代码或穷举；也可 `--add-pattern` 扩展 |
| 规则误伤内容标签 | 加白名单立刻恢复显示；或 `--disable` 整体退回登记值口径 |
| 规则模块异常 / 库不可读 | `_node_rule_overlay()` 退回原语义，`tag-stats` 不 500 |
| 统计文件过期 / 未生成 | 端点实时叠加规则视图，开关仍然生效 |
| 并发 / 服务重启 | 规则只存小 JSON，原子写；内存状态刷新即重读 |
| 规则匹配性能 | 只对 ≤128 字符标签名、≤32 条规则做 `fullmatch`，标签名总数上限 20000 |
| 数据一致性 | 不写任何资产 / 标签 / 向量；不改 schema、检索谓词、RRF、整理脚本、安全退出 |

---

## 五、验证

新增 `tools/verification/verify_node_tag_rules.py` **39/39**，纳入 `verify_continue.py`
串联（18 → **19 套**，57 → **58 项**）。

- 真 SQLite：把用户列出的 11 种变体与 7 个内容标签一起入库，只登记 `NodeA`，
  断言 11 种变体全部靠规则命中、`nodebook`/中文/`cat`/`dog`/`white cat`/`卧室` 不误伤；
  `nodes` 被 `node[a-z]` 命中正好演示白名单价值。
- 白名单覆盖登记值与规则、`enabled=False` 退回 `["NodeA"]`、非法正则不落盘、
  坏 JSON 回退、`--reset` 恢复默认、空目录不创建 `meta.db`。
- FastAPI 端点：GET/POST 规则、非法 400、`/tag-stats` 叠加、`/tag-stats/refresh` 带视图。
- 前后端语义交叉：从 `admin.html` 抽出 5 个真判定函数用 node 执行，
  与 Python `classify()` 的隐藏集合逐项比对，并验证尾空格变体在结果卡片也被隐藏。
- CLI 五类操作端到端，含非法正则不落盘。

全套回归：`pytest` 87 passed / 2 skipped，`verify_continue.py` **58/58**（19 套），
其余 16 个验证脚本全绿，191 个 `.py` 编译 0 失败，`admin.html` 内联 JS 全通过。

---

## 六、修改文件清单

| 文件 | 改动 |
|---|---|
| `app/modules/admin/node_tag_rules.py` | **新增**：规则 / 白名单 / 分类视图 / 原子读写 / 容错 |
| `app/modules/admin/tag_stats.py` | `build_stats()` 输出规则化 `node_tags` 与 `node_tag_rules` |
| `app/modules/admin/router.py` | `_node_rule_overlay()`、`GET/POST /node-tag-rules`、`/tag-stats` 实时叠加 |
| `static/admin.html` | 规则表单 / 保存 / 恢复 / 预览；`visibleTags` 与 chips 共用 `isHiddenNodeTag` |
| `scripts/node_tag_rules.py` | **新增**运维脚本 |
| `tools/verification/verify_node_tag_rules.py` | **新增** 39 项验证 |
| `tools/verification/verify_continue.py` | 串联清单加入新脚本 |
| `常用命令.md` / v4.1 手册 / 主审查报告 | 新增命令、附 H、第十八节 |

**未改**：任何资产 / 标签 / 向量数据、schema、检索谓词与 RRF、入库 / 整理 /
看门狗、CLI 默认值、安全退出、「原文件缺失默认保留」、路线 B 四步。
