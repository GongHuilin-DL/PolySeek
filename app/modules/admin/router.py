# app/modules/admin/router.py
"""管理端 API：资产列表、策略化删除、标注审核、对账报告、人脸身份管理。

对账双模式（与 scripts/reconcile.py 共用 app/modules/admin/reconcile.py）：
  GET /api/admin/reconcile                 → health（默认，秒级，只逐资产 stat 核验 DB）
  GET /api/admin/reconcile?mode=coverage   → 链接感知全盘扫描（慢，追踪未入库积压）

语义分离：
  db_missing_file = 数据不一致（故障）
  fs_orphan       = 未入库积压（待办，不是错误）
"""
from __future__ import annotations

import logging
import time
import uuid as _uuid
from collections import defaultdict
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy import func, select

from app.core.config import settings
from app.infra.db import SessionLocal
from app.infra.lancedb_client import (
    connect, ensure_face_table, ensure_media_table, upsert_rows,
)
from app.infra.models import AnnotationSuggestion, Asset, AssetTag, Face, Tag
from app.modules.admin.reconcile import (
    build_fs_universe, build_summary, reconcile,
)
from app.modules.admin.service import delete_asset
from app.modules.annotation.service import AnnotationService, build_index_propagator
from app.modules.admin import tag_stats as tag_stats_mod
from app.modules.search.tag_expr import (
    TagExprError, compile_expr, describe, parse as parse_tag_expr)

router = APIRouter(prefix="/api/admin", tags=["admin"])
logger = logging.getLogger("admin")


# ---------- 依赖与工具 ----------
def get_annotation_service() -> AnnotationService:
    db = connect()
    media_tbl = ensure_media_table(db)
    face_tbl = ensure_face_table(db, settings.face_dim)
    return AnnotationService(
        SessionLocal, propagator=build_index_propagator(SessionLocal, media_tbl, face_tbl))


def _face_table():
    return ensure_face_table(connect(), settings.face_dim)


def _sql_in(values) -> str:
    """构造 LanceDB IN 列表（转义单引号）。"""
    return ", ".join("'" + str(v).replace("'", "''") + "'" for v in values)


def _chunks(seq, n=200):
    for i in range(0, len(seq), n):
        yield seq[i:i + n]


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
    status: Literal["proposed", "approved", "rejected"] | None = "proposed"
    reviewer: str | None
    created_at: str
    reviewed_at: str | None


class SuggestionListPaginated(BaseModel):
    items: list[SuggestionResponse]
    total: int
    page: int
    page_size: int


class ReconcileResponse(BaseModel):
    db_missing_file: list[dict]
    fs_orphan: list[str]                 # 已截断，全量计数见 summary
    islands: list[dict]
    summary: dict
    fs_orphan_by_dir: list[dict] = []
    fs_orphan_by_ext: list[dict] = []
    scan: dict | None = None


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
    """资产列表（服务端分页、过滤、排序）。标签批量查询，消除 N+1。"""
    with SessionLocal() as s:
        query = select(Asset)
        if media_type:
            query = query.where(Asset.media_type == media_type)
        if is_searchable is not None:
            query = query.where(Asset.is_searchable == is_searchable)
        if tag:
            tag_query = (select(AssetTag.asset_id)
                         .join(Tag, Tag.tag_id == AssetTag.tag_id)
                         .where(Tag.name == tag))
            query = query.where(Asset.asset_id.in_(tag_query))

        total = s.execute(select(func.count()).select_from(query.subquery())).scalar()

        sort_col = getattr(Asset, sort_by)
        query = query.order_by(sort_col.desc() if sort_order == "desc" else sort_col.asc())
        assets = s.execute(
            query.offset((page - 1) * page_size).limit(page_size)).scalars().all()

        tag_map: dict[str, list[str]] = defaultdict(list)
        ids = [a.asset_id for a in assets]
        if ids:
            for aid, name in s.execute(
                    select(AssetTag.asset_id, Tag.name)
                    .join(Tag, Tag.tag_id == AssetTag.tag_id)
                    .where(AssetTag.asset_id.in_(ids))).all():
                tag_map[aid].append(name)

        items = [AssetListResponse(
            asset_id=a.asset_id, node_id=a.node_id, media_type=a.media_type,
            file_path=a.file_path, title=a.title, description=a.description,
            is_searchable=bool(a.is_searchable), has_mosaic=bool(a.has_mosaic),
            tags=sorted(tag_map.get(a.asset_id, [])), created_at=a.created_at,
        ) for a in assets]
    return AssetListPaginated(items=items, total=total, page=page, page_size=page_size)


