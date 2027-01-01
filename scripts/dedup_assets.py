# scripts/dedup_assets.py
"""合并重复资产：resolve 后指向同一真实文件的记录只保留一条。
保留优先级：有向量 > 有 file_hash > 创建最早。
删除其余资产及其标签/人脸/建议/LanceDB 向量行。**不动磁盘文件**。
用法:
  python scripts/dedup_assets.py
  python scripts/dedup_assets.py --apply
"""
import sys
import os
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import argparse
from collections import Counter, defaultdict
from sqlalchemy import select

from app.core import graceful_exit as graceful
from app.infra.db import SessionLocal
from app.infra.lancedb_client import (
    connect, ensure_face_table, ensure_media_table,
    purge_vectors_for_assets, restore_purged_vectors,
)
from app.infra.models import (AnnotationSuggestion, Asset, AssetRelation,
                             AssetTag, Face)


def merge_asset_metadata(s, keep_id: str, rest_ids: list[str]) -> dict:
    """把被合并掉的重复资产上的标注成果迁移到保留资产，再随 rest 一起删记录。

    ★ 数据保全修复：旧逻辑保留「有向量 > 有 file_hash > 创建最早」的一条，
    直接级联删掉其余资产的 asset_tags / annotation_suggestions / faces /
    asset_relations。但重复资产常是「未走完入库流程」的标注成果载体——
    已批准的标签、描述建议、人脸身份、关系可能全在被删的那条上，删完不可恢复。

    迁移范围（只搬与向量行不绑定的元数据）：
      * asset_tags        → keep 已有同 tag_id 则跳过，否则原样插入（source/confidence 保留）
      * annotation_suggestions → 直接改 asset_id（suggestion_id 主键独立，无冲突）
      * asset_relations   → from_id / to_id 中的 rest 改指向 keep；
        跳过会产生自环或与已有主键冲突的记录（由 CASCADE 清理）
      * faces             → 不迁移：face_id 即 vector_id，对应将被删除的
        face_vectors 行，迁到 keep 反而制造 SQLite/Lance 不一致
    """
    rest = set(rest_ids)
    stat = {"tags": 0, "suggestions": 0, "relations": 0, "relations_skipped": 0}
    if not rest:
        return stat
    # --- asset_tags ---
    keep_tags = set(s.execute(
        select(AssetTag.tag_id).where(AssetTag.asset_id == keep_id)).scalars().all())
    for link in s.execute(select(AssetTag).where(AssetTag.asset_id.in_(rest))).scalars().all():
        if link.tag_id in keep_tags:
            s.delete(link)                 # 重复关联，随 rest 清理
            continue
        s.add(AssetTag(asset_id=keep_id, tag_id=link.tag_id,
                       source=link.source, confidence=link.confidence))
        keep_tags.add(link.tag_id)
        stat["tags"] += 1
    s.flush()
    # --- annotation_suggestions（主键独立，直接重定向） ---
    for sg in s.execute(select(AnnotationSuggestion).where(
            AnnotationSuggestion.asset_id.in_(rest))).scalars().all():
        sg.asset_id = keep_id
        stat["suggestions"] += 1
    # --- asset_relations（先删后插 + flush，避免主键冲突/ORM 顺序问题） ---
    from sqlalchemy import or_
    rels = s.execute(select(AssetRelation).where(
        or_(AssetRelation.from_id.in_(rest), AssetRelation.to_id.in_(rest)))).scalars().all()
    existing = {(r.from_id, r.to_id, r.relation_type)
                for r in s.execute(select(AssetRelation)).scalars().all()}
    planned = []
    for r in rels:
        nf = keep_id if r.from_id in rest else r.from_id
        nt = keep_id if r.to_id in rest else r.to_id
        key = (nf, nt, r.relation_type)
        if nf == nt or key in existing:
            stat["relations_skipped"] += 1
        else:
            planned.append(key)
            existing.add(key)
        s.delete(r)
    s.flush()
    for nf, nt, kind in planned:
        s.add(AssetRelation(from_id=nf, to_id=nt, relation_type=kind))
        stat["relations"] += 1
    return stat


def norm(p: str) -> str:
    try:
        return os.path.normcase(str(Path(p).resolve()))
    except Exception:
        return os.path.normcase(p or "")


def main():
    with graceful.script_guard():
        _run()


