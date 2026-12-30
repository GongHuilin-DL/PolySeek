# app/modules/assets/repository.py
"""检索结果的元数据补全（hydration）。
编排层只传入融合后的排名条目（FusedHit）；本模块负责联 SQLite 元数据、
标签投影、片段目录与人脸目录，组装最终响应 item。
依赖方向：search 编排 → assets repository（单向），本模块不 import 任何检索实现。
"""
from dataclasses import asdict

from sqlalchemy import select

from app.infra.db import SessionLocal
from app.infra.models import Asset, AssetTag, Tag


def hydrate_hits(fused, segments_by_asset=None, browse=False, face_catalog=None):
    """
    fused:             list[FusedHit]，已按 per_asset_limit / top_k 裁剪排序
    segments_by_asset: {(node_id, asset_id): [Segment, ...]} 资产级匹配片段目录（分数降序）
    browse:            T-s 独立使用 → 按 created_at 倒序（浏览模式）
    face_catalog:      {(node_id, asset_id): [{face_id, bbox, timestamp, score}, ...]} F 通道人脸目录
    """
    ids = list({f.asset_id for f in fused})
    if not ids:
        return []
    # 分块 IN：召回上限已放宽到 10000，一次 IN 会撞 SQLite 变量上限（旧版 999）
    # 且 20 万资产库上极慢。分块只读，不改变水合结果（items 仍按 fused 顺序）。
    assets: dict = {}
    tagrows: list = []
    with SessionLocal() as s:
        for i in range(0, len(ids), 500):
            part = ids[i:i + 500]
            for a in s.execute(select(Asset).where(Asset.asset_id.in_(part))).scalars():
                assets[a.asset_id] = a
            tagrows += s.execute(select(AssetTag.asset_id, Tag.name)
                                 .join(Tag, Tag.tag_id == AssetTag.tag_id)
                                 .where(AssetTag.asset_id.in_(part))).all()
    tags: dict = {}
    for aid, name in tagrows:
        tags.setdefault(aid, []).append(name)

    items = []
    for f in fused:
        a = assets.get(f.asset_id)
        if a is None:                      # 元数据缺失 → 第 6 步对账兜底
            continue
        segs = (segments_by_asset or {}).get((f.node_id, f.asset_id))
        if not segs:
            segs = [f.segment] if f.segment else []
        faces = (face_catalog or {}).get((f.node_id, f.asset_id), [])
        items.append({
            "asset_id": f.asset_id, 
            "node_id": f.node_id, 
            "media_type": f.media_type,
            "file_path": a.file_path,      # ✅ 修复：从 Asset 对象 a 获取，而不是 f
            "score": round(f.segment.score, 4),  # ✅ 新增：提供原始相似度供前端显示
            "rrf_score": round(f.rrf_score, 6),
            "sources": [{"channel": x.channel, "rank": x.rank, "score": round(x.score, 4)}
                        for x in f.sources],
            "segment": asdict(f.segment) if f.segment else None,
            "matched_segment_count": len(segs),
            "matched_segments": [asdict(x) for x in segs if x is not None],
            "matched_face_count": len(faces),
            "matched_faces": faces,
            "face": ({"face_id": f.segment.face_id, "bbox": f.segment.bbox}
                     if f.segment and f.segment.face_id else None),
            "title": a.title, 
            "description": a.description, 
            "resolution": a.resolution,
            "has_mosaic": a.has_mosaic, 
            "tags": sorted(tags.get(f.asset_id, [])),
            "created_at": a.created_at, 
            "file_url": f"/api/assets/{f.asset_id}/raw",
        })
    if browse:                              # T-s 独立使用：按入库时间倒序浏览
        items.sort(key=lambda it: (it["created_at"] or "", it["asset_id"]), reverse=True)
    for r, it in enumerate(items, 1):
        it["rank"] = r
    return items