"""加权 RRF 融合（Reciprocal Rank Fusion）。

设计约定：
1. 排名驱动：融合分只来自 Σ w/(k+rank)，与通道原始相似度的量纲无关。
2. 通道内去重：同一通道对同一 (node_id, asset_id, segment_key) 只贡献一次，
   取最好名次，避免折叠产出重复 key 时分数被重复累加。
3. 代表片段：由"贡献最大的通道"决定（真正把它推上榜的那个通道），
   不再跨通道比较原始 cosine（视觉 ~0.9 与文本 ~0.3 不可比）。
4. 确定性排序：RRF 降序 → 最好名次 → asset_id → segment_key，全部 None 安全。
"""
from __future__ import annotations

from app.modules.search.ports import ChannelSource, FoldedHit, FusedHit, Segment


def _s(v) -> str:
    """None 安全的排序键。"""
    return v if isinstance(v, str) else ("" if v is None else str(v))


def _fuse(entries, weights: dict, k: int) -> list:
    """entries: list[(channel_name, list[FoldedHit])]，加权 RRF：Σ w/(k+rank)。"""
    k = max(1, int(k))                      # 修复 4：下界校验
    weights = weights or {}
    acc: dict = {}
    best: dict = {}                         # key -> (contrib, rank, score) 选代表片段

    for channel, folded in entries:
        if not folded:                      # 修复 5：空通道跳过
            continue
        try:
            w = float(weights.get(channel, 1.0))
        except (TypeError, ValueError):
            w = 1.0
        if w <= 0:                          # 权重 0 = 关闭该通道
            continue

        seen: set = set()                   # 修复 1：通道内去重
        for rank, fh in enumerate(folded, start=1):
            seg = fh.segment
            if seg is None:                 # 修复 5
                continue
            key = (fh.node_id, fh.asset_id, _s(seg.segment_key))
            if key in seen:
                continue                    # 同通道同 key 只认最好名次
            seen.add(key)

            contrib = w / (k + rank)
            score = float(seg.score or 0.0)
            src = ChannelSource(channel, rank, score)
            cur = acc.get(key)

            if cur is None:
                acc[key] = FusedHit(fh.node_id, fh.asset_id, fh.media_type,
                                    seg.segment_key, contrib, [src], fh.rep, seg)
                best[key] = (contrib, rank, score)
            else:
                cur.rrf_score += contrib
                cur.sources.append(src)
                # 修复 2：按"贡献度 → 名次 → 原始分"选代表，而非跨通道比 cosine
                prev_c, prev_r, prev_s = best[key]
                if (contrib, -rank, score) > (prev_c, -prev_r, prev_s):
                    cur.segment, cur.best = seg, fh.rep
                    best[key] = (contrib, rank, score)

    for f in acc.values():                  # 修复 6：sources 按名次稳定排序
        f.sources.sort(key=lambda s: (s.rank, _s(s.channel)))

    return sorted(
        acc.values(),
        key=lambda f: (-f.rrf_score,
                       min(s.rank for s in f.sources),
                       _s(f.asset_id),
                       _s(f.segment_key)),   # 修复 3：None 安全
    )


def rrf_fuse_folded(entries, weights: dict, k: int = 60) -> list:
    """主入口：各通道已折叠的 FoldedHit 列表做加权 RRF。"""
    return _fuse(entries, weights, k)


def rrf_fuse(results, weights: dict, k: int = 60) -> list:
    """第 1 步兼容入口：原始 VectorHit 按资产粒度融合（segment_key 恒为 'asset'）。"""
    entries = []
    for cr in results:
        if getattr(cr, "error", None):
            continue
        folded = [FoldedHit(h.node_id, h.asset_id, h.media_type,
                            Segment("asset", h.timestamp, h.score, h.scene_id, h.frame_index, 1),
                            h, [h])
                  for h in cr.hits]
        entries.append((cr.channel, folded))
    return _fuse(entries, weights, k)