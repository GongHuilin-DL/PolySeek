# tests/fakes.py
import math
from dataclasses import replace

from app.core.face_embedder import NoFaceDetectedError
from app.modules.search.ports import ChannelResult, VectorHit


class FakeEmbedder:
    def __init__(self, fail_text: bool = False):
        self.fail_text = fail_text
        self.image_calls = 0

    def embed_text(self, text: str):
        if self.fail_text:
            raise RuntimeError("模型未加载")
        return [0.0, 1.0, 0.0]

    def embed_image_bytes(self, data: bytes):
        self.image_calls += 1
        return [1.0, 0.0, 0.0]


class FakeFaceEmbedder:
    def __init__(self, faces=None, no_face=False):
        self.faces = faces if faces is not None else [([1.0, 0.0], [0, 0, 10, 10], 0.99)]
        self.no_face = no_face

    def embed_query_faces(self, data, pick="largest"):
        if self.no_face:
            raise NoFaceDetectedError("查询图中未检测到人脸")
        return self.faces if pick == "all" else self.faces[:1]

    def detect_faces(self, data):
        if self.no_face:
            raise NoFaceDetectedError("查询图中未检测到人脸")
        return self.faces


def _pass(h, f):
    if f is None:
        return True
    tags = set(h.tags or ())
    if f.tags_all and not set(f.tags_all) <= tags:
        return False
    if f.tags_any and not (set(f.tags_any) & tags):
        return False
    if f.duration_gte is not None and (h.duration is None or h.duration < f.duration_gte):
        return False
    if f.duration_lte is not None and (h.duration is None or h.duration > f.duration_lte):
        return False
    if f.has_mosaic is not None and h.has_mosaic != f.has_mosaic:
        return False
    if f.media_type and h.media_type != f.media_type:
        return False
    return True


class FakeIndex:
    def __init__(self, rows, *, search_filters=None, scan_filters=None):
        self.rows, self.search_filters, self.scan_filters = rows, search_filters, scan_filters

    def search(self, vector, *, where: str, limit: int):
        assert "is_searchable = true" in where
        def cos(a, b):
            na, nb = math.sqrt(sum(x * x for x in a)), math.sqrt(sum(x * x for x in b))
            return sum(x * y for x, y in zip(a, b)) / (na * nb)
        pool = [(h, v) for h, v in self.rows if _pass(h, self.search_filters)]
        scored = sorted(((cos(vector, v), h) for h, v in pool), key=lambda t: -t[0])[:limit]
        return [replace(h, score=sc) for sc, h in scored]

    def scan(self, *, where: str, limit: int):
        assert "is_searchable = true" in where
        return [h for h, _ in self.rows if _pass(h, self.scan_filters)][:limit]


def make_rows():
    def ih(a, tags):
        return VectorHit(a, a, "n1", "image", 0.0, tags=tuple(tags))
    return [(ih("A", ["测试", "海边"]), [1, 1, 0]),
            (ih("B", ["测试"]), [1, 0, 0]),
            (ih("C", ["海边"]), [0, 1, 0]),
            (ih("D", []), [0, 0, 1])]


def make_face_rows():
    return [(VectorHit("f1", "X", "n1", "image", 0.0, bbox="[0,0,10,10]"), [1.0, 0.0]),
            (VectorHit("f2", "X", "n1", "image", 0.0, bbox="[10,0,20,10]"), [0.9, 0.1]),
            (VectorHit("f3", "Y", "n1", "image", 0.0, bbox="[0,0,10,10]"), [0.0, 1.0])]


def make_video_rows(asset="V"):
    spec = [("s1", 10, [1, 0, 0]), ("s1", 12, [1, 0, 0]), ("s1", 14, [0.98, 0.2, 0]),
            ("s2", 200, [0.3, 0.95, 0]), ("s2", 202, [0.3, 0.95, 0]),
            ("s3", 400, [0, 0, 1])]
    rows = []
    for i, (scene, ts, vec) in enumerate(spec):
        h = VectorHit(f"{asset}:{i}", asset, "n1", "video", 0.0, timestamp=float(ts),
                      scene_id=scene, frame_index=i, tags=("测试", "演示视频"), duration=600.0)
        rows.append((h, vec))
    return rows


CREATED = {"A": "2026-01-03", "B": "2026-01-02", "C": "2026-01-01", "D": "2026-01-00",
           "V": "2026-01-05", "X": "2026-01-06", "Y": "2026-01-04"}


def fake_hydrate(fused, segments_by_asset=None, browse=False, face_catalog=None):
    items = []
    for f in fused:
        segs = (segments_by_asset or {}).get((f.node_id, f.asset_id)) or [f.segment]
        faces = (face_catalog or {}).get((f.node_id, f.asset_id), [])
        items.append({"asset_id": f.asset_id, "node_id": f.node_id, "media_type": f.media_type,
                      "rrf_score": round(f.rrf_score, 6),
                      "sources": [{"channel": s.channel, "rank": s.rank, "score": round(s.score, 4)}
                                  for s in f.sources],
                      "segment": {"segment_key": f.segment.segment_key, "timestamp": f.segment.timestamp,
                                  "score": f.segment.score, "scene_id": f.segment.scene_id,
                                  "frame_count": f.segment.frame_count, "face_id": f.segment.face_id,
                                  "bbox": f.segment.bbox},
                      "matched_segment_count": len(segs),
                      "matched_segments": [{"segment_key": s.segment_key, "timestamp": s.timestamp,
                                            "score": s.score, "scene_id": s.scene_id,
                                            "frame_count": s.frame_count} for s in segs],
                      "matched_face_count": len(faces), "matched_faces": faces,
                      "face": ({"face_id": f.segment.face_id, "bbox": f.segment.bbox}
                               if f.segment.face_id else None),
                      "created_at": CREATED.get(f.asset_id, "2026-01-01")})
    if browse:
        items.sort(key=lambda it: (it["created_at"], it["asset_id"]), reverse=True)
    for r, it in enumerate(items, 1):
        it["rank"] = r
    return items


def mk_channel(channel: str, ids: list, node: str = "n1") -> ChannelResult:
    return ChannelResult(channel, [VectorHit(i, i, node, "image", 1.0 - r * 0.01)
                                   for r, i in enumerate(ids, 1)])