# tests/test_search_step2.py
import asyncio
import base64

from app.modules.search.dsl import Filters, SearchRequest
from app.modules.search.service import SearchService
from tests.fakes import FakeEmbedder, FakeIndex, fake_hydrate, make_rows, make_video_rows

IMG_B64 = base64.b64encode(b"fake-image").decode()


def test_both_mode_constrains_and_reports_provenance():
    f = Filters(tags_any=["海边"])
    svc = SearchService(FakeEmbedder(), FakeIndex(make_rows(), search_filters=f, scan_filters=f),
                        fake_hydrate, top_k_per_channel=10)
    resp = asyncio.run(svc.search(SearchRequest(filters=f, semantic_text="夕阳")))
    ids = {it["asset_id"] for it in resp["items"]}
    assert ids <= {"A", "C"}                                   # 硬约束生效
    assert any("filter" in {s["channel"] for s in it["sources"]} for it in resp["items"])
    assert resp["browse"] is False


def test_channel_mode_keeps_unconstrained_recall():
    f = Filters(tags_any=["海边"], mode="channel")
    svc = SearchService(FakeEmbedder(), FakeIndex(make_rows(), search_filters=None, scan_filters=f),
                        fake_hydrate, top_k_per_channel=10)
    resp = asyncio.run(svc.search(SearchRequest(filters=f, semantic_text="夕阳")))
    assert {it["asset_id"] for it in resp["items"]} == {"A", "B", "C", "D"}


def test_browse_mode_orders_by_recency():
    f = Filters(tags_any=["海边"])
    svc = SearchService(FakeEmbedder(), FakeIndex(make_rows(), scan_filters=f),
                        fake_hydrate, top_k_per_channel=10)
    resp = asyncio.run(svc.search(SearchRequest(filters=f)))
    assert resp["browse"] is True
    assert [it["asset_id"] for it in resp["items"]] == ["A", "C"]


def test_video_folding_segments_and_per_asset_limit():
    svc = SearchService(FakeEmbedder(), FakeIndex(make_video_rows()), fake_hydrate,
                        top_k_per_channel=50)
    resp = asyncio.run(svc.search(SearchRequest(visual_image=IMG_B64, per_asset_limit=0)))
    v = [it for it in resp["items"] if it["asset_id"] == "V"]
    assert len(v) == 3                                          # 三个场景 = 三个排名位置
    assert v[0]["matched_segment_count"] == 3
    assert {s["scene_id"] for s in v[0]["matched_segments"]} == {"s1", "s2", "s3"}
    assert v[0]["segment"]["scene_id"] == "s1"                  # 最相似场景排第一

    resp1 = asyncio.run(svc.search(SearchRequest(visual_image=IMG_B64, per_asset_limit=1)))
    v1 = [it for it in resp1["items"] if it["asset_id"] == "V"]
    assert len(v1) == 1 and v1[0]["matched_segment_count"] == 3  # K=1 展示收敛，片段目录仍完整