# scripts/fix_faces_schema.py
"""修复 faces 表结构：添加缺失的 person_id 列。"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import text
from app.infra.db import engine


def main():
    with engine.connect() as conn:
        # 检查列是否存在 (必须使用 text() 包装原生 SQL)
        result = conn.execute(text("PRAGMA table_info(faces)"))
        columns = [row[1] for row in result]
        
        if 'person_id' not in columns:
            print("添加 person_id 列到 faces 表...")
            conn.execute(text("ALTER TABLE faces ADD COLUMN person_id TEXT"))
            conn.commit()
            print("✓ 添加成功")
        else:
            print("✓ person_id 列已存在，无需修复")


if __name__ == "__main__":
    main()