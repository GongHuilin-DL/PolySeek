
import os
import ctypes
import torch

# 注册 DLL 搜索目录，并保留句柄
handles = []

directories = [
    os.path.join(os.path.dirname(torch.__file__), "lib"),
    os.path.join(os.environ.get("CUDA_PATH", ""), "bin"),
]

for directory in directories:
    if os.path.isdir(directory):
        handles.append(os.add_dll_directory(directory))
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
