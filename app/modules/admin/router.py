# app/modules/admin/router.py
"""管理端 API：资产列表、策略化删除、标注审核、对账报告。"""
from __future__ import annotations

from pathlib import Path
from typing import Literal
import pandas as pd

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy import func, select

from app.core.config import settings
from app.infra.db import SessionLocal
from app.infra.lancedb_client import connect, ensure_face_table, ensure_media_table
from app.infra.models import AnnotationSuggestion, Asset, AssetTag, Face, Tag
from app.modules.admin.reconcile import reconcile
from app.modules.admin.service import DELETE_POLICIES, delete_asset
from app.modules.annotation.service import AnnotationService, build_index_propagator



router = APIRouter(prefix="/api/admin", tags=["admin"])


# ---------- 依赖注入 ----------
def get_annotation_service() -> AnnotationService:
    db = connect()
    media_tbl = ensure_media_table(db)
    propagator = build_index_propagator(SessionLocal, media_tbl)
    return AnnotationService(SessionLocal, propagator=propagator)


# ---------- 数据模型 ----------
class AssetListResponse(BaseModel):
    asset_id: str
    node_id: str
    media_type: str
    file_path: str
    title: str | None
    description: str | None
    is_searchable: bool
    has_mosaic: bool
    tags: list[str]
    created_at: str


class AssetListPaginated(BaseModel):
    items: list[AssetListResponse]
    total: int
    page: int
    page_size: int


class SuggestionResponse(BaseModel):
    suggestion_id: str
    asset_id: str
    kind: Literal["description", "tag"]
    value: str
    source: str
    # status: Literal["proposed", "approved", "rejected"]
    status: Literal["proposed", "approved", "rejected"] | None = "proposed"
    reviewer: str | None
    created_at: str
    reviewed_at: str | None


class ReconcileResponse(BaseModel):
    db_missing_file: list[dict]
    fs_orphan: list[str]
    islands: list[dict]
    summary: dict


# ---------- 资产列表 ----------
@router.get("/assets", response_model=AssetListPaginated)
def list_assets(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    media_type: str | None = None,
    is_searchable: bool | None = None,
    tag: str | None = None,
    sort_by: Literal["created_at", "asset_id"] = "created_at",
    sort_order: Literal["asc", "desc"] = "desc",
):
    """资产列表（分页、过滤、排序）。"""
    with SessionLocal() as s:
        # 基础查询
        query = select(Asset)

        # 过滤
        if media_type:
            query = query.where(Asset.media_type == media_type)
        if is_searchable is not None:
            query = query.where(Asset.is_searchable == is_searchable)
        if tag:
            # 子查询：找出包含指定标签的 asset_id
            tag_query = (
                select(AssetTag.asset_id)
                .join(Tag, Tag.tag_id == AssetTag.tag_id)
                .where(Tag.name == tag)
            )
            query = query.where(Asset.asset_id.in_(tag_query))

        # 总数
        total = s.execute(select(func.count()).select_from(query.subquery())).scalar()

        # 排序
        sort_col = getattr(Asset, sort_by)
        if sort_order == "desc":
            query = query.order_by(sort_col.desc())
        else:
            query = query.order_by(sort_col.asc())

        # 分页
        offset = (page - 1) * page_size
        query = query.offset(offset).limit(page_size)

        assets = s.execute(query).scalars().all()

        # 查询每个资产的标签
        items = []
        for a in assets:
            tags = s.execute(
                select(Tag.name)
                .join(AssetTag, AssetTag.tag_id == Tag.tag_id)
                .where(AssetTag.asset_id == a.asset_id)
            ).scalars().all()

            items.append(
                AssetListResponse(
                    asset_id=a.asset_id,
                    node_id=a.node_id,
                    media_type=a.media_type,
                    file_path=a.file_path,
                    title=a.title,
                    description=a.description,
                    is_searchable=bool(a.is_searchable),
                    has_mosaic=bool(a.has_mosaic),
                    tags=sorted(tags),
                    created_at=a.created_at,
                )
            )

    return AssetListPaginated(items=items, total=total, page=page, page_size=page_size)


# ---------- 策略化删除 ----------
@router.delete("/assets/{asset_id}")
def delete_asset_endpoint(
    asset_id: str,
    policy: Literal["soft", "index_only", "index_file"] = "soft",
    operator: str = "cli",
):
    """策略化删除资产。
    - soft: 隐藏（is_searchable=False），文件/索引/DB 全保留
    - index_only: 删向量+人脸索引，保留文件与 DB 行
    - index_file: 删向量+人脸索引 + 删文件 + 硬删 DB 行
    """
    db = connect()
    media_tbl = ensure_media_table(db)
    face_tbl = ensure_face_table(db)

    try:
        action = delete_asset(SessionLocal, media_tbl, asset_id, policy, operator, face_tbl)
        return {"status": "ok", "action": action, "asset_id": asset_id}
    except KeyError:
        raise HTTPException(status_code=404, detail=f"Asset {asset_id} not found")
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


