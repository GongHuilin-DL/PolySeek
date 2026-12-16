# scripts/ingest_all.py
"""统一入库脚本：自动识别图片/视频，支持软连接，幂等执行。

隔离由环境变量决定（务必带 MS_ 前缀）：
    set MS_NODE_ID=node-A
    set MS_DATA_DIR=data-a
    python scripts/ingest_all.py data-a\\samples --tags NodeA
"""
from __future__ import annotations

import argparse
import hashlib
import io
import sys
import uuid
from bisect import bisect_right
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import cv2
import imagehash
from PIL import Image
from sqlalchemy import select

from app.core.config import settings
from app.core.embeddings import SigLIP2Embedder
from app.core.scene_detector import detect_scenes
from app.infra.db import SessionLocal
from app.infra.lancedb_client import (
    connect, ensure_media_table, ensure_scalar_indexes, upsert_rows,
)
from app.infra.models import Asset, AssetTag, Tag

IMG_EXT = {".jpg", ".jpeg", ".png", ".webp", ".bmp"}
VID_EXT = {".mp4", ".mov", ".avi", ".mkv", ".webm"}


def sha256(p: Path) -> str:
    h = hashlib.sha256()
    with p.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _ensure_tags(s, asset_id: str, names: list[str]):
    for name in names:
        tag = s.execute(select(Tag).where(Tag.name == name)).scalars().first()
        if tag is None:
            tag = Tag(tag_id=str(uuid.uuid4()), name=name)
            s.add(tag)
            s.flush()
        exists = s.execute(select(AssetTag).where(
            AssetTag.asset_id == asset_id, AssetTag.tag_id == tag.tag_id)).scalars().first()
        if exists is None:
            s.add(AssetTag(asset_id=asset_id, tag_id=tag.tag_id, source="manual"))


def _asset_tags(s, asset_id: str) -> list[str]:
    return list(s.execute(
        select(Tag.name).join(AssetTag, AssetTag.tag_id == Tag.tag_id)
        .where(AssetTag.asset_id == asset_id)).scalars().all())


def process_image(p: Path, a: Asset, embedder, tbl, s, tag_names):
    vec = embedder.embed_image(p)
    _ensure_tags(s, a.asset_id, tag_names)
    s.flush()
    s.refresh(a)                      # 读回触发器置位的 is_searchable，杜绝投影漂移
    upsert_rows(tbl, {
        "vector_id": a.asset_id, "asset_id": a.asset_id, "node_id": a.node_id,
        "media_type": "image", "vector": vec.tolist(),
        "model_version": settings.siglip_model_id,
        "timestamp": None, "scene_id": None, "frame_index": None,
        "tags": _asset_tags(s, a.asset_id), "duration": a.duration,
        "has_mosaic": a.has_mosaic, "is_searchable": a.is_searchable,
    })
    a.embedding_model_version = settings.siglip_model_id
    s.commit()
    print(f"  [OK] 图片: {p.name}")


