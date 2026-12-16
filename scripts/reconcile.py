# scripts/reconcile.py
"""目录—数据库对账，输出三类清单到 data/reconcile/（JSON 供脚本、CSV 供人工）。"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import csv
import json

from sqlalchemy import select

from app.core.config import settings
from app.infra.db import SessionLocal
from app.infra.models import Asset
from app.modules.admin.reconcile import reconcile

MEDIA_EXT = {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".mp4", ".mov", ".avi", ".mkv"}


def main():
    with SessionLocal() as s:
        db_assets = [{"asset_id": a.asset_id, "file_path": a.file_path,
                      "is_searchable": bool(a.is_searchable), "media_type": a.media_type}
                     for a in s.execute(select(Asset)).scalars().all()]
    fs_files = {p.resolve().as_posix() for p in settings.data_dir.rglob("*")
                if p.is_file() and p.suffix.lower() in MEDIA_EXT}
    result = reconcile(db_assets, fs_files)

    outdir = settings.data_dir / "reconcile"
    outdir.mkdir(parents=True, exist_ok=True)
    (outdir / "reconcile.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    for key in ("db_missing_file", "fs_orphan", "islands"):
        with open(outdir / f"{key}.csv", "w", newline="", encoding="utf-8-sig") as f:
            w = csv.writer(f)
            if key == "fs_orphan":
                w.writerow(["file_path"])
                for x in result[key]:
                    w.writerow([x])
            else:
                w.writerow(["asset_id", "file_path", "is_searchable", "media_type"])
                for x in result[key]:
                    w.writerow([x["asset_id"], x["file_path"], x["is_searchable"], x["media_type"]])

    print(f"DB 资产={len(db_assets)}  FS 文件={len(fs_files)}")
    print(f"DB-FS 缺失文件={len(result['db_missing_file'])}")
    print(f"FS-DB 孤儿文件={len(result['fs_orphan'])}")
    print(f"孤岛资产={len(result['islands'])}")
    print(f"输出 → {outdir}")


if __name__ == "__main__":
    main()