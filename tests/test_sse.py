# tests/test_sse.py
import base64
import json

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from app.modules.search.broker import Broker
from app.modules.search.local_node import LocalNodeClient
from app.modules.search.router import router
from app.modules.search.service import SearchService
from tests.fakes import FakeEmbedder, FakeIndex, fake_hydrate, make_rows

IMG_B64 = base64.b64encode(b"fake-image").decode()


def _app():
    svc = SearchService(FakeEmbedder(), FakeIndex(make_rows()), fake_hydrate, top_k_per_channel=2)
    app = FastAPI()
    app.state.broker = Broker([LocalNodeClient("n1", svc)])
    app.state.search_service = svc
    app.include_router(router)
    return app


@pytest.mark.anyio
async def test_sync_endpoint_still_works():
    async with AsyncClient(transport=ASGITransport(app=_app()), base_url="http://t") as c:
        r = await c.post("/api/search", json={"semantic_text": "海边", "visual_image": IMG_B64})
    assert r.status_code == 200
    body = r.json()
    assert {"took_ms", "channels", "items", "errors"} <= body.keys()
    assert body["items"][0]["asset_id"] == "A"


@pytest.mark.anyio
async def test_stream_endpoint_events():
    async with AsyncClient(transport=ASGITransport(app=_app()), base_url="http://t") as c:
        async with c.stream("POST", "/api/search/stream",
                            json={"semantic_text": "海边", "visual_image": IMG_B64}) as resp:
            assert resp.headers["content-type"].startswith("text/event-stream")
            events = await _parse_sse(resp)
    assert [e["event"] for e in events] == ["partial", "done"]
    assert events[0]["data"]["node_id"] == "n1"
    assert events[1]["data"]["items"][0]["asset_id"] == "A"


@pytest.mark.anyio
async def test_stream_invalid_input_emits_error_event():
    async with AsyncClient(transport=ASGITransport(app=_app()), base_url="http://t") as c:
        async with c.stream("POST", "/api/search/stream", json={"visual_image": "!!!"}) as resp:
            events = await _parse_sse(resp)
    assert events[0]["event"] == "error"
    assert events[0]["data"]["code"] == "invalid_image"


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
    return out