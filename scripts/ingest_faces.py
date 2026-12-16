# scripts/ingest_faces.py
"""人脸入库：Asset → InsightFace 检测 → face_vectors（LanceDB）。

只写 LanceDB face_vectors；SQLite faces 表由 cluster_faces.py 的 save_clusters 建立。
person_id 留空，聚类后回填。

用法:
    set MS_NODE_ID=node-A
    set MS_DATA_DIR=data-a
    python scripts/ingest_faces.py data-a\\samples
    python scripts/ingest_faces.py data-a\\samples --force
    python scripts/ingest_faces.py data-a\\samples --video      # 视频帧也做人脸
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import select

from app.core.config import settings
from app.core.face_embedder import FaceEmbedder
from app.infra.db import SessionLocal
from app.infra.lancedb_client import (
    connect, ensure_face_table, ensure_media_table, upsert_rows,
)
from app.infra.models import Asset

IMG_EXT = {".jpg", ".jpeg", ".png", ".webp", ".bmp"}
VID_EXT = {".mp4", ".mov", ".avi", ".mkv", ".webm"}


def _asset_tags(s, asset_id: str) -> list[str]:
    from app.infra.models import AssetTag, Tag
    return list(s.execute(
        select(Tag.name).join(AssetTag, AssetTag.tag_id == Tag.tag_id)
        .where(AssetTag.asset_id == asset_id)).scalars().all())


def _row(a: Asset, vid: str, emb, bbox, score, *, tags,
         timestamp=None, scene_id=None, frame_index=None) -> dict:
    return {
        "vector_id": vid,
        "asset_id": a.asset_id,
        "node_id": a.node_id,
        "media_type": a.media_type,
        "vector": [float(x) for x in emb],
        "model_version": settings.face_model_version,
        "timestamp": timestamp,
        "scene_id": scene_id,
        "frame_index": frame_index,
        "bbox": json.dumps([float(x) for x in bbox]),   # 与既有数据格式一致
        "person_id": None,                              # 聚类后回填
        "tags": tags,
        "duration": a.duration,
        "has_mosaic": bool(a.has_mosaic),
        "is_searchable": bool(a.is_searchable),
    }


def faces_of_image(p: Path, a: Asset, fe: FaceEmbedder, s, tags) -> list[dict]:
    detections = fe.detect_faces(p.read_bytes())
    # 按检测分降序，保证 _face0 是最可信的那张
    detections = sorted(detections, key=lambda d: -d[2])
    return [_row(a, f"{a.asset_id}_face{k}", emb, bbox, score, tags=tags)
            for k, (emb, bbox, score) in enumerate(detections)]


def faces_of_video(p: Path, a: Asset, fe: FaceEmbedder, s, tags,
                   media_tbl) -> list[dict]:
    """对齐 media_vectors 已抽样的帧，避免重复解码、保证时间戳/场景一致。"""
    import cv2

    mrows = (media_tbl.to_lance().to_table(filter=f"asset_id = '{a.asset_id}'")
             .to_pylist())
    frames = sorted(
        (r for r in mrows if r.get("frame_index") is not None),
        key=lambda r: r["frame_index"])
    if not frames:
        print(f"  [SKIP] 视频无 media 帧，先跑 ingest_all: {p.name}")
        return []

    cap = cv2.VideoCapture(str(p))
    if not cap.isOpened():
        raise RuntimeError(f"无法打开视频: {p.name}")
    out: list[dict] = []
    try:
        for fr in frames:
            idx = int(fr["frame_index"])
            cap.set(cv2.CAP_PROP_POS_FRAMES, idx)
            ok, frame = cap.read()
            if not ok or frame is None:
                continue
            ok2, buf = cv2.imencode(".jpg", frame, [int(cv2.IMWRITE_JPEG_QUALITY), 90])
            if not ok2:
                continue
            dets = sorted(fe.detect_faces(buf.tobytes()), key=lambda d: -d[2])
            for k, (emb, bbox, score) in enumerate(dets):
                out.append(_row(
                    a, f"{a.asset_id}_f{idx}_face{k}", emb, bbox, score, tags=tags,
                    timestamp=fr.get("timestamp"), scene_id=fr.get("scene_id"),
                    frame_index=idx))
    finally:
        cap.release()
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("data_dir", type=Path, help="媒体目录")
    ap.add_argument("--tags", nargs="+", default=[], help="全局附加标签（空格分隔）")
    ap.add_argument("--force", action="store_true", help="已有人脸也重算")
    ap.add_argument("--limit", type=int, default=0, help="只处理前 N 个文件")
    ap.add_argument("--video", action="store_true", help="同时处理视频帧（默认只图片）")
    args = ap.parse_args()

    src: Path = args.data_dir
    print("=" * 64)
    print(f"  node_id   = {settings.node_id}")
    print(f"  meta.db   = {settings.sqlite_path}")
    print(f"  lancedb   = {settings.lancedb_dir}")
    print(f"  src       = {src}")
    print(f"  face      = {settings.face_model_name}  dim={settings.face_dim}"
          f"  min_score={settings.face_min_det_score}")
    print(f"  video     = {args.video}   force={args.force}")
    print("=" * 64)

    if not src.exists():
        print(f"✗ 目录不存在: {src}")
        sys.exit(1)

    allow = IMG_EXT | (VID_EXT if args.video else set())
    files = sorted(p for p in src.rglob("*")
                   if p.is_file() and p.suffix.lower() in allow)
    if args.limit:
        files = files[: args.limit]
    print(f"待处理 {len(files)} 个文件")
    if not files:
        return

    db = connect()
    face_tbl = ensure_face_table(db, settings.face_dim)
    media_tbl = ensure_media_table(db)
    fe = FaceEmbedder(settings.face_model_name, settings.face_ctx_id,
                      settings.face_det_size, settings.face_min_det_score)

    # 已有人脸的 asset 集合（一次读出，避免逐条查）
    done: set[str] = set()
    if not args.force:
        try:
            done = {r["asset_id"] for r in
                    face_tbl.to_lance().to_table(columns=["asset_id"]).to_pylist()}
        except Exception:
            done = set()

    n_asset = n_face = n_skip = n_noface = n_err = 0
    with SessionLocal() as s:
        for p in files:
            path = p.resolve().as_posix()
            a = s.execute(select(Asset).where(Asset.file_path == path)).scalars().first()
            if a is None:
                print(f"  [SKIP] 未入库，先跑 ingest_all: {p.name}")
                n_skip += 1
                continue
            if a.asset_id in done:
                n_skip += 1
                continue

            try:
                tags = _asset_tags(s, a.asset_id)
                if args.tags:
                    tags = list(dict.fromkeys(tags + args.tags))
                if a.media_type == "image":
                    rows = faces_of_image(p, a, fe, s, tags)
                else:
                    rows = faces_of_video(p, a, fe, s, tags, media_tbl)

                if not rows:
                    n_noface += 1
                    continue
                upsert_rows(face_tbl, rows)
                n_asset += 1
                n_face += len(rows)
                print(f"  [OK] {p.name} → {len(rows)} 张人脸")
            except Exception as e:
                print(f"  [ERR] {p.name}: {type(e).__name__}: {e}")
                n_err += 1

    try:
        face_tbl.optimize()
    except Exception as e:
        print(f"[WARN] optimize: {e}")

    # print(f"\n完成: 资产 {n_asset}, 人脸 {n_face}, 跳过 {n_skip}, "
    #       f"无脸 {n_noface}, 失败 {n_err}")
    # print(f"face_vectors 总计 {face_tbl.count_rows()} 行")
    # if n_face == 0:
    #     print("提示: 未检测到人脸 → F 通道不可用，可跳过 cluster_faces，不阻塞其他通道。")
    # else:
    #     print("下一步: python scripts/cluster_faces.py --eps 0.6 --min-samples 2")

    total = face_tbl.count_rows()
    print(f"\n本次: 新增资产 {n_asset}, 新增人脸 {n_face}, "
          f"跳过(已有) {n_skip}, 无脸 {n_noface}, 失败 {n_err}")
    print(f"face_vectors 累计 {total} 行")

    if total == 0:
        print("提示: 库中无任何人脸 → F 通道不可用，可跳过 cluster_faces，不阻塞其他通道。")
    else:
        try:
            n_cov = len({r["asset_id"] for r in
                         face_tbl.to_lance().to_table(columns=["asset_id"]).to_pylist()})
            print(f"覆盖资产 {n_cov} 个（{total / max(1, n_cov):.1f} 张脸/资产）")
        except Exception:
            pass
        print("下一步: python scripts/cluster_faces.py --eps 0.6 --min-samples 2 --metric cosine")

if __name__ == "__main__":
    main()