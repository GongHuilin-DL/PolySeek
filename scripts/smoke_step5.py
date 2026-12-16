import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import select

from app.infra.db import SessionLocal
from app.infra.models import AnnotationSuggestion, Asset, AssetTag, Tag, Task
from app.workers.bootstrap import build_worker_context


def main():
    ctx, queue = build_worker_context(use_mock_vlm=True)

    with SessionLocal() as s:
        candidates = s.execute(select(Asset).where(Asset.media_type == "image")
                               .order_by(Asset.created_at)).scalars().all()
    target = next((a for a in candidates if Path(a.file_path).is_file()), None)
    if target is None:
        print("没有文件存在的图片资产，先运行 ingest")
        sys.exit(2)
    aid = target.asset_id

    tid = queue.enqueue("vlm_annotate", {"asset_id": aid})
    queue.drain()

    with SessionLocal() as s:
        t = s.get(Task, tid)
        if t.status != "succeeded":
            print(f"任务未成功: status={t.status}  error={t.error}")
            print("若提示 no such table: annotation_suggestions → 重跑 python scripts/init_db.py")
            sys.exit(1)
        sugs = s.execute(select(AnnotationSuggestion)
                         .where(AnnotationSuggestion.asset_id == aid)).scalars().all()
    assert sugs, "未生成标注建议"
    print(f"PASS ① VLM 标注生成 {len(sugs)} 条建议（task=succeeded）")

    for sug in sugs:
        if sug.status == "proposed":  # 只 approve 未审核的建议
            ctx.annotation.approve(sug.suggestion_id)
    
    with SessionLocal() as s:
        asset = s.get(Asset, aid)
        tags = s.execute(select(Tag.name).join(AssetTag, AssetTag.tag_id == Tag.tag_id)
                         .where(AssetTag.asset_id == aid)).scalars().all()
        statuses = s.execute(select(AnnotationSuggestion.status)
                             .where(AnnotationSuggestion.asset_id == aid)).scalars().all()
    assert set(statuses) == {"approved"}
    assert asset.is_searchable in (1, True)
    print(f"PASS ② 审核回写 is_searchable={asset.is_searchable} tags={tags}")
    print("smoke_step5 全部通过")


if __name__ == "__main__":
    main()