# scripts/run_watcher.py
"""链接感知的增量入库守护进程（增强版）。

用法:
    set MS_NODE_ID=node-A
    set MS_DATA_DIR=data-a
    python scripts/run_watcher.py                          # 默认监听 <data>/samples
    python scripts/run_watcher.py data-a\\samples --tags NodeA
    python scripts/run_watcher.py --annotate --auto-approve --providers ollama
    python scripts/run_watcher.py --no-follow-links        # 退回旧行为
    python scripts/run_watcher.py --rescan-interval 0      # 关闭周期补扫

目录链接（管理员 CMD）:
    mklink /J data-a\\samples\\external  D:\\media\\photos
"""
from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.core import graceful_exit as graceful
from app.core.config import settings
from app.core.embeddings import SigLIP2Embedder
from app.core.fs_walk import build_watch_roots
from app.core.watcher import AnnotationWorker, WatchService
from app.infra.lancedb_client import connect, ensure_face_table, ensure_media_table


def main():
    with graceful.script_guard(note_fn=lambda: "下次启动自动续跑"):
        _run()


def _run():
    ap = argparse.ArgumentParser()
    ap.add_argument("watch_dir", type=Path, nargs="?", default=None)
    ap.add_argument("--debounce", type=float, default=2.0, help="事件防抖秒数")
    ap.add_argument("--stable-for", type=float, default=1.5,
                    help="文件大小/mtime 需连续不变的秒数")
    ap.add_argument("--stable-timeout", type=float, default=180.0)
    ap.add_argument("--fps", type=float, default=1.0)
    ap.add_argument("--tags", default="", help="新资产附加标签，逗号分隔")
    ap.add_argument("--no-faces", action="store_true", help="不做人脸入库")
    ap.add_argument("--faces-video", action="store_true", help="视频帧也做人脸（慢）")
    ap.add_argument("--no-follow-links", action="store_true",
                    help="不进入目录符号链接 / junction")
    ap.add_argument("--max-depth", type=int, default=40)
    ap.add_argument("--rescan-interval", type=float, default=300.0,
                    help="周期补扫秒数，0=关闭")
    ap.add_argument("--rescan-delete", action="store_true",
                    help="显式允许补扫清理「stat 复核确认原文件缺失」的资产；默认一律保留")
    ap.add_argument("--no-rescan-delete", action="store_true",
                    help="（兼容旧参数）补扫只补入库，不自动删除；当前已是默认行为")
    ap.add_argument("--rescan-delete-limit", type=int, default=200,
                    help="单次补扫允许自动删除的上限，超出则跳过并告警")
    ap.add_argument("--optimize-interval", type=float, default=1800.0)
    ap.add_argument("--delete-policy", choices=["index_file", "index_only", "soft"],
                    default="index_file")
    ap.add_argument("--annotate", action="store_true", help="入库后异步 VLM 标注")
    ap.add_argument("--auto-approve", action="store_true", help="标注后自动批准")
    ap.add_argument("--providers", default="ollama")
    # 已确认：watcher 只开 rescan() 补扫聚合，实时事件默认仍逐条（默认 1）
    ap.add_argument("--batch", "-b", type=int, default=1,
                    help="rescan 补扫聚合的批量上限；1=实时事件逐条（默认）")
    ap.add_argument("--optimize-min-interval", type=float, default=0,
                    help="Q5-B 跨进程 optimize 时间窗秒数，0=现状")
    ap.add_argument("--reclaim-min-interval", type=float, default=0,
                    help="在线回收旧 data files 的时间窗秒数，0=关闭（默认）；推荐 1800")
    # ap.add_argument("--max-side", type=int, default=768)
    ap.add_argument("--max-side", type=int, default=1024)
    args = ap.parse_args()

    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s [%(levelname)s] %(message)s",
                        datefmt="%H:%M:%S")

    root = (args.watch_dir or settings.samples_dir).resolve()
    if not root.is_dir():
        print(f"✗ 目录不存在: {root}")
        sys.exit(1)

    tags = [t.strip() for t in args.tags.split(",") if t.strip()]
    follow = not args.no_follow_links

    print("=" * 72)
    print(f"  node_id   = {settings.node_id}")
    print(f"  meta.db   = {settings.sqlite_path}")
    print(f"  lancedb   = {settings.lancedb_dir}")
    print(f"  watch_dir = {root}")
    print(f"  follow_links={follow}  debounce={args.debounce}s  "
          f"stable_for={args.stable_for}s")
    print(f"  faces={not args.no_faces}  faces_video={args.faces_video}  fps={args.fps}")
    print(f"  annotate={args.annotate}  auto_approve={args.auto_approve}")
    print(f"  rescan={args.rescan_interval}s  optimize={args.optimize_interval}s"
          f"  reclaim={args.reclaim_min_interval}s")
    print(f"  rescan_delete={args.rescan_delete and not args.no_rescan_delete} "
          f"limit={args.rescan_delete_limit}  policy={args.delete_policy}")
    print("  本地原文件缺失的数据默认保留（补扫只补入库）；需清理请显式 --rescan-delete")
    print("=" * 72)

    roots, res = build_watch_roots(root, follow_links=follow, max_depth=args.max_depth)
    print(f"预解析监听根 {len(roots)} 个：")
    for r in roots:
        print(f"  • {r}")
    if res.dir_links:
        print(f"目录链接 {len(res.dir_links)} 个：")
        for link, target in res.dir_links:
            print(f"  {'✓' if follow else '✗'} {link} → {target}")
    if res.cycles:
        print(f"⚠ 环路 {len(res.cycles)} 处（已跳过）")

    print("\n正在加载 SigLIP2 ...")
    embedder = SigLIP2Embedder(settings.siglip_model_id, settings.embed_device)
    db = connect()
    media_tbl = ensure_media_table(db)

    fe = ftbl = None
    if not args.no_faces or args.faces_video:
        from app.core.face_embedder import FaceEmbedder
        print("正在加载 InsightFace ...")
        fe = FaceEmbedder(settings.face_model_name, settings.face_ctx_id,
                          settings.face_det_size, settings.face_min_det_score)
        ftbl = ensure_face_table(db, settings.face_dim)

    annotator = None
    if args.annotate:
        providers = [x.strip() for x in args.providers.split(",") if x.strip()]
        annotator = AnnotationWorker(media_tbl, providers,
                                     auto_approve=args.auto_approve,
                                     max_side=args.max_side, face_tbl=ftbl)

    svc = WatchService(root, embedder=embedder, media_tbl=media_tbl,
                       face_tbl=ftbl, face_embedder=fe,
                       debounce=args.debounce, stable_for=args.stable_for,
                       stable_timeout=args.stable_timeout, fps=args.fps,
                       tags=tags, faces=not args.no_faces,
                       faces_video=args.faces_video, follow_links=follow,
                       max_depth=args.max_depth,
                       rescan_interval=args.rescan_interval,
                       optimize_interval=args.optimize_interval,
                       delete_policy=args.delete_policy,
                       rescan_delete=(args.rescan_delete and not args.no_rescan_delete),
                       rescan_delete_limit=args.rescan_delete_limit,
                       annotator=annotator,
                       batch_size=args.batch,
                       optimize_min_interval=args.optimize_min_interval,
                       reclaim_min_interval=args.reclaim_min_interval)
    svc.run()


if __name__ == "__main__":
    main()