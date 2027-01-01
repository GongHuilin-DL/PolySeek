# scripts/approve_all_ai.py
"""批量批准 AI 建议：proposed → approved，补标签/描述，并同步 LanceDB 投影。
用法:
  python scripts/approve_all_ai.py --dry-run
  python scripts/approve_all_ai.py                 # 批准 tag + description
  python scripts/approve_all_ai.py --kind tag      # 只批准标签
"""
import sys
import datetime
import uuid
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import argparse
from sqlalchemy import select

from app.core import graceful_exit as graceful
from app.infra.db import SessionLocal
from app.infra.models import AnnotationSuggestion, Asset, AssetTag, Tag, _now
from app.infra.lancedb_client import (
    connect, ensure_face_table, ensure_media_table,
    maybe_optimize as maybe_optimize_tbl, maybe_reclaim, sync_projections_all,
)


def main():
    with graceful.script_guard():
        _run()


def _run():
    ap = argparse.ArgumentParser()
    ap.add_argument("--kind", choices=["tag", "description", "all"], default="all")
    ap.add_argument("--reviewer", default="batch-approve")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--batch", type=int, default=500, help="投影批量同步的分块大小")
    ap.add_argument("--no-optimize", action="store_true",
                    help="跳过本脚本末尾 optimize，由巡检收尾点统一整理（默认 False=现状）")
    ap.add_argument("--optimize-min-interval", type=float, default=0,
                    help="Q5-B 跨进程 optimize 时间窗秒数，0=现状")
    ap.add_argument("--final-reclaim", action="store_true",
                    help="末尾额外回收旧 data files（0=关闭，默认行为不变）")
    args = ap.parse_args()
    if args.no_optimize and args.optimize_min_interval:
        print(f"⚠ --no-optimize 已跳过末尾 optimize，"
              f"--optimize-min-interval {args.optimize_min_interval} 本次不生效（可省略该参数）")

    db = connect()
    tbl = ensure_media_table(db)
    ftbl = ensure_face_table(db)      # 人脸通道同样受 is_searchable/tags 投影约束

    with SessionLocal() as s:
        q = select(AnnotationSuggestion).where(
            AnnotationSuggestion.source == "ai",
            AnnotationSuggestion.status == "proposed")
        if args.kind != "all":
            q = q.where(AnnotationSuggestion.kind == args.kind)
        sugg = list(s.execute(q).scalars().all())
        if args.limit:
            sugg = sugg[:args.limit]
        print(f"待批准 {len(sugg)} 条")
        if not sugg:
            return
        if args.dry_run:
            print("(dry-run，未写入)")
            return

        affected, n_tag, n_desc = set(), 0, 0
        now = _now()                # S1：统一项目字符串格式；不回填任何历史行
        for sg in sugg:
            if not (sg.value or "").strip():
                continue
            sg.status = "approved"
            sg.reviewer = args.reviewer
            sg.reviewed_at = now
            if sg.kind == "tag":
                tag = s.execute(select(Tag).where(Tag.name == sg.value)).scalars().first()
                if tag is None:
                    tag = Tag(tag_id=str(uuid.uuid4()), name=sg.value)
                    s.add(tag)
                    s.flush()
                link = s.execute(select(AssetTag).where(
                    AssetTag.asset_id == sg.asset_id,
                    AssetTag.tag_id == tag.tag_id)).scalars().first()
                if link is None:
                    s.add(AssetTag(asset_id=sg.asset_id, tag_id=tag.tag_id, source="ai"))
                n_tag += 1
            elif sg.kind == "description":
                a = s.get(Asset, sg.asset_id)
                if a is not None and not a.description:
                    a.description = sg.value
                n_desc += 1
            affected.add(sg.asset_id)
        s.commit()
        # ★ 修复：SessionLocal 为 expire_on_commit=False，且 is_searchable 由 SQLite
        #   触发器在数据库层置位（trg_asset_tags_ai / trg_assets_searchable_au）。
        #   循环里 description 分支会先把 Asset 载入 identity map，若 tag 建议排在
        #   其后（annotate_vlm.do_apply 正是 description 先、tags 后），触发器置 1
        #   后 ORM 对象仍持有旧值 0；commit 后再 s.get() 命中缓存 → 投影写回 False，
        #   造成「SQLite 可搜索、LanceDB 不可搜索」的单向漂移，资产检索不到。
        #   expire_all() 让后续 s.get() 从数据库重新加载，读回触发器后的真实值。
        s.expire_all()
        print(f"已批准 tag {n_tag} / description {n_desc}，涉及 {len(affected)} 资产")

        # Q1/Q2：N 次「逐资产全行读 + merge_insert」→ 1 次批量读 + 分块写 + 无漂移跳过；
        # 目标值仍全部取自 SQLite 真实字段，与逐资产版本逐字段相同。
        updates = {}
        for i, aid in enumerate(sorted(affected), 1):
            graceful.checkpoint("approve_all_ai:collect")
            a = s.get(Asset, aid)
            if a is None:
                continue
            tags = list(s.execute(
                select(Tag.name).join(AssetTag, AssetTag.tag_id == Tag.tag_id)
                .where(AssetTag.asset_id == aid)).scalars().all())
            updates[aid] = {"tags": tags, "duration": a.duration,
                            "has_mosaic": a.has_mosaic, "is_searchable": a.is_searchable}
            if i % 100 == 0:
                print(f"  投影同步 {i}/{len(affected)}")
        # 目标值全部取自 SQLite 真实字段；media_vectors 与 face_vectors 同步，
        # 避免人脸通道的 tags/is_searchable 投影长期漂移。
        n = sync_projections_all(tbl, ftbl, updates, batch=args.batch)
        print(f"  投影回写 {n} 行（{len(updates)} 个资产，两表无漂移行已跳过）")
        if not args.no_optimize:
            for t in (tbl, ftbl):
                if t is None:
                    continue
                try:
                    maybe_optimize_tbl(t, min_interval=args.optimize_min_interval)
                except Exception:
                    pass
        if args.final_reclaim:
            for t in (tbl, ftbl):
                if t is None:
                    continue
                r = maybe_reclaim(t, min_interval=0, print_skip=False)
                if r:
                    print(f"  [FINAL-RECLAIM] {r.get('key')}: "
                          f"{'OK' if r.get('ok') else 'SKIP'} {r.get('detail', '')[:160]}")
        print("✓ 投影同步完成")


if __name__ == "__main__":
    main()