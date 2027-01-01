# app/modules/search/channels/text_filter.py
import time
from dataclasses import replace

from app.modules.search.ports import ChannelResult


class FilterChannel:
    """T-s：纯标量扫描，不触发任何向量计算。
    打分 = 请求标签命中率；同分按 asset_id 定序（确定性）。"""
    name = "filter"

    def __init__(self, index, top_k: int):
        self.index, self.top_k = index, top_k

    def run(self, filters, where: str) -> ChannelResult:
        t0 = time.perf_counter()
        try:
            hits = self.index.scan(where=where, limit=self.top_k)
            req = set((filters.tags_all or []) + (filters.tags_any or []))
            # 标签表达式也要携带相关性信号：否则 req 为空 → 所有命中同分 1.0，
            # 退化为按 asset_id 定序，会以等权 RRF 注入噪声（compiler.py 已明确
            # 禁止属性类条件产生这种噪声）。用 AST 的标签清单做命中率打分。
            if getattr(filters, "tag_expr", None):
                try:
                    from app.modules.search.tag_expr import (
                        parse as parse_tag_expr, positive_tags)
                    node = parse_tag_expr(filters.tag_expr)
                    if node is not None:
                        req |= set(positive_tags(node))
                except Exception:
                    pass          # DSL 层已校验；异常时退回 tags_all/any 语义
            scored = []
            for h in hits:
                ov = (len(req & set(h.tags or ())) / len(req)) if req else 1.0
                scored.append(replace(h, score=ov))
            scored.sort(key=lambda h: (-h.score, h.asset_id))
            return ChannelResult(self.name, scored, (time.perf_counter() - t0) * 1000)
        except Exception as e:
            return ChannelResult(self.name, [], (time.perf_counter() - t0) * 1000,
                                 error=f"{type(e).__name__}: {e}")