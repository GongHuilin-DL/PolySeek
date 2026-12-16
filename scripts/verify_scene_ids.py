# scripts/verify_scene_ids.py
"""验证 media_vectors 表中视频帧的 scene_id 是否正确写入。"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.infra.lancedb_client import connect, ensure_media_table


def main():
    db = connect()
    tbl = ensure_media_table(db)

    df = tbl.to_pandas()
    video_rows = df[df["media_type"] == "video"]

    print(f"视频帧总数: {len(video_rows)}")
    if len(video_rows) > 0:
        print("\nScene ID 分布:")
        print(video_rows["scene_id"].value_counts())

        print("\n前 5 行样例:")
        print(video_rows[["asset_id", "frame_index", "timestamp", "scene_id"]].head())
    else:
        print("未找到视频帧数据")


if __name__ == "__main__":
    main()