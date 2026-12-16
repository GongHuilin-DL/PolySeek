以下指南结合你的笔记片段与 Ollama 官方文档，覆盖性能诊断、并发调优、KV 缓存量化与精度权衡。

---

# Ollama 性能、并发与精度调试指南

> 适用场景：本地 GPU 推理，多并发 VLM/LLM 标注任务（如你的 `qwen2.5vl:7b` 标注流水线）

---

## 一、关键环境变量与默认值速查

以下为 Ollama 服务端影响性能与精度的核心变量。**环境变量必须在启动 `ollama serve` 之前设置**，运行时修改无效（`setx` 需要重启终端或服务才能生效）。

| 变量 | 默认值 | 作用 | 对你的场景意味着什么 |
|---|---|---|---|
| `OLLAMA_NUM_PARALLEL` | **1**（官方 FAQ 口径）；部分版本/内存充足时自动选 4 | 每个模型同时处理的最大请求数 | 客户端 `--concurrency 3` 但服务端默认 1 → **3 个请求在服务端串行排队**，这是“锯齿波形”的根源 |
| `OLLAMA_FLASH_ATTENTION` | **Disabled**（传统默认）；较新版本对部分模型（如 Qwen 3 系）默认启用 | Flash Attention，降低显存访问、加速长上下文推理 | 开启后 KV 缓存量化才生效；不开则量化设置被静默忽略 |
| `OLLAMA_KV_CACHE_TYPE` | **`f16`**（精度最高、显存最大） | K/V 缓存量化类型，可选 `q8_0` / `q4_0` | `q8_0` 约省 50% KV 显存；**必须配合 `OLLAMA_FLASH_ATTENTION=1`**，否则回退 `f16` |
| `OLLAMA_CONTEXT_LENGTH` | **2048** tokens | 新加载模型的默认上下文窗口 | 你的笔记中设为 `2048` 是合理基线；标注任务通常无需放大 |
| `OLLAMA_MAX_LOADED_MODELS` | **3 × GPU 数量**，CPU 推理为 3 | 同时驻留内存的模型数量上限 | 单模型标注场景无需调整；多模型轮流加载时才相关 |
| `OLLAMA_MAX_QUEUE` | 未显式设置时有内部上限；超出返回 503 | 等待队列长度 | 并发超过 `NUM_PARALLEL` 时，请求在队列中等待而非立即 503 |

> ⚠️ 关于 `OLLAMA_NUM_PARALLEL` 的“默认 1”与“自动选 4”：官方 FAQ 文档写的是默认 1，但部分社区文档和 PR 描述提到会根据可用内存自动在 1 和 4 之间选择。稳妥做法是**显式设置**，而不是依赖自动行为。

---

## 二、并发行为：为什么你看到“忙一下、闲一下”

Ollama 的并发模型分两层：

1. **多模型并发**：内存/显存足够时，可以同时加载多个不同模型。
2. **单模型内并发**：由 `OLLAMA_NUM_PARALLEL` 控制。**默认 1** 意味着同一模型一次只处理 1 个请求，其余请求进入队列等待。

你的客户端 `--concurrency 3` 发出 3 个请求，但服务端 `NUM_PARALLEL=1` → **请求 2、3 排队**，GPU 只服务请求 1，处理完后才轮到下一个。1 秒粒度的 `nvidia-smi` 采样很容易在请求切换的间隙采到“谷底”，表现为锯齿波形。

**关键洞察（你的笔记已触及但未展开）** ：锯齿波形不一定代表 GPU 没工作。如果吞吐量符合 GPU 推理的正常区间，GPU 大概率是在工作的，问题只是**并发被服务端序列化了**。

---

## 三、诊断工具与判读方法

### 3.1 GPU 实时采样

```bash
# 每秒采样一次 GPU 利用率与显存
nvidia-smi --query-gpu=utilization.gpu,memory.used,memory.total --format=csv -l 1

# 列出占用 GPU 的计算进程
nvidia-smi --query-compute-apps=pid,name,used_memory --format=csv
```

**判读要点**：
- `utilization.gpu` 在请求间隙会瞬间掉到 0%，这是正常的请求切换现象，不代表 GPU 没参与推理。
- 如果**长时间**（数秒到数十秒）利用率持续为 0% 但吞吐仍在产生，才需要怀疑回退到了 CPU。
- 结合第二节的并发行为理解：`NUM_PARALLEL=1` 时，锯齿是**预期行为**，不是故障。

### 3.2 `ollama ps`：模型实际跑在哪里

```bash
ollama ps
```

输出中的 `PROCESSOR` 列是关键：