def _run():
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args()

    db = connect()
    tbl = ensure_media_table(db)
    ftbl = ensure_face_table(db)
    # 只读 asset_id 一列做计数，避免把 768 维向量整表读入 pandas（大库内存爆）
    vec = Counter(r["asset_id"] for r in
                  tbl.to_lance().to_table(columns=["asset_id"]).to_pylist())

    with SessionLocal() as s:
        assets = list(s.execute(select(Asset)).scalars().all())
        groups = defaultdict(list)
        for a in assets:
            groups[norm(a.file_path)].append(a)

        dups = {k: v for k, v in groups.items() if len(v) > 1}
        print(f"资产总数 {len(assets)} | 唯一文件 {len(groups)} | 重复组 {len(dups)}")

        to_delete = []
        merge_plan: list[tuple[str, list[str]]] = []
        for k, group in dups.items():
            group.sort(key=lambda a: (vec.get(a.asset_id, 0) > 0,
                                      bool(a.file_hash),
                                      a.created_at or ""), reverse=True)
            keep, rest = group[0], group[1:]
            print(f"\n{Path(k).name}")
            print(f"  保留 {keep.asset_id[:8]} vec={vec.get(keep.asset_id, 0):3d} "
                  f"hash={'Y' if keep.file_hash else 'N'} {keep.file_path}")
            rest_ids = []
            for a in rest:
                print(f"  删除 {a.asset_id[:8]} vec={vec.get(a.asset_id, 0):3d} "
                      f"hash={'Y' if a.file_hash else 'N'} {a.file_path}")
                to_delete.append(a.asset_id)
                rest_ids.append(a.asset_id)
            merge_plan.append((keep.asset_id, rest_ids))

        no_vec = [a for a in assets if vec.get(a.asset_id, 0) == 0]
        print(f"\n无向量资产 {len(no_vec)}（交给 probe_media.py 体检）")

        if not args.apply:
            print(f"\n（预览）将删除 {len(to_delete)} 条重复资产，加 --apply 执行")
            return

        # ① 先合并标注成果：标签/建议/关系从待删资产迁到保留资产，避免丢数据
        merged = {"tags": 0, "suggestions": 0, "relations": 0, "relations_skipped": 0}
        for keep_id, rest_ids in merge_plan:
            m = merge_asset_metadata(s, keep_id, rest_ids)
            for k in merged:
                merged[k] += m[k]
        print(f"\n标注迁移: 标签 {merged['tags']}, 建议 {merged['suggestions']}, "
              f"关系 {merged['relations']}（跳过 {merged['relations_skipped']}）")

        # ② 一致性协议：备份 → 删两张表向量 → SQLite 级联删除并 commit → 失败补偿写回
        backup = purge_vectors_for_assets((tbl, ftbl), to_delete)
        for aid in to_delete:
            s.query(AssetTag).filter(AssetTag.asset_id == aid).delete()
            s.query(Face).filter(Face.asset_id == aid).delete()
            s.query(AnnotationSuggestion).filter(AnnotationSuggestion.asset_id == aid).delete()
            a = s.get(Asset, aid)
            if a is not None:
                s.delete(a)
        try:
            s.commit()
        except Exception:
            restore_purged_vectors(backup)
            raise

        # ③ commit 后同步保留资产的投影（迁移标签会触发 is_searchable 置 1）
        from app.infra.lancedb_client import sync_projections_all
        from app.infra.models import Tag
        keep_ids = [kid for kid, _r in merge_plan]
        updates = {}
        for kid in keep_ids:
            a = s.get(Asset, kid)
            if a is None:
                continue
            s.refresh(a)
            names = list(s.execute(
                select(Tag.name).join(AssetTag, AssetTag.tag_id == Tag.tag_id)
                .where(AssetTag.asset_id == kid)).scalars().all())
            updates[kid] = {"tags": names, "duration": a.duration,
                            "has_mosaic": bool(a.has_mosaic),
                            "is_searchable": bool(a.is_searchable)}
        try:
            n = sync_projections_all(tbl, ftbl, updates)
            print(f"  保留资产投影同步 {n} 行")
        except Exception as e:
            print(f"  [WARN] 投影同步失败（可用 scripts/resync_projection.py --apply 修复）: {e}")

    for t in (tbl, ftbl):
        if t is None:
            continue
        try:
            t.optimize()
        except Exception:
            pass
    print(f"\n✓ 已删除 {len(to_delete)} 条重复资产（含两张向量表）"
          f" | LanceDB 剩余 {tbl.count_rows()} 行")


if __name__ == "__main__":
    main()