# app/core/watcher.py
"""文件系统监听与增量入库引擎。
支持防抖、自动查重、向量计算与级联清理。
"""
import time
import threading
import queue
import logging
import hashlib
import uuid
import io
from pathlib import Path
from watchdog.events import FileSystemEventHandler
from sqlalchemy import select
import cv2
from PIL import Image
import imagehash

from app.infra.db import SessionLocal
from app.infra.models import Asset, AssetTag, Face
from app.infra.lancedb_client import ensure_media_table, ensure_face_table, upsert_rows
from app.core.config import settings

logger = logging.getLogger("watcher")

MEDIA_EXT = {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".mp4", ".mov", ".avi", ".mkv", ".webm"}

def sha256(p: Path) -> str:
    h = hashlib.sha256()
    with p.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


class DebouncedEventHandler(FileSystemEventHandler):
    """防抖事件处理器：收集事件，延迟 2 秒后推入队列。"""
    def __init__(self, event_queue: queue.Queue, debounce_sec: float = 2.0):
        self.event_queue = event_queue
        self.debounce_sec = debounce_sec
        self.events = {}  # path_str -> (event_type, timestamp)
        self.lock = threading.Lock()

    def on_any_event(self, event):
        if event.is_directory:
            return
        p = Path(event.src_path)
        if p.suffix.lower() not in MEDIA_EXT:
            return

        if event.event_type == 'moved':
            # moved 包含 src 和 dest，拆分为 deleted + created
            with self.lock:
                self.events[str(Path(event.src_path).resolve())] = ('deleted', time.time())
                self.events[str(Path(event.dest_path).resolve())] = ('created', time.time())
            return

        with self.lock:
            self.events[str(p.resolve())] = (event.event_type, time.time())

    def poll(self):
        """由主循环定期调用，将到期的事件推入队列。"""
        now = time.time()
        to_process = []
        with self.lock:
            for path_str, (evt, ts) in list(self.events.items()):
                if now - ts >= self.debounce_sec:
                    to_process.append((evt, path_str))
                    del self.events[path_str]
        for evt, path_str in to_process:
            self.event_queue.put((evt, path_str))


def _delete_asset_internal(s, media_tbl, face_tbl, asset_id: str):
    """内部级联删除：LanceDB + SQLite 关联 + Asset 记录。"""
    try:
        media_tbl.delete(f"asset_id = '{asset_id}'")
        face_tbl.delete(f"asset_id = '{asset_id}'")
    except Exception as e:
        logger.warning(f"LanceDB 删除跳过: {e}")
    
    s.query(AssetTag).filter(AssetTag.asset_id == asset_id).delete()
    s.query(Face).filter(Face.asset_id == asset_id).delete()
    asset = s.get(Asset, asset_id)
    if asset:
        s.delete(asset)


def _process_video_frames(asset: Asset, p: Path, embedder, media_tbl):
    """视频抽帧与场景检测（简化版，复用 ingest_all 逻辑）。"""
    from app.core.scene_detector import detect_scenes
    try:
        scenes = detect_scenes(p)
    except Exception:
        scenes = [(0.0, 99999.0, f"{asset.asset_id[:8]}s0")]

    cap = cv2.VideoCapture(str(p))
    fps = cap.get(cv2.CAP_PROP_FPS) or 25.0
    frame_interval = max(1, int(fps / 1.0))  # 1 fps
    rows, frame_idx = [], 0

    while True:
        ret, frame = cap.read()
        if not ret:
            break
        if frame_idx % frame_interval == 0:
            ts = frame_idx / fps
            scene_id = scenes[-1][2]
            for s_start, s_end, s_id in scenes:
                if s_start <= ts <= s_end:
                    scene_id = s_id
                    break
            
            img = Image.fromarray(cv2.cvtColor(frame, cv2.COLOR_BGR2RGB))
            buf = io.BytesIO()
            img.save(buf, format='JPEG')
            vec = embedder.embed_image_bytes(buf.getvalue())
            
            rows.append({
                "vector_id": f"{asset.asset_id}_f{frame_idx}", "asset_id": asset.asset_id,
                "node_id": asset.node_id, "media_type": "video", "vector": vec.tolist(),
                "model_version": settings.siglip_model_id, "timestamp": ts,
                "scene_id": scene_id, "frame_index": frame_idx, "tags": [],
                "duration": asset.duration, "has_mosaic": False, "is_searchable": False
            })
        frame_idx += 1
    cap.release()
    
    if rows:
        upsert_rows(media_tbl, rows)


