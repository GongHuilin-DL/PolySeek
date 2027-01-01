# scripts/fix_face_vectors.py
"""修复 face_vectors 表：删除旧表，按新 schema 重建（默认只预览）。

⚠ 这是**显式破坏性**工具：会删掉 face_vectors 全部人脸向量。
   默认 dry-run；必须显式 --apply 且输入 yes 才执行。
   本脚本不读、不判、不删任何本地原文件资产数据（SQLite assets / 标签 / 建议 / 媒体向量一律不动）。

用法:
    python scripts/fix_face_vectors.py            # 预览
    python scripts/fix_face_vectors.py --apply    # 交互确认后执行
    python scripts/fix_face_vectors.py --apply --purge-physical  # 额外清理残留物理目录
"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import argparse
import shutil

from app.core import graceful_exit as graceful
from app.core.config import settings
from app.infra.lancedb_client import connect, list_table_names


def main():
    with graceful.script_guard():
        _run()


def _run():
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true",
                    help="显式确认执行；不带则只预览，绝不删表")
    ap.add_argument("--purge-physical", action="store_true",
                    help="--apply 时额外清理 <data>/lancedb/face_vectors.lance 残留物理目录")
    args = ap.parse_args()

    db = connect()
    # 兼容新旧 SDK：list_tables() 返回分页对象，list() 收集全部；旧版回退 table_names()
    table_names = list_table_names(db)
    print(f"当前 LanceDB 表: {table_names}")

    if "face_vectors" not in table_names:
        print("face_vectors 表不存在，无需修复")
        return
    print(f"将删除 face_vectors 表（data_dir={settings.data_dir}）")
    print("提醒：本地原文件缺失的资产一律默认保留，本脚本不触碰 assets/标签/建议/media_vectors。")
    if not args.apply:
        print("（预览模式，加 --apply 并输入 yes 才执行）")
        return
    try:
        confirm = input("确认删除 face_vectors 全部向量？(输入 yes 继续): ")
    except (EOFError, KeyboardInterrupt):
        print("\n已取消")
        return
    if confirm.lower() != "yes":
        print("已取消")
        return

    print("删除旧的 face_vectors 表...")
    db.drop_table("face_vectors")
    graceful.checkpoint("fix_face_vectors:dropped")
    print("✓ 已删除")

    if args.purge_physical:
        # 目标严格限定为 data_dir/lancedb/face_vectors.lance（不递归到别的盘/目录）
        target = settings.lancedb_dir / "face_vectors.lance"
        if target.is_dir() and target.parent.resolve() == settings.lancedb_dir.resolve():
            print(f"清理残留物理目录: {target}")
            shutil.rmtree(target)
            print("✓ 已清理")

    print("\n✓ face_vectors 表已重置")
    print("下一步: python scripts/ingest_faces.py")


if __name__ == "__main__":
    main()
