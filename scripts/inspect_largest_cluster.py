# scripts/inspect_largest_cluster.py
"""检查最大身份簇的具体情况。"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import select
from app.infra.db import SessionLocal
from app.infra.models import Face, Asset


def main():
    with SessionLocal() as s:
        # 1. 找出所有身份及其人脸数
        faces = s.execute(select(Face).where(Face.person_id.isnot(None))).scalars().all()
        
        person_counts = {}
        for f in faces:
            pid = f.person_id
            if pid not in person_counts:
                person_counts[pid] = []
            person_counts[pid].append(f)
        
        # 2. 按人脸数排序
        sorted_persons = sorted(person_counts.items(), key=lambda x: len(x[1]), reverse=True)
        
        print(f"共 {len(sorted_persons)} 个身份\n")
        
        # 3. 显示前 5 个最大身份
        for i, (person_id, person_faces) in enumerate(sorted_persons[:5], 1):
            print(f"{'='*60}")
            print(f"身份 {i}: {person_id}")
            print(f"人脸数: {len(person_faces)}")
            print(f"涉及的资产:")
            
            # 统计每个资产出现的人脸数
            asset_counts = {}
            for f in person_faces:
                aid = f.asset_id
                asset_counts[aid] = asset_counts.get(aid, 0) + 1
            
            # 显示前 10 个资产
            sorted_assets = sorted(asset_counts.items(), key=lambda x: x[1], reverse=True)
            for aid, count in sorted_assets[:10]:
                asset = s.get(Asset, aid)
                if asset:
                    filename = Path(asset.file_path).name
                    print(f"  - {aid[:8]}... ({count} 张人脸) {filename}")
            
            if len(sorted_assets) > 10:
                print(f"  ... 还有 {len(sorted_assets) - 10} 个资产")
            print()


if __name__ == "__main__":
    main()