# scripts/test_scene_detection.py
"""测试视频场景检测。"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.core.scene_detector import detect_scenes, get_frame_timestamps


def main():
    # 查找测试视频
    video_dir = Path("data/samples")
    videos = list(video_dir.glob("*.mp4")) + list(video_dir.glob("*.mov"))
    
    if not videos:
        print("没有找到测试视频文件")
        print("请在 data/samples/ 目录下放置一个视频文件")
        return
    
    video_path = videos[0]
    print(f"测试视频: {video_path}")
    print()
    
    # 1. 检测场景
    print("检测场景边界...")
    # scenes = detect_scenes(video_path)
    
    # 改成（降低阈值到 10.0）
    scenes = detect_scenes(video_path, threshold=10.0)
    
    print(f"检测到 {len(scenes)} 个场景:")
    for start, end, sid in scenes:
        print(f"  场景 {sid}: {start:.2f}s - {end:.2f}s (时长 {end-start:.2f}s)")
    print()
    
    # 2. 获取抽帧时间点
    print("获取抽帧时间点...")
    timestamps = get_frame_timestamps(video_path, fps=1.0)
    print(f"抽取 {len(timestamps)} 帧")
    if timestamps:
        print(f"  第一帧: {timestamps[0]:.2f}s")
        print(f"  最后一帧: {timestamps[-1]:.2f}s")


if __name__ == "__main__":
    main()