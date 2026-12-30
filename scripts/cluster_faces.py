# scripts/cluster_faces.py
"""人脸身份聚类脚本。
用法：
  python scripts/cluster_faces.py                    # 默认参数
  python scripts/cluster_faces.py --eps 0.5          # 调整邻域半径
  python scripts/cluster_faces.py --min-samples 3    # 调整最小样本数
"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import argparse

from app.core import graceful_exit as graceful
from app.core.face_cluster import cluster_faces, save_clusters, get_person_stats


def main():
    with graceful.script_guard():
        _run()


def _run():
    ap = argparse.ArgumentParser()
    ap.add_argument("--eps", type=float, default=0.6, help="DBSCAN 邻域半径 (cosine 距离)")
    ap.add_argument("--min-samples", type=int, default=2, help="最小样本数")
    ap.add_argument("--metric", choices=["cosine", "euclidean"], default="cosine", help="距离度量")
    ap.add_argument("--batch", type=int, default=500, help="LanceDB person_id 分块回写大小")
    args = ap.parse_args()
    
    print("=" * 60)
    print("人脸身份聚类")
    print("=" * 60)
    
    # 1. 聚类
    face_to_person = cluster_faces(
        eps=args.eps,
        min_samples=args.min_samples,
        metric=args.metric,
    )
    
    if not face_to_person:
        print("没有人脸数据，退出")
        return
    
    # 2. 保存结果
    save_clusters(face_to_person, batch=args.batch)
    
    # 3. 统计信息
    stats = get_person_stats()
    print()
    print("聚类统计:")
    print(f"  总人脸数: {stats['total_faces']}")
    print(f"  已聚类人脸: {stats['clustered_faces']}")
    print(f"  身份数量: {stats['n_persons']}")
    if stats['person_distribution']:
        print(f"  身份分布: {stats['person_distribution'][:10]}...")  # 前 10 个最大的簇
    
    print()
    print("✓ 聚类完成")


if __name__ == "__main__":
    main()