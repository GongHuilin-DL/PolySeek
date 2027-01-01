# PolySeek v4.1 入库疑惑与标签检索体验改进：问题分析与实现报告

> 依据 `data-a` 入库日志、HF-Mirror 文档、`scripts/ingest_all.py` /
> `scripts/annotate_vlm.py` / `scripts/sweep.bat` / `app/modules/search/*` /
> `static/admin.html` 源码逐条核对。
> 覆盖用户提出的 10 个问题：先给结论与代码依据，再给实现方案与异常处理。

---

## 总览：10 个问题的定性

| # | 问题 | 定性 | 本轮动作 |
|---|---|---|---|
| 1 | HF-Mirror 域名解析失败 + `批量差异 0.000977` + "回退到cpu" | **环境/口径问题，不是数据损坏** | 修抽样校验开销、cosine 裁剪 |
| 2 | `--no-optimize` 与 `--optimize-min-interval 1800` 冲突 | **属实，且连带跳过标量索引（真 bug）** | 解耦 + 告警 |
| 3 | 打标签能否后期单独执行 | **可以，完全独立** | 文档说明完整链路 |
| 4 | `--apply` 是否要指定缓存路径 / 改 META_TAGS、VISUAL | **都不需要** | 明确默认路径与词表作用域 |
| 5 | 人脸身份页每次切换重载 | **体验问题** | 首次自动加载 + 手动刷新 |
| 6 | 检索结果显示 `--tags` 节点信息 | **体验需求** | 显示开关 + 节点标签登记 |
| 7 | 不知道库里有哪些标签 | **体验需求** | 离线统计脚本 + 2 个 API + 页面 |
| 8 | 逗号分隔无法表达复杂过滤 | **功能缺口** | 标签布尔表达式引擎（前端结果层） |
| 9 | 检索时没用标签信息 | **部分属实：已有 filter 通道，但缺表达式与命中率信号** | 表达式进服务端谓词 + 修打分 |
| 10 | 标签是标量检索，文本/图像/人脸是向量检索 | **判断正确** | 架构口径说明 |

---

## 一、Q1：模型下载失败与新的嵌入日志

### 1.1 `hf-mirror.com` 解析失败

```
NameResolutionError(... Failed to resolve 'hf-mirror.com' ([Errno 11001] getaddrinfo failed))
thrown while requesting HEAD https://hf-mirror.com/google/siglip2-base-patch16-256/resolve/main/config.json
Retrying in 1s/2s/4s/8s [Retry 1..4/5]
```

`[Errno 11001] getaddrinfo failed` 是 Windows DNS 解析失败，典型**断网 / DNS 未就绪 / 代理未启动**；
`huggingface_hub` 的 `HF_ENDPOINT` 指向 `https://hf-mirror.com`，所以连 `config.json` 的 HEAD
都发不出去。HF-Mirror 文档说明该站是 `huggingface.co` 的公益镜像，非侵入式用法就是设
`HF_ENDPOINT=https://hf-mirror.com`，工具链据此决定下载地址。[^mirror]

**联网后自动下载了模型、重新执行入库即成功** —— 说明模型缓存已补齐，数据库/向量库
**没有产生半成品**：`SigLIP2Embedder._load()` 是带锁的懒加载 `AutoModel.from_pretrained`，
失败时不会写任何向量或 SQLite 行。异常情况下入库会走 `_ingest_chunk` 的错误隔离
「整批回退逐文件 `ingest()`」，不会留下脏行。

> 运维建议（不属本轮代码改动）：把 `HF_ENDPOINT` 写进 `sweep.bat` / 环境变量；
> 若报 `xet-read-token 404`，按镜像站说明设 `HF_HUB_DISABLE_XET=1` 走普通 HTTP。
> 已下载的模型缓存可复用，离线重跑不需要再联网。

### 1.2 `max|Δ|=0.000977, cosine=1.000013, N=727`

与上一轮 `0.000748` 同源：批量 `_processor(images=imgs)` 与单图
`_processor(images=img)` 在 SigLIP2 NaFlex 下 patch padding / attention mask 口径不同，
叠加 fp16 kernel 累加差异。降级逐样本是**正确性护栏生效**，入库向量与
`embed_image_bytes` / 检索 query 完全同口径，数据没问题。