# ---------- 策略化删除 ----------
@router.delete("/assets/{asset_id}")
def delete_asset_endpoint(
    asset_id: str,
    policy: Literal["soft", "index_only", "index_file"] = "soft",
    operator: str = "cli",
):
    """soft 隐藏 / index_only 删索引保留文件 / index_file 删索引+文件+DB 行。"""
    db = connect()
    media_tbl = ensure_media_table(db)
    face_tbl = ensure_face_table(db, settings.face_dim)
    try:
        action = delete_asset(SessionLocal, media_tbl, asset_id, policy, operator, face_tbl)
        return {"status": "ok", "action": action, "asset_id": asset_id}
    except KeyError:
        raise HTTPException(404, detail=f"Asset {asset_id} not found")
    except ValueError as e:
        raise HTTPException(400, detail=str(e))


# ---------- 标注审核 ----------
@router.get("/suggestions", response_model=SuggestionListPaginated)
def list_suggestions(
    status: Literal["proposed", "approved", "rejected"] | None = "proposed",
    asset_id: str | None = None,
    kind: Literal["description", "tag"] | None = None,
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
):
    with SessionLocal() as s:
        query = select(AnnotationSuggestion)
        if status:
            query = query.where(AnnotationSuggestion.status == status)
        if asset_id:
            query = query.where(AnnotationSuggestion.asset_id == asset_id)
        if kind:
            query = query.where(AnnotationSuggestion.kind == kind)

        total = s.execute(select(func.count()).select_from(query.subquery())).scalar()
        query = query.order_by(AnnotationSuggestion.created_at.desc())
        rows = s.execute(
            query.offset((page - 1) * page_size).limit(page_size)).scalars().all()

        items = [SuggestionResponse(
            suggestion_id=x.suggestion_id, asset_id=x.asset_id, kind=x.kind,
            value=x.value, source=x.source, status=x.status, reviewer=x.reviewer,
            created_at=x.created_at, reviewed_at=x.reviewed_at,
        ) for x in rows]
    return SuggestionListPaginated(items=items, total=total, page=page, page_size=page_size)


@router.post("/suggestions/{suggestion_id}/approve")
def approve_suggestion(suggestion_id: str, reviewer: str = "human",
                       ann: AnnotationService = Depends(get_annotation_service)):
    try:
        ann.approve(suggestion_id, reviewer)
        return {"status": "ok", "suggestion_id": suggestion_id, "action": "approved"}
    except KeyError:
        raise HTTPException(404, detail=f"Suggestion {suggestion_id} not found")
    except ValueError as e:
        raise HTTPException(400, detail=str(e))


@router.post("/suggestions/{suggestion_id}/reject")
def reject_suggestion(suggestion_id: str, reviewer: str = "human",
                      ann: AnnotationService = Depends(get_annotation_service)):
    try:
        ann.reject(suggestion_id, reviewer)
        return {"status": "ok", "suggestion_id": suggestion_id, "action": "rejected"}
    except KeyError:
        raise HTTPException(404, detail=f"Suggestion {suggestion_id} not found")
    except ValueError as e:
        raise HTTPException(400, detail=str(e))


