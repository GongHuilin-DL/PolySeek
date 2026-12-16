# app/modules/search/channels/base.py
import time
from typing import Sequence
from app.modules.search.ports import ChannelResult, Embedder, VectorIndex

class AnnChannel:
    name = ""
    def __init__(self, index: VectorIndex, embedder: Embedder, top_k: int):
        self.index, self.embedder, self.top_k = index, embedder, top_k
    def _embed(self, payload) -> Sequence[float]:
        raise NotImplementedError
    def run(self, payload, where: str) -> ChannelResult:
        t0 = time.perf_counter()
        try:
            hits = self.index.search(self._embed(payload), where=where, limit=self.top_k)
            return ChannelResult(self.name, hits, (time.perf_counter() - t0) * 1000)
        except Exception as e:                       # 部分失败：不拖垮其他通道
            return ChannelResult(self.name, [], (time.perf_counter() - t0) * 1000,
                                 error=f"{type(e).__name__}: {e}")