# scripts/smoke_step6.py
"""第 6 步本机集成：只读对账 + 审计可读。删除策略由 pytest 覆盖，避免破坏样本。"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import select

from app.core.config import settings
from app.infra.db import SessionLocal
from app.infra.models import Asset, AuditLog
from app.modules.admin.reconcile import reconcile

MEDIA_EXT = {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".mp4", ".mov"}


def main():
    with SessionLocal() as s:
        db_assets = [{"asset_id": a.asset_id, "file_path": a.file_path,
                      "is_searchable": bool(a.is_searchable), "media_type": a.media_type}
                     for a in s.execute(select(Asset)).scalars().all()]
        audit_n = len(s.execute(select(AuditLog)).scalars().all())
    fs = {p.resolve().as_posix() for p in settings.data_dir.rglob("*")
          if p.is_file() and p.suffix.lower() in MEDIA_EXT}
    r = reconcile(db_assets, fs)
    print(f"资产={len(db_assets)}  FS文件={len(fs)}")
    print(f"DB-FS 缺失={len(r['db_missing_file'])}  FS-DB 孤儿={len(r['fs_orphan'])}  "
          f"孤岛={len(r['islands'])}")
    print(f"审计日志条数={audit_n}")
    assert audit_n > 0, "ingest/删除应已产生审计记录"
    print("PASS smoke_step6（只读对账 + 审计）")


if __name__ == "__main__":
    main()