| PROCESSOR 列 | 含义 | 对性能的影响 |
|---|---|---|
| `100% GPU` | 模型全部加载到显存 | 最快 |
| `48%/52% CPU/GPU`（类似混合比例） | 模型部分在显存、部分在系统内存 | 速度明显下降，因为跨 PCIe 传输 |
| `100% CPU` | 完全在 CPU 上推理 | 最慢，7B Q4 量级会是 20–60s/张 |

**你的笔记中“从吞吐反推 GPU 大概率在工作”的判断方法是正确的**：如果 `ollama ps` 显示 `100% GPU`，且吞吐符合 GPU 区间（例如 7B Q4 约 0.5 张/秒量级，单张 5–6 秒），就不需要因为锯齿波形而怀疑 GPU 未工作。

### 3.3 验证 Ollama 服务端可达性

```bash
curl http://127.0.0.1:11434/api/tags
```

或使用你笔记中的 Python 方式：

```python
import httpx
print(httpx.get('http://127.0.0.1:11434/api/tags', timeout=5).status_code)
```

### 3.4 模型加载预热

`ollama ps` 在模型未加载时为空。如需确认 GPU 占用，先发一个轻量请求让模型加载：

```bash
curl http://127.0.0.1:11434/v1/chat/completions \
  -X POST -H "Content-Type: application/json" \
  -d '{"model": "qwen2.5vl:7b", "messages": [{"role": "user", "content": "hi"}], "max_tokens": 5}'
```

随后立即执行 `ollama ps`，即可看到 PROCESSOR 列。

---

## 四、性能调优：从默认到你的场景

### 4.1 第一步：对齐并发数

你的客户端并发是 3（`--concurrency 3`），服务端应至少设置为相同的值：

```bat
set OLLAMA_NUM_PARALLEL=3
```

**注意**：`OLLAMA_NUM_PARALLEL` 的显存开销近似按 `NUM_PARALLEL × CONTEXT_LENGTH` 缩放。增大并发会线性增加 KV 缓存显存占用。如果你的显存余量不足，先结合 KV 量化（见下一节）腾出空间，再提高并发。

### 4.2 第二步：开启 Flash Attention + KV 缓存量化

这是**显存效率最高性价比**的组合，也是你笔记中已经尝试的方向：

```bat
set OLLAMA_FLASH_ATTENTION=1
set OLLAMA_KV_CACHE_TYPE=q8_0
set OLLAMA_CONTEXT_LENGTH=2048
set OLLAMA_NUM_PARALLEL=3
```

**为什么这个组合有效**：
- `OLLAMA_FLASH_ATTENTION=1` 是 `q8_0` / `q4_0` KV 量化的**硬前提**。不开启 Flash Attention 时，即使设置了 `OLLAMA_KV_CACHE_TYPE`，Ollama 会**静默回退到 `f16`**，量化设置形同虚设。
- `q8_0` 相对 `f16` 约省 50% KV 缓存显存，精度损失很小，是**推荐的首选量化档位**。
- `q4_0` 进一步压缩到约 1/4 显存，但**精度损失在小到中等程度，在上下文较长时更明显**。你的标注任务上下文通常不超过 2048，`q4_0` 可以作为显存极度紧张时的备选，但优先用 `q8_0`。

**重要**：`OLLAMA_KV_CACHE_TYPE` 当前是**全局选项**，对所有已加载模型生效。如果你的环境中同时有其他精度敏感的模型，需要权衡是否全局启用。

### 4.3 第三步：重启 Ollama 使配置生效

环境变量对已经在运行的 Ollama 服务无效。Windows 下需要先终止旧进程，再以新的环境变量启动：

```bat
:: 关掉现有 Ollama
taskkill /IM "ollama app.exe" /F
taskkill /IM ollama.exe /F

:: 同一窗口设置变量后启动（推荐，变量仅对当前进程生效，便于对比实验）
set OLLAMA_NUM_PARALLEL=3
set OLLAMA_CONTEXT_LENGTH=2048
set OLLAMA_FLASH_ATTENTION=1
set OLLAMA_KV_CACHE_TYPE=q8_0

ollama serve
```

> 使用 `set` 而非 `setx`：`set` 只影响当前命令行窗口，方便你对比不同配置的效果；`setx` 写入用户环境变量，会影响后续所有 Ollama 启动，调试阶段不建议使用。

### 4.4 第四步：验证调整是否生效

1. 新开窗口发请求让模型加载（见 3.4）。
2. `ollama ps` 确认 `PROCESSOR` 为 `100% GPU`。
3. 用 `nvidia-smi` 观察：**锯齿的“谷底”仍然存在，但吞吐应提升**。因为并发从 1 升到 3 后，队列等待减少，单位时间内完成的请求数增加。
4. 重新记录吞吐（张/秒或 token/秒），与调整前的基线对比。

---

## 五、精度调试与回退策略

