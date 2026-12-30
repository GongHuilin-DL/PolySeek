# scripts/probe_media.py
"""体检所有资产文件：图片能否解码、视频能否打开并读出首帧。
产出 data/eval/bad_media.json。
--purge 删除损坏文件的资产记录与向量（**磁盘文件保留**，便于你重新下载）。
用法:
  python scripts/probe_media.py
  python scripts/probe_media.py --purge
"""
import sys
import json
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import argparse
import cv2
from PIL import Image
from sqlalchemy import select

from app.infra.db import SessionLocal
from app.infra.lancedb_client import connect, ensure_media_table, sql_lit
from app.infra.models import AnnotationSuggestion, Asset, AssetTag, Face

VID_EXT = {".mp4", ".mov", ".avi", ".mkv", ".webm"}


def probe(a) -> str | None:
    p = Path(a.file_path)
    if not p.is_file():
        return "文件不存在"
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
    ap = argparse.ArgumentParser()
    ap.add_argument("--purge", action="store_true")
    args = ap.parse_args()

    tbl = ensure_media_table(connect())
    with SessionLocal() as s:
        assets = list(s.execute(select(Asset)).scalars().all())
        print(f"体检 {len(assets)} 个资产...")

        bad = []
        for i, a in enumerate(assets, 1):
            err = probe(a)
            if err:
                bad.append({"asset_id": a.asset_id, "media_type": a.media_type,
                            "file_path": a.file_path, "error": err})
            if i % 200 == 0:
                print(f"  进度 {i}/{len(assets)}，已发现 {len(bad)} 个异常")

        out = Path("data/eval/bad_media.json")
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(bad, ensure_ascii=False, indent=2), encoding="utf-8")

        print(f"\n异常资产 {len(bad)} 个 → {out}")
        for b in bad:
            print(f"  {b['asset_id'][:8]} {b['media_type']:5s} {b['error']} | {b['file_path']}")

        if not args.purge:
            print("\n（体检模式，加 --purge 删除这些资产记录；磁盘文件保留）")
            return

        for b in bad:
            aid = b["asset_id"]
            s.query(AssetTag).filter(AssetTag.asset_id == aid).delete()
            s.query(Face).filter(Face.asset_id == aid).delete()
            s.query(AnnotationSuggestion).filter(AnnotationSuggestion.asset_id == aid).delete()
            a = s.get(Asset, aid)
            if a is not None:
                s.delete(a)
            try:
                tbl.delete(f"asset_id = {sql_lit(aid)}")
            except Exception:
                pass
        s.commit()
        try:
            tbl.optimize()
        except Exception:
            pass
        print(f"\n✓ 已清除 {len(bad)} 条异常资产记录 | LanceDB 剩余 {tbl.count_rows()} 行")


if __name__ == "__main__":
    main()