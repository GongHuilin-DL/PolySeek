from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.infra.models import Base, Task
from app.workers.queue import TASK_HANDLERS, InProcessQueue, TaskExecutor, WorkerContext


def _queue():
    engine = create_engine("sqlite://", poolclass=StaticPool, future=True)
    Base.metadata.create_all(engine)
    sf = sessionmaker(bind=engine, expire_on_commit=False, future=True)
    return sf, InProcessQueue(sf, TaskExecutor(WorkerContext(session_factory=sf)))


def test_enqueue_drain_success_and_failure():
    executed = []
    TASK_HANDLERS["t_ok"] = lambda payload, ctx: executed.append(payload)

    def bad(payload, ctx):
        raise RuntimeError("boom")
    TASK_HANDLERS["t_bad"] = bad

    sf, q = _queue()
    a = q.enqueue("t_ok", {"x": 1})
    b = q.enqueue("t_bad", {})
    assert q.drain() == 2
    with sf() as s:
        assert s.get(Task, a).status == "succeeded"
        tb = s.get(Task, b)
        assert tb.status == "failed" and "boom" in tb.error
    assert executed == [{"x": 1}]


def test_no_double_claim():
    TASK_HANDLERS["t_once"] = lambda payload, ctx: None
    sf, q = _queue()
    q.enqueue("t_once", {})
    assert q.drain() == 1
    assert q.drain() == 0          # 已 succeeded，不会再被执行