精度问题通常不会以“报错”形式出现，而是表现为**输出质量下降**。排查顺序如下：

### 5.1 先确认量化是否真的生效

如果同时设置了 `OLLAMA_KV_CACHE_TYPE=q8_0` 但**没有** `OLLAMA_FLASH_ATTENTION=1`，量化不会生效，此时你观察到的是 `f16` 精度下的结果。**精度异常时，首先确认这两个变量同时设置**。

### 5.2 逐级回退

| 观察到的现象 | 优先排查 | 回退动作 |
|---|---|---|
| 输出质量明显变差 | KV 量化是否用了 `q4_0` | 改为 `q8_0` |
| `q8_0` 下仍有质量疑虑 | Flash Attention 在某些模型/后端上的行为差异 | 临时关闭 `OLLAMA_FLASH_ATTENTION`，回到 `f16` 基线对比 |
| 回退 `f16` 后质量恢复正常 | 确认是 KV 量化导致的精度损失 | 在标注质量与显存之间做取舍：关键任务保持 `f16`，大批量低敏感任务用 `q8_0` |
| 长上下文任务质量下降 | `q4_0` 在高上下文下的精度衰减更明显 | 提升到 `q8_0`，或缩短 `OLLAMA_CONTEXT_LENGTH` |

### 5.3 精度基线对照法

建立一个小规模固定测试集（例如 20–50 张代表性图片 + 固定 prompt），分别在以下配置下记录输出：

- `f16` + Flash Attention 关（原始基线）
- `f16` + Flash Attention 开
- `q8_0` + Flash Attention 开
- （可选）`q4_0` + Flash Attention 开

对比标注结果的一致性（如标签覆盖率、关键实体召回率）。**只有对照基线才能判断精度损失是否可接受**，不要凭单次输出的主观感觉下结论。

---

## 六、吞吐基准与“GPU 是否在工作”的判断

你的笔记给出了一个很有价值的经验法则，整理如下：

| 模型/量化 | 推理设备 | 预期速度 | 判读 |
|---|---|---|---|
| 7B Q4，~150 token 输出 | GPU | 约 5–6 秒/张（~0.5–0.6 张/秒） | 正常 GPU 区间 |
| 7B Q4，~150 token 输出 | CPU | 20–60 秒/张量级 | 如果实测落在这个区间，说明回退到了 CPU |

**使用方式**：
- 如果实测吞吐在 **GPU 区间**，即使 `nvidia-smi` 采样出现锯齿，也不需要怀疑 GPU 未参与计算。锯齿是并发被序列化 + 请求切换间隙的正常表现。
- 如果实测吞吐在 **CPU 区间**，用 `ollama ps` 检查 `PROCESSOR` 列。若显示 `100% CPU` 或混合比例，说明显存不足导致模型被拆分，需要降低 `NUM_PARALLEL`、启用 KV 量化、或缩短 `CONTEXT_LENGTH` 来让模型完整装入显存。

---

## 七、推荐的调试工作流（汇总）

```bat
:: ── 1. 终止旧服务 ──
taskkill /IM "ollama app.exe" /F
taskkill /IM ollama.exe /F

:: ── 2. 以目标配置启动（同一窗口） ──
set OLLAMA_NUM_PARALLEL=3
set OLLAMA_CONTEXT_LENGTH=2048
set OLLAMA_FLASH_ATTENTION=1
set OLLAMA_KV_CACHE_TYPE=q8_0
ollama serve

:: ── 3. 新窗口：预热模型 ──
curl http://127.0.0.1:11434/v1/chat/completions -X POST -H "Content-Type: application/json" -d "{\"model\": \"qwen2.5vl:7b\", \"messages\": [{\"role\": \"user\", \"content\": \"hi\"}], \"max_tokens\": 5}"

:: ── 4. 确认加载状态 ──
ollama ps

:: ── 5. 实时采样 ──
nvidia-smi --query-gpu=utilization.gpu,memory.used,memory.total --format=csv -l 1

:: ── 6. 跑标注，记录吞吐 ──
python scripts/annotate_vlm.py --providers ollama --concurrency 3 --cache data-a\annot\vlm_cache.jsonl
```

**调优顺序原则**：
1. **先对齐并发**（`NUM_PARALLEL` = 客户端 `concurrency`），消除不必要的队列等待。
2. **再开显存效率组合**（Flash Attention + `q8_0`），在不明显损失精度的前提下腾出 KV 空间。
3. **用吞吐基准判断 GPU 是否在工作**，而不是仅凭 `nvidia-smi` 的瞬时锯齿下结论。
4. **精度出现疑虑时**，回到 `f16` + Flash Attention 关的基线做对照，再逐级放开量化。
5. **每次只改一个变量**，并用 `ollama ps` + 吞吐数据验证效果。