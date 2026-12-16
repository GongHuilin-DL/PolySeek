`25%/75% CPU/GPU` —— **确认是部分 offload，我上一条倾向"假警报"的判断偏了**，向你更正。这就是 CPU 高、GPU 利用率接近 0 的直接原因。

## 一、为什么 25% 的层在 CPU，会让 GPU 几乎全程空闲

llama.cpp 的层切分是**串行**执行的：每生成一个 token，必须依次穿过全部层。

```
token → [CPU 上的 25% 层] → [GPU 上的 75% 层] → 输出
         ~100ms（慢）        ~5ms（快）
                              ↑ 算完就干等下一轮的 CPU 部分
```

GPU 占空比 ≈ 5/(100+5) ≈ **5%**，任务管理器 1 秒采样大概率采到 0。

**关键**：25% 的层放 CPU，损失的不是 25% 速度，而是 **5–10 倍**吞吐。你之前 0.55 张/秒正是这个量级。

---

## 二、为什么只 offload 了 75%

| 数字 | 含义 |
|---|---|
| `SIZE 5.7 GB` | 模型总需求 = 权重 + **KV cache** + 视觉编码器 |
| 你观察到显存占用 4533MB | 实际装进 GPU 的部分 |
| 差额 ≈ 1.2GB | 被挤到系统内存，即那 25% |

**注意 `CONTEXT 4096`** —— KV cache 大小 = `上下文长度 × 并行槽位数`。Ollama 的 `OLLAMA_NUM_PARALLEL` 默认可能是 **4**，那就是 4096×4 = 16384 token 的 KV cache，白白吃掉一大块显存，把模型层挤到 CPU。

**这是最容易回收的部分。**

---

## 三、立即修复（三个环境变量，重点第一个）

| 变量 | 值 | 作用 |
|---|---|---|
| `OLLAMA_NUM_PARALLEL` | `1` | **KV cache 直接降到 1/4**，你是单人标注，不需要并行槽位 |
| `OLLAMA_CONTEXT_LENGTH` | `2048` | 再降一半。标注提示词+图像token+输出远用不到 4096 |
| `OLLAMA_FLASH_ATTENTION` | `1` | 启用 FA，是下一项的前置条件 |
| `OLLAMA_KV_CACHE_TYPE` | `q8_0` | KV cache 量化，再省一半（需 FA 开启） |

### 执行（新开一个 CMD 窗口，这个窗口专门跑 Ollama）

```cmd
REM 1. 关掉现有 Ollama（托盘 + 服务进程）
taskkill /IM "ollama app.exe" /F
taskkill /IM ollama.exe /F

REM 2. 在同一窗口设置变量后启动服务（set 只对本窗口生效，便于回滚）
set OLLAMA_NUM_PARALLEL=1
set OLLAMA_CONTEXT_LENGTH=2048
set OLLAMA_FLASH_ATTENTION=1
set OLLAMA_KV_CACHE_TYPE=q8_0

ollama serve
```

**保持这个窗口不关**。回到你原来的窗口重新跑标注：

```cmd
python scripts/annotate_vlm.py --providers ollama --concurrency 2 --max-side 768 --cache data-a\annot\vlm_cache.jsonl
```

> `--concurrency 2`：服务端并行已设 1，客户端 3 并发只会排队，降到 2 减少无谓等待
> `--max-side 768`：qwen2.5vl 是动态分辨率，图越小视觉 token 越少 → KV 压力更小、prefill 更快，对标签质量影响很小

### 验证（第三个窗口，标注跑着的时候）

```cmd
ollama ps
```

**目标：`PROCESSOR` 显示 `100% GPU`**。

---

## 四、如果调完仍是部分 offload

说明显存确实装不下 7B。两条路：

### 路线 A：换 3B 模型（推荐，性价比最高）

```cmd
ollama pull qwen2.5vl:3b
```

然后标注时指定模型：
```cmd
python scripts/annotate_vlm.py --providers ollama --model ollama=qwen2.5vl:3b --concurrency 2 --max-side 768 --cache data-a\annot\vlm_cache.jsonl
```

3B 约 2.5GB，**能完整装进 GPU**，速度预计提升 3–5 倍。你的任务是"3-6 个中文标签 + 一句描述 + 马赛克判断"，3B 完全够用——之前 7B 产出的标签（女性/面部特写/背景模糊/微笑）都属于粗粒度视觉属性，不是需要强推理的任务。

> 建议先拿 5 张图对比 3B 与 7B 的标签质量：
> `python scripts/annotate_vlm.py --providers ollama --model ollama=qwen2.5vl:3b --limit 5 --probe`

### 路线 B：腾出被占用的显存

```cmd
nvidia-smi
```

看底部进程列表，如果还有 `python.exe`（多节点测试时开的 3 个 uvicorn 没退干净），按 PID 杀掉：
```cmd
taskkill /PID <pid> /F
```

**顺便说明**：你设的 `MS_EMBED_DEVICE=cpu` 只管 SigLIP2，**管不到 InsightFace**（它走 `settings.face_ctx_id="auto"`，会自己探测 CUDA）。不过从你之前的启动日志看 `Applied providers: ['CPUExecutionProvider']`，说明 onnxruntime 没拿到 CUDA，所以 InsightFace 这次没占显存。但多节点测试时仍值得确认。

---

## 五、还需要一个信息

请把这个输出发我：

```cmd
nvidia-smi
```

我要看 **`Memory-Usage` 的总量**（比如 `4533MiB / 8192MiB`）。
- 如果是 **8GB 卡** → 上面的环境变量调完应该能到 100% GPU
- 如果是 **6GB 卡** → 7B 基本无解，直接走路线 A 换 3B

先跑第三节的重启 + 环境变量，把 `ollama ps` 和 `nvidia-smi` 两个输出发我，我据此给最终参数。