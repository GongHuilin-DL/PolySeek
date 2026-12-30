# app/core/ort_runtime.py
"""ONNX Runtime 执行后端选择：GPU 优先、CPU 兜底（InsightFace 等共用）。

为什么需要这个模块（历史 bug 的根因）：
    旧版 FaceEmbedder._load() 用 `ort.InferenceSession([], providers=['CUDAExecutionProvider'])`
    当「CUDA 可用性探针」。onnxruntime 1.20 的 InferenceSession 对非 str/bytes/PathLike 的
    第一个参数必抛 `TypeError: Unable to load from type '<class 'list'>`；异常被
    `except Exception` 吞掉后 use_cuda=False 恒成立 → 即便装了 onnxruntime-gpu、
    `get_available_providers()` 里 CUDA EP 明明在，也永远只给 insightface 传
    ['CPUExecutionProvider']（启动日志 `Applied providers: ['CPUExecutionProvider']`）。

正确的判据（两层，都不产生网络请求、不写文件）：
  1) get_available_providers()：看 CUDA EP 的 DLL 是否注册成功（onnxruntime-gpu 是否生效）；
  2) 用内存里最小 ONNX 模型真正创建一次 session，检查 get_providers() 是否真的落到 CUDA。
     这能识别「EP 列出了但缺 cudnn/cublas DLL，实际被 ORT 静默回退到 CPU」的情况。

Windows 额外处理：Python 3.8+ 不再从 PATH 搜索扩展 DLL，需在 import/创建 session 前
用 os.add_dll_directory 注册 CUDA / torch / onnxruntime 的 DLL 目录；句柄必须常驻，
否则 GC 后目录注册失效。非 Windows 平台全程 no-op。

对外只暴露 resolve_providers()，返回可直接喂给 insightface FaceAnalysis 的
providers / provider_options / ctx_id，任何异常都回退 CPU 且给出可读原因。
"""
from __future__ import annotations

import os
import sys
from dataclasses import dataclass

CUDA_EP = "CUDAExecutionProvider"
CPU_EP = "CPUExecutionProvider"

# os.add_dll_directory 返回的句柄必须保活：被 GC 后 Windows 会撤销该目录注册
_DLL_HANDLES: list = []
_DLL_REGISTERED = False


@dataclass(frozen=True)
class ProviderPlan:
    providers: list[str]
    provider_options: list[dict] | None
    ctx_id: int
    reason: str
    available_providers: list[str]

    @property
    def using_gpu(self) -> bool:
        return CUDA_EP in self.providers


def _candidate_dll_dirs() -> list[str]:
    """按优先级给出 Windows DLL 目录候选（只返回真实存在的目录）。"""
    dirs: list[str] = []
    # 用户显式指定优先（os.pathsep 分隔，Windows 上是 ';'）
    for d in str(os.getenv("MS_ORT_DLL_DIRS") or "").split(os.pathsep):
        if d.strip():
            dirs.append(d.strip())
    cuda_root = os.getenv("CUDA_PATH") or os.getenv("CUDA_HOME") or ""
    if cuda_root:
        dirs.append(os.path.join(cuda_root, "bin"))
        dirs.append(os.path.join(cuda_root, "libnvvp"))
    # torch 若已被导入（SigLIP2Embedder 在 lifespan 里先加载），其 lib 常含 cuDNN/cuBLAS
    torch_mod = sys.modules.get("torch")
    if torch_mod is not None:
        tf = getattr(torch_mod, "__file__", None)
        if tf:
            dirs.append(os.path.join(os.path.dirname(tf), "lib"))
    ort_mod = sys.modules.get("onnxruntime")
    if ort_mod is not None:
        of = getattr(ort_mod, "__file__", None)
        if of:
            dirs.append(os.path.dirname(of))       # onnxruntime/capi
    out, seen = [], set()
    for d in dirs:
        d = os.path.normpath(d)
        key = d.lower()
        if key not in seen and os.path.isdir(d):
            seen.add(key)
            out.append(d)
    return out


def register_dll_dirs() -> list[str]:
    """Windows 专属、幂等；返回本次注册的目录。Linux/WSL 下返回空列表。"""
    global _DLL_REGISTERED
    if _DLL_REGISTERED or os.name != "nt":
        return []
    add = getattr(os, "add_dll_directory", None)
    if add is None:
        return []
    registered = []
    for d in _candidate_dll_dirs():
        try:
            _DLL_HANDLES.append(add(d))       # 句柄常驻，勿删
            registered.append(d)
        except (OSError, ValueError):
            continue
    _DLL_REGISTERED = True
    return registered


