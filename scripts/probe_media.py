# scripts/probe_media.py
"""体检所有资产文件：图片能否解码、视频能否打开并读出首帧。
产出 <MS_DATA_DIR>/eval/bad_media.json。

--purge 删除【损坏但文件仍存在】的资产记录与两张向量表中的行（**磁盘文件保留**，
便于你重新下载/修复）。

★ 硬约束：本地原文件缺失（可能删除、移动、重命名、外置盘临时掉线）的资产
  **默认保留**，永远不进入 --purge 候选；确需清理须显式加 --purge-missing。
  这类资产只出现在体检报告里，供人工核对，不影响其 DB 记录、标签、建议与向量。

用法:
  python scripts/probe_media.py
  python scripts/probe_media.py --purge
  python scripts/probe_media.py --purge --purge-missing   # 显式允许清理缺失文件的资产
"""
import sys
import json
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import argparse
import cv2
from PIL import Image
from sqlalchemy import select

from app.core import graceful_exit as graceful
from app.core.config import settings
from app.infra.db import SessionLocal
from app.infra.lancedb_client import (
    connect, ensure_face_table, ensure_media_table,
    purge_vectors_for_assets, restore_purged_vectors,
)
from app.infra.models import AnnotationSuggestion, Asset, AssetTag, Face

VID_EXT = {".mp4", ".mov", ".avi", ".mkv", ".webm"}
MISSING_REASON = "文件不存在"


def probe(a) -> str | None:
    p = Path(a.file_path)
    if not p.is_file():
        return MISSING_REASON
    try:
        if a.media_type == "video" or p.suffix.lower() in VID_EXT:
            cap = cv2.VideoCapture(str(p))
            if not cap.isOpened():
                cap.release()
                return "视频无法打开（moov atom 缺失 / 编码不支持）"
            ok, _ = cap.read()
            cap.release()
            return None if ok else "视频已打开但读不出帧"
        with Image.open(p) as img:
            img.load()
        return None
    except Exception as e:
        return f"{type(e).__name__}: {e}"


def main():
    with graceful.script_guard():
        _run()


def _run():
    ap = argparse.ArgumentParser()
    ap.add_argument("--purge", action="store_true",
                    help="删除损坏媒体的资产记录与向量（磁盘文件保留）")
    ap.add_argument("--purge-missing", action="store_true",
                    help="显式允许把「原文件缺失」的资产也纳入 --purge；默认一律保留")
    args = ap.parse_args()

    db = connect()
    tbl = ensure_media_table(db)
    ftbl = ensure_face_table(db)
    missing_ids = []
    bad = []
    with SessionLocal() as s:
        assets = list(s.execute(select(Asset)).scalars().all())
        print(f"体检 {len(assets)} 个资产...")

        for i, a in enumerate(assets, 1):
            err = probe(a)
            if err:
                bad.append({"asset_id": a.asset_id, "media_type": a.media_type,
                            "file_path": a.file_path, "error": err})
                if err == MISSING_REASON:
                    missing_ids.append(a.asset_id)
            if i % 200 == 0:
                print(f"  进度 {i}/{len(assets)}，已发现 {len(bad)} 个异常")

        out = Path(settings.data_dir) / "eval" / "bad_media.json"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(bad, ensure_ascii=False, indent=2), encoding="utf-8")

        print(f"\n异常资产 {len(bad)} 个 → {out}")
        for b in bad:
            print(f"  {b['asset_id'][:8]} {b['media_type']:5s} {b['error']} | {b['file_path']}")
        print(f"\n其中【原文件缺失】{len(missing_ids)} 个 → 默认保留（不删 DB、标签、建议、向量）")

        if not args.purge:
            print("\n（体检模式，加 --purge 仅删除损坏媒体的资产记录；磁盘文件保留）")
            return

        purge = ([b for b in bad if b["error"] != MISSING_REASON]
                 if not args.purge_missing else bad)
        skipped = len(bad) - len(purge)
        print(f"\n本次清理候选 {len(purge)} 个；原文件缺失保留 {skipped} 个")
        if not purge:
            return

        # 一致性协议：备份 → 删两张表向量 → SQLite 删除并 commit → 失败补偿写回。
        # 改造前「先 commit 再删向量且吞失败」会留下不可自愈的幽灵向量。
        ids = [b["asset_id"] for b in purge]
        backup = purge_vectors_for_assets((tbl, ftbl), ids)
        for aid in ids:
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

    try:
        tbl.optimize()
    except Exception:
        pass
    print(f"\n✓ 已清除 {len(ids)} 条异常资产记录 | LanceDB 剩余 {tbl.count_rows()} 行")
    print(f"  原文件缺失的 {skipped} 个资产保持原样（如需清理请显式 --purge-missing）")


if __name__ == "__main__":
    main()
