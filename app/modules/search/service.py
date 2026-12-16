# app/modules/search/service.py
"""单节点检索编排：四通道并发召回 → 折叠 → 加权 RRF → per-asset 限流 → 水合。

失败语义：
  - 客户端输入错误（未检测到人脸 / 图片非法 / 通道未实装）→ 向上抛，router 转 400
  - 单通道内部故障（索引异常等）→ 隔离为该通道的 error，其余通道继续融合
"""
import asyncio
import time

from app.core.face_embedder import NoFaceDetectedError
from app.modules.search.channels.face import FaceChannel
from app.modules.search.channels.text_filter import FilterChannel
from app.modules.search.channels.text_semantic import SemanticChannel
from app.modules.search.channels.visual import VisualChannel
from app.modules.search.compiler import (
    ChannelNotReadyError, InvalidImageError, compile_query,
)
from app.modules.search.dsl import SearchRequest
from app.modules.search.fusion import rrf_fuse_folded
from app.modules.search.ports import ChannelResult
from app.modules.search.postprocess import fold_channel, fold_faces

CLIENT_ERRORS = (ChannelNotReadyError, InvalidImageError, NoFaceDetectedError)


class SearchService:
    def __init__(self, embedder, index, hydrate, *, top_k_per_channel: int = 200,
                 t_cluster_seconds: float = 30.0, face_embedder=None, face_index=None,
                 face_pick: str = "largest"):
        self.channels = {
            "visual": VisualChannel(index, embedder, top_k_per_channel),
            "semantic": SemanticChannel(index, embedder, top_k_per_channel),
        }
        self.filter_channel = FilterChannel(index, top_k_per_channel)
        self.face_channel = (
            FaceChannel(face_index, face_embedder, top_k_per_channel, pick=face_pick)
            if face_embedder is not None and face_index is not None else None
        )
        self.hydrate = hydrate
        self.t_cluster_seconds = t_cluster_seconds

    async def search(self, req: SearchRequest) -> dict:
        t0 = time.perf_counter()
        plan = compile_query(req)

        async def _run(task):
            tc0 = time.perf_counter()
            try:
                if task.channel == "filter":
                    return await asyncio.to_thread(
                        self.filter_channel.run, task.payload, plan.filter_where)
                if task.channel == "face":
                    if self.face_channel is None:
                        raise ChannelNotReadyError("face", 3)
                    return await asyncio.to_thread(
                        self.face_channel.run, task.payload, plan.base_where)
                return await asyncio.to_thread(
                    self.channels[task.channel].run, task.payload, plan.base_where)
            except CLIENT_ERRORS:
                raise                                  # → router 400
            except Exception as e:                     # 单通道故障隔离
                return ChannelResult(
                    task.channel, [], (time.perf_counter() - tc0) * 1000,
                    error=f"{type(e).__name__}: {e}")

        results = await asyncio.gather(*[_run(t) for t in plan.tasks])

        entries, catalog, face_catalog = [], {}, {}
        for cr in results:
            if cr.error:                               # 故障通道不参与融合
                continue
            if cr.channel == "face":
                folded = fold_faces(cr, req.face_granularity,
                                    t_cluster_seconds=req.fold.t_cluster_seconds,
                                    use_scene_id=req.fold.use_scene_id)
                for h in cr.hits:
                    face_catalog.setdefault((h.node_id, h.asset_id), []).append(
                        {"face_id": h.vector_id, "bbox": h.bbox,
                         "timestamp": h.timestamp, "score": round(h.score, 4)})
            else:
                folded = fold_channel(cr, t_cluster_seconds=req.fold.t_cluster_seconds,
                                      use_scene_id=req.fold.use_scene_id)
            entries.append((cr.channel, folded))
            for fh in folded:
                k = (fh.node_id, fh.asset_id, fh.segment.segment_key)
                cur = catalog.get(k)
                if cur is None or fh.segment.score > cur.score:
                    catalog[k] = fh.segment

        fused = rrf_fuse_folded(entries, req.fusion.weights, req.fusion.rrf_k)

        if req.per_asset_limit:
            seen, kept = {}, []
            for f in fused:
                ak = (f.node_id, f.asset_id)
                c = seen.get(ak, 0)
                if c < req.per_asset_limit:
                    kept.append(f)
                    seen[ak] = c + 1
            fused = kept
        fused = fused[: req.top_k]

        segs_by_asset: dict = {}
        for (node, aid, _key), seg in catalog.items():
            segs_by_asset.setdefault((node, aid), []).append(seg)
        for lst in segs_by_asset.values():
            lst.sort(key=lambda s: -s.score)
        for lst in face_catalog.values():
            lst.sort(key=lambda d: -d["score"])

        items = await asyncio.to_thread(
            self.hydrate, fused, segs_by_asset, plan.browse, face_catalog)

        return {
            "took_ms": round((time.perf_counter() - t0) * 1000, 1),
            "browse": plan.browse,
            "filter_sql": plan.filter_sql,
            "errors": [{"channel": r.channel, "error": r.error}
                       for r in results if r.error],
            "channels": [{"channel": r.channel, "hits": len(r.hits),
                          "elapsed_ms": round(r.elapsed_ms, 1), "error": r.error}
                         for r in results],
            "items": items,
        }