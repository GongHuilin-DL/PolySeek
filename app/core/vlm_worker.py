# app/core/vlm_worker.py
import asyncio
import logging
from pathlib import Path
from sqlalchemy import select

from app.infra.db import SessionLocal
from app.infra.models import Asset, AnnotationSuggestion, AssetTag, Tag
from app.core.vlm import get_vlm_client

logger = logging.getLogger("vlm_worker")
_queue: asyncio.Queue | None = None
_task: asyncio.Task | None = None

def _get_queue() -> asyncio.Queue:
    global _queue
    if _queue is None:
        _queue = asyncio.Queue()
    return _queue

async def _worker_loop():
    """后台常驻 Worker：从队列取任务，调用 VLM 并写入 proposed 建议。"""
    logger.info("🚀 VLM Worker 已启动")
    while True:
        asset_id, file_path = await _get_queue().get()
        try:
            logger.info(f"🧠 [VLM Worker] 开始标注: {Path(file_path).name}")
            # 在线程中运行 VLM 推理，避免阻塞 FastAPI 事件循环
            client = get_vlm_client()
            img_bytes = Path(file_path).read_bytes()
            result = await asyncio.to_thread(client.caption, img_bytes)
            
            # 写入 SQLite 建议
            with SessionLocal() as s:
                # 1. 写 description
                if result.description:
                    s.add(AnnotationSuggestion(
                        suggestion_id=__import__('uuid').uuid4().hex,
                        asset_id=asset_id, kind="description",
                        value=result.description, source="ai_auto", status="proposed"
                    ))
                # 2. 写 tags
                for tag_name in result.tags:
                    tag = s.execute(select(Tag).where(Tag.name == tag_name)).scalars().first()
                    if not tag:
                        tag = Tag(tag_id=__import__('uuid').uuid4().hex, name=tag_name)
                        s.add(tag)
                        s.flush()
                    s.add(AnnotationSuggestion(
                        suggestion_id=__import__('uuid').uuid4().hex,
                        asset_id=asset_id, kind="tag",
                        value=tag_name, source="ai_auto", status="proposed"
                    ))
                s.commit()
            logger.info(f"✅ [VLM Worker] 标注完成: {Path(file_path).name} -> {len(result.tags)} tags")
        except Exception as e:
            logger.error(f"❌ [VLM Worker] 标注失败 {file_path}: {e}")
        finally:
            _get_queue().task_done()

def start_vlm_worker():
    global _task
    if _task is None or _task.done():
        _task = asyncio.create_task(_worker_loop())

def stop_vlm_worker():
    global _task
    if _task and not _task.done():
        _task.cancel()

def enqueue_vlm_task(asset_id: str, file_path: str):
    """供 Watcher 或入库脚本调用的入口。"""
    _get_queue().put_nowait((asset_id, file_path))