两个新的观察点：

1. **`cosine=1.000013 > 1`** 不是异常数据，是 fp16→fp32 归一化后逐行点积的浮点越界。
   已在 `_batch_delta` 用 `np.clip(cos, -1.0, 1.0)` 裁剪到合法 cosine 域。
2. **`N=727` 是视频帧批**（命令里 `视频批固定为 1` 指的是**文件数**，一个视频
   会产生 727 帧送入 SigLIP）。旧版首块校验逻辑是：

   ```python
   ref = np.stack([self._embed_one_unlocked(d) for d in data_list])  # 727 次前向
   ... 降级 ...
   return ref                                                       # 再用这 727 个结果
   ```

   即**先做 727 次逐样本前向做参考，再返回同一份结果**，随后整批又按 `_batch_usable=False`
   重新逐样本算了 727 次 —— 首块共约 **1454 次前向**，这才是「速度明显变慢很多」的主因。

### 1.3 澄清："回退到cpu执行"是误解

代码里**没有任何 CPU 回退路径**：

- `SigLIP2Embedder.__init__`：`self.device = "cuda"`（你的 `MS_EMBED_DEVICE=cuda`），
  `self.dtype = torch.float16`；
- `_load()` 里 `AutoModel.from_pretrained(..., torch_dtype=self.dtype).to(self.device)`；
- 唯一的 `.cpu()` 是 `feats.float().cpu().numpy()` —— 把结果张量搬到主机内存转 numpy，
  与推理设备无关；
- 日志里 `[face] ORT 1.20.0 | CUDA session 冒烟通过` / `Applied providers:
  ['CUDAExecutionProvider','CPUExecutionProvider']` 也说明人脸后端走 GPU。

所以准确说法是「**回退到逐样本推理（仍在 cuda/fp16）**」，不是回退到 CPU。
慢是因为 1 次批量 GEMM 变成 727 次单样本 kernel launch，GPU 图上会出现大量短脉冲 +
空闲（与上一轮 GPU-Z 传感器图的形态一致），`PerfCap Reason: Idle` 也印证没有限频。

### 1.4 本轮修复：抽样等价性校验

`app/core/embeddings.py` 新增 `VERIFY_SAMPLES = 8` 与 `_verify_indices(n)`：
取前 8 行 + 均匀铺开的 8 行（去重后 8~16 个），只对这些行做逐样本参考推理。

关键性质：`out` 本身就是**一次整批前向的真实输出**，抽样比对足以判定
「批量 processor 口径与检索 query 是否一致」；判失败时仍整批逐样本重算
（抽样结果不拼进返回，避免混合两种口径）。

| | 旧版（N=727） | 新版（N=727） |
|---|---:|---:|
| 整批前向 | 1 | 1 |
| 校验用逐样本参考 | 727 | ≤16 |
| 降级重算 | 727 | 727 |
| **首块合计** | **≈1455** | **≤744（约 −49%）** |

诊断新增 `sampled=` 字段，便于区分「N 是批大小」与「抽样数」。
复检路径（`--embed-batch-recheck`）同样改为抽样比对。
`--no-verify-batch` / 放大 `--verify-epsilon` 依然明确禁止（约 1e-4 量级系统性 cosine 偏差）。

---

## 二、Q2：`--no-optimize` 与 `--optimize-min-interval 1800`

### 2.1 你的判断正确，且发现一个连带 bug

原代码：

```python
if not args.no_optimize:
    ensure_scalar_indexes(tbl)                      # ← 被连带跳过（真 bug）
    for t in (tbl, ftbl):
        maybe_optimize_tbl(t, min_interval=args.optimize_min_interval)
```

`--no-optimize` 整块跳过，因此 `--optimize-min-interval 1800` 确实**完全无效**。
更关键的是 `ensure_scalar_indexes` 也被跳过 —— 它负责 5 个标量索引
（`is_searchable` / `has_mosaic` / `media_type` BITMAP、`duration` BTREE、
`tags` LABEL_LIST），正是**标签表达式谓词 `array_has_any(tags, ...)` 与 prefilter
的性能前提**。`sweep.bat` 第 3 步恰好就是这条命令，等于每次巡检都没建索引，
第 7 步靠 `rebuild_indexes.py` 补回来。

