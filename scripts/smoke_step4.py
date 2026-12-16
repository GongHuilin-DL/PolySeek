# scripts/smoke_step4.py
"""第 4 步本机集成验收：真实 LanceDB + SigLIP + buffalo_l，验证 Broker + SSE 事件流。
前置：已完成 ingest / ingest_faces（media_vectors、face_vectors 均有数据）。
运行：python scripts\\smoke_step4.py
"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import asyncio
import base64
import json

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from app.core.config import settings
from app.core.embeddings import SigLIP2Embedder
from app.core.face_embedder import FaceEmbedder
from app.infra.lancedb_client import (LanceVectorIndex, connect, ensure_face_table,
                                      ensure_media_table)
from app.modules.assets.repository import hydrate_hits
from app.modules.search.broker import Broker
from app.modules.search.local_node import LocalNodeClient
from app.modules.search.router import router
from app.modules.search.service import SearchService

IMG_EXT = (".jpg", ".jpeg", ".png", ".webp", ".bmp")


def _first_sample_b64() -> str:
    """取 data/samples 里第一张图片做视觉查询探针。"""
    samples = sorted(p for p in (settings.data_dir / "samples").rglob("*")
                     if p.suffix.lower() in IMG_EXT)
    if not samples:
        print("data/samples 无图片，无法做视觉探针")
        sys.exit(2)
    return base64.b64encode(samples[0].read_bytes()).decode()


def _build_app() -> FastAPI:
    db = connect()
    emb = SigLIP2Embedder(settings.siglip_model_id, settings.embed_device)
    fe = FaceEmbedder(settings.face_model_name, settings.face_ctx_id,
                      settings.face_det_size, settings.face_min_det_score)
    svc = SearchService(emb, LanceVectorIndex(ensure_media_table(db)), hydrate_hits,
                        top_k_per_channel=settings.top_k_per_channel,
                        t_cluster_seconds=settings.t_cluster_seconds,
                        face_embedder=fe,
                        face_index=LanceVectorIndex(ensure_face_table(db, settings.face_dim)),
                        face_pick=settings.face_pick)
    app = FastAPI()
    app.state.search_service = svc
    app.state.broker = Broker([LocalNodeClient(settings.node_id, svc)])
    app.include_router(router)
    return app


async def _parse_sse(resp):
    out, name, data = [], "message", ""
    async for line in resp.aiter_lines():
        if not line:
            if data:
                out.append({"event": name, "data": json.loads(data)})
            name, data = "message", ""
            continue
        if line.startswith("event:"):
            name = line[6:].strip()
        elif line.startswith("data:"):
            data = line[5:].strip()
    if data:
        out.append({"event": name, "data": json.loads(data)})
    return out


async def run_checks(app: FastAPI):
    img_b64 = _first_sample_b64()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t",
                           timeout=120) as c:

        # ① sync 端点仍通（双通道，top1 应为可检索资产）
        r = await c.post("/api/search",
                         json={"semantic_text": "a photo", "visual_image": img_b64, "top_k": 5})
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["items"], "sync 端点无结果"
        assert {"took_ms", "channels", "items", "errors"} <= body.keys()
        print("PASS ① sync 端点  items =", len(body["items"]),
              " top1 =", body["items"][0]["asset_id"][:8])

        # ② SSE 事件流：partial + done
        async with c.stream("POST", "/api/search/stream",
                            json={"semantic_text": "a photo", "visual_image": img_b64,
                                  "top_k": 5}) as resp:
            assert resp.headers["content-type"].startswith("text/event-stream")
            events = await _parse_sse(resp)
        names = [e["event"] for e in events]
        assert names == ["partial", "done"], names
        assert events[0]["data"]["node_id"] == settings.node_id
        assert events[1]["data"]["items"][0]["asset_id"] == body["items"][0]["asset_id"]
        print("PASS ② SSE 事件流  事件序列 =", names,
              " done items =", len(events[1]["data"]["items"]))

        # ③ 浏览模式（仅 T-s，无向量计算）
        async with c.stream("POST", "/api/search/stream",
                            json={"filters": {"tags_any": ["测试"]}}) as resp:
            events = await _parse_sse(resp)
        done = next(e["data"] for e in events if e["event"] == "done")
        assert done["browse"] is True
        print("PASS ③ 浏览模式  browse =", done["browse"],
              " items =", len(done["items"]))

        # ④ 非法输入 → SSE error 事件（不是 500）
        async with c.stream("POST", "/api/search/stream",
                            json={"visual_image": "!!!"}) as resp:
            events = await _parse_sse(resp)
        assert events[0]["event"] == "error"
        assert events[0]["data"]["code"] == "invalid_image"
        print("PASS ④ 非法输入  error.code =", events[0]["data"]["code"])

    print("smoke_step4 全部通过")


def main():
    app = _build_app()
    asyncio.run(run_checks(app))


if __name__ == "__main__":
    main()