def _smoke_model_bytes() -> bytes | None:
    """内存里造一个最小 Identity ONNX 模型；onnx 不可用时返回 None。"""
    try:
        import onnx
        from onnx import TensorProto, helper
        x = helper.make_tensor_value_info("X", TensorProto.FLOAT, [1, 3])
        y = helper.make_tensor_value_info("Y", TensorProto.FLOAT, [1, 3])
        graph = helper.make_graph([helper.make_node("Identity", ["X"], ["Y"])],
                                  "ort_gpu_smoke", [x], [y])
        model = helper.make_model(graph, opset_imports=[helper.make_opsetid("", 13)])
        model.ir_version = 8
        return model.SerializeToString()
    except Exception:
        return None


def _cuda_really_works(ort, available: list[str]) -> tuple[bool, str]:
    """真实创建一次 CUDA session；ORT 会自动回退到 CPU，故必须查 get_providers()。"""
    if CUDA_EP not in available:
        return False, "onnxruntime 未注册 CUDAExecutionProvider（装的是 CPU 版或 CUDA EP DLL 加载失败）"
    blob = _smoke_model_bytes()
    if blob is None:
        # 无 onnx 包时不做冒烟：仍把 CPU 放在第二位，由 ORT 自身兜底
        return True, "CUDA EP 已注册（未做 session 冒烟：onnx 包不可用，由 ORT 自行兜底 CPU）"
    try:
        sess = ort.InferenceSession(blob, providers=[CUDA_EP, CPU_EP])
        active = list(sess.get_providers())
        if CUDA_EP in active:
            return True, f"CUDA session 冒烟通过，实际生效 {active}"
        return False, f"CUDA EP 已列出但 session 静默回退到 {active}（多为缺 cudnn/cublas DLL）"
    except Exception as e:
        return False, f"CUDA session 冒烟失败: {type(e).__name__}: {str(e)[:160]}"


def _parse_ctx_id(value) -> tuple[int | None, bool]:
    """返回 (指定 GPU id / None=auto, 是否强制 CPU)。"""
    if value is None or value == "" or (isinstance(value, str)
                                        and value.strip().lower() in ("auto", "none")):
        return None, False
    if isinstance(value, str) and value.strip().lower() == "cpu":
        return None, True
    try:
        n = int(value)
    except (TypeError, ValueError):
        return None, False
    return (None, True) if n < 0 else (n, False)


def resolve_providers(ctx_id="auto", *, ort_module=None) -> ProviderPlan:
    """决定最终 providers / provider_options / ctx_id；永不抛异常。

    ctx_id:
      "auto" / None / ""        → 自动：GPU 可用则用 0 号 GPU，否则 CPU
      0 / 1 / "1" 等非负整数    → 指定 GPU id（provider_options.device_id）
      -1 / "cpu"                → 强制 CPU，跳过 CUDA 探测
    ort_module: 测试注入用；None 时 import onnxruntime。
    """
    want_gpu_id, force_cpu = _parse_ctx_id(ctx_id)
    if force_cpu:
        return ProviderPlan([CPU_EP], None, -1,
                            "face_ctx_id 显式指定 CPU，跳过 GPU 探测", [])

    dirs = register_dll_dirs()
    dir_note = f"，已注册 DLL 目录 {dirs}" if dirs else ""
    try:
        ort = ort_module if ort_module is not None else __import__("onnxruntime")
        available = list(ort.get_available_providers())
        version = getattr(ort, "__version__", "?")
    except Exception as e:
        return ProviderPlan([CPU_EP], None, -1,
                            f"无法导入 onnxruntime，回退 CPU: {type(e).__name__}: {str(e)[:160]}", [])

    ok, why = _cuda_really_works(ort, available)
    if not ok:
        return ProviderPlan([CPU_EP], None, -1,
                            f"ORT {version} | {why}{dir_note} → 回退 CPU",
                            available)

    gpu_id = 0 if want_gpu_id is None else want_gpu_id
    providers = [CUDA_EP, CPU_EP]
    # provider_options 必须与 providers 等长；device_id 只作用于 CUDA EP
    options = [{"device_id": str(gpu_id)}, {}]
    return ProviderPlan(providers, options, gpu_id,
                        f"ORT {version} | {why} → 使用 GPU:{gpu_id}"
                        f"（providers={providers}）{dir_note}",
                        available)