### 2.2 修复

1. **解耦**：`ensure_scalar_indexes(tbl)` 移到 `if not args.no_optimize:` 之外，
   无条件执行。它是幂等的（`list_indices()` 跳过已建列），已有索引时只是一次
   `list_indices()` 调用，开销可忽略，且 try/except 包住不影响入库。
2. **明确告警**：同时传两个参数时打印

   ```
   ⚠ --no-optimize 已跳过末尾 optimize，--optimize-min-interval 1800 本次不生效（可省略该参数）
   ```

   避免用户以为设置了 1800 秒时间窗。
3. **保持既有语义**：`--no-optimize` 依然跳过 `maybe_optimize_tbl`；
   `--final-reclaim` 与在线回收独立，不受影响。
4. **正确用法**：二选一 —— 想省时间用 `--no-optimize`（不要带 min-interval）；
   想做跨进程节流用 `--optimize-min-interval 1800`（不要带 no-optimize）。

---

## 三、Q3：打标签能否从入库流程里独立出来

**可以，完全独立。** 看 `sweep.bat` 的分步就能确认职责边界：

| 步骤 | 脚本 | 作用 |
|---|---|---|
| 3/8 | `ingest_all.py` | 文件 → assets / 向量 / 人脸 |
| 4/8 | `ingest_faces.py` + `cluster_faces.py` | 人脸补漏与聚类 |
| 5/8 | `annotate_vlm.py ...` + `annotate_vlm.py --apply` | **VLM 推理 + 写 proposed 建议** |
| 6/8 | `approve_all_ai.py` | **批准建议 → 写 `asset_tags` → 触发器置 `is_searchable`** |
| 7/8 | `resync_projection.py` / `rebuild_indexes.py` / `reconcile.py` | 投影同步、索引、对账 |

`annotate_vlm.py` 是**缓存驱动的断点续跑**：结果以 JSONL 追加写
`MS_DATA_DIR/annot/vlm_cache.jsonl`，`--only-missing` 按已写入的 AI 建议二次过滤，
只跳过 `status=ok` 的 asset_id，失败/被拦截下次自动重试；`--apply` 只把缓存里
`status=ok` 的记录转成 `AnnotationSuggestion(status='proposed')`，并且按
`(asset_id, kind, value)` 去重、按 200 个 asset_id 分块查已有建议（大库不拉全表）。

因此：

- **后期单独跑完全可以**，无需重新入库、无需 `--force`；
- 只要 `MS_DATA_DIR` 指向同一个 `data-a`，`--apply` 会读同一个缓存；
- 但**只跑这两条还不够**：`--apply` 产出的是 `proposed`，标签要真正生效必须再批准
  （管理面板「标注审核 → 批准全部」，或 `python scripts/approve_all_ai.py`），
  批准写入 `asset_tags` 后 SQLite 触发器 `trg_asset_tags_ai` 才会把 `is_searchable` 置 1，
  再由 `resync_projection.py` 把 `tags` / `is_searchable` 投影同步到两张 Lance 表。
- 想省事的完整后置链路：

  ```bat
  python scripts\annotate_vlm.py --providers ollama --only-missing --concurrency 4 --model ollama=qwen2.5vl:7b --batch-size 1
  python scripts\annotate_vlm.py --apply
  python scripts\approve_all_ai.py
  python scripts\resync_projection.py --apply
  python scripts\tag_stats.py
  ```

- 若 Ollama 不在线，`sweep.bat` 第 5 步会先探测 `http://127.0.0.1:11434/api/tags`，
  失败则打印 `[SKIP] Ollama 未就绪，跳过标注` —— 属于设计内的降级，不影响已入库数据。

---

## 四、Q4：`--apply` 的缓存路径与 META_TAGS / VISUAL

### 4.1 不需要指定路径

```python
CACHE_DIR = settings.annot_dir          # = MS_DATA_DIR/annot
ap.add_argument("--cache", type=Path, default=CACHE_DIR / "vlm_cache.jsonl")
```

