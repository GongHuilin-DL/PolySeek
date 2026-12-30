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

from sqlalchemy import select

from app.infra.lancedb_client import sql_lit, sync_projection
from app.infra.models import Asset, AssetTag, AuditLog, Tag

DELETE_POLICIES = ("soft", "index_only", "index_file")


def _snapshot(a: Asset) -> dict:
    return {"file_path": a.file_path, "media_type": a.media_type,
            "is_searchable": bool(a.is_searchable), "title": a.title}


def _sync_hidden_projection(session_factory, media_tbl, face_tbl,
                            asset_id: str, projection: dict, before: dict) -> None:
    """soft 隐藏：SQLite 与 LanceDB 标量投影必须一起翻牌。

    检索的 base_where 恒含 is_searchable = true，且 face 通道同样受该列约束；
    只改 SQLite 会让资产在 V/T-c/T-s/F 四通道中依然可见。
    投影同步失败时回滚 SQLite 隐藏状态，避免留下单向漂移。
    """
    synced = []
    for tbl in (media_tbl, face_tbl):
        if tbl is None or not hasattr(tbl, "to_lance"):
            continue          # 兼容测试替身 / 非 LanceDB 适配器
        try:
            sync_projection(tbl, asset_id, **projection)
            synced.append(tbl)
        except Exception:
            restored = dict(projection)
            restored["is_searchable"] = bool(before["is_searchable"])
            for done in synced:          # 已翻牌的表一并补偿回原值
                try:
                    sync_projection(done, asset_id, **restored)
                except Exception:
                    pass
            with session_factory() as s:
                a = s.get(Asset, asset_id)
                if a is not None:
                    a.is_searchable = bool(before["is_searchable"])
                s.commit()
            raise


def delete_asset(session_factory, media_tbl, asset_id: str, policy: str,
                 operator: str = "cli", face_tbl=None) -> str:
    if policy not in DELETE_POLICIES:
        raise ValueError(f"未知删除策略: {policy}")
    projection = None
    with session_factory() as s:
        a = s.get(Asset, asset_id)
        if a is None:
            raise KeyError(asset_id)
        before = _snapshot(a)
        file_path = a.file_path
        if policy == "soft":
            a.is_searchable = False
            action = "delete_soft"
            tags = list(s.execute(
                select(Tag.name).join(AssetTag, AssetTag.tag_id == Tag.tag_id)
                .where(AssetTag.asset_id == asset_id)).scalars().all())
            projection = dict(tags=tags, duration=a.duration,
                              has_mosaic=bool(a.has_mosaic), is_searchable=False)
        else:
            media_tbl.delete(f"asset_id = {sql_lit(asset_id)}")
            if face_tbl is not None:
                face_tbl.delete(f"asset_id = {sql_lit(asset_id)}")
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
    if projection is not None:
        _sync_hidden_projection(session_factory, media_tbl, face_tbl,
                                asset_id, projection, before)
    return action