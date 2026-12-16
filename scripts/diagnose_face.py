# scripts/diagnose_face.py
"""诊断 F 通道零召回：face_vectors 投影 / 孤立行 / 实际请求响应。"""
import sys
import json
import base64
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import httpx
from sqlalchemy import select

from app.infra.db import SessionLocal
from app.infra.lancedb_client import connect, ensure_face_table
from app.infra.models import Asset, Face

BASE = "http://127.0.0.1:8000"


def main():
    tbl = ensure_face_table(connect())
    df = tbl.to_pandas()
    print(f"=== face_vectors 行数: {len(df)} ===")
    if len(df) == 0:
        print("✗ 表为空，需重跑 scripts/ingest_faces.py")
        return

    print("\n投影分布:")
    print(df.groupby(["media_type", "is_searchable"]).size().to_string())
    print("\nnode_id 分布:")
    print(df["node_id"].value_counts().to_string())

    with SessionLocal() as s:
        assets = {a.asset_id: a for a in s.execute(select(Asset)).scalars().all()}
        face_aids = {r for r in s.execute(select(Face.asset_id)).scalars().all()}

    lance_aids = set(df["asset_id"])
    orphan = lance_aids - set(assets)
    print(f"\nSQLite 资产 {len(assets)} | SQLite faces 覆盖资产 {len(face_aids)}")
    print(f"face_vectors 覆盖资产 {len(lance_aids)} | 孤立（DB 已无）{len(orphan)}")

    ok = df[df["is_searchable"] == True]
    ok_aids = set(ok["asset_id"]) & set(assets)
    print(f"可召回面（searchable=True 且 DB 有记录）覆盖资产: {len(ok_aids)}")

    # 取一张确定含人脸且可召回的图片做实测
    target = None
    for aid in sorted(ok_aids):
        a = assets[aid]
        if a.media_type == "image" and Path(a.file_path).is_file():
            target = a
            break
    if target is None:
        print("\n✗ 找不到可用于实测的人脸图片 —— 基本确认是投影或孤立问题")
        return

    print(f"\n实测图片: {target.asset_id[:8]} {Path(target.file_path).name}")
    b64 = base64.b64encode(Path(target.file_path).read_bytes()).decode()
    r = httpx.post(f"{BASE}/api/search",
                   json={"face_image": b64, "top_k": 20, "per_asset_limit": 1}, timeout=180.0)
    print(f"HTTP {r.status_code}")
    if r.status_code != 200:
        print(r.text[:800])
        return
    d = r.json()
    print(f"channels: {json.dumps(d.get('channels'), ensure_ascii=False)}")
    print(f"filter_sql: {d.get('filter_sql')!r} | items: {len(d.get('items', []))}")
    for it in d.get("items", [])[:3]:
        print(f"  #{it['rank']} {it['asset_id'][:8]} faces={it.get('matched_face_count')} "
              f"sources={it['sources']}")


if __name__ == "__main__":
    main()