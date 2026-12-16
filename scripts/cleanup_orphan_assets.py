# scripts/cleanup_orphan_assets.py
"""清理僵尸资产：删除 DB 中文件不存在的资产记录。"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import select
from app.infra.db import SessionLocal
from app.infra.models import Asset, AssetTag, Face, AnnotationSuggestion


def main():
    with SessionLocal() as s:
        # 1. 找出所有文件不存在的资产
        assets = s.execute(select(Asset)).scalars().all()
        orphans = [a for a in assets if not Path(a.file_path).is_file()]
        
        print(f"找到 {len(orphans)} 个僵尸资产")
        
        if not orphans:
            print("无需清理")
            return
        
        # 2. 显示前 10 个
        print("\n前 10 个僵尸资产:")
        for a in orphans[:10]:
            print(f"  - {a.asset_id[:8]}... {a.file_path}")
        
        if len(orphans) > 10:
            print(f"  ... 还有 {len(orphans) - 10} 个")
        
        # 3. 确认删除
        confirm = input(f"\n确认删除这 {len(orphans)} 个僵尸资产？(输入 yes 继续): ")
        if confirm.lower() != "yes":
            print("已取消")
            return
        
        # 4. 级联删除
        for a in orphans:
            aid = a.asset_id
            # 删除关联的 tags
            s.query(AssetTag).filter(AssetTag.asset_id == aid).delete()
            # 删除关联的人脸
            s.query(Face).filter(Face.asset_id == aid).delete()
            # 删除关联的建议
            s.query(AnnotationSuggestion).filter(AnnotationSuggestion.asset_id == aid).delete()
            # 删除资产本身
            s.delete(a)
        
        s.commit()
        print(f"\n✓ 已删除 {len(orphans)} 个僵尸资产及其关联数据")


if __name__ == "__main__":
    main()