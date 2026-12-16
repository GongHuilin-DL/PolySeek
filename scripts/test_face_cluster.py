# scripts/test_face_cluster.py
"""测试人脸身份聚类。"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.core.face_cluster import get_person_stats


def main():
    stats = get_person_stats()
    
    print("人脸聚类统计:")
    print(f"  总人脸数: {stats['total_faces']}")
    print(f"  已聚类人脸: {stats['clustered_faces']}")
    print(f"  身份数量: {stats['n_persons']}")
    
    if stats['total_faces'] == 0:
        print()
        print("⚠ 没有人脸数据")
        print("请先运行: python scripts/ingest_faces.py")
        return
    
    if stats['clustered_faces'] == 0:
        print()
        print("⚠ 没有聚类结果")
        print("请先运行: python scripts/cluster_faces.py")
        return
    
    if stats['person_distribution']:
        print(f"  身份分布（前 10）: {stats['person_distribution'][:10]}")
    
    print()
    print("✓ 聚类数据正常")


if __name__ == "__main__":
    main()