# ---------- 标注审核工作台 ----------
class SuggestionListPaginated(BaseModel):
    items: list[SuggestionResponse]
    total: int
    page: int
    page_size: int

@router.get("/suggestions", response_model=SuggestionListPaginated)
def list_suggestions(
    status: Literal["proposed", "approved", "rejected"] | None = "proposed",
    asset_id: str | None = None,
    kind: Literal["description", "tag"] | None = None,
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
):
    """列出标注建议（服务端分页，避免大数据量卡死前端）。"""
    with SessionLocal() as s:
        query = select(AnnotationSuggestion)
        if status:
            query = query.where(AnnotationSuggestion.status == status)
        if asset_id:
            query = query.where(AnnotationSuggestion.asset_id == asset_id)
        if kind:
            query = query.where(AnnotationSuggestion.kind == kind)
            
        # 计算总数
        total = s.execute(select(func.count()).select_from(query.subquery())).scalar()
        
        # 排序与分页
        query = query.order_by(AnnotationSuggestion.created_at.desc())
        offset = (page - 1) * page_size
        suggestions = s.execute(query.offset(offset).limit(page_size)).scalars().all()
        
        items = [
            SuggestionResponse(
                suggestion_id=sug.suggestion_id, asset_id=sug.asset_id,
                kind=sug.kind, value=sug.value, source=sug.source,
                status=sug.status, reviewer=sug.reviewer,
                created_at=sug.created_at, reviewed_at=sug.reviewed_at,
            ) for sug in suggestions
        ]
        
    return SuggestionListPaginated(items=items, total=total, page=page, page_size=page_size)
@router.post("/suggestions/{suggestion_id}/approve")
def approve_suggestion(
    suggestion_id: str,
    reviewer: str = "human",
    ann: AnnotationService = Depends(get_annotation_service),
):
    """批准标注建议（回写资产 + 同步投影）。"""
    try:
        ann.approve(suggestion_id, reviewer)
        return {"status": "ok", "suggestion_id": suggestion_id, "action": "approved"}
    except KeyError:
        raise HTTPException(status_code=404, detail=f"Suggestion {suggestion_id} not found")
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.post("/suggestions/{suggestion_id}/reject")
def reject_suggestion(
    suggestion_id: str,
    reviewer: str = "human",
    ann: AnnotationService = Depends(get_annotation_service),
):
    """拒绝标注建议。"""
    try:
        ann.reject(suggestion_id, reviewer)
        return {"status": "ok", "suggestion_id": suggestion_id, "action": "rejected"}
    except KeyError:
        raise HTTPException(status_code=404, detail=f"Suggestion {suggestion_id} not found")
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


# ---------- 对账报告 ----------
@router.get("/reconcile", response_model=ReconcileResponse)
def reconcile_report():
    """目录-数据库对账报告。
    返回三类差异：
    - db_missing_file: DB 有记录但文件不存在
    - fs_orphan: 文件存在但 DB 无记录
    - islands: is_searchable=False 的孤岛资产
    """
    MEDIA_EXT = {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".mp4", ".mov", ".avi", ".mkv"}

    with SessionLocal() as s:
        db_assets = [
            {
                "asset_id": a.asset_id,
                "file_path": a.file_path,
                "is_searchable": bool(a.is_searchable),
                "media_type": a.media_type,
            }
            for a in s.execute(select(Asset)).scalars().all()
        ]

    fs_files = {
        p.resolve().as_posix()
        for p in settings.data_dir.rglob("*")
        if p.is_file() and p.suffix.lower() in MEDIA_EXT
    }

    result = reconcile(db_assets, fs_files)

    summary = {
        "total_db_assets": len(db_assets),
        "total_fs_files": len(fs_files),
        "db_missing_file_count": len(result["db_missing_file"]),
        "fs_orphan_count": len(result["fs_orphan"]),
        "islands_count": len(result["islands"]),
    }

    return ReconcileResponse(
        db_missing_file=result["db_missing_file"],
        fs_orphan=result["fs_orphan"],
        islands=result["islands"],
        summary=summary,
    )

# 在文件末尾添加

# ---------- 人脸身份管理 ----------
class PersonResponse(BaseModel):
    person_id: str
    face_count: int
    face_ids: list[str]

