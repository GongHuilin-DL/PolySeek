# scripts/ingest.py
"""文件系统 → SQLite → LanceDB（图片链路）。
幂等 + 自愈：
- 哈希/路径已存在且向量版本一致 → 跳过；
- 已入库但向量缺失/版本不符（上次嵌入崩溃留下的孤儿）→ 只补向量，不重复建资产；
- --force 强制重算向量。
用法: python scripts/ingest.py data/samples --tags 测试 --description "冒烟测试图集"
"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import argparse
import hashlib
import json
import uuid

import imagehash
from PIL import Image
from sqlalchemy import select

from app.core.config import settings
from app.core.embeddings import SigLIP2Embedder
from app.infra.db import SessionLocal
from app.infra.models import Asset, AssetTag, AuditLog, Tag
from app.infra.lancedb_client import connect, ensure_media_table, ensure_scalar_indexes, upsert_rows

IMG_EXT = {".jpg", ".jpeg", ".png", ".webp", ".bmp"}


def sha256(p: Path) -> str:
    h = hashlib.sha256()
    with p.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _tags_of(s, asset_id: str) -> list:
    return list(s.execute(select(Tag.name).join(AssetTag, AssetTag.tag_id == Tag.tag_id)
                          .where(AssetTag.asset_id == asset_id)).scalars().all())


def _ensure_tags(s, asset_id: str, names: list):
    for name in names:
        tag = s.execute(select(Tag).where(Tag.name == name)).scalars().first()
        if tag is None:
            tag = Tag(tag_id=str(uuid.uuid4()), name=name)
            s.add(tag)
            s.flush()
        exists = s.execute(select(AssetTag).where(AssetTag.asset_id == asset_id,
                                                  AssetTag.tag_id == tag.tag_id)).scalars().first()
        if exists is None:
            s.add(AssetTag(asset_id=asset_id, tag_id=tag.tag_id, source="manual"))


def _row(a: Asset, vec, tags: list) -> dict:
    return {"vector_id": a.asset_id, "asset_id": a.asset_id, "node_id": a.node_id,
            "media_type": a.media_type, "vector": vec.tolist(),
            "model_version": settings.model_version,
            "timestamp": None, "scene_id": None, "frame_index": None,
            "tags": tags, "duration": a.duration,
            "has_mosaic": a.has_mosaic, "is_searchable": a.is_searchable}


# 在 process_video() 函数中添加场景检测逻辑

def process_video(asset_id: str, video_path: Path, node_id: str):
    """处理视频文件：抽帧 + 场景检测 + 嵌入。"""
    from app.core.embeddings import SigLIP2Embedder
    from app.core.scene_detector import detect_scenes, get_frame_timestamps
    from app.infra.lancedb_client import ensure_media_table, upsert_rows
    import cv2
    
    # 1. 检测场景边界
    scenes = detect_scenes(video_path)
    print(f"  检测到 {len(scenes)} 个场景")
    
    # 2. 获取抽帧时间点
    timestamps = get_frame_timestamps(video_path, fps=1.0)
    print(f"  抽取 {len(timestamps)} 帧")
    
    # 3. 打开视频，逐帧处理
    cap = cv2.VideoCapture(str(video_path))
    video_fps = cap.get(cv2.CAP_PROP_FPS)
    
    embedder = SigLIP2Embedder()
    rows = []
    
    for ts in timestamps:
        # 跳转到指定时间点
        frame_idx = int(ts * video_fps)
        cap.set(cv2.CAP_PROP_POS_FRAMES, frame_idx)
        ret, frame = cap.read()
        
        if not ret:
            continue
        
        # 转换为 PIL Image
        frame_rgb = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
        img = Image.fromarray(frame_rgb)
        
        # 计算向量
        vec = embedder.embed_image(img)
        
        # 确定该帧属于哪个场景
        scene_id = None
        for scene_start, scene_end, sid in scenes:
            if scene_start <= ts < scene_end:
                scene_id = sid
                break
        
        # 构建行数据
        vector_id = f"{asset_id}:{frame_idx}"
        rows.append({
            "vector_id": vector_id,
            "asset_id": asset_id,
            "node_id": node_id,
            "media_type": "video",
            "vector": vec,
            "model_version": embedder.model_version,
            "timestamp": ts,
            "scene_id": scene_id,  # 场景 ID
            "frame_index": frame_idx,
        })
    
    cap.release()
    
    # 4. 写入 LanceDB
    db = connect()
    tbl = ensure_media_table(db)
    upsert_rows(tbl, rows)
    
    print(f"  写入 {len(rows)} 帧到 LanceDB")

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("src", type=Path)
    ap.add_argument("--tags", default="")
    ap.add_argument("--description", default=None)
    ap.add_argument("--no-embed", action="store_true")
    ap.add_argument("--force", action="store_true", help="已向量化的也重算")
    args = ap.parse_args()

    files = ([args.src] if args.src.is_file()
             else sorted(p for p in args.src.rglob("*") if p.suffix.lower() in IMG_EXT))
    if not files:
        print(f"未找到图片: {args.src.resolve()}（支持 {sorted(IMG_EXT)}）")
        print("可先运行 python scripts/make_samples.py 生成测试图")
        return
    tag_names = [t.strip() for t in args.tags.split(",") if t.strip()]

    db = connect()
    tbl = ensure_media_table(db)
    embedder = None if args.no_embed else SigLIP2Embedder(settings.siglip_model_id, settings.embed_device)
    n_new = n_skip = n_repair = 0

    with SessionLocal() as s:
        for p in files:
            path = p.resolve().as_posix()
            h = sha256(p)
            a = s.execute(select(Asset).where((Asset.file_hash == h) | (Asset.file_path == path))
                          ).scalars().first()

            if a is not None and a.embedding_model_version == settings.model_version and not args.force:
                n_skip += 1
                print(f"skip(已完成) {p.name}")
                continue

            is_new = a is None
            if is_new:
                with Image.open(p) as img:
                    w, hh = img.size
                    ph = str(imagehash.phash(img))
                a = Asset(asset_id=str(uuid.uuid4()), node_id=settings.node_id, media_type="image",
                          file_path=path, file_hash=h, perceptual_hash=ph,
                          description=args.description, resolution=f"{w}x{hh}")
                s.add(a)
                s.flush()
            else:
                if args.description and not a.description:
                    a.description = args.description

            _ensure_tags(s, a.asset_id, tag_names)
            s.flush()
            s.refresh(a)                    # 读回触发器置位的 is_searchable
            s.commit()

            if embedder is not None:
                vec = embedder.embed_image(p)
                upsert_rows(tbl, [_row(a, vec, _tags_of(s, a.asset_id))])
                a.embedding_model_version = settings.model_version   # 向量成功才置位

            s.add(AuditLog(operator="cli", action="ingest" if is_new else "repair_embed",
                           target_ids=json.dumps([a.asset_id]), source="cli"))
            s.commit()
            if is_new:
                n_new += 1
            else:
                n_repair += 1
            print(f"ok {p.name} searchable={a.is_searchable} vector={'yes' if embedder else 'no'}")

    if (n_new or n_repair) and embedder is not None:
        ensure_scalar_indexes(tbl)
    print(f"完成: 新增 {n_new}, 修复 {n_repair}, 跳过 {n_skip}, lance 行数 {tbl.count_rows()}")


if __name__ == "__main__":
    main()