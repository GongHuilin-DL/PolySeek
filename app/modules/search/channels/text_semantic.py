# app/modules/search/channels/text_semantic.py
from app.modules.search.channels.base import AnnChannel

class SemanticChannel(AnnChannel):
    name = "semantic"
    def _embed(self, payload: str):
        return self.embedder.embed_text(payload)