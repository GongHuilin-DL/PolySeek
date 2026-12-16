"""任务队列端口 + 进程内实现（单机默认，Windows 原生，任务持久化到 SQLite）。"""
from __future__ import annotations

import json
import threading
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Callable, Protocol

from sqlalchemy import select


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


# ---------- 任务处理器注册表 ----------
TASK_HANDLERS: dict[str, Callable] = {}


def task(kind: str):
    def deco(fn):
        TASK_HANDLERS[kind] = fn
        return fn
    return deco


@dataclass
class WorkerContext:
    session_factory: Callable
    vlm: object = None
    annotation: object = None
    index: object = None


class TaskQueue(Protocol):
    def enqueue(self, kind: str, payload: dict) -> str: ...
    def drain(self) -> int: ...


def ensure_builtin_tasks():
    """显式注册内置任务（不依赖装饰器副作用）。"""
    from app.workers.tasks import vlm_annotate
    TASK_HANDLERS.setdefault("vlm_annotate", vlm_annotate)
    return TASK_HANDLERS


class TaskExecutor:
    def __init__(self, ctx: WorkerContext):
        self.ctx = ctx
        ensure_builtin_tasks()

    def execute(self, kind: str, payload: dict):
        handler = TASK_HANDLERS.get(kind)
        if handler is None:
            ensure_builtin_tasks()
            handler = TASK_HANDLERS.get(kind)
        if handler is None:
            raise KeyError(f"未注册的任务类型: {kind}（当前已注册: {sorted(TASK_HANDLERS)}）")
        return handler(payload, self.ctx)


class InProcessQueue:
    def __init__(self, session_factory: Callable, executor: TaskExecutor):
        self.session_factory = session_factory
        self.executor = executor
        self._stop = threading.Event()

    def enqueue(self, kind: str, payload: dict) -> str:
        from app.infra.models import Task
        tid = str(uuid.uuid4())
        with self.session_factory() as s:
            s.add(Task(task_id=tid, kind=kind,
                       payload=json.dumps(payload, ensure_ascii=False), status="pending"))
            s.commit()
        return tid

    def _claim(self):
        from app.infra.models import Task
        with self.session_factory() as s:
            t = s.execute(select(Task).where(Task.status == "pending")
                          .order_by(Task.created_at).limit(1)).scalars().first()
            if t is None:
                return None
            t.status, t.started_at = "running", _now()
            s.commit()
            return {"task_id": t.task_id, "kind": t.kind,
                    "payload": json.loads(t.payload or "{}")}

    def _finish(self, tid: str, ok: bool, error: str | None = None):
        from app.infra.models import Task
        with self.session_factory() as s:
            t = s.get(Task, tid)
            if t is not None:
                t.status = "succeeded" if ok else "failed"
                t.error, t.finished_at = error, _now()
                s.commit()

    def drain(self) -> int:
        n = 0
        while True:
            claimed = self._claim()
            if claimed is None:
                break
            try:
                self.executor.execute(claimed["kind"], claimed["payload"])
                self._finish(claimed["task_id"], True)
            except Exception as e:
                import traceback
                err_msg = f"{type(e).__name__}: {e}\n{traceback.format_exc()}"
                self._finish(claimed["task_id"], False, err_msg)
            n += 1
        return n

    def start_background(self, poll_interval: float = 0.5):
        def loop():
            while not self._stop.is_set():
                if self.drain() == 0:
                    self._stop.wait(poll_interval)
        th = threading.Thread(target=loop, daemon=True, name="task-worker")
        th.start()
        return th

    def stop(self):
        self._stop.set()