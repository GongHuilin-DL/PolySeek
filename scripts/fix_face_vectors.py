# scripts/fix_face_vectors.py
"""修复 face_vectors 表：删除旧表，按新 schema 重建。"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import shutil

from app.core.config import settings
from app.infra.lancedb_client import connect


def main():
    db = connect()
    
    # 检查表是否存在
    table_names = db.table_names()
    print(f"当前 LanceDB 表: {table_names}")
    
    if "face_vectors" not in table_names:
        print("face_vectors 表不存在，无需修复")
        return
    
    # 删除旧表
    print("删除旧的 face_vectors 表...")
    db.drop_table("face_vectors")
    print("✓ 已删除")
    
    # 清理 LanceDB 物理目录（如果存在）
    lancedb_dir = settings.data_dir / "lancedb" / "face_vectors.lance"
    if lancedb_dir.exists():
        print(f"清理物理目录: {lancedb_dir}")
        shutil.rmtree(lancedb_dir)
        print("✓ 已清理")
    
    print("\n✓ face_vectors 表已重置")
    print("下一步: python scripts/ingest_faces.py")


if __name__ == "__main__":
    main()