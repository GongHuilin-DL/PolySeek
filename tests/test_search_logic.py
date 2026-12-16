# tests/test_search_logic.py
import asyncio
import base64

import pytest

from app.modules.search.compiler import InvalidImageError, compile_query
from app.modules.search.dsl import Filters, SearchRequest
from app.modules.search.service import SearchService
from tests.fakes import FakeEmbedder, FakeIndex, fake_hydrate, make_rows

IMG_B64 = base64.b64encode(b"fake-image").decode()


def _svc(fail_text=False, embedder=None):
    return SearchService(embedder or FakeEmbedder(fail_text), FakeIndex(make_rows()),
                         fake_hydrate, top_k_per_channel=2)


def test_two_channel_provenance_and_scores():
    # 每通道 top2：visual=[B,A]，semantic=[C,A] → A 双来源且 RRF 最高
    resp = asyncio.run(_svc().search(SearchRequest(semantic_text="海边", visual_image=IMG_B64)))
    by_id = {it["asset_id"]: it for it in resp["items"]}
    assert resp["items"][0]["asset_id"] == "A"
    assert {s["channel"] for s in by_id["A"]["sources"]} == {"visual", "semantic"}
    pure_semantic = [i["asset_id"] for i in resp["items"]
                     if {s["channel"] for s in i["sources"]} == {"semantic"}]
    assert pure_semantic == ["C"]
    assert abs(by_id["A"]["rrf_score"] - 2/62) < 1e-5
    assert abs(by_id["B"]["rrf_score"] - 1/61) < 1e-5
    assert len(resp["channels"]) == 2 and all(c["error"] is None for c in resp["channels"])


def test_channel_failure_degrades_gracefully():
    resp = asyncio.run(_svc(fail_text=True).search(
        SearchRequest(semantic_text="海边", visual_image=IMG_B64)))
    errs = {c["channel"]: c["error"] for c in resp["channels"]}
    assert errs["semantic"] is not None and errs["visual"] is None
    assert len(resp["items"]) == 2          # visual top2 = B, A 照常返回


def test_compiler_gates():
    # T-s 已实装 → 浏览模式
    plan = compile_query(SearchRequest(filters=Filters(tags_any=["海边"])))
    assert plan.browse is True
    # F 已实装：合法 base64 → face task（不再是 channel_not_ready）
    plan = compile_query(SearchRequest(face_image=IMG_B64))
    assert {t.channel for t in plan.tasks} == {"face"} and plan.browse is False
    # 非法 base64 → InvalidImageError（face 与 visual 同一解码门禁）
    with pytest.raises(InvalidImageError):
        compile_query(SearchRequest(face_image="!!!not-base64!!!"))
    with pytest.raises(InvalidImageError):
        compile_query(SearchRequest(visual_image="!!!not-base64!!!"))


def test_query_image_lru_cache():
    emb = FakeEmbedder()
    svc = _svc(embedder=emb)
    asyncio.run(svc.search(SearchRequest(visual_image=IMG_B64)))
    asyncio.run(svc.search(SearchRequest(visual_image=IMG_B64)))
    assert emb.image_calls == 1             # 同图第二次命中缓存，零嵌入调用