这次日志信息非常完整，我定位到了**真正的瓶颈**——已经不是 offload 问题了。

## 一、先确认两个成功

```
load_tensors: offloaded 29/29 layers to GPU        ← ✅ 全量 GPU
common_fit_params: successfully fit params to free device memory
标注完成: 49/49 ok | 累计可用 83 | 不同标签 131     ← ✅ Node A 标注已跑完
```

**`ollama ps` 显示 22%/78% 现在是无害的**：日志里 `CUDA_Host model buffer size = 292.36 MiB` 是 token embedding 表放在 pinned host memory（llama.cpp 的正常设计），Ollama 把这部分算进了"CPU"百分比。29 层 transformer 全在 GPU。

---

## 二、真正的瓶颈：prefill 占了 93% 的时间

```
prompt eval time = 19613.00 ms / 1165 tokens (16.84 ms/token, 59.40 tokens/s)
       eval time =  1354.04 ms /   55 tokens (25.07 ms/token, 39.88 tokens/s)
      total time = 20967.03 ms
```

| 阶段 | 耗时 | 占比 | 速度 | 评价 |
|---|---|---|---|---|
| 图像编码（ViT） | 0.73 s | 3.5% | 1477 tok/s | ✅ 正常（GPU 速度） |
| **LLM prefill** | **18.9 s** | **90%** | **~60 tok/s** | ❌ **异常** |
| LLM decode | 1.35 s | 6.5% | 39.9 tok/s | ✅ 正常 |

**decode 40 tok/s 是健康的**：4070 Laptop 显存带宽 ~256 GB/s ÷ 4.4GB 权重 ≈ 理论上限 58 tok/s，实测 40 = 69% 效率，完全正常。**这证明 GPU 在正常工作。**

**但 prefill 只有 60 tok/s 是严重异常**。prefill 是计算密集型，4070 上 7B-Q4 应该跑 **1000–2000 tok/s**。更关键的信号：

> prefill 每 token 16.84ms，decode 每 token 25.07ms —— **prefill 只比 decode 快 1.5 倍**。
> 正常应该是 **20–50 倍**。

这个特征说明 **prefill 没有真正批处理**，几乎退化成逐 token 执行。

### 为什么最终是 0.05 张/秒

```
[GIN] | 200 | 1m0s | POST "/v1/chat/completions"
```
每个 HTTP 请求耗时 **60 秒**，但内部处理只有 21 秒 —— 因为 `OLLAMA_NUM_PARALLEL=1` + 客户端 `--concurrency 3`，**3 个请求排队串行**，每个等前面两个。21s × 3 ≈ 60s，吞吐 1/21 ≈ 0.05 张/秒，完全吻合。

---

## 三、最可疑的原因：刚引入的 FA + q8_0 KV

prefill 异常是**这次改动后才出现的**（之前 0.55 张/秒，现在 0.05）。新引入的变量只有两个：`OLLAMA_FLASH_ATTENTION=1` 和 `OLLAMA_KV_CACHE_TYPE=q8_0`。

日志里还有一个可疑信号：
```
sched_graph_realloc: graph reallocation: nodes = 1409, splits = 30
```
28 层模型出现 **30 个 graph split**，意味着计算图被切碎、每片都要 CPU-GPU 同步。量化 KV 的 FA 路径在某些 build 上会触发逐层 dequant 回退。

### 实验 A：单变量回退（先做这个）

现在显存有 **2699 MiB 余量**，完全放得下 f16 KV（2048 ctx 只需 224 MiB）。

```cmd
REM 在跑 ollama serve 的窗口按 Ctrl+C，然后：
set OLLAMA_NUM_PARALLEL=1
set OLLAMA_CONTEXT_LENGTH=2048
set OLLAMA_FLASH_ATTENTION=0
set OLLAMA_KV_CACHE_TYPE=f16
set OLLAMA_DEBUG=0

ollama serve
```

> `OLLAMA_DEBUG=0` 顺手关掉 `--log-verbosity 4`，日志会从几千行降到几十行（现在每次请求都在打印 48 条 prompt cache 明细，纯噪音）。

**然后跑 3 张图测速：**
```cmd
python scripts/annotate_vlm.py --providers ollama --concurrency 1 --limit 3 --force --cache data-a\annot\test.jsonl
```

**在 serve 窗口搜 `prompt eval time`**，对比：

