# scripts/ingest_videos.py
"""视频入库 + 场景检测 + 抽帧 + 嵌入。
扫描 data/samples 下的视频文件，创建 Asset 记录，运行 PySceneDetect，抽帧并写入 LanceDB。
"""
raise SystemExit("已废弃：请改用 scripts/ingest_all.py（统一图片/视频入库，含哈希与真实路径）")

import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import argparse
import uuid
import cv2
from PIL import Image
from sqlalchemy import select

from app.core.config import settings
from app.core.embeddings import SigLIP2Embedder
from app.core.scene_detector import detect_scenes
from app.infra.db import SessionLocal
from app.infra.lancedb_client import connect, ensure_media_table, sql_lit
from app.infra.models import Asset, Tag, AssetTag


VIDEO_EXT = {".mp4", ".mov", ".avi", ".mkv", ".webm"}


def get_or_create_asset(session, file_path: Path, node_id: str) -> Asset:
    """获取或创建 Asset 记录。"""
    # 先按 file_path 查找
    existing = session.execute(
        select(Asset).where(Asset.file_path == str(file_path))
    ).scalars().first()
    
    if existing:
        return existing
    
    # 创建新 Asset
    asset_id = str(uuid.uuid4())
    asset = Asset(
        asset_id=asset_id,
        node_id=node_id,
        media_type="video",
        file_path=str(file_path),
        title=file_path.stem,
        is_searchable=True,
        has_mosaic=False,
    )
    session.add(asset)
    session.flush()
    return asset


def process_video(asset: Asset, embedder: SigLIP2Embedder, tbl, target_fps: float = 1.0):
    """处理单个视频：场景检测 + 抽帧 + 嵌入。"""
    print(f"\n处理视频: {Path(asset.file_path).name}")
    
    # 1. 场景检测
    try:
        scenes = detect_scenes(asset.file_path)
        print(f"  检测到 {len(scenes)} 个场景")
        for s_start, s_end, s_id in scenes[:5]:
            print(f"    场景 {s_id}: {s_start:.2f}s - {s_end:.2f}s")
        if len(scenes) > 5:
            print(f"    ... 还有 {len(scenes) - 5} 个场景")
    except Exception as e:
        print(f"  ⚠ 场景检测失败: {e}，使用全局单一场景")
        scenes = [(0.0, 99999.0, str(uuid.uuid4())[:8])]
    
    # 2. 删除旧帧
    try:
        tbl.delete(f"asset_id = {sql_lit(asset.asset_id)}")
        print(f"  已删除旧帧")
    except Exception:
        pass
    
    # 3. 获取资产 tags
    with SessionLocal() as s:
        tags = s.execute(
            select(Tag.name).join(AssetTag, AssetTag.tag_id == Tag.tag_id)
            .where(AssetTag.asset_id == asset.asset_id)
        ).scalars().all()
    
    # 4. 抽帧 + 嵌入
    cap = cv2.VideoCapture(str(asset.file_path))
    if not cap.isOpened():
        print(f"  ❌ 无法打开视频")
        return 0
    
    fps = cap.get(cv2.CAP_PROP_FPS)
    if fps <= 0:
        fps = 25.0
    
    frame_interval = max(1, int(fps / target_fps))
    rows = []
    frame_idx = 0
    
    while True:
        ret, frame = cap.read()
        if not ret:
            break
        
        if frame_idx % frame_interval == 0:
            timestamp = frame_idx / fps
            
            # 匹配 scene_id
            scene_id = scenes[-1][2]
            for s_start, s_end, s_id in scenes:
                if s_start <= timestamp <= s_end:
                    scene_id = s_id
                    break
            
            # 计算向量（关键修复：PIL Image → bytes）
            img = Image.fromarray(cv2.cvtColor(frame, cv2.COLOR_BGR2RGB))
            import io
            img_bytes = io.BytesIO()
            img.save(img_bytes, format='JPEG')
            img_bytes = img_bytes.getvalue()
            vec = embedder.embed_image_bytes(img_bytes)
            
            rows.append({
                "vector_id": f"{asset.asset_id}_f{frame_idx}",
                "asset_id": asset.asset_id,
                "node_id": asset.node_id,
                "media_type": "video",
                "vector": vec.tolist(),
                # "model_version": embedder.model_version,
                "model_version": settings.siglip_model_id,
                "timestamp": timestamp,
                "scene_id": scene_id,
                "frame_index": frame_idx,
                "tags": list(tags),
                "duration": float(asset.duration) if asset.duration else None,
                "has_mosaic": bool(asset.has_mosaic),
                "is_searchable": bool(asset.is_searchable),
            })
        
        frame_idx += 1
    
    cap.release()
    
    if rows:
        (tbl.merge_insert("vector_id")
         .when_matched_update_all()
         .when_not_matched_insert_all()
         .execute(rows))
        print(f"  ✓ 写入 {len(rows)} 帧到 LanceDB")
    else:
        print(f"  ⚠ 未提取到任何帧")
    
    return len(rows)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("data_dir", type=Path, nargs="?", default=Path("data/samples"), help="媒体目录")
    ap.add_argument("--fps", type=float, default=1.0, help="抽帧频率（帧/秒）")
    ap.add_argument("--tags", nargs="+", default=[], help="全局附加标签")
    args = ap.parse_args()
    
    # 1. 扫描视频文件
    video_files = [p for p in args.data_dir.rglob("*") if p.suffix.lower() in VIDEO_EXT]
    print(f"找到 {len(video_files)} 个视频文件")
    
    if not video_files:
        print("未找到视频文件")
        return
    
    # 2. 初始化
    embedder = SigLIP2Embedder(settings.siglip_model_id, settings.embed_device)
    db = connect()
    tbl = ensure_media_table(db)
    
    # 3. 逐个处理
    total_frames = 0
    processed_count = 0
    
    for vf in video_files:
        try:
            # 创建或获取 Asset
            with SessionLocal() as s:
                asset = get_or_create_asset(s, vf, settings.node_id)
                
                # 添加全局标签
                for tag_name in args.tags:
                    tag = s.execute(select(Tag).where(Tag.name == tag_name)).scalars().first()
                    if tag is None:
                        tag = Tag(tag_id=str(uuid.uuid4()), name=tag_name)
                        s.add(tag)
                        s.flush()
                    
                    exists = s.execute(
                        select(AssetTag).where(
                            AssetTag.asset_id == asset.asset_id,
                            AssetTag.tag_id == tag.tag_id
                        )
                    ).scalars().first()
                    if exists is None:
                        s.add(AssetTag(asset_id=asset.asset_id, tag_id=tag.tag_id, source="manual"))
                
                s.commit()
                asset_id = asset.asset_id
            
            # 重新加载 asset（带 tags）
            with SessionLocal() as s:
                asset = s.get(Asset, asset_id)
            
            # 处理视频
            n = process_video(asset, embedder, tbl, target_fps=args.fps)
            total_frames += n
            processed_count += 1
            
        except Exception as e:
            print(f"❌ 处理 {vf} 失败: {e}")
            import traceback
            traceback.print_exc()
    
    print(f"\n完成: 处理 {processed_count}/{len(video_files)} 个视频, 共写入 {total_frames} 帧")
    print(f"media_vectors 总计: {tbl.count_rows()} 行")


if __name__ == "__main__":
    main()