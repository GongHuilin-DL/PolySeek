# scripts/annotate.py
"""手动触发 VLM 标注。用法: python scripts/annotate.py [--limit 10] [--mock]"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import argparse

from sqlalchemy import select

from app.infra.db import SessionLocal
from app.infra.models import Asset
from app.workers.bootstrap import build_worker_context


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=10)
    ap.add_argument("--mock", action="store_true", help="用 MockVlm（验收/无大显存时）")
    args = ap.parse_args()

    ctx, queue = build_worker_context(use_mock_vlm=args.mock)
    with SessionLocal() as s:
        ids = s.execute(select(Asset.asset_id)
                        .where(Asset.media_type == "image", Asset.is_searchable == True)
                        .limit(args.limit)).scalars().all()
    for aid in ids:
        queue.enqueue("vlm_annotate", {"asset_id": aid})
    n = queue.drain()
    print(f"已处理 {n} 个标注任务（建议为 proposed，待人工审核）")


if __name__ == "__main__":
    main()