"""Windows 下 ONNX Runtime CUDA 可用性诊断脚本（非 Windows 平台直接跳过）。

os.add_dll_directory 是 Windows 专属 API；WSL/Linux 下原实现在 pytest 收集阶段
抛 AttributeError，会中断整个测试会话。
"""
import os

import pytest

if os.name != "nt":
    pytest.skip("Windows ORT/CUDA 诊断：当前非 Windows 平台，跳过",
                allow_module_level=True)

import sys  # noqa: E402
import tempfile  # noqa: E402
from pathlib import Path  # noqa: E402

import torch  # noqa: E402

print("Python:", sys.version)
print("Torch:", torch.__version__)
print("Torch CUDA:", torch.version.cuda)
print("CUDA available:", torch.cuda.is_available())

add_dll_directory = getattr(os, "add_dll_directory", None)

# 保留 DLL 目录句柄，避免目录注册提前失效
dll_handles = []

torch_lib = os.path.join(os.path.dirname(torch.__file__), "lib")
if os.path.isdir(torch_lib) and add_dll_directory is not None:
    dll_handles.append(add_dll_directory(torch_lib))
    print("Added Torch DLL directory:", torch_lib)

cuda_path = os.environ.get("CUDA_PATH")
if cuda_path:
    cuda_bin = os.path.join(cuda_path, "bin")
    if os.path.isdir(cuda_bin) and add_dll_directory is not None:
        dll_handles.append(add_dll_directory(cuda_bin))
        print("Added CUDA DLL directory:", cuda_bin)

import onnxruntime as ort  # noqa: E402

print("\nONNX Runtime:", ort.__version__)
print("Available providers:", ort.get_available_providers())

# 检查 GPU 是否能够被 ONNX Runtime 使用
try:
    options = ort.SessionOptions()
    options.log_severity_level = 2

    import numpy as np  # noqa: E402
    import onnx  # noqa: E402
    from onnx import TensorProto, helper  # noqa: E402

    X = helper.make_tensor_value_info("X", TensorProto.FLOAT, [1, 3])
    Y = helper.make_tensor_value_info("Y", TensorProto.FLOAT, [1, 3])
    node = helper.make_node("Identity", ["X"], ["Y"])
    graph = helper.make_graph([node], "cuda_test", [X], [Y])
    model = helper.make_model(graph, opset_imports=[helper.make_opsetid("", 13)])
    model.ir_version = 8

    # 临时文件：不污染项目根目录，退出即清理
    with tempfile.TemporaryDirectory(prefix="ort-cuda-") as tmp:
        model_path = Path(tmp) / "ort_cuda_test.onnx"
        onnx.save(model, str(model_path))
        session = ort.InferenceSession(
            str(model_path), sess_options=options,
            providers=["CUDAExecutionProvider", "CPUExecutionProvider"])
        print("\nSession providers:", session.get_providers())
        result = session.run(None, {"X": np.array([[1, 2, 3]], dtype=np.float32)})
        print("Inference result:", result[0])

    print("ONNX Runtime test: SUCCESS")

except Exception as e:
    print("\nONNX Runtime test: FAILED")
    print(type(e).__name__, e)
