# tests/test_folding.py
from app.modules.search.postprocess import fold_channel
from app.modules.search.ports import ChannelResult, VectorHit


def vh(vid, ts, scene, score, asset="V"):
    return VectorHit(vid, asset, "n1", "video", score, timestamp=float(ts),
                     scene_id=scene, frame_index=int(ts))


def test_time_adjacency_clusters():
    cr = ChannelResult("visual", [vh("f1", 10, None, 0.9), vh("f2", 20, None, 0.8),
                                  vh("f3", 100, None, 0.95)])
    folded = fold_channel(cr, t_cluster_seconds=30)
    assert len(folded) == 2
    assert folded[0].segment.timestamp == 100 and folded[0].segment.score == 0.95
    assert folded[1].segment.frame_count == 2 and folded[1].rep.vector_id == "f1"


def test_scene_boundary_overrides_time():
    cr = ChannelResult("visual", [vh("f1", 10, "s1", 0.9), vh("f2", 12, "s2", 0.8)])
    folded = fold_channel(cr, t_cluster_seconds=30)
    assert len(folded) == 2
    assert {f.segment.segment_key for f in folded} == {"s1", "s2"}


def test_same_scene_merges_across_large_gap():
    cr = ChannelResult("visual", [vh("f1", 10, "s1", 0.7), vh("f2", 500, "s1", 0.9)])
    folded = fold_channel(cr, t_cluster_seconds=30)
    assert len(folded) == 1 and folded[0].segment.frame_count == 2
    assert folded[0].segment.score == 0.9


def test_use_scene_id_false_falls_back_to_time():
    cr = ChannelResult("visual", [vh("f1", 10, "s1", 0.9), vh("f2", 12, "s2", 0.8)])
    assert len(fold_channel(cr, use_scene_id=False)) == 1


def test_image_not_folded():
    cr = ChannelResult("visual", [VectorHit("i", "I", "n1", "image", 0.5)])
    folded = fold_channel(cr)
    assert len(folded) == 1 and folded[0].segment.frame_count == 1
    assert folded[0].segment.segment_key == "asset"


def test_frames_preserved_and_ordering():
    cr = ChannelResult("visual", [vh("a", 10, "s1", 0.6), vh("b", 200, "s2", 0.9),
                                  vh("c", 400, "s3", 0.7), vh("a2", 12, "s1", 0.5)])
    folded = fold_channel(cr)
    assert [f.segment.segment_key for f in folded] == ["s2", "s3", "s1"]
    assert len(folded[-1].frames) == 2          # 簇内非代表帧未丢弃


def test_error_channel_folds_empty():
    assert fold_channel(ChannelResult("visual", [], error="x")) == []