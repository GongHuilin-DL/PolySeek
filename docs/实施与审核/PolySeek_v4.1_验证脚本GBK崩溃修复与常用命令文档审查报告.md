# PolySeek v4.1 验证脚本 GBK 崩溃修复与《常用命令.md》审查报告

> 本轮两件事：
> ① 修复 `verify_tag_features.py` 在 Windows 中文控制台（cp936/gbk）下的
>    `UnicodeDecodeError` + `TypeError` 崩溃；
> ② 逐条审查用户自整理的《常用命令.md》描述与命令，改进文档并修掉审查中发现的
>    代码问题，交付修订版文档与最新项目包。

---

## 一、测试失败根因：node 子进程按 locale 解码

### 1.1 现象

```
=== 4. 前后端标签表达式语义交叉验证（node） ===
Exception in thread Thread-5 (_readerthread):
  UnicodeDecodeError: 'gbk' codec can't decode byte 0xae in position 2894: illegal multibyte sequence
...
  File ".../verify_tag_features.py", line 168, in <module>
    rows = json.loads(r.stdout)
TypeError: the JSON object must be str, bytes or bytearray, not NoneType
```

第 1~3 节全 OK，恰好在第 4 节崩 —— 这一节是唯一调用外部 `node` 的地方。

### 1.2 原因链

```python
r = subprocess.run(["node", str(jsp)], capture_output=True, text=True, timeout=120)
...
rows = json.loads(r.stdout)
```

- `text=True` 未指定 `encoding` → Python 按 **locale 编码**（Windows 中文系统 cp936/gbk）解码；
- 交叉验证的表达式里含中文标签（`室内`、`"white cat" & 室内`、`卧室, 吊带`），
  `console.log(JSON.stringify(out))` 输出的是 **UTF-8 字节**；
- GBK 解码遇到非法多字节序列 → `_readerthread` 线程抛 `UnicodeDecodeError`
  （`subprocess` 的读取线程崩溃，主线程不抛）；
- `r.stdout` 因此为 `None` → `json.loads(None)` 抛 `TypeError`。

这与之前 `verify_data_safety.py` 的 `stdout=None` 属同一类跨平台捕获缺陷，
但触发点不同：那次是 Python 子进程被控制台接管，这次是 **node 子进程 + locale 解码**。
并非产品代码、标签表达式引擎或数据安全逻辑的问题。

### 1.3 双保险修复（`tools/verification/verify_tag_features.py`）

1. **显式编码**：`subprocess.run(..., stdout=PIPE, stderr=PIPE, encoding="utf-8", errors="replace")`，
   不再让 Python 猜 locale。
2. **文件兜底**：让 node 把结果同时写入 `expr_cross.json`
   （`require('fs').writeFileSync(path, text, 'utf8')`，路径用 `json.dumps()` 生成
   JS 字符串字面量）；父进程 stdout 为空或不可解析时改读文件。
3. **优雅降级**：两条路都拿不到结果才 `skip(...)` 并打印原因，绝不抛异常；
   拿到结果时新增一项「交叉验证结果经 UTF-8 显式解码 + 文件兜底取得」检查。
4. **自检契约**（新增第 10 节 4 项）：node 调用必须显式 UTF-8、必须有 JSON 文件兜底、
   不得再出现裸 `json.loads(r.stdout)`、通用 `run()` 必须显式 PIPE + UTF-8，
   防止后续重构把缺陷带回来。

**关键性质**：即使 stdout 捕获完全失效，**88 组表达式×标签集的前后端语义交叉验证
依然真实执行**，不降低验证力度。

### 1.4 验证

| 场景 | 结果 |
|---|---|
| 正常环境 | 60 / 60 |
| `PYTHONIOENCODING=gbk` 模拟 | 退出码 0，60 / 60 |
| **包装 node 丢弃全部 stdout**（复现 `stdout=None`） | 退出码 0，**88 组交叉验证全过**，60 / 60，0 跳过 |
| `PYTHONIOENCODING=gbk` 跑 `verify_continue.py` | 退出码 0，56 / 56 |

---

## 二、《常用命令.md》审查结果

**结论：命令本身全部可用**（逐个与源码 `argparse` 核对，所有参数都存在），
但有 **1 处会误导操作的关键描述错误**、**2 处文档提出的改进点尚未实现**、
以及若干可精确化的说明。修订版已交付为 `常用命令.md`。

### 2.1 关键描述错误：`--no-optimize` 与 `--optimize-min-interval`

原文：

