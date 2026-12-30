# -*- coding: utf-8 -*-
"""验证：ONNX Runtime 执行后端「GPU 优先 / CPU 兜底」的全部决策分支。

不依赖真实 GPU：注入 fake onnxruntime 模块，覆盖 CUDA 真可用、假可用（EP 列出但
session 静默回退）、CPU 版、冒烟异常、显式强制 CPU、指定 GPU id、无 onnx 包等场景；
再用 fake insightface 驱动真实的 FaceEmbedder._load()，核对传入参数。
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[2]
os.environ.setdefault("MS_DATA_DIR", tempfile.mkdtemp(prefix="polyseek-ort-"))
sys.path.insert(0, str(ROOT))

OK, FAIL = [], []


def check(name, cond, detail=""):
    (OK if cond else FAIL).append(name)
    print(f"  {'OK' if cond else 'FAIL'} {name}" + (f" -- {detail}" if detail and not cond else ""))


from app.core import ort_runtime as R  # noqa: E402

CPU, CUDA = R.CPU_EP, R.CUDA_EP


class FakeSession:
    """模拟 ORT：active 指定 get_providers() 的返回值；raise_on 可模拟创建失败。"""
    active = [CUDA, CPU]
    raise_on = False
    created = []

    def __init__(self, model, providers=None, provider_options=None, **kw):
        FakeSession.created.append({"model": model, "providers": list(providers or []),
                                    "options": provider_options})
        if FakeSession.raise_on:
            raise RuntimeError("CUDA DLL 加载失败（模拟）")
        self._p = list(FakeSession.active)

    def get_providers(self):
        return self._p


class FakeOrt:
    def __init__(self, available):
        self.__version__ = "1.20.0"
        self._available = list(available)
        self.InferenceSession = FakeSession
        self.get_available_providers = lambda: list(self._available)


def reset(available=(CUDA, CPU), active=(CUDA, CPU), raise_on=False, smoke=b"smoke"):
    FakeSession.active, FakeSession.raise_on, FakeSession.created = list(active), raise_on, []
    R._smoke_model_bytes = lambda: smoke
    return FakeOrt(available)


print("=== 1. GPU 真可用 ===")
ort = reset()
p = R.resolve_providers("auto", ort_module=ort)
check("选中 CUDA 且 CPU 作为兜底", p.providers == [CUDA, CPU], str(p.providers))
check("ctx_id=0（insightface 不会 set_providers 回 CPU）", p.ctx_id == 0, str(p.ctx_id))
check("device_id=0 且 options 与 providers 等长",
      p.provider_options == [{"device_id": "0"}, {}], str(p.provider_options))
check("using_gpu=True", p.using_gpu)
check("冒烟用了真实模型 bytes 而非空列表",
      FakeSession.created and FakeSession.created[0]["model"] == b"smoke",
      str(FakeSession.created))
check("冒烟请求带 CPU 兜底", FakeSession.created[0]["providers"] == [CUDA, CPU])
check("reason 含 ORT 版本与「冒烟通过」", "1.20.0" in p.reason and "冒烟通过" in p.reason, p.reason)

print("=== 2. CPU 版 onnxruntime ===")
ort = reset(available=(CPU,))
p = R.resolve_providers("auto", ort_module=ort)
check("回退 CPU", p.providers == [CPU] and p.ctx_id == -1, str(p.providers))
check("不做无意义的 session 冒烟", not FakeSession.created, str(FakeSession.created))
check("reason 说明未注册 CUDA EP", "未注册 CUDAExecutionProvider" in p.reason, p.reason)

print("=== 3. CUDA EP 列出但 session 静默回退到 CPU（缺 cudnn/cublas）===")
ort = reset(available=(CUDA, CPU), active=(CPU,))
p = R.resolve_providers("auto", ort_module=ort)
check("识别假可用并回退 CPU", p.providers == [CPU] and p.ctx_id == -1, str(p.providers))
check("reason 提示 DLL 版本问题", "静默回退" in p.reason and "DLL" in p.reason, p.reason)

print("=== 4. CUDA session 创建抛异常 ===")
ort = reset(raise_on=True)
p = R.resolve_providers("auto", ort_module=ort)
check("异常时回退 CPU 不抛出", p.providers == [CPU] and p.ctx_id == -1)
check("reason 带异常类型", "RuntimeError" in p.reason, p.reason)

print("=== 5. 显式 ctx_id ===")
ort = reset()
p = R.resolve_providers(-1, ort_module=ort)
check("-1 强制 CPU 且不探测", p.providers == [CPU] and p.ctx_id == -1
      and not FakeSession.created and p.available_providers == [])
p = R.resolve_providers("cpu", ort_module=ort)
check("'cpu' 强制 CPU", p.providers == [CPU] and p.ctx_id == -1)
p = R.resolve_providers(2, ort_module=ort)
check("指定 GPU:2 → ctx_id=2 / device_id=2",
      p.ctx_id == 2 and p.provider_options == [{"device_id": "2"}, {}], str(p.provider_options))
p = R.resolve_providers("1", ort_module=ort)
check("字符串 '1' 也能解析", p.ctx_id == 1 and p.using_gpu)
p = R.resolve_providers("auto", ort_module=ort)
check("'auto' 自动选 0 号 GPU", p.ctx_id == 0 and p.using_gpu)
p = R.resolve_providers("乱写的值", ort_module=ort)
check("非法 ctx_id 退化为 auto 不报错", p.ctx_id == 0 and p.using_gpu)

print("=== 6. 无 onnx 包（无法造冒烟模型）===")
ort = reset(smoke=None)
p = R.resolve_providers("auto", ort_module=ort)
check("仍按 get_available_providers 判 GPU", p.using_gpu and p.ctx_id == 0)
check("CPU 仍在兜底位", p.providers == [CUDA, CPU])
check("reason 说明未做冒烟", "未做 session 冒烟" in p.reason, p.reason)

print("=== 7. 非 Windows / DLL 注册 no-op ===")
check("当前平台 register_dll_dirs 不抛异常", isinstance(R.register_dll_dirs(), list))
check("_candidate_dll_dirs 返回存在的目录",
      all(Path(d).is_dir() for d in R._candidate_dll_dirs()))
os.environ["MS_ORT_DLL_DIRS"] = str(ROOT / "app") + os.pathsep + str(ROOT / "static")
check("MS_ORT_DLL_DIRS 优先且去重", R._candidate_dll_dirs()[:2] ==
      [str(ROOT / "app"), str(ROOT / "static")], str(R._candidate_dll_dirs()[:3]))
os.environ.pop("MS_ORT_DLL_DIRS", None)

print("=== 8. 真实 FaceEmbedder._load 传入参数（fake insightface）===")
from app.core.face_embedder import FaceEmbedder  # noqa: E402

calls = {}


class FakeFaceAnalysis:
    def __init__(self, **kwargs):
        calls["init"] = kwargs
        self.models = {}

    def prepare(self, **kwargs):
        calls["prepare"] = kwargs

    def get(self, img):
        return []


fake_pkg = SimpleNamespace(FaceAnalysis=FakeFaceAnalysis)
sys.modules["insightface"] = SimpleNamespace(app=fake_pkg)
sys.modules["insightface.app"] = fake_pkg
ort = reset()
R.resolve_providers_orig = R.resolve_providers
R.resolve_providers = lambda ctx, **kw: R.resolve_providers_orig(ctx, ort_module=ort, **kw)
fe = FaceEmbedder()
fe._load()
check("FaceAnalysis providers 含 CUDA + CPU 兜底",
      calls["init"]["providers"] == [CUDA, CPU], str(calls["init"]))
check("FaceAnalysis provider_options 正确透传",
      calls["init"]["provider_options"] == [{"device_id": "0"}, {}], str(calls["init"]))
check("FaceAnalysis.prepare(ctx_id=0)",
      calls["prepare"]["ctx_id"] == 0, str(calls["prepare"]))
check("allowed_modules 不变", calls["init"]["allowed_modules"] == ["detection", "recognition"])
check("execution_info 有 plan 与 sessions",
      fe.execution_info()["plan"].using_gpu and fe.execution_info()["sessions"] == {})
R.resolve_providers = R.resolve_providers_orig

print("=== 9. 源码契约（防止必错探针回归）===")
fe_src = (ROOT / "app/core/face_embedder.py").read_text(encoding="utf-8")
check("face_embedder 不再有 InferenceSession([]) 必错探针",
      "InferenceSession([])" not in fe_src and "ort.InferenceSession" not in fe_src)
check("face_embedder 使用 resolve_providers", "resolve_providers(" in fe_src)
check("face_embedder 有 execution_info 回执", "def execution_info(" in fe_src)
main_src = (ROOT / "app/main.py").read_text(encoding="utf-8")
check("main.py 预热后打印实际 EP", "实际 EP" in main_src and "execution_info()" in main_src)
doc_src = (ROOT / "scripts/doctor.py").read_text(encoding="utf-8")
check("doctor.py 有 ORT/GPU 诊断段", "resolve_providers" in doc_src and "可用 EP" in doc_src)
rt = (ROOT / "app/core/ort_runtime.py").read_text(encoding="utf-8")
check("ort_runtime 用真实模型冒烟而非空列表", "_smoke_model_bytes" in rt and "get_providers()" in rt)
check("ort_runtime Windows DLL 句柄常驻防 GC", "_DLL_HANDLES" in rt and 'os.name != "nt"' in rt)

print("\n=== 汇总 ===")
print(f"通过 {len(OK)} / 失败 {len(FAIL)}")
if FAIL:
    print("失败项:", FAIL)
sys.exit(1 if FAIL else 0)
