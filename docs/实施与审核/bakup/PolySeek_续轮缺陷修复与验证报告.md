# 续轮：深度自查、缺陷修复与全量验证补齐

> 承接 `PolySeek_标注脚本与LLM配置需求分析.md` 与 `PolySeek_本轮标注脚本与前端完善实施报告.md`。
> 本轮不新增功能，而是把"正在测试中的最新完整项目"再过一遍：**找出剩余缺陷 → 修复 → 用真实依赖跑通全套验证 → 重新打包**。

---

## 1. 本轮做了什么

1. 把工作区当前代码与交付压缩包逐文件比对，确认以**最新工作区代码**为基准（含此前审核轮次的 `_split_args` 参数解析、`escHtml` 前端转义、`BUILTIN_PROVIDERS` 内置保护、停机死等修复、多帧批量不丢帧等加固）。
2. 补齐沙盒缺失依赖（`sqlalchemy`、`pydantic-settings`、`fastapi`、`pytest`、`lancedb`、`sse-starlette`、`imagehash`），把上轮"无法跑"的项目全部跑起来：全量 pytest、真实 FastAPI `TestClient`、真实 SQLite、`audit_verify.py`。
3. 用可执行证据复现并修复 5 个剩余缺陷（下表）。
4. 新增 `tools/verification/verify_continue.py`（37 项，真实依赖 + 真实 DB + 真实 API + 既有四套回归串联）。
5. 重新打包 `PolySeek完整项目.zip`。

## 2. 发现并修复的缺陷（均有复现证据）

| # | 缺陷（复现结果） | 影响 | 修复 |
|---|---|---|---|
| A | **删除自定义 LLM 服务实际无效**：`DELETE /api/admin/llm/config/provider/{name}` 返回 200，但 `save_config` 对 `provider_specs` 是"逐项合并"，传少一个 key 的 dict 删不掉已有规格；第二次 DELETE 仍返回 200（应为 404），`/providers` 清单也继续显示已删服务 | 用户在配置页点"✕"没反应，进程内 `PROVIDERS` 残留，热切换仍可能用到旧地址 | `save_config(..., replace_provider_specs=True)` 新增替换语义：删除时同步 `PROVIDERS.pop`、清空指向它的 `default_provider`、从 `providers` 列表移除、清理 `models/base_urls/api_keys` 映射、关闭缓存池连接；DELETE 端点改用它；内置名受 `BUILTIN_PROVIDERS` 双保险保护 |
| B | **智能搜索显式选了某服务，却仍走多后端默认池**：`get_pool_for(app,"ollama")` 返回 `['ollama/...', 'dashscope/...']`（`is_default_pool: True`），因为条件写成 `provider == default and not model and not base_url` 就回退默认池 | 用户选"本地 ollama"，失败时可能故障转移到**云端** dashscope，产生费用/数据外发，与"自由选择"语义相悖 | 改为：只有**完全不指定** `llm_provider` 才用默认池；显式传 provider 一律构造/复用单服务池（按 `provider/model/base_url` 三元组缓存）。配置页仍可保留多后端做默认故障转移，两者不冲突 |
| C | **`pull_model` 拉取失败时错误信息不可读**：起本地 404 服务实测返回 `{'ok': False, 'error': 'ResponseNotRead: Attempted to access streaming response content...'}`，真实 `HTTP 404` 与 `{"error":"model not found"}` 被掩盖 | 模型拉取失败时用户看不到原因，无法判断是模型名错、地址错还是权限问题 | 在 `httpx.stream` 上下文内先 `iter_bytes()`（保留 4096 上限）再判 `status_code`；非 200 返回 `HTTP 404: {"error":"model not found"}`；200 成功路径不受影响 |
| D | **`--apply` 一次性 `SELECT` 全表 `AnnotationSuggestion` 做去重**：20 万图 × (1 描述 + 6 标签) ≈ 140 万行全载入内存 | 大库 `--apply` 内存峰值高、可能 OOM，与用户"节省资源"诉求冲突 | 改为**只按本次 plan 涉及的 asset_id 分块查询**（200 个一批）。去重语义严格等价（plan 的 asset_id 集合就是原全表查询的有效作用域）；新增 `annotate_vlm:apply-dedup` 检查点，中断时事务回滚 |
| E | **配置页一次"保存并应用"会把多后端列表覆盖成单个** `providers:[p]` | 配置文件里手配的多后端故障转移被静默清掉 | 改为 `[p] + 原有其它 provider`，默认服务置首位，提示里显示后端数量。配合 B，显式选择时仍严格单服务 |

