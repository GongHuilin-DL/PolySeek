# scripts/debug_face_detect.py
"""调试单张图片的人脸检测，并画出边界框保存。"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import cv2
import numpy as np

from app.core.face_embedder import FaceEmbedder


def main():
    # 请在这里替换为你确信包含清晰人脸的图片路径
    test_image = "data/samples/AIKA.jpg"  # 或者换成其他你确定有人脸的图片
    
    if not Path(test_image).exists():
        print(f"图片不存在: {test_image}")
        print("请修改脚本中的 test_image 路径")
        return

    print(f"加载图片: {test_image}")
    data = Path(test_image).read_bytes()
    
    print("初始化检测器...")
    fe = FaceEmbedder()
    
    print("执行检测...")
    faces = fe.detect_faces(data)
    
    if not faces:
        print("❌ 未检测到任何人脸！")
        print("可能原因:")
        print("  1. 图片中确实没有清晰的人脸")
        print("  2. 人脸太小或角度太偏")
        print("  3. 图片分辨率过高，尝试在 app/core/config.py 中增大 face_det_size (如 1024)")
        return
    
    print(f"✓ 检测到 {len(faces)} 个人脸！")
    
    # 画出边界框并保存
    img_array = np.frombuffer(data, np.uint8)
    img = cv2.imdecode(img_array, cv2.IMREAD_COLOR)
    
    for i, (embedding, bbox, score) in enumerate(faces):
        x1, y1, x2, y2 = map(int, bbox)
        cv2.rectangle(img, (x1, y1), (x2, y2), (0, 255, 0), 2)
        cv2.putText(img, f"Face {i+1} ({score:.2f})", (x1, y1-10), 
                    cv2.FONT_HERSHEY_SIMPLEX, 0.5, (0, 255, 0), 2)
        print(f"  人脸 {i+1}: bbox={bbox}, score={score:.4f}")
    
    output_path = "data/debug_face_result.jpg"
    cv2.imwrite(output_path, imgPV)
    print(f"\n✓ 已保存带边界框的图片到: {output_path}")


if __name__ == "__main__":
    main()