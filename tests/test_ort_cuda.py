
import os
import sys
import torch

print("Python:", sys.version)
print("Torch:", torch.__version__)
print("Torch CUDA:", torch.version.cuda)
print("CUDA available:", torch.cuda.is_available())

# 保留 DLL 目录句柄，避免目录注册提前失效
dll_handles = []

torch_lib = os.path.join(
    os.path.dirname(torch.__file__),
    "lib"
)

if os.path.isdir(torch_lib):
    dll_handles.append(os.add_dll_directory(torch_lib))
    print("Added Torch DLL directory:", torch_lib)

cuda_path = os.environ.get("CUDA_PATH")

if cuda_path:
    cuda_bin = os.path.join(cuda_path, "bin")
    if os.path.isdir(cuda_bin):
        dll_handles.append(os.add_dll_directory(cuda_bin))
        print("Added CUDA DLL directory:", cuda_bin)

import onnxruntime as ort

print("\nONNX Runtime:", ort.__version__)
print("Available providers:", ort.get_available_providers())

# 检查 GPU 是否能够被 ONNX Runtime 使用
try:
    options = ort.SessionOptions()
    options.log_severity_level = 2

    # 这里使用一个简单的 ONNX 模型进行实际测试
    import numpy as np
    import onnx
    from onnx import helper, TensorProto

    X = helper.make_tensor_value_info(
        "X", TensorProto.FLOAT, [1, 3]
    )
    Y = helper.make_tensor_value_info(
        "Y", TensorProto.FLOAT, [1, 3]
    )

    node = helper.make_node("Identity", ["X"], ["Y"])

    graph = helper.make_graph(
        [node], "cuda_test", [X], [Y]
    )

    model = helper.make_model(
        graph,
        opset_imports=[helper.make_opsetid("", 13)]
    )
    model.ir_version = 8

    model_path = "ort_cuda_test.onnx"
    onnx.save(model, model_path)

    session = ort.InferenceSession(
        model_path,
        sess_options=options,
        providers=[
            "CUDAExecutionProvider",
            "CPUExecutionProvider"
        ]
    )

    print("\nSession providers:", session.get_providers())

    result = session.run(
        None,
        {"X": np.array([[1, 2, 3]], dtype=np.float32)}
    )

    print("Inference result:", result[0])
    print("ONNX Runtime test: SUCCESS")

except Exception as e:
    print("\nONNX Runtime test: FAILED")
    print(type(e).__name__, e)
