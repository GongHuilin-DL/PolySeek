# app/modules/search/events.py
"""SSE 序列化：把 Broker 事件转成 sse-starlette 需要的 {event, data(str)}。

⚠️ 只能有一个 to_sse 定义。
Broker 产出的是「已水合的 dict items」（service.search → hydrate_hits 的产物），
不是 FusedHit dataclass，因此绝不能再走 serialize_fused 的属性访问路径。
"""
from __future__ import annotations

import json
from dataclasses import asdict, is_dataclass


def dump(obj) -> str:
    """统一 JSON 序列化：中文不转义，未知类型降级为 str。"""
    return json.dumps(obj, ensure_ascii=False, default=str)


def serialize_fused(f) -> dict:
    """兼容工具：FusedHit dataclass → dict；若已是 dict 则原样返回。

    保留给可能直接消费 FusedHit 的旧调用方；Broker 主路径不再使用。
    """
    if isinstance(f, dict):
        return f
    if is_dataclass(f):
        d = asdict(f)
        d.setdefault("segment_key", getattr(f, "segment_key", None))
        return d
    return {"value": str(f)}


def to_sse(name: str, data) -> dict:
    """partial / done / error 三种事件统一透传，data 必须是字符串。"""
    if name not in ("partial", "done", "error"):
        raise ValueError(f"未知 SSE 事件: {name}")
    return {"event": name, "data": dump(data)}