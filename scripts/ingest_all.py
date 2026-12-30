# scripts/ingest_all.py
"""统一入库：图片 + 视频，支持文件链接与【目录符号链接 / junction】，幂等。

隔离由环境变量决定（务必带 MS_ 前缀）：
    set MS_NODE_ID=node-A
    set MS_DATA_DIR=data-a
    python scripts/ingest_all.py data-a\\samples --tags NodeA

外部数据挂载示例（管理员 CMD）：
    mklink /J data-a\\samples\\external  D:\\media\\photos
    mklink /D data-a\\samples\\videos    E:\\videos
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.core import graceful_exit as graceful
from app.core.config import settings
from app.core.embeddings import SigLIP2Embedder
from app.core.fs_walk import IMG_EXT, VID_EXT, scan_tree
from app.core.ingest import MediaIngestor
from app.infra.lancedb_client import (
    connect, ensure_face_table, ensure_media_table, ensure_scalar_indexes,
    maybe_optimize as maybe_optimize_tbl,
)


def main():
    state = {"done": 0, "total": 0}
    with graceful.script_guard(
            note_fn=lambda: f"已处理 {state['done']}/{state['total']}，下次运行自动续跑"):
        _run(state)


def _run(state):
    ap = argparse.ArgumentParser()
    ap.add_argument("src", type=Path, nargs="?", default=None, help="媒体目录")
    ap.add_argument("--tags", default="", help="全局标签，逗号分隔")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--force", action="store_true", help="已入库也强制重算")
    ap.add_argument("--fps", type=float, default=1.0, help="视频采样帧率")
    ap.add_argument("--skip-video", action="store_true")
    ap.add_argument("--skip-image", action="store_true")
    ap.add_argument("--faces", action="store_true", help="同时做人脸入库（图片）")
    ap.add_argument("--faces-video", action="store_true", help="视频帧也做人脸（慢）")
    ap.add_argument("--no-follow-links", action="store_true",
                    help="不进入目录符号链接（默认进入）")
    ap.add_argument("--max-depth", type=int, default=40)
    ap.add_argument("--list-links", action="store_true", help="只列出目录链接后退出")
    ap.add_argument("--dry-run", action="store_true", help="只列文件，不入库")
    ap.add_argument("--no-optimize", action="store_true")
    # ---- 新增可选参数（默认行为不变：--batch 1 精确走现状单文件路径） ----
    ap.add_argument("--batch", "-b", type=int, default=16,
                    help="每批文件数（已确认默认 16）；1 = 精确走现有 ingest() 单文件路径")
    ap.add_argument("--prefetch", type=int, default=0, help="并行准备线程上限，0=自动")
    ap.add_argument("--optimize-min-interval", type=float, default=0,
                    help="Q5-B 跨进程 optimize 时间窗秒数，0=现状（无条件 optimize）")
    ap.add_argument("--no-verify-batch", action="store_true",
                    help="关闭批量推理首块等价性校验（默认开启）")
    ap.add_argument("--verify-epsilon", type=float, default=1e-5,
                    help="批量推理首块校验阈值（已确认 1e-5），超阈值自动降级逐样本")
    args = ap.parse_args()

    src = args.src or settings.samples_dir
    tags = [t.strip() for t in args.tags.split(",") if t.strip()]

    print("=" * 72)
    print(f"  node_id  = {settings.node_id}")
    print(f"  meta.db  = {settings.sqlite_path}")
    print(f"  lancedb  = {settings.lancedb_dir}")
    print(f"  src      = {src}")
    print(f"  model    = {settings.siglip_model_id}  device={settings.embed_device}")
    print(f"  fps={args.fps}  force={args.force}  faces={args.faces}  "
          f"follow_links={not args.no_follow_links}")
    print("=" * 72)

    if not src.is_dir():
        print(f"✗ 目录不存在: {src}")
        sys.exit(1)

    exts = set()
    if not args.skip_image:
        exts |= IMG_EXT
    if not args.skip_video:
        exts |= VID_EXT

    res = scan_tree(src, exts=exts, follow_links=not args.no_follow_links,
                    max_depth=args.max_depth)

    if res.dir_links:
        print(f"目录链接 {len(res.dir_links)} 个：")
        for link, target in res.dir_links:
            mark = "✓" if not args.no_follow_links else "✗(已跳过)"
            print(f"  {mark} {link}  →  {target}")
    if res.cycles:
        print(f"⚠ 检测到 {len(res.cycles)} 处环路，已跳过：")
        for link, target in res.cycles[:5]:
            print(f"    {link} → {target}")
    if res.errors:
        print(f"⚠ {len(res.errors)} 处访问失败：")
        for p, msg in res.errors[:5]:
            print(f"    {p}: {msg}")

    if args.list_links:
        return

    files = res.files[: args.limit] if args.limit else res.files
    print(f"\n找到 {len(files)} 个媒体文件（真实目录 {len(res.real_dirs)} 个）")
    if not files:
        return
    if args.dry_run:
        for p in files[:40]:
            print(f"  {p}")
        print(f"\n(dry-run，未入库；共 {len(files)} 个)")
        return

    db = connect()
    tbl = ensure_media_table(db)
    embedder = SigLIP2Embedder(settings.siglip_model_id, settings.embed_device)

    fe = ftbl = None
    if args.faces or args.faces_video:
        from app.core.face_embedder import FaceEmbedder
        fe = FaceEmbedder(settings.face_model_name, settings.face_ctx_id,
                          settings.face_det_size, settings.face_min_det_score)
        ftbl = ensure_face_table(db, settings.face_dim)

    ing = MediaIngestor(embedder, tbl, fps=args.fps,
                        face_embedder=fe, face_tbl=ftbl,
                        operator="cli", source="cli")

    state["total"] = len(files)
    cnt = {"new": 0, "repair": 0, "skip": 0, "missing": 0, "error": 0}
    n_rows = n_faces = 0
    print(f"批量模式 batch={args.batch}（视频批固定为 1，不与图片混批）")
    if args.batch > 1:
        # 分批 + 检查点由 ingest_batch 内部实现（批边界 / 单视频完成处）
        outs = ing.ingest_batch(
            files, tags=tags, force=args.force,
            faces=args.faces or args.faces_video, faces_video=args.faces_video,
            batch_size=args.batch, prefetch=args.prefetch or None,
            verify=not args.no_verify_batch, epsilon=args.verify_epsilon)
        pairs = list(zip(files, outs))
        state["done"] = len(outs)
    else:
        pairs = []
        for i, p in enumerate(files, 1):
            graceful.checkpoint("ingest_all:file")
            out = ing.ingest(p, tags=tags, force=args.force,
                             faces=args.faces or args.faces_video,
                             faces_video=args.faces_video)
            pairs.append((p, out))
            state["done"] = i
            if i % 50 == 0:
                print(f"  ... {i}/{len(files)}")
    for i, (p, out) in enumerate(pairs, 1):
        cnt[out.status] = cnt.get(out.status, 0) + 1
        n_rows += out.n_rows
        n_faces += out.n_faces
        if out.status in ("new", "repair"):
            extra = f" 人脸={out.n_faces}" if out.n_faces else ""
            print(f"  [{out.status.upper()}] {p.name} 行数={out.n_rows}{extra}")
        elif out.status == "error":
            print(f"  [ERR] {p.name}: {out.message}")
        if args.batch > 1 and i % 50 == 0:
            print(f"  ... {i}/{len(files)}")

    if not args.no_optimize:
        try:
            ensure_scalar_indexes(tbl)
        except Exception as e:
            print(f"[WARN] 标量索引: {e}")
        for t in (tbl, ftbl):
            if t is None:
                continue
            try:
                # Q5-B：min_interval=0（默认）时精确等价于现状的无条件 optimize
                maybe_optimize_tbl(t, min_interval=args.optimize_min_interval)
            except Exception as e:
                print(f"[WARN] optimize: {e}")

    print(f"\n完成: 新增 {cnt['new']}, 修复 {cnt['repair']}, 跳过 {cnt['skip']}, "
          f"缺失 {cnt['missing']}, 失败 {cnt['error']}")
    print(f"本次写入 media 行 {n_rows}，face 行 {n_faces}")
    print(f"media_vectors 总计 {tbl.count_rows()} 行")
    if ftbl is not None:
        print(f"face_vectors  总计 {ftbl.count_rows()} 行")
    if not tags:
        print("提示: 未指定 --tags，新资产 is_searchable 仍为 False；"
              "需 VLM 标注并批准后才会进入召回。")


if __name__ == "__main__":
    main()