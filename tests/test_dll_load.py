"""Windows CUDA/Torch DLL 加载诊断脚本（非 Windows 平台直接跳过）。

os.add_dll_directory 与 ctypes.WinDLL 都是 Windows 专属：Linux/WSL 下
os 模块根本没有 add_dll_directory，原实现在 pytest 收集阶段就抛
AttributeError，导致整个测试会话 Interrupted。
"""
import os

import pytest

if os.name != "nt":
    pytest.skip("Windows DLL 加载诊断：当前非 Windows 平台，跳过",
                allow_module_level=True)

import ctypes  # noqa: E402  (Windows 专属，放在守卫之后)
import torch  # noqa: E402

# 双保险：即便未来某平台 os.name == "nt" 却没有该函数也不炸
add_dll_directory = getattr(os, "add_dll_directory", None)

# 注册 DLL 搜索目录，并保留句柄
handles = []

directories = [
    os.path.join(os.path.dirname(torch.__file__), "lib"),
    os.path.join(os.environ.get("CUDA_PATH", ""), "bin"),
]

for directory in directories:
    if os.path.isdir(directory) and add_dll_directory is not None:
        handles.append(add_dll_directory(directory))
        print("DLL directory:", directory)

dlls = [
    "cudart64_12.dll",
    "cublas64_12.dll",
    "cublasLt64_12.dll",
    "cudnn64_8.dll",
    "cudnn_ops_infer64_8.dll",
    "cudnn_cnn_infer64_8.dll",
    "cudnn_adv_infer64_8.dll",
    "zlibwapi.dll",
]

print("\n========== DLL Load Test ==========")

for name in dlls:
    try:
        dll = ctypes.WinDLL(name)
        print("[OK]     ", name)
    except OSError as e:
        print("[FAILED] ", name, "->", e)

print("\n========== End ==========")