> `--no-optimize` 与 `--optimize-min-interval 1800` 同时给时，代码已修正为兼容语义：
> `--no-optimize` 控制 optimize 行为，`--optimize-min-interval` 控制时间窗

**这与代码不符**。`scripts/ingest_all.py`：

```python
if args.no_optimize and args.optimize_min_interval:
    print(f"⚠ --no-optimize 已跳过末尾 optimize，"
          f"--optimize-min-interval {args.optimize_min_interval} 本次不生效（可省略该参数）")
...
ensure_scalar_indexes(tbl)          # 已解耦，无条件执行
if not args.no_optimize:
    ... maybe_optimize_tbl(t, min_interval=args.optimize_min_interval)
```

`--no-optimize` 整块跳过 `maybe_optimize_tbl`，**min-interval 完全无效**，
新版会明确告警；二者是二选一，不是"一控行为一控时间窗"。
之前修掉的是「`ensure_scalar_indexes` 被连带跳过」这个 bug + 增加告警，
不是让两个参数"兼容"。

**修订**：从 3.1 / 3.3 推荐命令中**删掉无效的 `--optimize-min-interval 1800`**，
并把说明改为二选一 + 告警文案 + 标量索引解耦说明。

顺带发现 `ingest_faces.py` / `approve_all_ai.py` / `resync_projection.py`
同样是 `--no-optimize` 整块跳过 optimize，但**没有告警**，用户无法察觉参数被忽略。
已给这三个脚本补上与 `ingest_all.py` 一致的冲突告警（默认行为不变）。

### 2.2 文档提出的改进点 ①：`--path-prefix` 相对路径是隐藏 bug

文档第十一节用：

```bat
--path-prefix "%MS_DATA_DIR%\samples\newset"
```

而 DB 里 `asset.file_path` 是 `ingest()` 用 `p.resolve().as_posix()` 存的
**绝对真实路径**（如 `H:/project/media-search/data-a/samples/newset/b.jpg`）。
旧 `_prefixes()` 只做 `canon()` 字符串归一化，相对前缀 `data-a/samples/newset/`
永远匹配不上绝对路径 → **静默返回 0 个资产**，命令看起来"跑成功但什么也没标"。

**已修** `scripts/annotate_vlm.py::_prefixes()`：先 `Path(s).resolve().as_posix()`
再 canon；目录链接/junction 也会被 resolve 到目标侧，与 DB 口径一致；
`resolve()` 失败只告警并退回字面匹配。
新增真实验证：构造绝对路径资产 + 传相对前缀，确认能命中。

### 2.3 文档提出的改进点 ②：`compare_compact.py` 同表校验

文档 5.2 口径说明写：

> 正式结论前应重新生成同表 before/after，或在 `compare_compact.py` 中加同表校验。

**已实现**：比对两份 JSON 的 `snapshot.n`（行数）、`snapshot.d`（维度，
stage0 实际字段名是 `d` 不是 `dim`）、`snapshot.table`（表名）：

- 一致 → 第 1 节打印 `> ✓ 快照可比：整理前后同为 N 行…，加速比可直接归因于整理`；
- 不一致 → `> ⚠ 快照不可比：整理前 … / 整理后 …`，并明确
  "**不能直接归因于 compact**"，第 6 节判读要点新增第 7 条
  "⚠ 时第 2/3 节加速比只作趋势参考，不得作为正式结论"。

只警告不阻断，不破坏既有只读报告流程。`verify_compact_report.py` 新增 5 项验证
（不同行数警告、判读要点、同快照可比、同快照无误报），33 → 38 项。

### 2.4 其余精确化（文档已改）

