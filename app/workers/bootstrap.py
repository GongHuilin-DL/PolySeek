# app/workers/bootstrap.py
"""Worker 上下文构建：装配嵌入器、向量表、标注服务、任务队列。"""
from app.core.vlm import MockVlmClient, Qwen25VlClient
from app.infra.db import SessionLocal  # 导入 sessionmaker 对象，不是模块
from app.infra.lancedb_client import connect, ensure_face_table, ensure_media_table
from app.modules.annotation.service import AnnotationService, build_index_propagator
from app.workers.queue import InProcessQueue, TaskExecutor, WorkerContext
import app.workers.tasks  # noqa: F401 确保任务被装饰器注册


def build_worker_context(use_mock_vlm: bool = False):
    vlm = MockVlmClient() if use_mock_vlm else Qwen25VlClient()
    
    db = connect()
    tbl = ensure_media_table(db)
    ftbl = ensure_face_table(db)

    # AnnotationService 需要 SessionLocal (sessionmaker 对象)；人脸表投影同步避免 F 通道漂移
    ann = AnnotationService(SessionLocal,
                            propagator=build_index_propagator(SessionLocal, tbl, ftbl))
    
    # 关键：传入 SessionLocal 本身（它是可调用的），而不是 app.infra.db 模块
    ctx = WorkerContext(
        session_factory=SessionLocal,  
        vlm=vlm,
        annotation=ann,
        index=tbl
    )
    
    queue = InProcessQueue(SessionLocal, TaskExecutor(ctx))
    return ctx, queue