# app/modules/search/remote_node.py
"""远程检索节点客户端：HTTP 调用远端 /api/search，实现 NodeClient 协议。

要点：
  - 超时由 MS_NODE_TIMEOUT 控制（本地 CPU 推理慢，默认 120s）
  - 远端 400（如未检测到人脸）→ 返回空结果 + client_error，不算节点宕机
  - 远端 422/500 → 抛出并带上响应体片段，便于定位
  - 复用 AsyncClient（连接池），关闭时 aclose()
"""
from __future__ import annotations

import logging

import httpx

from app.core.config import settings
from app.modules.search.broker import NodeResult
from app.modules.search.dsl import SearchRequest

logger = logging.getLogger("remote_node")


class RemoteNodeClient:
    def __init__(self, node_id: str, base_url: str, timeout: float | None = None):
        self.node_id = node_id
        self.base_url = base_url.rstrip("/")
        self.timeout = float(timeout if timeout is not None else settings.node_timeout)
        self._client = httpx.AsyncClient(
            timeout=httpx.Timeout(self.timeout, connect=10.0),
            limits=httpx.Limits(max_connections=16, max_keepalive_connections=8),
        )

    async def aclose(self):
        try:
            await self._client.aclose()
        except Exception:
            pass

    async def run(self, req: SearchRequest) -> NodeResult:
        payload = req.model_dump(exclude_none=True)
        url = f"{self.base_url}/api/search"
        try:
            resp = await self._client.post(url, json=payload)
        except httpx.TimeoutException:
            logger.error(f"❌ 节点 {self.node_id} ({self.base_url}) 超时 >{self.timeout}s")
            raise
        except httpx.TransportError as e:
            logger.error(f"❌ 节点 {self.node_id} ({self.base_url}) 连接失败: {type(e).__name__}")
            raise

        # 400 = 业务输入错误（未检测到人脸 / 图片非法），不是宕机
        if resp.status_code == 400:
            try:
                detail = resp.json().get("detail")
            except Exception:
                detail = None
            if not isinstance(detail, dict):
                detail = {"code": "invalid_image", "detail": str(detail or resp.text[:200])}
            logger.warning(f"⚠️ 节点 {self.node_id} 业务 400: {detail.get('code')} {detail.get('detail','')}")
            return NodeResult(node_id=self.node_id, client_error=detail)

        if resp.status_code >= 400:
            body = resp.text[:400].replace("\n", " ")
            logger.error(f"❌ 节点 {self.node_id} HTTP {resp.status_code}: {body}")
            raise RuntimeError(f"HTTP {resp.status_code}: {body}")

        data = resp.json()
        items = data.get("items", [])
        for it in items:
            it["node_id"] = self.node_id      # 注入来源，供联邦区分

        return NodeResult(
            node_id=self.node_id,
            channels=data.get("channels", []),
            items=items,
            browse=data.get("browse", False),
            filter_sql=data.get("filter_sql", ""),
            elapsed_ms=data.get("took_ms", 0.0),
        )