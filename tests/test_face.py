# tests/test_face.py
import asyncio
import base64

import pytest

from app.core.face_embedder import NoFaceDetectedError
from app.modules.search.channels.face import FaceChannel
from app.modules.search.compiler import compile_query
from app.modules.search.dsl import SearchRequest
from app.modules.search.postprocess import fold_faces
from app.modules.search.ports import ChannelResult, VectorHit
from app.modules.search.service import SearchService
from tests.fakes import (FakeEmbedder, FakeFaceEmbedder, FakeIndex, fake_hydrate,
                         make_face_rows, make_rows)

IMG = base64.b64encode(b"face-img").decode()


def fh(fid, aid, score, media="image", ts=None, scene=None):
    return VectorHit(fid, aid, "n1", media, score, timestamp=ts, scene_id=scene, bbox="[0,0,10,10]")


def test_fold_faces_granularity():
    cr = ChannelResult("face", [fh("f1", "X", 0.9), fh("f2", "X", 0.7), fh("f3", "Y", 0.6)])
    a, b = fold_faces(cr, "face"), fold_faces(cr, "asset")
    assert len(a) == 3
    assert len(b) == 2 and b[0].asset_id == "X" and b[0].segment.frame_count == 2
    assert b[0].segment.face_id == "f1"


def test_fold_faces_video_scenes():
    cr = ChannelResult("face", [fh("v1", "V", 0.9, "video", 10, "s1"),
                                fh("v2", "V", 0.8, "video", 12, "s1"),
                                fh("v3", "V", 0.7, "video", 200, "s2")])
    assert len(fold_faces(cr, "asset")) == 2
    assert len(fold_faces(cr, "face")) == 3


def test_face_channel_no_face_raises():
    ch = FaceChannel(FakeIndex(make_face_rows()), FakeFaceEmbedder(no_face=True), 10)
    with pytest.raises(NoFaceDetectedError):
        ch.run(b"img", "is_searchable = true")


def test_face_channel_partial_failure():
    class Broken:
        def embed_query_faces(self, d, pick="largest"):
            raise RuntimeError("x")
    r = FaceChannel(FakeIndex(make_face_rows()), Broken(), 10).run(b"img", "is_searchable = true")
    assert r.error is not None and r.hits == []


def test_compiler_face_task():
    plan = compile_query(SearchRequest(face_image=IMG))
    assert {t.channel for t in plan.tasks} == {"face"} and plan.browse is False


def _svc():
    return SearchService(FakeEmbedder(), FakeIndex(make_rows()), fake_hydrate,
                         top_k_per_channel=10, face_embedder=FakeFaceEmbedder(),
                         face_index=FakeIndex(make_face_rows()))


def test_service_face_asset_granularity():
    resp = asyncio.run(_svc().search(SearchRequest(face_image=IMG, face_granularity="asset")))
    assert resp["items"][0]["asset_id"] == "X"
    assert resp["items"][0]["matched_face_count"] == 2
    assert {c["channel"] for c in resp["channels"]} == {"face"}


def test_service_face_granularity_positions():
    resp = asyncio.run(_svc().search(SearchRequest(face_image=IMG, face_granularity="face",
                                                   per_asset_limit=0)))
    assert len([it for it in resp["items"] if it["asset_id"] == "X"]) == 2