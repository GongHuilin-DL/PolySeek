# conftest.py（项目根）
"""pytest 根配置：把项目根加入 sys.path，免 pip install -e 即可 import app。"""
import sys
from pathlib import Path
from app.core.gpu_scheduler import GPUScheduler

_scheduler = None

def get_scheduler():
    global _scheduler
    if _scheduler is None:
        _scheduler = GPUScheduler(budget_mb=24000)
    return _scheduler

# 注入到 app.core.gpu_scheduler 模块
import app.core.gpu_scheduler as gpu_mod
gpu_mod.get_scheduler = get_scheduler

ROOT = str(Path(__file__).resolve().parent)
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)