# ---------- 对账报告 ----------
@router.get("/reconcile", response_model=ReconcileResponse)
def reconcile_report(
    mode: Literal["health", "coverage"] = Query(
        "health", description="health=只核验DB(秒级) / coverage=全盘扫描(慢)"),
    follow_links: bool = Query(True, description="是否进入目录符号链接 / junction"),
    max_depth: int = Query(40, ge=0, le=200),
    stat_check: bool = Query(True, description="逐资产 stat 权威判定文件是否存在"),
    orphan_limit: int = Query(200, ge=0, le=10000,
                              description="响应最多返回多少条孤儿路径；全量走脚本导 CSV"),
    aggregate_depth: int = Query(4, ge=1, le=8),
    root: list[str] | None = Query(default=None, description="额外扫描根，可重复"),
    exclude_dir: list[str] | None = Query(default=None, description="排除目录名，可重复"),
):
    """对账报告。

    db_missing_file → 逐资产 stat 判定，免疫扫描范围 / 目录链接问题
    fs_orphan       → 仅 coverage 模式计算，表示"该入库但还没入库"
    """
    t0 = time.perf_counter()
    roots = [Path(r) for r in (root or [])] or [settings.samples_dir]
    print(f"[reconcile] ▶ mode={mode} follow_links={follow_links} "
          f"roots={[str(r) for r in roots]}", flush=True)

    try:
        with SessionLocal() as s:
            db_assets = [
                {"asset_id": a.asset_id, "file_path": a.file_path,
                 "is_searchable": bool(a.is_searchable), "media_type": a.media_type}
                for a in s.execute(select(Asset)).scalars().all()
            ]

        fs_files, scan = build_fs_universe(
            db_assets, roots, mode=mode,
            follow_links=follow_links, max_depth=max_depth,
            do_stat=stat_check, data_dir=settings.data_dir,
            exclude_dirs=set(exclude_dir) if exclude_dir else None)

        result = reconcile(db_assets, fs_files,
                           orphan_limit=orphan_limit, aggregate_depth=aggregate_depth)

        coverage_checked = scan.get("coverage_checked", mode == "coverage")
        summary = build_summary(result, db_assets, fs_files,
                                coverage_checked=coverage_checked)
        summary.update({
            "mode": mode,
            "n_scanned": scan.get("n_scanned", 0),
            "n_db_existing": scan.get("n_db_existing", 0),
            "n_external": (scan.get("external") or {}).get("n_external", 0),
            "n_dir_links": len(scan.get("dir_links") or []),
            "follow_links": follow_links,
            "stat_check": stat_check,
        })

        resp = ReconcileResponse(
            db_missing_file=result["db_missing_file"],
            fs_orphan=result["fs_orphan"],
            islands=result["islands"],
            summary=summary,
            fs_orphan_by_dir=result.get("fs_orphan_by_dir") or [],
            fs_orphan_by_ext=result.get("fs_orphan_by_ext") or [],
            scan=scan,
        )
        print(f"[reconcile] ✔ {time.perf_counter() - t0:.1f}s "
              f"db={summary['total_db_assets']} "
              f"missing={summary['db_missing_file_count']} "
              f"backlog={summary.get('fs_orphan_count')} "
              f"scanned={summary['n_scanned']}", flush=True)
        return resp

    except Exception as e:
        import traceback
        tb = traceback.format_exc()
        print(f"[reconcile] ✗ 内部错误:\n{tb}", flush=True)
        raise HTTPException(500, detail={"error": f"{type(e).__name__}: {e}",
                                         "traceback": tb})


