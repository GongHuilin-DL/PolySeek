# 装了 onnxruntime-gpu 却走 CPU：根因分析与修复

> 现象：`uvicorn app.main:app` 启动时 InsightFace 打印
> `Applied providers: ['CPUExecutionProvider'], with options: {'CPUExecutionProvider': {}}`，
> 但同一环境里 `check_onnx.py` 明确显示
> `Available providers: ['TensorrtExecutionProvider', 'CUDAExecutionProvider', 'CPUExecutionProvider']`，
> 且用真实 ONNX 模型 + `providers=['CUDAExecutionProvider']` 能成功创建 session。
> 目标：**onnxruntime-gpu 可用则优先 GPU，否则回退 CPU**。

---

## 一、结论先行

**不是环境问题，也不是 onnxruntime-gpu 装错，而是项目代码里一个"必错的健康检查"把 GPU 判成了不可用。**

`app/core/face_embedder.py` 的 `_load()` 原来这样判断 CUDA 是否可用：

```python
providers = onnxruntime.get_available_providers()
use_cuda = "CUDAExecutionProvider" in providers
if use_cuda:
    try:
        ort.InferenceSession([], providers=['CUDAExecutionProvider'])   # ← 致命
    except Exception:
        use_cuda = False
```

`InferenceSession` 的第一个参数只接受 `str` / `os.PathLike` / `bytes`（模型路径或模型字节）。
传 `[]`（空列表）在 onnxruntime 1.20.0 里必然走：

```python
raise TypeError(f"Unable to load from type '{type(path_or_bytes)}'")
```

本机用 `onnxruntime==1.20.0` 实测复现：

```
探针失败: TypeError : Unable to load from type '<class 'list'>'
```

这个 `TypeError` 被 `except Exception` 静默吞掉 → `use_cuda=False` **恒成立** →
后续 `providers=['CPUExecutionProvider']`、`ctx_id=-1` →
InsightFace 的 `ModelRouter.get_model(**kwargs)` 把这些 kwargs 原样传给
`PickableInferenceSession`（继承 `onnxruntime.InferenceSession`），于是打印
`Applied providers: ['CPUExecutionProvider']`。

**证据链完整闭合**：InsightFace 0.7 起默认 ORT provider 就是 CUDA+CPU（PyPI changelog
`[0.7] Set default ORT provider to CUDA and CPU`），官方示例也是
`FaceAnalysis(providers=['CUDAExecutionProvider','CPUExecutionProvider']); app.prepare(ctx_id=0, ...)`。
也就是说，只要项目不瞎传 CPU，本来就该走 GPU。

### 为什么用户环境里"看起来像环境问题"

- `env_check.py` 显示 `onnxruntime : (not installed)`：该脚本按**分发名** `onnxruntime` 查元数据，
  而装的是 `onnxruntime-gpu`（分发名不同）。`import onnxruntime` 完全正常，
  `check_onnx.py` 也证实 CUDA EP 可用。这不是缺包。
- `pip list` 里 `onnxruntime-gpu 1.20.0`、`torch 2.3.1+cu121`、`CUDA_PATH=...\v12.5`、
  驱动 610.78、RTX 4070 Laptop 8G、cuDNN 8907 —— 这套组合能跑 CUDA EP
  （用户已用真实模型验证过 `get_providers()` 返回 `['CUDAExecutionProvider','CPUExecutionProvider']`）。
- 项目里那堆 `test_ort_standalone.py` / `check_env.pl` / `test_dll_load.py` 是排查 DLL
  加载顺序留下的诊断脚本，容易让人误以为问题在 DLL；但 DLL 若能加载，
  `get_available_providers()` 就会列出 CUDA EP，而用户环境确实列出了。
  **所以不需要改 DLL，只需要别再误判。**

---

## 二、第二个坑：`ctx_id` 也会把 GPU 打回 CPU

InsightFace 0.7.3 的模型 `prepare(ctx_id)` 里有：

```python
if ctx_id < 0:
    self.session.set_providers(['CPUExecutionProvider'])
```

