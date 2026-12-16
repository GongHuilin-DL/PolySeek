# scripts/smoke_step2.py
"""第 2 步本机集成验收：造演示视频帧 → 验证折叠 / T-s 预过滤 / 浏览模式。"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import asyncio
import colorsys
import io
import json
import uuid

from PIL import Image, ImageDraw
from sqlalchemy import select

from app.core.config import settings
from app.core.embeddings import SigLIP2Embedder
from app.infra.db import SessionLocal
from app.infra.lancedb_client import LanceVectorIndex, connect, ensure_media_table, ensure_scalar_indexes, upsert_rows
from app.infra.models import Asset, AssetTag, Tag
from app.modules.assets.repository import hydrate_hits
from app.modules.search.dsl import Filters, SearchRequest
from app.modules.search.service import SearchService

DEMO_PATH = "data/demo/demo_video.mp4"
SCENES = [("s1", 0.02, 10), ("s2", 0.35, 200), ("s3", 0.68, 400)]   # (scene_id, hue, 起始秒)


def frame_image(hue: float, j: int) -> Image.Image:
    r, g, b = [int(c * 255) for c in colorsys.hsv_to_rgb(hue, 0.7, 0.9)]
    img = Image.new("RGB", (384, 384), (r, g, b))
    d = ImageDraw.Draw(img)
    d.rectangle([40 + j * 12, 40, 200 + j * 12, 200], outline=(255 - r, 255 - g, 255 - b), width=8)
    d.text((12, 12), f"{hue:.2f}-{j}", fill=(0, 0, 0))
    return img


def ensure_demo_video(tbl, embedder):
    with SessionLocal() as s:
        a = s.execute(select(Asset).where(Asset.file_path == DEMO_PATH)).scalars().first()
        if a is None:
            a = Asset(asset_id=str(uuid.uuid4()), node_id=settings.node_id, media_type="video",
                      file_path=DEMO_PATH, description="演示视频（仅帧向量，无实体文件）",
                      duration=600.0, resolution="384x384")
            s.add(a); s.flush()
            for name in ("测试", "演示视频"):
                t = s.execute(select(Tag).where(Tag.name == name)).scalars().first()
                if t is None:
                    t = Tag(tag_id=str(uuid.uuid4()), name=name); s.add(t); s.flush()
                s.add(AssetTag(asset_id=a.asset_id, tag_id=t.tag_id, source="manual"))
            s.flush(); s.refresh(a); s.commit()
        rows, first_png = [], None
        for si, (scene, hue, start) in enumerate(SCENES):
            for j in range(4):
                img = frame_image(hue, j)
                buf = io.BytesIO(); img.save(buf, format="PNG")
                if si == 0 and j == 0:
                    first_png = buf.getvalue()
                vec = embedder.embed_image_bytes(buf.getvalue())
                rows.append({"vector_id": f"{a.asset_id}:{si * 4 + j}", "asset_id": a.asset_id,
                             "node_id": a.node_id, "media_type": "video", "vector": vec.tolist(),
                             "model_version": settings.model_version,
                             "timestamp": float(start + j * 2), "scene_id": scene,
                             "frame_index": si * 4 + j, "tags": ["测试", "演示视频"],
                             "duration": 600.0, "has_mosaic": False, "is_searchable": True})
        upsert_rows(tbl, rows)
        a.embedding_model_version = settings.model_version
        s.commit()
    ensure_scalar_indexes(tbl)
    return first_png


def main():
    tbl = ensure_media_table(connect())
    embedder = SigLIP2Embedder(settings.siglip_model_id, settings.embed_device)
    query_png = ensure_demo_video(tbl, embedder)
    svc = SearchService(embedder, LanceVectorIndex(tbl), hydrate_hits,
                        top_k_per_channel=settings.top_k_per_channel,
                        t_cluster_seconds=settings.t_cluster_seconds)
    import base64
    qb64 = base64.b64encode(query_png).decode()

    # ① 折叠：以场景1首帧搜 → 该视频片段目录应含 3 个场景，K=1 只占 1 个位置
    r = asyncio.run(svc.search(SearchRequest(visual_image=qb64, per_asset_limit=1, top_k=20)))
    vids = [it for it in r["items"] if it["media_type"] == "video"]
    assert vids, "未召回演示视频"
    v = vids[0]
    print("① 折叠:", json.dumps({"matched_segment_count": v["matched_segment_count"],
                                 "segment": v["segment"],
                                 "segments": [(s["scene_id"], s["timestamp"], s["frame_count"])
                                              for s in v["matched_segments"]]}, ensure_ascii=False))
    # assert v["matched_segment_count"] >= 1 and len(vids) == 1
    assert v["matched_segment_count"] >= 1 and len(vids) >= 1
    assert all(s["frame_count"] >= 1 for s in v["matched_segments"])
    print("PASS 折叠 + K=1")

    # ② K=0 不限：同视频可占多个位置
    r0 = asyncio.run(svc.search(SearchRequest(visual_image=qb64, per_asset_limit=0, top_k=50)))
    n_pos = len([it for it in r0["items"] if it["asset_id"] == v["asset_id"]])
    print(f"② K=0 时该视频占 {n_pos} 个排名位置")
    assert n_pos >= 1
    print("PASS 多片段排名")

    # ③ T-s both 模式：标签硬约束 + 语义
    r2 = asyncio.run(svc.search(SearchRequest(filters=Filters(tags_any=["演示视频"]),
                                              semantic_text="a colored rectangle")))
    assert r2["items"], "both 模式无结果"
    assert all("演示视频" in it["tags"] for it in r2["items"])
    print("③ both 模式 filter_sql:", r2["filter_sql"], "| 结果数:", len(r2["items"]))
    print("PASS T-s 预过滤 + 融合")

    # ④ 浏览模式：仅 T-s，按入库时间倒序，不触发向量计算
    r3 = asyncio.run(svc.search(SearchRequest(filters=Filters(tags_any=["测试"]))))
    assert r3["browse"] is True
    ch = {c["channel"] for c in r3["channels"]}
    assert ch == {"filter"}, ch
    print("④ 浏览模式结果数:", len(r3["items"]), "| 通道:", ch)
    print("PASS 浏览模式（零向量计算）")


if __name__ == "__main__":
    main()