# ---------- 标签参考 / 标签表达式 ----------
def _node_rule_overlay() -> dict:
    """规则化节点标签视图：登记值 + 正则命中 - 白名单。

    任何异常都退回原「只读 node_tags.json」语义，绝不让标签统计端点 500。
    """
    try:
        from app.modules.admin import node_tag_rules as ntr
        v = ntr.view()
        return {"node_tags": v["node_tags"], "node_tag_rules": v}
    except Exception as e:
        return {"node_tags": tag_stats_mod.read_node_tags(),
                "node_tag_rules": {"enabled": False,
                                   "error": f"{type(e).__name__}: {e}",
                                   "patterns": [], "whitelist": [], "whitelist_keys": [],
                                   "node_tags": tag_stats_mod.read_node_tags()}}


@router.get("/tag-stats")
def get_tag_stats():
    """读取离线统计文件；未生成时给出可执行提示，不抛 500。"""
    data = tag_stats_mod.read_stats()
    if data is None:
        # node_tags.json 由 ingest_all --tags 独立维护，可能先于统计文件存在；
        # 此时也必须返回，否则 UI「显示节点信息」开关在生成统计前完全失效。
        return {"available": False,
                "node_tags": tag_stats_mod.read_node_tags(),
                **_node_rule_overlay(),
                "hint": "尚未生成标签统计：运行 python scripts/tag_stats.py 或点页面「扫描标签」"}
    # 统计文件可能是规则启用前生成的，用实时视图叠加，保证开关与规则即刻生效
    return {"available": True, **data, **_node_rule_overlay()}


class NodeTagRulesRequest(BaseModel):
    enabled: bool = True
    patterns: list[str] = []
    whitelist: list[str] = []
    reset: bool = False


@router.get("/node-tag-rules")
def get_node_tag_rules():
    """只读：当前规则、白名单、规则命中的节点标签与保护明细。"""
    try:
        return _node_rule_overlay()["node_tag_rules"]
    except Exception as e:
        raise HTTPException(500, detail={"error": f"{type(e).__name__}: {e}"})


@router.post("/node-tag-rules")
def save_node_tag_rules(body: NodeTagRulesRequest):
    """保存命名规则 / 白名单（只写 node_tag_rules.json）；非法正则 400 且不落盘。"""
    from app.modules.admin.node_tag_rules import NodeTagRuleError, save_rules
    try:
        v = save_rules(enabled=body.enabled, patterns=body.patterns,
                       whitelist=body.whitelist, reset=body.reset)
    except NodeTagRuleError as e:
        raise HTTPException(400, detail={"code": "invalid_node_tag_rule", "detail": str(e)})
    except OSError as e:
        raise HTTPException(500, detail={"error": f"规则文件写入失败: {type(e).__name__}: {e}"})
    return {"status": "ok", "path": str(settings.data_dir / "node_tag_rules.json"),
            "node_tags": v["node_tags"], "node_tag_rules": v}


@router.post("/tag-stats/refresh")
def refresh_tag_stats(include_lance: bool = Query(False)):
    """页面触发离线重扫并持久化；只读数据库，仅写 tag_stats.json。

    include_lance=True 会扫描两表 tags 投影列做一致性核对，大库较慢，默认关闭。
    """
    try:
        r = tag_stats_mod.refresh(include_lance=include_lance)
    except Exception as e:
        raise HTTPException(500, detail={"error": f"{type(e).__name__}: {e}"})
    return {"status": "ok", "path": r["path"], **r["stats"]}


@router.get("/tag-expr/validate")
def validate_tag_expr(expr: str = Query("", max_length=2000)):
    """只读校验标签表达式，返回标签清单与谓词摘要，供 UI 即时反馈。"""
    try:
        node = parse_tag_expr(expr)
    except TagExprError as e:
        raise HTTPException(400, detail={"code": "invalid_tag_expr", "detail": str(e)})
    return {"valid": True, **describe(node), "predicate": compile_expr(node)}


# ---------- 人脸身份 ----------
class PersonMergeRequest(BaseModel):
    target: str
    sources: list[str]


class PersonSplitRequest(BaseModel):
    person_id: str
    face_ids: list[str]


