import torch

# 1. 查看 PyTorch 版本
print("PyTorch Version:", torch.__version__)

# 2. 检查 CUDA 是否可用
print("CUDA Available:", torch.cuda.is_available())

# 3. 查看可用的 GPU 数量
if torch.cuda.is_available():
    print("Number of GPUs:", torch.cuda.device_count())
    print("Current GPU:", torch.cuda.current_device())
    print("GPU Name:", torch.cuda.get_device_name(torch.cuda.current_device()))
else:
    print("Warning: No GPU detected. Running on CPU.")

# 4. 创建一个在 GPU 上的张量进行测试（若 CUDA 可用）
if torch.cuda.is_available():
    x = torch.tensor([1.0, 2.0, 3.0]).cuda()
    print("Tensor on GPU:", x)