def process_video(p: Path, a: Asset, embedder, tbl, s, tag_names, fps_sample: float = 1.0):
    # ---- 场景切分：失败必须兜底，否则下面引用 scenes 会 UnboundLocalError ----
    try:
        raw_scenes = detect_scenes(p)
    except Exception as e:
        print(f"  [WARN] 场景检测失败 {p.name}: {type(e).__name__}: {e}")
        raw_scenes = []
    if not raw_scenes:
        raw_scenes = [(0.0, 1e9, "s0")]
    # scene_id 由 asset_id + 序号派生：重跑幂等、可跨次比对
    scenes = [(float(st), float(en), f"{a.asset_id[:8]}s{i}")
              for i, (st, en, _sid) in enumerate(raw_scenes)]
    starts = [st for st, _en, _sid in scenes]

    cap = cv2.VideoCapture(str(p))
    if not cap.isOpened():
        raise RuntimeError(f"无法打开视频: {p.name}")
    try:
        fps = cap.get(cv2.CAP_PROP_FPS) or 25.0
        interval = max(1, int(round(fps / max(0.05, fps_sample))))

        _ensure_tags(s, a.asset_id, tag_names)
        s.flush()
        s.refresh(a)
        tags = _asset_tags(s, a.asset_id)

        rows, frame_idx, n_sampled = [], 0, 0
        while True:
            # grab() 只解复用不解码；仅在采样点 retrieve() 解码 → 大幅省时
            if not cap.grab():
                break
            if frame_idx % interval == 0:
                ok, frame = cap.retrieve()
                if ok and frame is not None:
                    ts = frame_idx / fps
                    si = max(0, bisect_right(starts, ts) - 1)
                    scene_id = scenes[si][2]
                    img = Image.fromarray(cv2.cvtColor(frame, cv2.COLOR_BGR2RGB))
                    buf = io.BytesIO()
                    img.save(buf, format="JPEG", quality=90)
                    vec = embedder.embed_image_bytes(buf.getvalue())
                    rows.append({
                        "vector_id": f"{a.asset_id}_f{frame_idx}",
                        "asset_id": a.asset_id, "node_id": a.node_id,
                        "media_type": "video", "vector": vec.tolist(),
                        "model_version": settings.siglip_model_id,
                        "timestamp": ts, "scene_id": scene_id, "frame_index": frame_idx,
                        "tags": tags, "duration": a.duration,
                        "has_mosaic": a.has_mosaic, "is_searchable": a.is_searchable,
                    })
                    n_sampled += 1
            frame_idx += 1
    finally:
        cap.release()

    if not rows:
        s.rollback()
        raise RuntimeError(f"未抽到任何帧（解码失败或视频为空）: {p.name}")

    upsert_rows(tbl, rows)
    a.embedding_model_version = settings.siglip_model_id
    s.commit()
    print(f"  [OK] 视频: {p.name} ({n_sampled} 帧 / 共 {frame_idx} 帧, {len(scenes)} 场景)")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("src", type=Path, nargs="?", default=None, help="媒体目录")
    ap.add_argument("--tags", default="", help="全局标签，逗号分隔")
    ap.add_argument("--limit", type=int, default=0, help="只处理前 N 个文件（调试用）")
    ap.add_argument("--force", action="store_true", help="已入库也强制重算向量")
    ap.add_argument("--fps", type=float, default=1.0, help="视频采样帧率，默认 1.0")
    ap.add_argument("--skip-video", action="store_true")
    ap.add_argument("--skip-image", action="store_true")
    args = ap.parse_args()

    src = args.src or settings.samples_dir
    tag_names = [t.strip() for t in args.tags.split(",") if t.strip()]

    print("=" * 64)
    print(f"  node_id  = {settings.node_id}")
    print(f"  meta.db  = {settings.sqlite_path}")
    print(f"  lancedb  = {settings.lancedb_dir}")
    print(f"  src      = {src}")
    print(f"  model    = {settings.siglip_model_id}  device={settings.embed_device}")
    print(f"  fps      = {args.fps}   force={args.force}")
    print("=" * 64)

    if not src.exists():
        print(f"✗ 目录不存在: {src}")
        sys.exit(1)

    allow = set()
    if not args.skip_image:
        allow |= IMG_EXT
    if not args.skip_video:
        allow |= VID_EXT

    db = connect()
    tbl = ensure_media_table(db)
    embedder = SigLIP2Embedder(settings.siglip_model_id, settings.embed_device)

    all_files = sorted(p for p in src.rglob("*")
                       if p.is_file() and p.suffix.lower() in allow)
    if args.limit:
        all_files = all_files[: args.limit]
    print(f"找到 {len(all_files)} 个媒体文件（含软连接）")

    n_new = n_skip = n_repair = n_err = 0
    with SessionLocal() as s:
        for p in all_files:
            path = p.resolve().as_posix()      # 解析软连接到真实绝对路径
            try:
                h = sha256(p)
            except OSError as e:
                print(f"  [ERR] 读取失败 {p.name}: {e}")
                n_err += 1
                continue

            a = s.execute(select(Asset).where(
                (Asset.file_hash == h) | (Asset.file_path == path))).scalars().first()
            if (a is not None and not args.force
                    and a.embedding_model_version == settings.siglip_model_id):
                n_skip += 1
                continue

            is_new = a is None
            if is_new:
                if p.suffix.lower() in IMG_EXT:
                    with Image.open(p) as img:
                        w, hh = img.size
                        ph = str(imagehash.phash(img))
                    a = Asset(asset_id=str(uuid.uuid4()), node_id=settings.node_id,
                              media_type="image", file_path=path, file_hash=h,
                              perceptual_hash=ph, resolution=f"{w}x{hh}")
                else:
                    cap = cv2.VideoCapture(str(p))
                    fps = cap.get(cv2.CAP_PROP_FPS) or 25.0
                    dur = cap.get(cv2.CAP_PROP_FRAME_COUNT) / fps
                    cap.release()
                    a = Asset(asset_id=str(uuid.uuid4()), node_id=settings.node_id,
                              media_type="video", file_path=path, file_hash=h,
                              duration=dur)
                s.add(a)
                s.flush()

            try:
                if a.media_type == "image":
                    process_image(p, a, embedder, tbl, s, tag_names)
                else:
                    process_video(p, a, embedder, tbl, s, tag_names, args.fps)
                if is_new:
                    n_new += 1
                else:
                    n_repair += 1
            except Exception as e:
                print(f"  [ERR] 处理失败 {p.name}: {type(e).__name__}: {e}")
                s.rollback()
                n_err += 1

    try:
        ensure_scalar_indexes(tbl)
    except Exception as e:
        print(f"[WARN] 标量索引: {e}")
    try:
        tbl.optimize()
    except Exception as e:
        print(f"[WARN] optimize: {e}")

    print(f"\n完成: 新增 {n_new}, 修复 {n_repair}, 跳过 {n_skip}, 失败 {n_err}")
    print(f"LanceDB media_vectors 总计 {tbl.count_rows()} 行")
    if not tag_names:
        print("提示: 未指定 --tags，资产 is_searchable 仍为 False；"
              "需 VLM 标注并批准后才会进入 T-s 召回。")


if __name__ == "__main__":
    main()