所以即便 providers 传对了，只要 `ctx_id=-1`，检测/识别模型仍会被强制切到 CPU。
修复必须**同时**保证 `ctx_id >= 0`（GPU 分支取 0，或用户指定的 GPU id）。

---

## 三、修复方案

新增 `app/core/ort_runtime.py`，把"选后端"这件事从 FaceEmbedder 里独立出来，
对外只暴露 `resolve_providers(ctx_id) -> ProviderPlan(providers, provider_options, ctx_id, reason, available_providers)`。

### 判据（两层，不联网、不写文件、不产生业务副作用）

1. `ort.get_available_providers()` —— 看 **CUDA EP 的 DLL 是否注册成功**。
   这才是"onnxruntime-gpu 是否真的生效"的权威信号，而不是 `pip list` 里的包名。
2. 用 **内存中最小 ONNX 模型**（`onnx` 生成 85 字节的 Identity，`SerializeToString()`）
   真正创建一次 `InferenceSession(blob, providers=[CUDA, CPU])`，再检查
   `sess.get_providers()` 是否**真的**含 CUDA。
   > 关键：ORT 在 CUDA 初始化失败时**不会抛异常**，会静默回退到 CPU。
   > 只看"创建成功没报错"会漏判，必须查 `get_providers()`。
   > 这一层能识别「EP 列出了但缺 cudnn/cublas DLL」这类真实世界最常见的假可用。

### 结果

| 情况 | providers | provider_options | ctx_id |
|---|---|---|---|
| GPU 可用 | `['CUDAExecutionProvider','CPUExecutionProvider']` | `[{"device_id":"0"}, {}]` | `0` |
| GPU 不可用（CPU 版 / EP 加载失败 / 冒烟失败） | `['CPUExecutionProvider']` | `None` | `-1` |
| 显式 `ctx_id=-1` 或 `"cpu"` | 同上 CPU | `None` | `-1` |
| 显式 `ctx_id=2` | GPU 分支 | `device_id="2"` | `2` |

CPU 始终留在 providers 第二位作为兜底；ORT 自身也会在 CUDA 失败时自动降级，双保险。
`resolve_providers()` 内部任何异常都收敛成"回退 CPU + 可读原因"，**绝不抛异常中断 lifespan**。

### Windows DLL 注册（预防性，非必需）

Python 3.8+ 不再从 PATH 搜索扩展 DLL。模块在探测前用 `os.add_dll_directory`
按优先级注册 `MS_ORT_DLL_DIRS` → `CUDA_PATH/bin` → `torch/lib`（若 torch 已导入，
SigLIP2Embedder 在 lifespan 里确实先加载）→ `onnxruntime/capi`。
句柄保存在模块级 `_DLL_HANDLES` 常驻（被 GC 后 Windows 会撤销目录注册），
幂等且非 Windows 全程 no-op。若某台机器把 cuDNN 装在别处，可用：

```bat
set MS_ORT_DLL_DIRS=C:\path\to\cudnn\bin;C:\path\to\cuda\bin
```

### 改动文件

| 文件 | 改动 |
|---|---|
| `app/core/ort_runtime.py` | **新增**：DLL 注册 + 冒烟模型 + `resolve_providers()` |
| `app/core/face_embedder.py` | 删掉必错探针；用 `resolve_providers`；`provider_options` 透传；新增 `execution_info()` 回执实际生效的 EP |
| `app/main.py` | 预热后打印 `实际 EP` 与各模型 session 的 `get_providers()`；计划 GPU 却落到 CPU 时告警 |
| `scripts/doctor.py` | 修掉那个把 16 个依赖名循环成 16 行 numpy 的 bug；新增「ONNX Runtime / 人脸后端」诊断段，直接给出可用 EP、选择结果与建议 `face_ctx_id` |

启动时现在会看到：

```
[face] ORT 1.20.0 | CUDA session 冒烟通过，实际生效 ['CUDAExecutionProvider', 'CPUExecutionProvider']
       → 使用 GPU:0（providers=['CUDAExecutionProvider', 'CPUExecutionProvider']）
Applied providers: ['CUDAExecutionProvider', 'CPUExecutionProvider'], with options: ...
✅ [Lifespan] 人脸模型预热完成 | 实际 EP: ['CUDAExecutionProvider', 'CPUExecutionProvider'] ...
```