| 结果 | 结论 |
|---|---|
| prefill 变成 **500+ tok/s** | ✅ 确认是 FA/q8_0 的问题，保持 f16 |
| prefill 仍是 **~60 tok/s** | 排除 KV 因素，进实验 B |

---

## 四、实验 B：把并行度提回来（吞吐直接 ×2–3）

不管 prefill 是否修好，**现在显存有余量了，`NUM_PARALLEL=1` 已经没必要**。

之前设 1 是为了省 KV cache 挤显存，但现在：
- KV q8_0 @ 2048 ctx ≈ 112 MiB/slot
- 3 slots ≈ 336 MiB，而余量 2699 MiB

```cmd
REM 在跑 ollama serve 的窗口按 Ctrl+C，然后：
set OLLAMA_NUM_PARALLEL=1
set OLLAMA_CONTEXT_LENGTH=2048
set OLLAMA_FLASH_ATTENTION=0
set OLLAMA_KV_CACHE_TYPE=f16
set OLLAMA_DEBUG=0

set OLLAMA_NUM_PARALLEL=3
set OLLAMA_CONTEXT_LENGTH=2048
set OLLAMA_FLASH_ATTENTION=0
set OLLAMA_KV_CACHE_TYPE=f16
set OLLAMA_DEBUG=0

ollama serve

ollama serve
```

配合客户端：
```cmd
python scripts/annotate_vlm.py --providers ollama --concurrency 3 --cache data-a\annot\vlm_cache.jsonl
```

3 个请求真正并行 → prefill 批处理 + decode 批处理，**吞吐预期 2–3 倍**。

改完务必 `ollama ps` 确认仍是 `29/29`（f16 KV × 3 slots = 672 MiB，加模型 4168 + mmproj，应该还在 8GB 内）。

---

## 五、两个次要问题（不阻塞，但值得知道）

**1. prompt cache 完全无效且在膨胀**
```
- checking sim = 0.013 (15/1180) > 0.100     ← 相似度 1.3%，永远不命中
- cache state: 48 prompts, 1722.588 MiB (limits: 8192.000 MiB)
```
每张图都不同，缓存命中率 0，却每次保存 36 MiB、扫描全部条目。已占 1.7GB 宿主内存，上限 8GB。你的空闲内存只有 12.7GB，继续跑会挤压系统。这是 Ollama 0.40.x 的 `--context-shift` 行为，`OLLAMA_DEBUG=0` 至少能消掉日志开销。

**2. GPU discovery watchdog 超时**
```
10:49:05 WARN "llama-server GPU discovery watchdog timed out"
```
出现在标注结束后的空闲期。如果同时有别的进程在抢 GPU（比如残留的 uvicorn），会导致这个。跑一下 `nvidia-smi` 看进程列表确认。

---

## 六、重要：Node A 的标注已经完成了，别卡在这

```
✓ 缓存 → data-a\annot\vlm_cache.jsonl
  累计可用 83 | 不同标签 131
  后端统计: {'ollama/qwen2.5vl:7b': {'ok': 49, 'blocked': 0, 'fail': 0}}
```

**83 个资产全部标注成功，0 失败**。性能优化是"下一轮更快"的事，不该阻塞当前流程。建议**先把 Node A 走完**：

```cmd
REM 环境变量仍是 MS_NODE_ID=node-A / MS_DATA_DIR=data-a

python scripts/annotate_vlm.py --import-only --cache data-a\annot\vlm_cache.jsonl
python scripts/annotate_vlm.py --apply --cache data-a\annot\vlm_cache.jsonl
python scripts/approve_all_ai.py --dry-run
python scripts/approve_all_ai.py

python scripts/resync_projection.py --apply
python scripts/doctor.py

uvicorn app.main:app --host 127.0.0.1 --port 8001
```

**门禁**：`doctor.py` 里 `searchable` 应该 ≈ 83（`--tags NodeA` + 批准的 AI 标签都会触发 `is_searchable=1`）。

---

## 建议顺序

1. **先跑第六节**，把 Node A 单机验证闭环（标注数据已在手，几分钟就完）
2. 然后做**实验 A**（3 张图，1 分钟），把 prefill 异常定性
3. 根据结果做**实验 B**，定下最终 Ollama 参数
4. 用调好的参数跑 Node B 的标注（那时就快了）

把第六节的 `doctor.py` 输出 + 实验 A 的 `prompt eval time` 那几行发我，我就能给出定稿的 Ollama 配置和 Node B 完整命令。