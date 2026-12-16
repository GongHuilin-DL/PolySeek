# app/modules/admin/service.py
"""管理端：策略化删除 + 审计记录。
策略：
  soft        隐藏（is_searchable=False），文件/索引/DB 全保留，可恢复
  index_only  删向量+人脸索引，保留文件与 DB 行
  index_file  删向量+人脸索引 + 删文件 + 硬删 DB 行（级联 tags/faces/suggestions）
"""
from __future__ import annotations

import json
from pathlib import Path

from app.infra.models import Asset, AuditLog

DELETE_POLICIES = ("soft", "index_only", "index_file")


def _snapshot(a: Asset) -> dict:
    return {"file_path": a.file_path, "media_type": a.media_type,
            "is_searchable": bool(a.is_searchable), "title": a.title}


def delete_asset(session_factory, media_tbl, asset_id: str, policy: str,
                 operator: str = "cli", face_tbl=None) -> str:
    if policy not in DELETE_POLICIES:
        raise ValueError(f"未知删除策略: {policy}")
    with session_factory() as s:
        a = s.get(Asset, asset_id)
        if a is None:
            raise KeyError(asset_id)
        before = _snapshot(a)
        file_path = a.file_path
        if policy == "soft":
            a.is_searchable = False
            action = "delete_soft"
        else:
            media_tbl.delete(f"asset_id = '{asset_id}'")
            if face_tbl is not None:
                face_tbl.delete(f"asset_id = '{asset_id}'")
            if policy == "index_file":
                p = Path(file_path)
                if p.is_file():
                    p.unlink()
                s.delete(a)                     # 级联删 asset_tags/faces/annotation_suggestions
                action = "delete_index_file"
            else:
                action = "delete_index_only"
        s.add(AuditLog(operator=operator, action=action,
                       target_ids=json.dumps([asset_id]),
                       before_snapshot=json.dumps(before, ensure_ascii=False),
                       source="cli"))
        s.commit()
    return action