# app/modules/search/postprocess.py
"""视频帧折叠：单节点召回之后、RRF 之前。
- 有 scene_id：同场景归一簇，跨场景绝不合并（场景边界优先）
- 无 scene_id：时间邻近聚类，间隔 < T_cluster 归一簇
- 每簇取最高分帧为代表参与排名；簇内其余帧保留在 frames
- 图片不折叠，matched_segment_count 恒 1
后端无关：LanceDB / 未来 pgvector 复用同一份代码。
"""
from app.modules.search.ports import ChannelResult, FoldedHit, Segment, VectorHit


def _cluster(frames: list, t_cluster: float, use_scene: bool) -> list:
    frames = sorted(frames, key=lambda h: (h.timestamp if h.timestamp is not None else float("inf"),
                                           h.frame_index if h.frame_index is not None else 0))
    clusters: list = []
    for h in frames:
        if not clusters:
            clusters.append([h])
            continue
        prev = clusters[-1][-1]
        if use_scene and h.scene_id is not None and prev.scene_id is not None:
            same = h.scene_id == prev.scene_id
        else:
            a = prev.timestamp if prev.timestamp is not None else 0.0
            b = h.timestamp if h.timestamp is not None else 0.0
            same = (b - a) < t_cluster
        clusters[-1].append(h) if same else clusters.append([h])
    return clusters


def fold_channel(cr: ChannelResult, *, t_cluster_seconds: float = 30.0,
                 use_scene_id: bool = True) -> list:
    if cr.error:
        return []
    by_asset: dict = {}
    for h in cr.hits:
        by_asset.setdefault((h.node_id, h.asset_id), []).append(h)

    out: list = []
    for (node, aid), hs in by_asset.items():
        if hs[0].media_type != "video":
            rep = max(hs, key=lambda h: h.score)
            seg = Segment("asset", rep.timestamp, rep.score, rep.scene_id, rep.frame_index, 1)
            out.append(FoldedHit(node, aid, hs[0].media_type, seg, rep, [rep]))
            continue
        for cl in _cluster(hs, t_cluster_seconds, use_scene_id):
            rep = max(cl, key=lambda h: h.score)
            key = rep.scene_id if (use_scene_id and rep.scene_id) else f"t{int(cl[0].timestamp or 0)}"
            seg = Segment(key, rep.timestamp, rep.score, rep.scene_id, rep.frame_index, len(cl))
            out.append(FoldedHit(node, aid, "video", seg, rep, cl))

    out.sort(key=lambda f: (-f.segment.score, f.asset_id, f.segment.segment_key))
    return out


def dedup_assets(cr: ChannelResult) -> ChannelResult:
    """保留：无时间戳的静态资产去重仍可用（第 1 步接口兼容）。"""
    best: dict = {}
    for h in cr.hits:
        key = (h.node_id, h.asset_id)
        if key not in best or h.score > best[key].score:
            best[key] = h
    return ChannelResult(cr.channel, sorted(best.values(), key=lambda h: -h.score),
                         cr.elapsed_ms, cr.error)
                    
def fold_faces(cr: ChannelResult, granularity: str = "asset", *,
               t_cluster_seconds: float = 30.0, use_scene_id: bool = True) -> list:
    """F 通道折叠：粒度 face=每脸一位置；asset=图片取最高分脸/视频按场景簇。"""
    if cr.error:
        return []
    by_asset: dict = {}
    for h in cr.hits:
        by_asset.setdefault((h.node_id, h.asset_id), []).append(h)
    out: list = []
    for (node, aid), hs in by_asset.items():
        media = hs[0].media_type
        if granularity == "face":
            for h in hs:
                seg = Segment(h.vector_id, h.timestamp, h.score, h.scene_id, h.frame_index, 1,
                              face_id=h.vector_id, bbox=h.bbox)
                out.append(FoldedHit(node, aid, media, seg, h, [h]))
        elif media != "video":
            rep = max(hs, key=lambda h: h.score)
            seg = Segment("asset", rep.timestamp, rep.score, rep.scene_id, rep.frame_index, len(hs),
                          face_id=rep.vector_id, bbox=rep.bbox)
            out.append(FoldedHit(node, aid, media, seg, rep, hs))
        else:
            for cl in _cluster(hs, t_cluster_seconds, use_scene_id):
                rep = max(cl, key=lambda h: h.score)
                key = rep.scene_id if (use_scene_id and rep.scene_id) else f"t{int(cl[0].timestamp or 0)}"
                seg = Segment(key, rep.timestamp, rep.score, rep.scene_id, rep.frame_index, len(cl),
                              face_id=rep.vector_id, bbox=rep.bbox)
                out.append(FoldedHit(node, aid, "video", seg, rep, cl))
    out.sort(key=lambda f: (-f.segment.score, f.asset_id, f.segment.segment_key))
    return out                    