---

## 四、怎么确认修好了

```bat
python scripts\doctor.py
```
看「ONNX Runtime / 人脸后端」段：应显示 `可用 EP` 含 CUDA、`选择` 为冒烟通过并 `使用 GPU:0`、
`face_ctx_id 应为: 0`。

```bat
uvicorn app.main:app --host 127.0.0.1 --port 8000
```
看 `Applied providers:` 是否变成 `['CUDAExecutionProvider', 'CPUExecutionProvider']`，
以及预热行的 `实际 EP`。GPU 占用可用 `nvidia-smi` 观察。

若仍是 CPU，`doctor.py` 的「选择」会直接告诉你卡在哪一层：
- `未注册 CUDAExecutionProvider` → 装的是 CPU 版 `onnxruntime`，或 CUDA EP DLL 加载失败；
  检查 `onnxruntime-gpu` 版本与 CUDA/cuDNN 匹配（1.20.0 对应 CUDA 12.x + cuDNN 9.x）。
- `EP 已列出但 session 静默回退` → 缺 cudnn/cublas DLL，用 `MS_ORT_DLL_DIRS` 指过去。
- `CUDA session 冒烟失败` → 看具体异常类型（通常是 DLL 版本冲突）。

> 环境提示：`torch 2.3.1+cu121` 与 `CUDA_PATH ...\v12.5` 版本不完全对齐，
> 而 uvicorn 进程里 SigLIP2Embedder 会先 `import torch`，其 `torch/lib` 里的
> CUDA 12.1 / cuDNN 8 DLL 可能与 onnxruntime-gpu 的 CUDA 12.x / cuDNN 9 需求冲突。
> 本项目已把 `CUDA_PATH/bin` 排在 DLL 目录首位；若仍有冲突，用
> `MS_ORT_DLL_DIRS` 把正确版本的 cudnn/cublas bin 提到最前即可，无需改代码。

---

## 五、验证结果

| 验证 | 结果 |
|---|---|
| `tools/verification/verify_ort_gpu.py`（新增，38 项） | **38 / 38** |
| `pytest -q`（全量） | 87 passed, 2 skipped |
| `tools/verification/verify_continue.py` | 全通过（已串入 ORT 验证） |
| `tools/verification/verify_providers.py` | 31 / 31 |
| 167 个 `.py` 编译 | 0 失败 |
| 沙盒 CPU 版 ORT 跑 `doctor.py` 诊断段 | 正确识别"未注册 CUDA EP → 回退 CPU" |

`verify_ort_gpu.py` 不依赖真实 GPU，注入 fake onnxruntime 覆盖 8 类分支：
CUDA 真可用、CPU 版、**EP 列出但 session 静默回退**、冒烟抛异常、显式强制 CPU、
指定 GPU id、无 onnx 包、`MS_ORT_DLL_DIRS` 优先级；并用 fake insightface 驱动真实的
`FaceEmbedder._load()`，核对 `providers` / `provider_options` / `prepare(ctx_id=...)`；
最后用源码契约断言防止"空模型探针"回归。

## 六、兼容性说明

- `ProviderSpec`/LLM 配置、检索、入库、停机、前端等既有模块**一字未动**；
  `scripts/ingest_faces.py`、`run_watcher.py`、`ingest_all.py`、`smoke_face.py` 等
  都通过 `FaceEmbedder` 取后端，自动受益。
- 默认 `MS_FACE_CTX_ID=auto` 行为升级为"有 GPU 就用 GPU"；想强制 CPU 仍可
  `set MS_FACE_CTX_ID=-1`（或 `cpu`），想指定第二块卡用 `MS_FACE_CTX_ID=1`。
- CPU-only 环境行为与修复前完全一致（`providers=['CPUExecutionProvider']`, `ctx_id=-1`），
  不会尝试加载 CUDA DLL，也不会抛异常。