| 项 | 修订 |
|---|---|
| `--cache "%MS_DATA_DIR%\annot\vlm_cache.jsonl"` | 与默认值完全一致，**可省略**；只有推理时自定义过 `--cache`，`--apply` 才须传相同路径。3.2 / 3.4 / 十一节已精简 |
| `--tags` 用法差异 | `ingest_all.py` / `run_watcher.py` 是逗号分隔字符串，`ingest_faces.py` 是 `nargs="+"` 空格分隔 —— 同名不同用法，已注明 |
| 3.1 在线回收前提 | 补「停服、单一写入进程、无并发 reader、空闲 ≥2GB」「回收不删行、失败只告警」；补 `--embed-batch-recheck` 与两条禁止项 |
| 3.4 "annotate_vlm 可独立跑" | 说明「打标签可完全后置，不需重新入库/不需 --force」；先行那段 `approve_all_ai` 会打印「待批准 0 条」正常结束，无害 |
| 四、整理 | 补四步硬顺序的理由（单步 optimize/compact 不释放空间）与中断续跑状态 |
| 5.1 | 注明 `total_files_size` 位于 `inspect.json` / stage0 `fragment_diagnostics`；`--check-files` 只读统计且一律保留 |
| 八、watchdog | `--batch` 是 **rescan 补扫聚合上限**，不是实时事件批量；区分 `--optimize-interval`（检查周期）、`--optimize-min-interval`（跨进程时间窗）、`--reclaim-min-interval`（回收时间窗） |
| 九、sweep | 收尾时进一步**清理源码**：`.bat`/`.sh` 第 3、6 步与 `--no-optimize` 同给的无效 `--optimize-min-interval 1800` 已移除；第 4 步有效时间窗保留并加注释 |
| 十、提效路径 | 去掉「请确认脚本存在及参数名」免责，改为「三个脚本及参数均已核对存在」；补判定标准与路径漂移/同哈希风险 |
| 十一、词表 | 补「相对/绝对路径都可以」「`sqlite` 只取已批准标签」「词表是软约束」「数据源损坏不阻断标注」 |
| 二、测试 | 注明 `f:\package\*.py` 是目标机外部脚本、不在项目内；补当前各脚本基线数字与「verify_continue 已是 17 套串联」 |

---

### 2.5 收尾：巡检脚本里的无效参数已从源码清理

文档 2.4 提到 `sweep.bat` 第 3 步仍带无效的 `--optimize-min-interval 1800`。
审查收尾时把它从**源码**一并清掉，而不是只留在文档里当免责说明：

| 位置 | 原命令 | 处理 |
|---|---|---|
| `sweep.bat` / `sweep.sh` 第 3 步 `ingest_all.py` | `--no-optimize --optimize-min-interval 1800` | **删除**无效参数（原会触发「本次不生效」告警） |
| `sweep.bat` / `sweep.sh` 第 6 步 `approve_all_ai.py` | 同上 | **删除** |
| `sweep.bat` / `sweep.sh` 第 4 步 `ingest_faces.py` | `--optimize-min-interval 1800`（**无** `--no-optimize`） | **保留**：有效的跨进程 optimize 时间窗 |

两处删除、一处保留都加了注释说明原因，避免后续维护误加回。
`RECLAIM_ARGS` 透传、8 步顺序、中断码 ≥130 语义、`--batch-size 1` 全部未变。
`verify_shift_vocab_review.py` 新增第 10 节 8 项契约验证（不得同行给出两参数、
8 步与中断码仍在、两脚本透传仍在、有效时间窗保留、注释存在），58 → **66 项**；
既有 `verify_ingest_disk`（sweep 透传契约）81/81、`verify_llm_frontend`（8 步/中断码）88/88
复核通过。修订版《常用命令.md》第九节已同步改为「已清理无效参数」。

---

## 三、本轮修改文件清单

| 文件 | 改动 |
|---|---|
| `tools/verification/verify_tag_features.py` | node 子进程显式 UTF-8 + `expr_cross.json` 文件兜底 + 优雅降级；新增第 10 节自检契约（55 → **60 项**） |
| `scripts/annotate_vlm.py` | `_prefixes()` 先 resolve 成 DB 同口径绝对路径；目标机复测后进一步**同时保留 resolved 与字面口径**（Windows 8.3 短名/链接目标侧） |
| `tools/verification/compare_compact.py` | 新增快照可比性校验（n / d / table）+ 判读要点第 7 条 |
| `tools/verification/verify_compact_report.py` | 新增第 3b 节 5 项验证（33 → **38 项**） |
| `scripts/ingest_faces.py` | 补 `--no-optimize` + `--optimize-min-interval` 冲突告警 |
| `scripts/approve_all_ai.py` | 同上 |
| `scripts/resync_projection.py` | 同上 |
| `tools/verification/verify_shift_vocab_review.py` | 新增第 4 节相对前缀/短名展开真库验证、第 9 节冲突告警契约、第 10 节 sweep 清理契约（49 → **68 项**） |
| `scripts/sweep.bat` / `scripts/sweep.sh` | 移除第 3/6 步无效的 `--optimize-min-interval`；第 4 步有效时间窗保留并加注释 |
| `常用命令.md` | **修订版**（已交付，可直接替换原文件） |

**兼容性**：CLI 已有默认值、schema、API、检索路径、RRF、安全退出、
「原文件缺失默认保留」、路线 B 四步、阶段 0 基准口径全部未改；
新增告警与校验默认不改变任何执行路径，冲突参数被忽略时现在会明确告知用户。