推理写缓存用 `args.cache`，`do_apply` 也用 `load_cache(args.cache)`。
**两条命令在同一个 `MS_DATA_DIR` 下默认就是同一个文件**
`data-a/annot/vlm_cache.jsonl`，所以 `--cache` 可以省略。

`sweep.bat` 显式传 `--cache "%CACHE%"`（其中 `CACHE=%DATA_DIR%\annot\vlm_cache.jsonl`）
只是为了日志/可读性更明确，数值上与默认值完全一致。

**只有一种情况需要指定**：推理时用过自定义 `--cache <其它路径>`，
那么 `--apply` 必须传**相同的** `--cache`。
另有 legacy 兼容：`load_cache` 在新路径不存在时会只读 `data/annot/vlm_cache.jsonl`
并打印提示（不搬移、不改写）。

### 4.2 不需要改 META_TAGS 和 VISUAL

代码核对结论：

```
META_TAGS / VISUAL  →  仅被 phrase_of() 使用  →  仅被 do_fill_queries() 调用
```

`phrase_of(tags, desc)` 用它们过滤「元标签」和 2~4 字非视觉词，生成 P1 评测集的
查询文本（`--fill-queries`，写 `data/eval/p1/queries.jsonl`）。

而 `do_annotate()`（推理）、`do_apply()`（写建议）**完全不引用这两个常量**。
`--apply` 写库时只有 `args.max_tags`（默认 6）控制每条记录取几个标签：

```python
for t in (r.get("tags") or [])[:args.max_tags]:
    plan.append((r["asset_id"], "tag", t))
```

想放宽标签数用 `--apply --max-tags 10`；想改「哪些词算元标签」才是改 META_TAGS，
但那也只影响评测查询文本生成，不影响打标签结果。

### 4.3 "高频标签"说明

`--apply` 不会"生成高频标签"，它只是把缓存里的 tags 写成 `proposed` 建议；
真正进入 `tags` 表并被检索用到，必须经过批准 + 投影同步（见 Q3）。
本轮新增的 `scripts/tag_stats.py` 才会做「全库标签频数统计」。

---

## 五、Q5：人脸身份页重复加载

原 `switchTab()` 里 `if(name==='persons') loadPersons();` —— 每次切到该 tab
都请求 `GET /api/admin/persons`，后端 `_read_face_rows` 会 `tbl.to_lance().to_table()`
扫全表人脸行并关联 assets 取路径，大库代价不小。

**修复**：

- 新增 `personsLoaded` 标志，`switchTab` 改为
  `if(name==='persons' && !personsLoaded) loadPersons();`；
- `loadPersons(force)` 只有 `force=true`（刷新按钮）才重新扫描，
  加载失败**不置位**，下次切换自动重试；并对 `!res.ok` 抛错走错误提示；
- 按钮文案改为「🔄 刷新（重新扫描）」，语义更明确；
- 合并/拆分后原有 `loadPersons()` 调用同步改为 `loadPersons(true)`：这两个操作
  会改 `person_id`，必须重新扫描，否则会被首次加载标志吞掉、界面停留在陈旧身份。

---

## 六、Q6：检索结果的节点信息显示开关

`--tags NodeA` 会把 `NodeA` 作为普通标签写入 `asset_tags`，所以结果卡片的
`item.tags` 里会带上它 —— 它既是"节点信息"也是合法标签，二者在数据层无法区分。

**方案**：把 `--tags` 的值**登记**为节点标签，UI 据此做展示层过滤。

- `app/modules/admin/tag_stats.py::merge_node_tags(tags)`：累积去重写入
  `MS_DATA_DIR/node_tags.json`（临时文件 + `os.replace` 原子替换，失败不影响入库）；
- `scripts/ingest_all.py` 在解析 `--tags` 后立即调用并打印
  `节点标签已登记: ...`；
- `GET /api/admin/tag-stats` 返回 `node_tags` 字段；
- 前端 `visibleTags(it)` 在「显示节点信息」关闭时从展示数组里剔除节点标签，
  结果卡片和大图查看器（`viewer` 信息栏）都走这个函数；