def _read_face_rows(columns: list[str], where: str | None = None) -> list[dict]:
    """只读必要列，避免把 512 维向量整表拉进内存。"""
    tbl = _face_table()
    try:
        return tbl.to_lance().to_table(columns=columns, filter=where).to_pylist()
    except Exception:
        return tbl.to_lance().to_table(filter=where).to_pylist()


@router.get("/persons")
def list_persons():
    """已聚类人脸（含 bbox），关联 Asset 拿预览路径。"""
    rows = _read_face_rows(["vector_id", "asset_id", "person_id", "bbox"])
    with SessionLocal() as s:
        paths = dict(s.execute(select(Asset.asset_id, Asset.file_path)).all())

    persons: dict = {}
    for r in rows:
        pid = r.get("person_id")
        if not pid:
            continue
        aid = r.get("asset_id")
        p = persons.setdefault(pid, {"person_id": pid, "face_count": 0, "faces": []})
        p["face_count"] += 1
        p["faces"].append({"face_id": r.get("vector_id"), "asset_id": aid,
                           "file_path": paths.get(aid), "bbox": r.get("bbox")})
    return sorted(persons.values(), key=lambda x: -x["face_count"])


def _bulk_update_person_ids(updates: dict) -> int:
    """updates: {vector_id: new_person_id}。只重写受影响行，分块控内存。"""
    if not updates:
        return 0
    tbl = _face_table()
    changed = 0
    for chunk in _chunks(list(updates), 200):
        rows = tbl.to_lance().to_table(
            filter=f"vector_id IN ({_sql_in(chunk)})").to_pylist()
        if not rows:
            continue
        for r in rows:
            r["person_id"] = updates[r["vector_id"]]
        upsert_rows(tbl, rows)
        changed += len(rows)

    with SessionLocal() as s:
        for fid, pid in updates.items():
            f = s.get(Face, fid)
            if f is not None:
                f.person_id = pid
        s.commit()
    return changed


@router.post("/persons/merge")
def merge_persons(req: PersonMergeRequest):
    """合并身份：将 sources 里所有人脸归入 target。"""
    if req.target in req.sources:
        return {"status": "error", "detail": "target 不能出现在 sources 里"}
    if not req.sources:
        return {"status": "error", "detail": "sources 不能为空"}

    try:
        rows = _read_face_rows(["vector_id", "person_id"],
                               f"person_id IN ({_sql_in(req.sources)})")
    except Exception as e:
        return {"status": "error",
                "detail": f"读取人脸失败（person_id 列可能缺失，先跑 fix_faces_schema.py）: {e}"}
    if not rows:
        return {"status": "error", "detail": "sources 里没有任何人脸向量"}

    n = _bulk_update_person_ids({r["vector_id"]: req.target
                                 for r in rows if r.get("vector_id")})
    return {"status": "ok", "merged_faces": n, "target": req.target,
            "sources_absorbed": req.sources}


@router.post("/persons/split")
def split_person(req: PersonSplitRequest):
    """拆分身份：只允许拆出确实属于该身份的人脸，避免误改其它身份。"""
    if not req.face_ids:
        return {"status": "error", "detail": "face_ids 不能为空"}

    rows = _read_face_rows(["vector_id", "person_id"],
                           f"vector_id IN ({_sql_in(req.face_ids)})")
    owned = [r["vector_id"] for r in rows
             if r.get("person_id") == req.person_id and r.get("vector_id")]
    ignored = sorted(set(req.face_ids) - set(owned))
    if not owned:
        return {"status": "error",
                "detail": f"指定人脸都不属于 {req.person_id}",
                "ignored_faces": ignored}

    new_pid = f"person_{_uuid.uuid4().hex[:8]}"
    n = _bulk_update_person_ids({fid: new_pid for fid in owned})
    return {"status": "ok", "moved_faces": n, "from": req.person_id,
            "new_person_id": new_pid, "ignored_faces": ignored}