@router.get("/persons")
def list_persons():
    """从 LanceDB face_vectors 读取已聚类人脸（含 bbox），关联 Asset 拿预览路径。"""
    import pandas as pd
    from sqlalchemy import select
    from app.infra.db import SessionLocal
    from app.infra.models import Asset
    from app.infra.lancedb_client import connect, ensure_face_table

    tbl = ensure_face_table(connect())
    df = tbl.to_pandas()

    def _v(row, col):
        x = row.get(col)
        return None if x is None or pd.isna(x) else x

    rows = df[df["person_id"].notna()] if "person_id" in df.columns else df.iloc[0:0]

    with SessionLocal() as s:
        paths = {a.asset_id: a.file_path for a in s.execute(select(Asset)).scalars()}

    persons = {}
    for _, row in rows.iterrows():
        pid = _v(row, "person_id")
        if pid is None:
            continue
        fid = _v(row, "vector_id") or _v(row, "face_id")
        aid = _v(row, "asset_id")
        p = persons.setdefault(pid, {"person_id": pid, "face_count": 0, "faces": []})
        p["face_count"] += 1
        p["faces"].append({
            "face_id": fid,
            "asset_id": aid,
            "file_path": paths.get(aid),
            "bbox": _v(row, "bbox"),
        })
    return sorted(persons.values(), key=lambda x: -x["face_count"])
    

@router.post("/persons/{person_id}/split")
def split_person(person_id: str, face_ids: list[str]):
    """从身份中拆分出指定的人脸，形成新身份。"""
    if not face_ids:
        raise HTTPException(status_code=400, detail="至少需要 1 个人脸才能拆分")
    
    import uuid
    new_person_id = f"person_{uuid.uuid4().hex[:8]}"
    
    with SessionLocal() as s:
        # 将指定人脸的 person_id 改为新的 person_id
        for fid in face_ids:
            face = s.get(Face, fid)
            if face is not None and face.person_id == person_id:
                face.person_id = new_person_id
        s.commit()
    
    return {
        "status": "ok",
        "original_person_id": person_id,
        "split_face_ids": face_ids,
        "new_person_id": new_person_id,
    }

# ============ 身份合并 / 拆分 ============
import uuid as _uuid
from pydantic import BaseModel as _BaseModel


class PersonMergeRequest(_BaseModel):
    target: str                # 保留的 person_id
    sources: list[str]         # 要合并进 target 的 person_id 列表


class PersonSplitRequest(_BaseModel):
    person_id: str             # 要拆分的身份
    face_ids: list[str]        # 要拆出去的 face_id 列表


def _bulk_update_person_ids(updates: dict) -> int:
    """updates: {face_id(vector_id): new_person_id}，同时更新 LanceDB + SQLite。
    返回实际修改的行数。"""
    from app.infra.lancedb_client import connect, ensure_face_table, upsert_rows
    from app.infra.db import SessionLocal
    from app.infra.models import Face

    tbl = ensure_face_table(connect())
    rows = tbl.to_lance().to_table().to_pylist()
    changed = 0
    for r in rows:
        if r["vector_id"] in updates:
            r["person_id"] = updates[r["vector_id"]]
            changed += 1
    if changed:
        upsert_rows(tbl, rows)

    with SessionLocal() as s:
        for face_id, new_pid in updates.items():
            face = s.get(Face, face_id)
            if face is not None:
                face.person_id = new_pid
        s.commit()
    return changed


@router.post("/persons/merge")
def merge_persons(req: PersonMergeRequest):
    """合并身份：将 sources 里所有人脸归入 target。"""
    if req.target in req.sources:
        return {"status": "error", "detail": "target 不能出现在 sources 里"}
    if not req.sources:
        return {"status": "error", "detail": "sources 不能为空"}

    tbl = ensure_face_table(connect())
    df = tbl.to_pandas()
    df = df[df["person_id"].isin(req.sources)]
    if df.empty:
        return {"status": "error", "detail": "sources 里没有任何人脸向量"}

    updates = {row["vector_id"]: req.target for _, row in df.iterrows()}
    n = _bulk_update_person_ids(updates)
    return {"status": "ok", "merged_faces": n, "target": req.target,
            "sources_absorbed": req.sources}


@router.post("/persons/split")
def split_person(req: PersonSplitRequest):
    """拆分身份：将指定 face_ids 从 person_id 拆出为新身份。"""
    if not req.face_ids:
        return {"status": "error", "detail": "face_ids 不能为空"}

    new_pid = f"person_{_uuid.uuid4().hex[:8]}"
    updates = {fid: new_pid for fid in req.face_ids}
    n = _bulk_update_person_ids(updates)
    return {"status": "ok", "moved_faces": n, "from": req.person_id,
            "new_person_id": new_pid}