- **关键边界**：标签表达式的判定始终用**完整 `it.tags`**，不受显示开关影响，
  所以「不显示节点信息」不会改变任何检索/过滤结果，只是视觉隐藏。

---

## 七、Q7：全库标签离线统计

新增 `app/modules/admin/tag_stats.py` + `scripts/tag_stats.py` + 两个 API。

**统计口径**（与检索一致，以 SQLite 为权威）：

```
tags LEFT JOIN asset_tags  GROUP BY name → 每个标签的资产数（频数）
node_tags    ← data_dir/node_tags.json（由 --tags 累积）
pending_tags ← annotation_suggestions 里 status=proposed 且 kind=tag（只参考，不计入主集合）
```

输出 `MS_DATA_DIR/tag_stats.json`，原子写，字段含
`generated_at / total_tags / total_links / node_tags / pending_tags / tags[{name,count,category}]`。

**两种方式**：

```bat
python scripts\tag_stats.py                  :: 离线扫描 + 落盘 + 打印 Top20
python scripts\tag_stats.py --top 50 --include-lance
```

页面「🏷️ 标签参考」读 `GET /api/admin/tag-stats`，「🔄 扫描标签」调
`POST /api/admin/tag-stats/refresh` 重扫并持久化后返回前端渲染。

**异常处理**：

- 未生成统计文件时 `GET` 返回 `available=false` + 可执行 hint，不抛 500；
- `node_tags.json` 坏 JSON / 非列表 / 非字符串元素 → `read_node_tags()` 返回 `[]`；
- `tag_stats.json` 坏 JSON → `read_stats()` 返回 `None`，页面提示重新扫描；
- `--include-lance=True` 会额外扫两张 Lance 表的 `tags` 投影列，输出
  `only_in_lance` / `only_in_sqlite` 差异项用于排查投影漂移；**大库较慢，默认关闭**，
  列不存在时自动退回整表读取，任何异常都返回 `available=false` + 错误说明，不阻断主统计；
- 写入失败返回非 0 退出码并明确提示「统计结果未落盘」；
- 只读数据库，**不改 schema、不写任何业务表**。

页面还把高频标签渲染成可点击 chip，点击即 `AND` 追加到表达式输入框。

---

## 八、Q8：任意复杂的标签表达式（结果过滤）

新增 `app/modules/search/tag_expr.py`（后端）与 `admin.html` 内联同语法解析器（前端）。

**语法**：标签 / `AND` `OR` `NOT` / `&` `|` `!` `~` `&&` `||` / 括号 / 引号包裹含空格标签；
**逗号视为 OR**（旧输入「卧室, 吊带」无需改写即等价于 `卧室 OR 吊带`）。

```
cat AND (dog OR 室内) AND !mosaic
"white cat" | (NodeA & !NodeB)
```

**安全护栏**（重要）：

- 词法白名单式，非法字符（`;`、`=`、`<`、`>`、`"` 未闭合等）直接拒绝；
- 后端只输出固定模板 `array_has_any(tags, ['...'])` 与 `AND/OR/NOT` 组合，
  **绝不拼接用户提供的任意 SQL**；标签名一律 `_lit` 单引号加倍转义
  （`O'Brien` → `'O''Brien'`）；
- 硬上限：`MAX_EXPR_LEN=2000` / `MAX_TOKENS=400` / `MAX_NODES=200` /
  `MAX_DEPTH=32` / `MAX_TAG_LEN=64`；
- 非法表达式在 Pydantic DSL 层即 422；`/api/admin/tag-expr/validate` 返回可读 code
  `invalid_tag_expr`；router 把 `TagExprError` 归入 400 而非 500；
- 前后端用**同一套 AST 语义**（`parseTagExprUI` / `parse`、`evalTagExpr` / `eval_expr`），
  130 组表达式×标签集交叉验证逐项一致。

**「标签作用方式」三档**：

| 值 | 服务端谓词 | 前端结果层复核 |
|---|---|---|
| `both`（默认，推荐） | ✓ | ✓ |
| `retrieval` | ✓ | — |
| `post` | — | ✓ |

`post` 档保留旧「只过滤结果」语义；`both` 档前端复核用完整 `tags` 求值，
与节点显示开关无关。

---

