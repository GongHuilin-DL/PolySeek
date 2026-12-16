
import os
import ctypes
import numpy as np
import onnx
from onnx import helper, TensorProto

# 不导入 torch！
cuda_bin = r"C:\Program Files\NVIDIA GPU Computing Toolkit\CUDA\v12.5\bin"

os.environ["CUDA_PATH"] = r"C:\Program Files\NVIDIA GPU Computing Toolkit\CUDA\v12.5"

# 注册 CUDA DLL 目录
dll_handle = os.add_dll_directory(cuda_bin)

# 确认没有预先加载 PyTorch
print("Torch imported:", "torch" in __import__("sys").modules)

import onnxruntime as ort

print("ORT:", ort.__version__)
print("Available:", ort.get_available_providers())

# 创建简单 ONNX 测试模型
X = helper.make_tensor_value_info("X", TensorProto.FLOAT, [1, 3])
Y = helper.make_tensor_value_info("Y", TensorProto.FLOAT, [1, 3])

node = helper.make_node("Identity", ["X"], ["Y"])
graph = helper.make_graph([node], "test", [X], [Y])

model = helper.make_model(
    graph,
    opset_imports=[helper.make_opsetid("", 13)]
)
model.ir_version = 8

model_path = "tests/ort_standalone.onnx"
onnx.save(model, model_path)

print("\nCreating CUDA session...")

session = ort.InferenceSession(
    model_path,
    providers=[
        "CUDAExecutionProvider",
        "CPUExecutionProvider"
    ]
)

print("Session providers:", session.get_providers())

result = session.run(
    None,
    {"X": np.array([[1, 2, 3]], dtype=np.float32)}
)

print("Result:", result[0])
print("SUCCESS")
