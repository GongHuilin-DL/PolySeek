# app/modules/search/channels/face.py
import time

from app.core.face_embedder import NoFaceDetectedError
from app.modules.search.ports import ChannelResult


class FaceChannel:
    name = "face"

    def __init__(self, index, face_embedder, top_k, pick="largest"):
        self.index, self.embedder, self.top_k, self.pick = index, face_embedder, top_k, pick

    def run(self, payload: bytes, where: str) -> ChannelResult:
        t0 = time.perf_counter()
        try:
            probes = self.embedder.embed_query_faces(payload, pick=self.pick)
            merged: dict = {}
            for vec, _bbox, _score in probes:                 # 多探针按 face_id 取 max
                for h in self.index.search(vec, where=where, limit=self.top_k):
                    cur = merged.get(h.vector_id)
                    if cur is None or h.score > cur.score:
                        merged[h.vector_id] = h
            hits = sorted(merged.values(), key=lambda h: -h.score)[: self.top_k]
            return ChannelResult(self.name, hits, (time.perf_counter() - t0) * 1000)
        except NoFaceDetectedError:
            raise                                             # → router 400，不吞成空结果
        except Exception as e:
            return ChannelResult(self.name, [], (time.perf_counter() - t0) * 1000,
                                 error=f"{type(e).__name__}: {e}")