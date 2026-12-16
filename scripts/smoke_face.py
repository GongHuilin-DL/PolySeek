# scripts/smoke_face.py
"""第 3 步本机集成验收：人脸自检索 top1 + 粒度 A/B 召回对比。
前置：ingest_faces 已索引 ≥1 张人脸（真实含人脸图片）。
"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import asyncio
import base64

from sqlalchemy import select

from app.core.config import settings
from app.core.embeddings import SigLIP2Embedder
from app.core.face_embedder import FaceEmbedder
from app.infra.db import SessionLocal
from app.infra.lancedb_client import LanceVectorIndex, connect, ensure_face_table, ensure_media_table
from app.infra.models import Asset, Face
from app.modules.assets.repository import hydrate_hits
from app.modules.search.dsl import SearchRequest
from app.modules.search.service import SearchService


def main():
    db = connect()
    ftbl = ensure_face_table(db, settings.face_dim)
    if ftbl.count_rows() == 0:
        print("face_vectors 为空：先放入真实含人脸图片并运行 python scripts/ingest_faces.py")
        sys.exit(2)

    with SessionLocal() as s:
        face = s.execute(select(Face).limit(1)).scalars().first()
        a = s.get(Asset, face.asset_id)
    qb64 = base64.b64encode(Path(a.file_path).read_bytes()).decode()

    fe = FaceEmbedder(settings.face_model_name, settings.face_ctx_id,
                      settings.face_det_size, settings.face_min_det_score)
    emb = SigLIP2Embedder(settings.siglip_model_id, settings.embed_device)   # 懒加载，face-only 不触发
    svc = SearchService(emb, LanceVectorIndex(ensure_media_table(db)), hydrate_hits,
                        top_k_per_channel=50, face_embedder=fe, face_index=LanceVectorIndex(ftbl))

    stats = {}
    for gran in ("asset", "face"):
        r = asyncio.run(svc.search(SearchRequest(face_image=qb64, face_granularity=gran, top_k=20)))
        items = r["items"]
        assert items and items[0]["asset_id"] == a.asset_id, f"粒度 {gran} 自检索 top1 未命中"
        assets_covered = len({it["asset_id"] for it in items})
        stats[gran] = {"结果数": len(items), "覆盖资产数": assets_covered}
        print(f"粒度 {gran}: 结果数={len(items)} 覆盖资产={assets_covered} "
              f"top1_faces={items[0].get('matched_face_count')}")
        for it in items[:5]:
            print(f"  #{it['rank']} {it['asset_id'][:8]} rrf={it['rrf_score']} "
                  f"face={it.get('face')}")
    print("A/B 对比:", stats)
    print("PASS 人脸自检索 + 粒度 A/B（A 结果数 ≥ B，覆盖资产数 A ≤ B 属正常）")


if __name__ == "__main__":
    main()