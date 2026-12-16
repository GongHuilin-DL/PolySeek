"""GPU 调度器测试。"""
import pytest
from app.core.gpu_scheduler import GPUScheduler


def test_lru_eviction():
    """LRU 策略：超预算时卸载最近最少使用的模型。"""
    scheduler = GPUScheduler(budget_mb=100)

    class FakeModel:
        def __init__(self, name):
            self.name = name

    def make_loader(name):
        return lambda: FakeModel(name)

    def make_unloader(obj):
        pass  # 不真正卸载，只标记

    scheduler.register("a", 40, make_loader("a"), make_unloader)
    scheduler.register("b", 40, make_loader("b"), make_unloader)
    scheduler.register("c", 40, make_loader("c"), make_unloader)

    # 加载 a 和 b（80MB，未超预算）
    a = scheduler.acquire("a")
    b = scheduler.acquire("b")
    assert scheduler.stats()["total_mb"] == 80

    # 加载 c（120MB，超预算）→ 应该卸载 a（LRU）
    c = scheduler.acquire("c")
    stats = scheduler.stats()
    assert "a" not in stats["loaded"]
    assert "b" in stats["loaded"]
    assert "c" in stats["loaded"]
    assert stats["total_mb"] == 80


def test_budget_exceeded():
    """无法加载任何模型时抛异常。"""
    scheduler = GPUScheduler(budget_mb=10)
    scheduler.register("big", 20, lambda: None, lambda _: None)

    with pytest.raises(RuntimeError, match="Cannot load"):
        scheduler.acquire("big")


def test_acquire_same_model_twice():
    """重复 acquire 同一模型不重复加载。"""
    scheduler = GPUScheduler(budget_mb=100)
    load_count = {"n": 0}

    def loader():
        load_count["n"] += 1
        return "instance"

    scheduler.register("x", 10, loader, lambda _: None)

    x1 = scheduler.acquire("x")
    x2 = scheduler.acquire("x")
    assert x1 is x2
    assert load_count["n"] == 1  # 只加载一次


def test_manual_release():
    """手动 release 后，下次 acquire 重新加载。"""
    scheduler = GPUScheduler(budget_mb=100)
    load_count = {"n": 0}

    def loader():
        load_count["n"] += 1
        return "instance"

    scheduler.register("x", 10, loader, lambda _: None)

    scheduler.acquire("x")
    scheduler.release("x")
    scheduler.acquire("x")
    assert load_count["n"] == 2  # 加载两次