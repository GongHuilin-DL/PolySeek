# app/modules/annotation/service.py
"""标注审核：AI 建议与人工确认分离。
proposed → approved（回写资产 + 同步投影）/ rejected。只有 approved 才影响检索。
"""
from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Callable

from sqlalchemy import select

from app.infra.models import AnnotationSuggestion, Asset, AssetTag, Tag
from app.infra.lancedb_client import sync_projection_all


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


class AnnotationService:
    def __init__(self, session_factory, propagator: Callable[[str], None] | None = None):
        self.session_factory = session_factory
        self._propagator = propagator      # callable(asset_id)，回写后同步索引投影

    # ---------- 建议 ----------
    def suggest(self, asset_id: str, kind: str, value: str, source: str = "ai") -> str:
        sid = str(uuid.uuid4())
        with self.session_factory() as s:
            s.add(AnnotationSuggestion(suggestion_id=sid, asset_id=asset_id, kind=kind,
                                       value=value, source=source, status="proposed"))
            s.commit()
        return sid

    def suggest_from_vlm(self, asset_id: str, vlm_result) -> list:
        ids = []
        if vlm_result.description:
            ids.append(self.suggest(asset_id, "description", vlm_result.description))
        for t in vlm_result.tags:
            ids.append(self.suggest(asset_id, "tag", t))
        return ids

    # ---------- 审核 ----------
    def approve(self, suggestion_id: str, reviewer: str = "human"):
        with self.session_factory() as s:
            sug = s.get(AnnotationSuggestion, suggestion_id)
            if sug is None:
                raise KeyError(suggestion_id)
            if sug.status != "proposed":
                raise ValueError(f"只能审核 proposed 状态，当前 {sug.status}")
            sug.status, sug.reviewer, sug.reviewed_at = "approved", reviewer, _now()
            asset_id, kind, value = sug.asset_id, sug.kind, sug.value
            if kind == "tag":
                self._apply_tag(s, asset_id, value)
            else:
                self._apply_description(s, asset_id, value)
            s.commit()
        if self._propagator:
            self._propagator(asset_id)

    def reject(self, suggestion_id: str, reviewer: str = "human"):
        with self.session_factory() as s:
            sug = s.get(AnnotationSuggestion, suggestion_id)
            if sug is None:
                raise KeyError(suggestion_id)
            if sug.status != "proposed":
                raise ValueError(f"只能审核 proposed 状态，当前 {sug.status}")
            sug.status, sug.reviewer, sug.reviewed_at = "rejected", reviewer, _now()
            s.commit()

    # ---------- 回写 ----------
    def _apply_tag(self, s, asset_id: str, tag_name: str):
        tag = s.execute(select(Tag).where(Tag.name == tag_name)).scalars().first()
        if tag is None:
            tag = Tag(tag_id=str(uuid.uuid4()), name=tag_name)
            s.add(tag)
            s.flush()
        exists = s.execute(select(AssetTag).where(AssetTag.asset_id == asset_id,
                                                  AssetTag.tag_id == tag.tag_id)).scalars().first()
        if exists is None:
            s.add(AssetTag(asset_id=asset_id, tag_id=tag.tag_id, source="ai"))

    def _apply_description(self, s, asset_id: str, value: str):
        a = s.get(Asset, asset_id)
        if a is not None:
            a.description = value


def build_index_propagator(session_factory, tbl, face_tbl=None):
    """回写后把最新 tags / is_searchable 等同步到 LanceDB 过滤投影。

    face_tbl 可选（默认 None = 原来的单表行为）；传入时同步 face_vectors，
    否则人脸通道的 is_searchable/tags 会与 SQLite 权威值漂移。
    注意：propagator 用**新 session** 读取，天然拿到触发器置位后的真实值。
    """
    def propagate(asset_id: str):
        with session_factory() as s:
            a = s.get(Asset, asset_id)
            if a is None:
                return
            tags = s.execute(select(Tag.name).join(AssetTag, AssetTag.tag_id == Tag.tag_id)
                             .where(AssetTag.asset_id == asset_id)).scalars().all()
            projection = dict(tags=list(tags), duration=a.duration,
                              has_mosaic=bool(a.has_mosaic),
                              is_searchable=bool(a.is_searchable))
        sync_projection_all(tbl, face_tbl, asset_id, **projection)
    return propagate