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

from app.infra.db import SessionLocal
from app.infra.models import AnnotationSuggestion, Asset, AssetTag, Tag
from app.infra.lancedb_client import connect, ensure_media_table, sync_projection


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--kind", choices=["tag", "description", "all"], default="all")
    ap.add_argument("--reviewer", default="batch-approve")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    tbl = ensure_media_table(connect())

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
        now = datetime.datetime.utcnow()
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
        print(f"已批准 tag {n_tag} / description {n_desc}，涉及 {len(affected)} 资产")

        for i, aid in enumerate(sorted(affected), 1):
            a = s.get(Asset, aid)
            if a is None:
                continue
            tags = list(s.execute(
                select(Tag.name).join(AssetTag, AssetTag.tag_id == Tag.tag_id)
                .where(AssetTag.asset_id == aid)).scalars().all())
            sync_projection(tbl, aid, tags=tags, duration=a.duration,
                            has_mosaic=a.has_mosaic, is_searchable=a.is_searchable)
            if i % 100 == 0:
                print(f"  投影同步 {i}/{len(affected)}")
        try:
            tbl.optimize()
        except Exception:
            pass
        print("✓ 投影同步完成")


if __name__ == "__main__":
    main()