# app/core/vlm_worker.py
import asyncio
import logging
import uuid
from pathlib import Path
from sqlalchemy import select

from app.infra.db import SessionLocal
from app.infra.models import Asset, AnnotationSuggestion, Tag
from app.core.vlm import get_vlm_client

logger = logging.getLogger("vlm_worker")
_queue: asyncio.Queue | None = None
_task: asyncio.Task | None = None
_loop: asyncio.AbstractEventLoop | None = None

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
            with SessionLocal() as s:
                a = s.get(Asset, asset_id)
                # 与 watcher/annotate_vlm 一致：VLM 只吃图片字节，视频由代表帧脚本处理
                media_type = a.media_type if a is not None else None
            if media_type == "video":
                logger.info(f"  [VLM Worker] 视频跳过（请用 annotate_vlm.py --media-type video）: {Path(file_path).name}")
                continue
            # 在线程中运行 VLM 推理，避免阻塞 FastAPI 事件循环
            client = get_vlm_client()
            img_bytes = Path(file_path).read_bytes()
            result = await asyncio.to_thread(client.caption, img_bytes)

            # 写入 SQLite 建议；source 必须与 approve_all_ai.py / --only-missing 的 "ai" 口径一致
            with SessionLocal() as s:
                # 1. 写 description
                if result.description:
                    s.add(AnnotationSuggestion(
                        suggestion_id=uuid.uuid4().hex,
                        asset_id=asset_id, kind="description",
                        value=result.description, source="ai", status="proposed"
                    ))
                # 2. 写 tags
                for tag_name in result.tags:
                    tag = s.execute(select(Tag).where(Tag.name == tag_name)).scalars().first()
                    if not tag:
                        tag = Tag(tag_id=uuid.uuid4().hex, name=tag_name)
                        s.add(tag)
                        s.flush()
                    s.add(AnnotationSuggestion(
                        suggestion_id=uuid.uuid4().hex,
                        asset_id=asset_id, kind="tag",
                        value=tag_name, source="ai", status="proposed"
                    ))
                s.commit()
            logger.info(f"✅ [VLM Worker] 标注完成: {Path(file_path).name} -> {len(result.tags)} tags")
        except Exception as e:
            logger.error(f"❌ [VLM Worker] 标注失败 {file_path}: {e}")
        finally:
            _get_queue().task_done()

def start_vlm_worker():
    global _task, _loop
    _loop = asyncio.get_running_loop()
    if _task is None or _task.done():
        _task = asyncio.create_task(_worker_loop())

async def stop_vlm_worker(wait_timeout: float = 2.0):
    """E11：cancel 后短等待，让正在 asyncio.to_thread 的标注任务收尾，不硬断事务。"""
    global _task
    t = _task
    if t and not t.done():
        t.cancel()
        try:
            await asyncio.wait_for(asyncio.shield(t), timeout=wait_timeout)
        except (asyncio.TimeoutError, asyncio.CancelledError):
            pass
        except Exception as e:
            logger.debug(f"VLM Worker 停止等待跳过: {type(e).__name__}: {e}")
    _task = None

def enqueue_vlm_task(asset_id: str, file_path: str):
    """供 Watcher 或入库脚本调用的入口。

    asyncio.Queue 不是线程安全的：从 watcher/入库线程入队必须走
    loop.call_soon_threadsafe，否则会静默丢任务或破坏队列内部状态。
    """
    item = (asset_id, file_path)
    loop = _loop
    if loop is None or not loop.is_running():
        _get_queue().put_nowait(item)
        return
    try:
        caller_loop = asyncio.get_running_loop()
    except RuntimeError:
        caller_loop = None
    if caller_loop is loop:
        _get_queue().put_nowait(item)
    else:
        loop.call_soon_threadsafe(_get_queue().put_nowait, item)