## 九、Q9：标签参与检索

### 9.1 先纠正一个认知

标签**已经在检索里用了**，不是完全没用：`compile_query()` 会把
`Filters` 编译成 `fsql`，在 `both`/`prefilter` 模式下作为 `base_where` 的硬约束
加到向量通道，并在 `both` 模式（有标签信号时）额外挂一个 `filter` 独立通道，
`FilterChannel` 用 `index.scan(where=..., limit=top_k)` 做**纯标量扫描、不触发向量计算**，
打分是「请求标签命中率」，最后与 `visual/semantic/face` 一起进加权 RRF 融合。

用户感受到"没用到"，是因为旧 UI 只发 `tags_any`（逗号分隔 → OR），
既不能表达 AND/OR/NOT，也没有把标签作为排序信号显式暴露。

### 9.2 本轮实现

- `Filters` 新增 `tag_expr`（DSL 层校验），`compile_filters()` 追加
  `compile_expr(parse_tag_expr(...))` 谓词；
- `has_tag_signal` 纳入 `tag_expr` → `both` 模式下自动启用 `filter` 独立通道；
- 三模式语义逐字保持：`prefilter` 只硬约束不独立召回、`channel` 只独立召回、
  `both` 两者兼有；纯标签无向量通道时 `browse=True` 退化为浏览；
- **修掉一个隐蔽噪声 bug**：`FilterChannel.run` 原来用
  `req = set(filters.tags_all + filters.tags_any)` 算命中率，只传 `tag_expr` 时
  `req` 为空 → 所有命中同分 `1.0` → 按 `asset_id` 定序，正是 `compiler.py` 注释里
  明令禁止的"以等权 RRF 注入随机噪声"。现在用 AST 的 `node.tags` 并入 `req`，
  命中率恢复相关性信号（已用 3 行不同标签的 stub 验证打分不再全体同分）；
- `/api/search` 非法表达式 422，`/search/stream` 与 broker 路径沿用既有错误处理。

### 9.3 边界与限制

- 表达式谓词依赖 `tags` 列的 `LABEL_LIST` 索引才能高效 —— 这正是 Q2 解耦
  `ensure_scalar_indexes` 的原因；
- `NOT` 会编译成 `NOT (array_has_any(...))`，在超大库上可能扫较多行，
  建议与正向条件一起用（`cat AND !mosaic`）而非纯 `!mosaic`；
- 结果数量仍受 `top_k`（≤10000）与 `top_k_per_channel`（10000）约束；
- 语义是**精确标签匹配**，不做标签文本嵌入、不做模糊/同义词扩展。

---

## 十、Q10：标量检索 vs 向量检索（架构口径确认）

用户判断正确。项目里的四通道分工：

| 通道 | 实现 | 数据类型 | 打分 |
|---|---|---|---|
| `visual` | `channels/visual.py` | 图像 → SigLIP2 768 维向量 | cosine |
| `semantic` | `channels/text_semantic.py` | 文本 → SigLIP2 文本向量 | cosine |
| `face` | `channels/face.py` | 人脸 → InsightFace 512 维向量 | cosine（每探针 top_k 后按 vector_id 取 max） |
| `filter` | `channels/text_filter.py` | **标量列**（tags / media_type / duration / has_mosaic / is_searchable） | 请求标签命中率 / 属性等值 |

`compile_query()` 生成 `base_where`（向量通道的硬约束）与 `filter_where`
（`filter` 通道恒含条件），`service.py` 用 `asyncio.to_thread` 并发跑各通道，
`fusion.py::rrf_fuse_folded` 按名次做加权 RRF，
`postprocess.py` 做片段折叠 —— 全程**没有任何标量条件被转成向量**，
也没有给标签建嵌入。本轮 `tag_expr` 完全落在 T-s 标量侧：
服务端是受控 SQL 谓词，前端是布尔求值，**没有新增任何向量通道、没有改 RRF 权重**。

---

## 十一、修改文件清单

