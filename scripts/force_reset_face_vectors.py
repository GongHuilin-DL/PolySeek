# scripts/force_reset_face_vectors.py
"""强力重置 face_vectors 表：物理删除 LanceDB 目录。"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import shutil

from app.core import graceful_exit as graceful
from app.core.config import settings


def main():
    with graceful.script_guard():
        _run()


def _run():
    # 1. 定位 LanceDB 目录（严格限定在 MS_DATA_DIR 下）
    lancedb_dir = settings.lancedb_dir
    print(f"LanceDB 目录: {lancedb_dir}")
    
    if not lancedb_dir.exists():
        print("LanceDB 目录不存在，无需修复")
        return
    
    # 2. 列出所有表目录
    print("\n当前表目录:")
    for item in lancedb_dir.iterdir():
        if item.is_dir():
            print(f"  - {item.name}")
    
    # 3. 查找并删除 face_vectors 相关目录
    face_dirs = [d for d in lancedb_dir.iterdir() 
                 if d.is_dir() and "face" in d.name.lower()]
    
    if not face_dirs:
        print("\n✓ 未找到 face_vectors 相关目录，无需修复")
        return
    
    print(f"\n找到 {len(face_dirs)} 个人脸表目录:")
    for d in face_dirs:
        print(f"  - {d.name}")
        print(f"    大小: {sum(f.stat().st_size for f in d.rglob('*') if f.is_file()) / 1024 / 1024:.2f} MB")
    
    # 4. 确认删除
    print("\n⚠️  即将删除以上所有人脸表数据，此操作不可恢复！")
    print("提醒：本地原文件缺失的资产一律默认保留，本脚本不触碰 assets/标签/建议/media_vectors。")
    try:
        confirm = input("确认删除？(输入 yes 继续): ")
    except (EOFError, KeyboardInterrupt):
        print("\n已取消")
        return

    if confirm.lower() != "yes":
        print("已取消")
        return
    
    # 5. 物理删除（只删 lancedb_dir 的直接子目录，且名字含 face）
    for d in face_dirs:
        if d.parent.resolve() != lancedb_dir.resolve():
            print(f"  [SKIP] 非本库直接子目录: {d}")
            continue
        print(f"删除: {d}")
        shutil.rmtree(d)
        graceful.checkpoint("force_reset_face_vectors:dir")
        print(f"✓ 已删除 {d.name}")
    
    print("\n✓ 所有人脸表数据已物理删除")
    print("\n下一步:")
    print("  python scripts/ingest_faces.py")


if __name__ == "__main__":
    main()