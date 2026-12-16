# tests/test_fusion.py
from app.modules.search.fusion import rrf_fuse
from app.modules.search.postprocess import dedup_assets
from app.modules.search.ports import ChannelResult, VectorHit
from tests.fakes import mk_channel


def _approx(a, b, eps=1e-6):
    return abs(a - b) < eps


def test_es_official_example_k1():
    fused = rrf_fuse([mk_channel("standard", ["4", "3", "2", "1"]),
                      mk_channel("knn", ["3", "2", "1", "5"])], {}, k=1)
    s = {f.asset_id: f.rrf_score for f in fused}
    assert [f.asset_id for f in fused] == ["3", "2", "4", "1", "5"]
    assert _approx(s["3"], 1/3 + 1/2)
    assert _approx(s["2"], 1/4 + 1/3)
    assert _approx(s["4"], 1/2)
    assert _approx(s["1"], 1/5 + 1/4)
    assert _approx(s["5"], 1/5)


def test_milvus_official_example_k60():
    fused = rrf_fuse([mk_channel("sparse", ["101", "203", "150", "198", "175"]),
                      mk_channel("dense", ["198", "101", "110", "175", "250"])], {}, k=60)
    s = {f.asset_id: f.rrf_score for f in fused}
    assert [f.asset_id for f in fused[:4]] == ["101", "198", "175", "203"]
    assert _approx(s["101"], 0.03252247, 1e-7)
    assert _approx(s["198"], 0.03201844, 1e-7)
    assert _approx(s["175"], 0.03100962, 1e-7)
    assert _approx(s["203"], 1/62)
    assert _approx(s["110"], 1/63)


def test_weighted_and_zero_weight():
    fused = rrf_fuse([mk_channel("visual", ["A", "B"]), mk_channel("semantic", ["C", "A"])],
                     {"visual": 2.0, "semantic": 1.0}, 60)
    assert fused[0].asset_id == "A"
    assert _approx(fused[0].rrf_score, 2/61 + 1/62)
    zero = rrf_fuse([mk_channel("visual", ["A"]), mk_channel("semantic", ["C"])],
                    {"visual": 0.0, "semantic": 1.0}, 60)
    assert [f.asset_id for f in zero] == ["C"]


def test_dedup_keeps_best_hit():
    cr = ChannelResult("visual", [
        VectorHit("v:2", "v", "n1", "video", 0.7, timestamp=20.0),
        VectorHit("v:1", "v", "n1", "video", 0.9, timestamp=10.0),
        VectorHit("i", "i", "n1", "image", 0.8)])
    assert [h.vector_id for h in dedup_assets(cr).hits] == ["v:1", "i"]


def test_error_channel_excluded():
    bad = ChannelResult("semantic", [], error="RuntimeError: x")
    fused = rrf_fuse([mk_channel("visual", ["A"]), bad], {}, 60)
    assert [f.asset_id for f in fused] == ["A"]