| 文件 | 改动 |
|---|---|
| `app/core/embeddings.py` | `_batch_delta` cosine 裁剪；`VERIFY_SAMPLES` / `_verify_indices`；首块与复检路径改抽样比对；诊断加 `sampled=` |
| `scripts/ingest_all.py` | 标量索引与 `--no-optimize` 解耦；参数冲突告警；`--tags` 登记 node_tags |
| `app/modules/search/tag_expr.py` | **新增**：表达式词法/解析/AST/谓词编译/求值/摘要 |
| `app/modules/search/dsl.py` | `Filters.tag_expr` + 入口校验 + `is_empty` |
| `app/modules/search/compiler.py` | `compile_filters` 接入表达式；`has_tag_signal` 纳入 |
| `app/modules/search/router.py` | `TagExprError` → 400 `invalid_tag_expr` |
| `app/modules/search/channels/text_filter.py` | 表达式标签并入命中率打分（防等权 RRF 噪声） |
| `app/modules/admin/tag_stats.py` | **新增**：统计 / 节点标签登记 / 原子读写 / 可选 Lance 核对 |
| `app/modules/admin/router.py` | `GET /tag-stats`、`POST /tag-stats/refresh`、`GET /tag-expr/validate` |
| `scripts/tag_stats.py` | **新增**：离线运维脚本 |
| `static/admin.html` | 表达式解析器/求值器、标签作用方式、节点显示开关、标签参考面板、persons 首次加载 |
| `tools/verification/verify_tag_features.py` | **新增**：55 项验证（含 130 组前后端语义交叉） |
| `tools/verification/verify_embed_diag.py` | 增补 N=727 抽样开销验证，共 44 项 |
| `tools/verification/verify_continue.py` | 纳入第 16 套串联 |

**兼容性**：CLI 已有参数默认值、schema、API、检索路径、RRF、安全退出、
「原文件缺失默认保留」、`compact_lancedb.py` 路线 B 四步、阶段 0 基准口径
全部未改；新增开关默认走原路径。

---

## 十二、验证结果

| 验证 | 结果 |
|---|---|
| `verify_tag_features.py`（新增） | **55 / 55** |
| `verify_embed_diag.py`（N=727 抽样验证） | **44 / 44** |
| `verify_continue.py`（16 套串联） | **55 / 55** |
| `verify_round` / `verify_e2e` | 50/50、端到端等价性全通过 |
| `verify_ingest_bugs` / `verify_ingest_disk` / `verify_ingest_review` | 33/33、81/81、53/53 |
| `verify_data_safety` / `verify_compact_plan` / `verify_compact_report` | 106/106、42/42、33/33 |
| `pytest -q` | 87 passed / 2 skipped |
| 185 个 `.py` 编译 / `admin.html` 3 个内联 JS 块 `node --check` | 0 失败 / 全通过 |
| GBK 控制台模拟 / `sweep.sh` 语法 | 退出码 0 / 通过 |
| 130 组表达式×标签集前后端语义交叉 | 0 不一致 |

---

## 十三、仍需注意 / 未做的事

1. **批量吞吐的根因没消除**：抽样校验只砍掉了"校验开销"，降级后仍要整批逐样本
   推理。要真正拿回批量吞吐，需单独立项让 `_image_inputs_batch` 按单图 processor
   口径组装（NaFlex 变长 patch 无法合并时显式回退），并用首块校验 + stage0 护栏
   实测通过才启用 —— 改核心模型口径需全量重算既有向量，风险高，本轮不擅动。
2. `--no-optimize` 现在会执行幂等的 `ensure_scalar_indexes`；若库从未建过索引，
   这一小步会产生一次索引构建（正是修复目的），不再是"零副作用跳过"。
3. 标签统计默认只扫 SQLite；`--include-lance` 在大库上会扫两表投影列，按需使用。
4. `tag_stats.json` / `node_tags.json` 是 `data_dir` 下的辅助 JSON，不进任何业务表，
   删除后只影响 UI 参考与节点显示开关，不影响检索正确性。
5. 标签表达式是精确标签匹配，不支持同义词/语义扩展；这类需求属于向量通道范畴。

[^mirror]: HF-Mirror 官方用法说明：`HF_ENDPOINT=https://hf-mirror.com` 为非侵入式环境变量，
`hf download` / `hfd` 亦支持；xet 404 时设 `HF_HUB_DISABLE_XET=1`。
