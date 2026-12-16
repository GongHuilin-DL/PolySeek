"""GPU 调度器：管理多个模型的加载/卸载，避免显存 OOM。
设计：
- 每个模型有 vram_mb 预估显存占用
- 总预算 budget_mb（默认 24GB）
- 当新模型加载会导致超预算时，卸载最近最少使用的模型（LRU）
- 线程安全（asyncio.Lock）
"""
from __future__ import annotations

import threading
import time
from typing import Callable, Optional


class ModelHandle:
    """模型句柄：封装加载/卸载逻辑。"""
    def __init__(self, name: str, vram_mb: int, loader: Callable[[], object], unloader: Callable[[object], None]):
        self.name = name
        self.vram_mb = vram_mb
        self.loader = loader
        self.unloader = unloader
        self.instance: Optional[object] = None
        self.last_used: float = 0.0

    def load(self) -> object:
        if self.instance is None:
            self.instance = self.loader()
        self.last_used = time.time()
        return self.instance

    def unload(self):
        if self.instance is not None:
            self.unloader(self.instance)
            self.instance = None


class GPUScheduler:
    """GPU 调度器：LRU 策略管理模型加载。"""
    def __init__(self, budget_mb: int = 24000):
        self.budget_mb = budget_mb
        self.models: dict[str, ModelHandle] = {}
        self._lock = threading.Lock()

    def register(self, name: str, vram_mb: int, loader: Callable[[], object], unloader: Callable[[object], None]):
        """注册模型（不立即加载）。"""
        with self._lock:
            self.models[name] = ModelHandle(name, vram_mb, loader, unloader)

    def acquire(self, name: str) -> object:
        """获取模型实例，必要时加载/卸载其他模型。"""
        with self._lock:
            handle = self.models.get(name)
            if handle is None:
                raise KeyError(f"Model '{name}' not registered")

            # 如果已加载，直接返回
            if handle.instance is not None:
                handle.last_used = time.time()
                return handle.instance

            # 计算当前显存占用
            current_usage = sum(h.vram_mb for h in self.models.values() if h.instance is not None)

            # 如果超预算，卸载最近最少使用的模型
            while current_usage + handle.vram_mb > self.budget_mb:
                loaded = [(h.name, h.last_used) for h in self.models.values() if h.instance is not None and h.name != name]
                if not loaded:
                    raise RuntimeError(f"Cannot load '{name}' ({handle.vram_mb}MB) without exceeding budget ({self.budget_mb}MB)")
                # LRU: 找 last_used 最小的
                lru_name = min(loaded, key=lambda x: x[1])[0]
                self.models[lru_name].unload()
                current_usage -= self.models[lru_name].vram_mb

            # 加载目标模型
            return handle.load()

    def release(self, name: str):
        """主动卸载模型（可选，LRU 会自动处理）。"""
        with self._lock:
            handle = self.models.get(name)
            if handle:
                handle.unload()

    def stats(self) -> dict:
        """当前状态。"""
        with self._lock:
            loaded = {name: h.vram_mb for name, h in self.models.items() if h.instance is not None}
            return {"loaded": loaded, "total_mb": sum(loaded.values()), "budget_mb": self.budget_mb}