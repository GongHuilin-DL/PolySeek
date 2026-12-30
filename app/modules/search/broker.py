# app/modules/search/broker.py
"""Broker：单节点直连 / 多节点联邦，两种模式统一编排。

融合策略：
  - 单节点：原样透传 service 的 rrf_score（保证与单机基线完全一致）
  - 多节点默认：按 rrf_score 归并（各节点 fusion 参数相同，分数量纲可比）
  - MS_FEDERATED_RRF=1：按节点内 rank 做联邦 RRF Σ 1/(rrf_k+rank)

跨节点同资产按 (node_id, asset_id) 命名空间区分，不合并。
"""
from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field
from typing import AsyncIterator, Protocol

from app.core.config import settings
from app.core.face_embedder import NoFaceDetectedError
from app.modules.search.compiler import ChannelNotReadyError, InvalidImageError
from app.modules.search.dsl import SearchRequest

# 客户端输入错误 → 传播成 400，不能当成节点故障吞掉
CLIENT_ERRORS = (ChannelNotReadyError, InvalidImageError, NoFaceDetectedError)


@dataclass
class NodeResult:
    node_id: str
    channels: list = field(default_factory=list)
    items: list = field(default_factory=list)
    browse: bool = False
    filter_sql: str = ""
    elapsed_ms: float = 0.0
    client_error: dict | None = None      # 远端 400（如未检测到人脸），不算宕机


class NodeClient(Protocol):
    node_id: str

    async def run(self, req: SearchRequest) -> NodeResult | dict: ...


