# app/modules/search/channels/visual.py
import hashlib, threading
from collections import OrderedDict
from typing import Sequence
from app.modules.search.channels.base import AnnChannel

class VisualChannel(AnnChannel):
    name = "visual"
    def __init__(self, *a, cache_size: int = 128, **kw):
        super().__init__(*a, **kw)
        self._cache: OrderedDict[str, Sequence[float]] = OrderedDict()
        self._cache_size, self._lock = cache_size, threading.Lock()
    def _embed(self, payload: bytes):
        key = hashlib.sha256(payload).hexdigest()
        with self._lock:
            if key in self._cache:
                self._cache.move_to_end(key); return self._cache[key]
        vec = self.embedder.embed_image_bytes(payload)
        with self._lock:
            self._cache[key] = vec; self._cache.move_to_end(key)
            while len(self._cache) > self._cache_size:
                self._cache.popitem(last=False)
        return vec