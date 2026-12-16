# app/modules/search/local_node.py
from app.modules.search.broker import NodeResult
from app.modules.search.dsl import SearchRequest
from app.modules.search.service import SearchService


class LocalNodeClient:
    def __init__(self, node_id: str, service: SearchService):
        self.node_id, self.service = node_id, service

    async def run(self, req: SearchRequest) -> NodeResult:
        payload = await self.service.search(req)
        return NodeResult(node_id=self.node_id, channels=payload["channels"],
                          items=payload["items"], browse=payload["browse"],
                          filter_sql=payload.get("filter_sql", ""),
                          elapsed_ms=payload["took_ms"])