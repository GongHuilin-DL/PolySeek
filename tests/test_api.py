# tests/test_api.py
import base64

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.modules.search.dsl import Filters
from app.modules.search.router import router
from app.modules.search.service import SearchService
from tests.fakes import (FakeEmbedder, FakeFaceEmbedder, FakeIndex, fake_hydrate,
                         make_face_rows, make_rows)

IMG_B64 = base64.b64encode(b"fake-image").decode()


def _client(*, search_filters=None, scan_filters=None, face=False) -> TestClient:
    kw = {}
    if face:
        kw = dict(face_embedder=FakeFaceEmbedder(), face_index=FakeIndex(make_face_rows()))
    svc = SearchService(FakeEmbedder(),
                        FakeIndex(make_rows(), search_filters=search_filters, scan_filters=scan_filters),
                        fake_hydrate, top_k_per_channel=2, **kw)
    app = FastAPI()                         # 不挂 lifespan：不触碰 LanceDB / 模型权重
    app.state.search_service = svc
    app.include_router(router)
    return TestClient(app)


def test_search_ok_contract():
    r = _client().post("/api/search", json={"semantic_text": "海边", "visual_image": IMG_B64})
    assert r.status_code == 200
    body = r.json()
    assert {"took_ms", "channels", "items"} <= body.keys()
    assert body["items"][0]["asset_id"] == "A"
    assert {s["channel"] for s in body["items"][0]["sources"]} == {"visual", "semantic"}


def test_filter_browse_ok():
    f = Filters(tags_any=["海边"])
    r = _client(scan_filters=f).post("/api/search", json={"filters": {"tags_any": ["海边"]}})
    assert r.status_code == 200
    body = r.json()
    assert body["browse"] is True
    assert {c["channel"] for c in body["channels"]} == {"filter"}
    assert [it["asset_id"] for it in body["items"]] == ["A", "C"]


def test_filter_plus_semantic_ok():
    f = Filters(tags_any=["海边"])
    r = _client(search_filters=f, scan_filters=f).post(
        "/api/search", json={"filters": {"tags_any": ["海边"]}, "semantic_text": "夕阳"})
    assert r.status_code == 200
    body = r.json()
    assert body["browse"] is False
    assert {c["channel"] for c in body["channels"]} == {"filter", "semantic"}
    assert {it["asset_id"] for it in body["items"]} <= {"A", "C"}


def test_face_invalid_base64_400():
    """非法 base64 → invalid_image（解码先于通道执行）。"""
    r = _client(face=True).post("/api/search", json={"face_image": "x"})
    assert r.status_code == 400
    assert r.json()["detail"]["code"] == "invalid_image"


def test_face_not_ready_without_wiring():
    """合法 base64 但服务未装配 face 模型 → channel_not_ready(step 3)。"""
    r = _client().post("/api/search", json={"face_image": IMG_B64})
    assert r.status_code == 400
    assert r.json()["detail"]["code"] == "channel_not_ready"
    assert r.json()["detail"]["available_in_step"] == 3


def test_face_ok_with_wiring():
    """装配 face 模型后 F 通道正常：asset 粒度 top1=X，matched_face_count=2。"""
    r = _client(face=True).post("/api/search",
                                json={"face_image": IMG_B64, "face_granularity": "asset"})
    assert r.status_code == 200
    body = r.json()
    assert {c["channel"] for c in body["channels"]} == {"face"}
    assert body["items"][0]["asset_id"] == "X"
    assert body["items"][0]["matched_face_count"] == 2


def test_empty_query_422():
    assert _client().post("/api/search", json={}).status_code == 422


def test_bad_base64_400():
    r = _client().post("/api/search", json={"visual_image": "!!!"})
    assert r.status_code == 400
    assert r.json()["detail"]["code"] == "invalid_image"