class Broker:
    def __init__(self, clients: list):
        self.clients = {c.node_id: c for c in clients}

    # ---------- 单节点执行 + 类型归一 ----------
    async def _run_one(self, client, req: SearchRequest):
        try:
            res = await client.run(req)
            if isinstance(res, dict):          # 兼容直接返回 dict 的客户端
                res = NodeResult(
                    node_id=res.get("node_id", client.node_id),
                    channels=res.get("channels", []),
                    items=res.get("items", []),
                    browse=res.get("browse", False),
                    filter_sql=res.get("filter_sql", ""),
                    elapsed_ms=res.get("took_ms", 0.0),
                    client_error=res.get("client_error"),
                )
            return "ok", res
        except CLIENT_ERRORS:
            raise                              # → router 400 / stream error
        except Exception as e:
            return "error", (client.node_id, f"{type(e).__name__}: {e}")

    # ---------- 流式：先到先吐 ----------
    async def run_stream(self, req: SearchRequest) -> AsyncIterator:
        if not self.clients:
            yield ("done", {"items": [], "browse": False, "filter_sql": ""})
            return

        tasks = [asyncio.create_task(self._run_one(c, req)) for c in self.clients.values()]
        partials: list[NodeResult] = []
        try:
            for fut in asyncio.as_completed(tasks):
                status, payload = await fut
                if status == "ok":
                    partials.append(payload)
                    yield ("partial", {
                        "node_id": payload.node_id,
                        "channels": payload.channels,
                        "items": payload.items,
                        "elapsed_ms": round(payload.elapsed_ms, 1),
                        "client_error": payload.client_error,
                    })
                else:
                    node_id, detail = payload
                    yield ("error", {"node_id": node_id, "detail": detail})
        except BaseException:
            for t in tasks:
                t.cancel()
            raise

        browse = bool(partials) and all(p.browse for p in partials)
        merged = self._merge(partials, req.per_asset_limit,
                             req.fusion.rrf_k, settings.federated_rrf,
                             browse=browse)

        # 所有节点都报"客户端输入错误"且无结果 → 抛回 400，而不是假装搜到 0 条
        if not merged and partials and all(p.client_error for p in partials):
            ce = partials[0].client_error or {}
            code = ce.get("code")
            if code == "invalid_face":
                raise NoFaceDetectedError(ce.get("detail") or "查询图中未检测到人脸")
            if code == "invalid_image":
                raise InvalidImageError(ce.get("detail") or "查询图片非法")
            if code == "channel_not_ready":
                raise ChannelNotReadyError(ce.get("channel") or "unknown",
                                           int(ce.get("available_in_step") or 0))

        filter_sql = next((p.filter_sql for p in partials if p.filter_sql), "")
        yield ("done", {"items": merged, "browse": browse, "filter_sql": filter_sql})

    # ---------- 融合 ----------
    @staticmethod
    def _merge(partials: list[NodeResult], per_asset_limit: int,
               rrf_k: int = 60, federated_rrf: bool = False,
               browse: bool = False) -> list:
        rows: list[dict] = []
        multi = len(partials) > 1
        for p in partials:
            for rank, it in enumerate(p.items, 1):
                d = dict(it)                       # 不污染节点原始 dict
                d.setdefault("node_id", p.node_id)
                d["node_rank"] = rank
                d["sources_nodes"] = [p.node_id]
                if multi and federated_rrf:
                    d["rrf_score"] = 1.0 / (rrf_k + rank)
                else:
                    d["rrf_score"] = float(d.get("rrf_score", 0.0))
                rows.append(d)

        if browse:
            # 浏览模式没有相关性分数：与水合层一致按入库时间倒序，
            # 否则 rrf_score 会把 hydrate_hits 已排好的 recency 顺序重新打乱。
            rows.sort(key=lambda d: (str(d.get("created_at") or ""),
                                     str(d.get("asset_id") or ""),
                                     str(d.get("node_id") or "")), reverse=True)
        else:
            # 分数降序；同分按节点内排名、node_id 稳定 tie-break
            rows.sort(key=lambda d: (-float(d.get("rrf_score", 0.0)),
                                     int(d.get("node_rank", 1)),
                                     str(d.get("node_id", ""))))

        if per_asset_limit:
            seen: dict = {}
            kept: list = []
            for d in rows:
                ak = (d.get("node_id"), d.get("asset_id"))
                c = seen.get(ak, 0)
                if c < per_asset_limit:
                    kept.append(d)
                    seen[ak] = c + 1
            rows = kept

        for r, d in enumerate(rows, 1):
            d["rank"] = r
        return rows

    # ---------- 一次性返回 ----------
    async def run(self, req: SearchRequest) -> dict:
        t0 = time.perf_counter()
        events: list = []
        async for name, data in self.run_stream(req):
            events.append((name, data))

        partials = [d for n, d in events if n == "partial"]   # list[dict]
        errors = [d for n, d in events if n == "error"]
        done = next((d for n, d in events if n == "done"), None)

        return {
            "took_ms": round((time.perf_counter() - t0) * 1000, 1),   # 墙钟，非累加
            "browse": done.get("browse", False) if done else False,
            "filter_sql": done.get("filter_sql", "") if done else "",
            "channels": _merge_channels(partials),
            "items": done.get("items", []) if done else [],
            "errors": errors,
            "nodes_queried": len(self.clients),
            "nodes_responded": len(partials),
            "degraded": bool(errors),
            "node_elapsed_ms": {p["node_id"]: p.get("elapsed_ms", 0) for p in partials},
        }


def _merge_channels(partials: list) -> list:
    """聚合各节点通道摘要。partials 是 run_stream yield 出的 dict 列表。"""
    acc: dict = {}
    for p in partials:
        channels = p.get("channels", []) if isinstance(p, dict) else getattr(p, "channels", [])
        for ch in channels:
            if isinstance(ch, dict):
                name = ch.get("channel")
                hits = ch.get("hits", 0)
                elapsed = ch.get("elapsed_ms", 0)
                err = ch.get("error")
                payload = dict(ch)
            else:
                name = getattr(ch, "channel", None)
                hits = getattr(ch, "hits", 0)
                elapsed = getattr(ch, "elapsed_ms", 0)
                err = getattr(ch, "error", None)
                payload = {"channel": name, "hits": hits, "elapsed_ms": elapsed, "error": err}
            if not name:
                continue
            cur = acc.get(name)
            if cur is None:
                acc[name] = payload
            else:
                cur["hits"] = cur.get("hits", 0) + hits
                cur["elapsed_ms"] = max(cur.get("elapsed_ms", 0), elapsed)
                if err and not cur.get("error"):
                    cur["error"] = err
    return list(acc.values())