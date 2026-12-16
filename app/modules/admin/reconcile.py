# app/modules/admin/reconcile.py
"""目录—数据库对账核心。纯函数，输入 DB 资产清单 + FS 文件集合，输出三类差异。"""
from __future__ import annotations


def reconcile(db_assets: list, fs_files) -> dict:
    """db_assets: [{asset_id, file_path, is_searchable, media_type}, ...]
    fs_files:   set[str] 磁盘上存在的文件路径（与 DB 同样的 as_posix 归一化）
    返回:
      db_missing_file  DB 有、磁盘无（文件丢失/被外部删除）
      fs_orphan        磁盘有、DB 无（未入库的孤儿文件）
      islands          is_searchable=False 的孤岛资产
    """
    db_by_path = {a["file_path"]: a for a in db_assets}
    fs_set = set(fs_files)
    return {
        "db_missing_file": [a for a in db_assets if a["file_path"] not in fs_set],
        "fs_orphan": sorted(f for f in fs_set if f not in db_by_path),
        "islands": [a for a in db_assets if not a["is_searchable"]],
    }