def process_event(evt_type: str, path_str: str, embedder, media_tbl, face_tbl):
    """处理单个防抖后的事件。"""
    p = Path(path_str)
    logger.info(f"🔥 [{evt_type.upper()}] {p.name}")

    with SessionLocal() as s:
        if evt_type in ('created', 'modified'):
            if not p.is_file():
                return
            
            h = sha256(p)
            path_posix = p.resolve().as_posix()
            asset = s.execute(select(Asset).where(
                (Asset.file_hash == h) | (Asset.file_path == path_posix)
            )).scalars().first()

            if evt_type == 'modified' and asset and asset.file_hash == h:
                logger.info(f"  [SKIP] Hash 未变，跳过: {p.name}")
                return

            if evt_type == 'modified' and asset:
                logger.info(f"  [UPDATE] 文件内容变化，重新入库: {p.name}")
                _delete_asset_internal(s, media_tbl, face_tbl, asset.asset_id)
                asset = None

            if asset is None:
                is_video = p.suffix.lower() in {".mp4", ".mov", ".avi", ".mkv", ".webm"}
                if is_video:
                    cap = cv2.VideoCapture(str(p))
                    dur = cap.get(cv2.CAP_PROP_FRAME_COUNT) / (cap.get(cv2.CAP_PROP_FPS) or 25.0)
                    cap.release()
                    asset = Asset(asset_id=str(uuid.uuid4()), node_id=settings.node_id,
                                  media_type="video", file_path=path_posix, file_hash=h, duration=dur)
                else:
                    with Image.open(p) as img:
                        w, hh = img.size
                        ph = str(imagehash.phash(img))
                    asset = Asset(asset_id=str(uuid.uuid4()), node_id=settings.node_id,
                                  media_type="image", file_path=path_posix, file_hash=h,
                                  perceptual_hash=ph, resolution=f"{w}x{hh}")
                s.add(asset)
                s.flush()
                logger.info(f"  [NEW] 资产已创建: {asset.asset_id[:8]}")

            # 写入向量
            if asset.media_type == "image":
                vec = embedder.embed_image(p)
                upsert_rows(media_tbl, [{
                    "vector_id": asset.asset_id, "asset_id": asset.asset_id, "node_id": asset.node_id,
                    "media_type": "image", "vector": vec.tolist(), "model_version": settings.siglip_model_id,
                    "timestamp": None, "scene_id": None, "frame_index": None, "tags": [],
                    "duration": None, "has_mosaic": False, "is_searchable": False
                }])
                # 🚀 触发异步 VLM 标注
                from app.core.vlm_worker import enqueue_vlm_task
                enqueue_vlm_task(asset.asset_id, path_posix)
            else:
                _process_video_frames(asset, p, embedder, media_tbl)
                
            s.commit()
            logger.info(f"  [OK] 向量入库完成，等待 VLM 标注后可搜")

        elif evt_type == 'deleted':
            path_posix = p.resolve().as_posix()
            asset = s.execute(select(Asset).where(Asset.file_path == path_posix)).scalars().first()
            if asset:
                _delete_asset_internal(s, media_tbl, face_tbl, asset.asset_id)
                s.commit()
                logger.info(f"  [DELETED] 资产已清理: {asset.asset_id[:8]}")