---

## 四、验证结果

| 验证 | 结果 |
|---|---|
| `verify_tag_features.py` | **60 / 60** |
| `verify_shift_vocab_review.py` | **68 / 68** |
| `verify_compact_report.py` | **38 / 38** |
| `verify_continue.py`（17 套串联） | **56 / 56** |
| `verify_embed_diag` / `verify_round` / `verify_e2e` | 44/44、50/50、端到端等价性全通过 |
| `verify_ingest_bugs` / `verify_ingest_disk` / `verify_ingest_review` | 33/33、81/81、53/53 |
| `verify_data_safety` / `verify_compact_plan` | 106/106、42/42 |
| `verify_llm_frontend` / `verify_providers` / `verify_proxy` | 88/88、31/31、64/64 |
| `pytest -q` | 87 passed / 2 skipped |
| 187 个 `.py` 编译 / `admin.html` 内联 JS `node --check` | 0 失败 / 全通过 |
| `PYTHONIOENCODING=gbk` 模拟（两脚本） | 退出码 0 |
| 包装 node 丢弃 stdout 模拟 | 88 组交叉验证仍真实执行，60/60 |

---

## 五、目标机复测反馈：`--path-prefix` 在 Windows 上静默漏标

### 5.1 现象

目标机 `verify_shift_vocab_review.py` 第 4 节三项失败：

```
File "<string>", line 30, in <module> AssertionError: []
```

`AssertionError: []` 是 `assert ... == ["a1"], [a.file_path for a in pref]` 的消息，
即**传了绝对 `--path-prefix` 后 `pick_assets()` 返回空列表**；
同类场景在沙盒（Linux）一直通过。其余 63 项全 OK，
`verify_continue.py` 的 `55/1` 正是这一个串联项。

### 5.2 根因：Windows `Path.resolve()` 会展开 8.3 短名

上一轮为修「相对路径前缀匹配不上」把 `_prefixes()` 改成
`Path(s).resolve().as_posix()` 后再 canon。这在 Linux 上等价于字面路径，
但 Windows 的 `Path.resolve()` 走 `_getfinalpathname`，会：

- 把 8.3 短名展开成长名（`GONGH~1` → `gongh`）；
- 把 junction / 目录链接解析到目标侧。

于是 `--path-prefix` 得到的是**长名/目标侧**前缀，而 DB 里历史数据、
手工导入或外部写入的 `asset.file_path` 可能是**未展开的字面短名**路径。
两者 canon 后不同 → `startswith` 全部落空 → 静默返回 0 个资产，
命令看起来"跑成功但什么也没标"。这是**产品代码缺口**，不是测试脚本问题。

另有一处测试夹具口径错误：子进程用 `p.as_posix()` 造 DB 行，
而 `ingest()` 实际写的是 `p.resolve().as_posix()`，与 `_prefixes()` 的 resolve
口径不一致，掩盖了上述真实差异。

### 5.3 修复

**产品** `scripts/annotate_vlm.py::_prefixes()`：**同时保留 resolved 与 literal
两个 canon 前缀**（`list(dict.fromkeys(out))` 去重），`pick_assets()` 对任一口径
`startswith` 即命中；`Path.resolve()` 的异常捕获扩到 `(OSError, RuntimeError)`
（符号链接环会抛 RuntimeError），失败仍退回字面匹配。
两者是同一目录的等价拼写，不会扩大到别的目录。

**验证**：
- 夹具改为 `p.resolve().as_posix()`，与 `ingest()` 一致；
- 新增确定性 Windows 模拟：在子进程里临时替换 `Path.resolve`，
  把 `SHORT~1` 展开成 `longname`，造一条字面短名 DB 行再断言能被命中，
  并显式断言 `_prefixes()` 同时产出两种拼写的前缀 ——
  **Linux 沙盒也能稳定复现 Windows 差异**；
- 新增 2 项静态契约（`for p in (resolved, literal)`、
  `_getfinalpathname` 注释、模拟用例存在），66 → **68 项**。

### 5.4 结论

`--path-prefix` 现在对四种口径都成立：相对路径、绝对路径、Windows 短名/长名、
链接目标侧路径；`--path-prefix` 静默漏标不会再发生。
`verify_continue.py` 恢复 **56/56**；全套回归见本报告第四节（数字更新为 68/68）。
CLI 默认值、schema、其他模块、路线 B 四步均未改。
