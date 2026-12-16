# scripts/run_watcher.py
"""启动 Watchdog 增量入库守护进程。
用法: python scripts/run_watcher.py [监听目录，默认 data/samples]
"""
import sys
import time
import queue
import logging
import argparse
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from watchdog.observers import Observer
from watchdog.events import FileSystemEventHandler

from app.core.config import settings
from app.core.embeddings import SigLIP2Embedder
from app.infra.lancedb_client import connect, ensure_media_table, ensure_face_table
from app.core.watcher import DebouncedEventHandler, process_event

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s [%(levelname)s] %(message)s',
    datefmt='%H:%M:%S'
)

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("watch_dir", type=Path, nargs="?", default=settings.data_dir / "samples")
    ap.add_argument("--debounce", type=float, default=2.0, help="防抖延迟(秒)")
    args = ap.parse_args()

    watch_dir = args.watch_dir.resolve()
    if not watch_dir.is_dir():
        print(f"✗ 目录不存在: {watch_dir}")
        sys.exit(1)

    print(f"👁️ 监听目录: {watch_dir}")
    print(f"⏱️ 防抖延迟: {args.debounce}s")
    print("正在加载 SigLIP2 模型...")
    
    embedder = SigLIP2Embedder(settings.siglip_model_id, settings.embed_device)
    db = connect()
    media_tbl = ensure_media_table(db)
    face_tbl = ensure_face_table(db)

    event_queue = queue.Queue()
    handler = DebouncedEventHandler(event_queue, debounce_sec=args.debounce)
    observer = Observer()
    observer.schedule(handler, str(watch_dir), recursive=True)
    observer.start()
    
    print("✅ Watcher 已启动。按 Ctrl+C 停止。")
    
    try:
        while True:
            handler.poll()
            try:
                evt, path_str = event_queue.get(timeout=0.5)
                process_event(evt, path_str, embedder, media_tbl, face_tbl)
            except queue.Empty:
                pass
    except KeyboardInterrupt:
        print("\n🛑 正在停止监听...")
        observer.stop()
    observer.join()

if __name__ == "__main__":
    main()