另核对通过（无需改动）：`script_guard(note_fn=...)` 签名与 `coordinator().stopping` 均存在；停机收敛逻辑已含"3s 收在途成果 + inflight 归零才抛中断"；`--video-frames>1` 自动关闭 batch_request 以免丢帧；`_valid_asset_ids` 500/批；`_split_args` Windows 带空格路径不吞反斜杠；`escHtml` 对全部动态文本生效。

## 3. 补齐的验证能力

| 验证 | 本轮结果 |
|---|---|
| 全项目 164 个 `.py` 编译 | 0 失败 |
| `node --check`（admin.html 3 段内联 JS + `llm-config.js`） | 通过 |
| **全量 pytest** | **87 passed**（`test_dll_load.py` / `test_ort_cuda.py` 需 torch，按环境忽略） |
| **`audit_verify.py`**（入库性能等价性 + 基准） | 3 项等价性全部 True（标签 2.4×、顺序解码 3.0×、幂等快速路径） |
| **真实 FastAPI `TestClient`** 冒烟（不进 lifespan，不加载模型） | 12 个 `/api/admin/llm/*` 端点 200/400/404/422 行为全部符合预期 |
| **真实 SQLite** 验证 `do_apply` | 450 资产 + 1 条脏数据 + 225 条既有建议 → 去重后 1125 条，写入/幂等/防御全部正确；分块 IN 次数精确匹配（建议去重 3 批、资产校验 1 批） |
| `verify_continue.py`（新增） | **37 / 37 通过**，并串联既有四套回归 |
| `verify_llm_frontend.py` / `verify_audit_round.py` / `verify_round.py` / `verify_e2e.py` | 88 / 37 / 50 / 4 场景全通过 |

`verify_continue.py` 与旧验证脚本的区别：依赖可用时**直接跑真实模块、真实数据库、真实 API**，不注入 stub；缺依赖时自动降级为静态契约检查并标记 SKIP。

## 4. 最终交付状态与仍需你侧验证的项

压缩包 `PolySeek完整项目.zip` 已按最新工作区重新生成（排除 `.git` / `__pycache__` / `.pytest_cache` 等运行产物），含本轮新增的 `tools/verification/verify_continue.py` 与本报告。

沙盒仍缺 `torch` / `transformers` / `insightface` / `onnxruntime-gpu`，因此**真实模型推理、GPU 相关两个测试文件、真实 SigLIP/人脸模型加载**未跑。建议在 Conda 环境按以下顺序做最后一轮确认：

```
pytest -q
python scripts/annotate_vlm.py --list-models --providers ollama
python scripts/annotate_vlm.py --providers ollama --probe --limit 1
python scripts/annotate_vlm.py --providers ollama --batch-size 4 --limit 20
python scripts/annotate_vlm.py --apply && python scripts/approve_all_ai.py
scripts\sweep.bat data-a node-A
```

页面点击回归重点（对应本轮 A/B/E 三处）：
1. 「⚙️ LLM 配置」→ 注册自定义服务 → 点 ✕ 删除 → 刷新后确实消失；
2. 配置里同时有本地与云端后端时，智能搜索页显式选「ollama」→ 用不存在的 ollama 模型触发失败，确认**不会**跑到云端（看 `vlm_report.json` 的 `backend_stats` / 云端控制台调用量）；
3. 「💾 保存并应用」后提示显示后端数量，且配置文件里其它后端仍在；
4. `←/→/Home/End`、`P/N`、`PageUp/PageDown` 在四个分页页面与查看器打开时的让位行为。

## 5. 仍存在的已知取舍（未改动，供后续评估）

- 批量推理（单次多图请求）输出与逐张不严格等价，提供 `--no-batch-request` / `--batch-size 1` 一键回退；`sweep.bat` 巡检显式保持逐张。
- 视频按 1~8 张代表帧标注，不是逐帧标注。
- API Key 明文存 `MS_DATA_DIR/llm_config.json`（页面 `***` 脱敏），可用环境变量替代。
- `pick_assets` 仍一次 `SELECT Asset` 并对每个文件 `Path.is_file()` stat（20 万次）。本轮未动：它只影响启动时耗时，不影响正确性/内存峰值；若实测启动过慢，下一步可改为惰性校验（把文件存在性判断并入 `media_bytes` 的异常兜底）。
- 缓存键仍为 `asset_id`（不含模型/后端）：换模型重算需 `--force`，这是"避免重复推理"与"可复现"之间的既有取舍。
