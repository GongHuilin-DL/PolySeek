# app/core/scene_detector.py
"""视频场景检测：使用 PySceneDetect 5.x 提取场景边界。"""
from __future__ import annotations

import uuid
from pathlib import Path
from typing import List, Tuple

from scenedetect import detect, ContentDetector


def detect_scenes(
    video_path: str | Path,
    threshold: float = 27.0,
    min_scene_len: int = 15,
) -> List[Tuple[float, float, str]]:
    """检测视频场景边界。
    
    Returns:
        List of (start_time_sec, end_time_sec, scene_id)
    """
    video_path = Path(video_path)
    if not video_path.exists():
        raise FileNotFoundError(f"视频文件不存在: {video_path}")
    
    # PySceneDetect 5.x 推荐 API
    detector = ContentDetector(threshold=threshold, min_scene_len=min_scene_len)
    scene_list = detect(str(video_path), detector)
    
    scenes = []
    for scene in scene_list:
        start_time = scene[0].get_seconds()
        end_time = scene[1].get_seconds()
        scene_id = str(uuid.uuid4())[:8]
        scenes.append((start_time, end_time, scene_id))
    
    # 如果整个视频没检测到切换，强制给一个全局 scene_id
    if not scenes:
        scenes.append((0.0, 99999.0, str(uuid.uuid4())[:8]))
        
    return scenes