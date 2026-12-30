# scripts/reingest_videos.py
"""专门重新处理视频资产：场景检测 + 抽帧 + 嵌入。
不影响已有的图片资产。会先删除该视频在 media_vectors 中的旧行，再重新写入。
"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import argparse
import cv2
from PIL import Image
from sqlalchemy import select

from app.core.config import settings
from app.core.embeddings import SigLIP2Embedder
from app.core.scene_detector import detect_scenes
from app.infra.db import SessionLocal
from app.infra.lancedb_client import connect, ensure_media_table, sql_lit
from app.infra.models import Asset, AssetTag, Tag


def process_video(asset: Asset, embedder: SigLIP2Embedder, tbl, target_fps: float = 1.0):
    """处理单个视频：场景检测 + 抽帧 + 嵌入。"""
    print(f"\n处理视频: {Path(asset.file_path).name}")

    # 1. 场景检测
    try:
        scenes = detect_scenes(asset.file_path)
        print(f"  检测到 {len(scenes)} 个场景")
        for s_start, s_end, s_id in scenes:
            print(f"    场景 {s_id}: {s_start:.2f}s - {s_end:.2f}s")
    except Exception as e:
        print(f"  ⚠ 场景检测失败: {e}，使用全局单一场景")
        import uuid
        scenes = [(0.0, 99999.0, str(uuid.uuid4())[:8])]

    # 2. 获取资产 tags
    with SessionLocal() as s:
        tags = s.execute(
            select(Tag.name).join(AssetTag, AssetTag.tag_id == Tag.tag_id)
            .where(AssetTag.asset_id == asset.asset_id)
        ).scalars().all()

    # 3. 删除旧的视频帧
    try:
        tbl.delete(f"asset_id = {sql_lit(asset.asset_id)}")
        print(f"  已删除旧帧")
    except Exception:
        pass  # 可能本来就没有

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

            # 计算向量
            img = Image.fromarray(cv2.cvtColor(frame, cv2.COLOR_BGR2RGB))
            vec = embedder.embed_image(img)

            rows.append({
                "vector_id": f"{asset.asset_id}_f{frame_idx}",
                "asset_id": asset.asset_id,
                "node_id": asset.node_id,
                "media_type": "video",
                "vector": vec.tolist(),
                "model_version": embedder.model_version,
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
        # 使用 merge_insert 写入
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
    ap.add_argument("--fps", type=float, default=1.0, help="抽帧频率（帧/秒）")
    ap.add_argument("--asset-id", type=str, help="只处理指定 asset_id")
    args = ap.parse_args()

    # 1. 查找视频资产
    with SessionLocal() as s:
        if args.asset_id:
            videos = s.execute(
                select(Asset).where(Asset.asset_id == args.asset_id, Asset.media_type == "video")
            ).scalars().all()
        else:
            videos = s.execute(
                select(Asset).where(Asset.media_type == "video")
            ).scalars().all()

    if not videos:
        print("未找到视频资产")
        return

    print(f"找到 {len(videos)} 个视频资产")

    # 2. 过滤文件存在的
    videos = [v for v in videos if Path(v.file_path).is_file()]
    print(f"其中 {len(videos)} 个文件存在")

    # 3. 初始化嵌入器
    embedder = SigLIP2Embedder(settings.siglip_model_id, settings.embed_device)
    db = connect()
    tbl = ensure_media_table(db)

    # 4. 逐个处理
    total_frames = 0
    for v in videos:
        try:
            n = process_video(v, embedder, tbl, target_fps=args.fps)
            total_frames += n
        except Exception as e:
            print(f"❌ 处理 {v.file_path} 失败: {e}")
            import traceback
            traceback.print_exc()

    print(f"\n完成: 处理 {len(videos)} 个视频, 共写入 {total_frames} 帧")
    print(f"media_vectors 总计: {tbl.count_rows()} 行")


if __name__ == "__main__":
    main()