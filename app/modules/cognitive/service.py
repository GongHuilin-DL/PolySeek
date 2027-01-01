# app/modules/cognitive/service.py
"""认知增强服务：意图路由、查询改写、多模态 RAG。

设计要点：
  - LLM 调用是同步阻塞的 → 一律经 asyncio.to_thread，绝不阻塞事件循环
  - LLM 输出不可信 → 权重/媒体类型/标签全部消毒后再进 DSL
  - 标签去重必须保序（dict.fromkeys），set() 会因哈希随机化破坏可复现性
"""
from __future__ import annotations

import asyncio
import json
import re
from dataclasses import dataclass, field

from app.modules.search.dsl import Filters, FusionSpec, SearchRequest

KNOWN_CHANNELS = ("visual", "semantic", "filter", "face")
DEFAULT_WEIGHTS = {c: 1.0 for c in KNOWN_CHANNELS}
RAG_HINTS = ("什么", "总结", "描述", "有没有", "多少", "哪些", "是否",
             "介绍", "概括", "讲讲", "看看这")


@dataclass
class CognitivePlan:
    rewritten_text: str | None = None
    tags: list[str] = field(default_factory=list)
    media_type: str | None = None
    weights: dict = field(default_factory=lambda: dict(DEFAULT_WEIGHTS))
    needs_rag: bool = False
    degraded: bool = False           # True = LLM 不可用/解析失败，走了降级


SYSTEM_PROMPT = """你是一个多媒体检索意图分析专家。分析用户查询，只输出 JSON 格式的检索策略。

字段规则：
1. rewritten_text: 把口语化描述改写为适合视觉模型(SigLIP)的简洁描述词，中英文均可。
   例："那个穿红衣服在笑的女孩" -> "red dress girl smiling, portrait"
2. tags: 提取明确的实体/场景名词标签，6-12 个，不要人名、不要形容词句子。
3. media_type: 明确找视频填 "video"，明确找图片填 "image"，否则 null。
4. weights: 四通道权重 visual/semantic/filter/face，取值 0~3。
   强调"找这个人/长相" -> 提高 face；强调场景氛围 -> 提高 visual/semantic；
   有明确标签词 -> 提高 filter。不确定的通道保持 1.0。
5. needs_rag: 用户在提问（"图里有什么""总结一下"）填 true；只是找图找人填 false。

只输出 JSON 本身，不要 markdown 代码块、不要任何解释文字。
示例：
{"rewritten_text":"sunset beach silhouette","tags":["海滩","日落"],"media_type":null,"weights":{"visual":1.2,"semantic":1.0,"filter":1.0,"face":0.5},"needs_rag":false}"""


def _extract_json(text: str) -> dict | None:
    """括号配平扫描，取第一个完整 JSON 对象（比贪婪正则稳）。"""
    if not text:
        return None
    s = re.sub(r"```(?:json)?|```", "", text).strip()
    for start, ch in enumerate(s):
        if ch != "{":
            continue
        depth = 0
        for end in range(start, len(s)):
            if s[end] == "{":
                depth += 1
            elif s[end] == "}":
                depth -= 1
                if depth == 0:
                    try:
                        d = json.loads(s[start:end + 1])
                    except (ValueError, TypeError):
                        break
                    if isinstance(d, dict):
                        return d
                    break
        break
    return None


def _clean_tags(raw) -> list[str]:
    if not isinstance(raw, (list, tuple)):
        return []
    out = []
    for t in raw:
        s = str(t).strip()
        if s and len(s) <= 32:
            out.append(s)
    return list(dict.fromkeys(out))[:8]          # 保序去重


def _clean_weights(raw) -> dict:
    w = dict(DEFAULT_WEIGHTS)
    if isinstance(raw, dict):
        for k, v in raw.items():
            if k not in KNOWN_CHANNELS:
                continue
            try:
                f = float(v)
            except (TypeError, ValueError):
                continue
            if f != f:                            # NaN
                continue
            w[k] = max(0.0, min(3.0, f))
    if sum(w.values()) <= 0:                      # 全 0 会关掉所有通道
        w = dict(DEFAULT_WEIGHTS)
    return w


def _clean_media_type(raw) -> str | None:
    s = str(raw).strip().lower() if raw is not None else ""
    return s if s in ("image", "video") else None


class CognitiveService:
    def __init__(self, llm_pool):
        self.llm = llm_pool

    # ---------------- 意图分析 ----------------
    def analyze(self, user_text: str, has_image: bool = False) -> CognitivePlan:
        """同步版（供脚本调用）。Web 路径请用 aanalyze，避免阻塞事件循环。"""
        text = (user_text or "").strip()
        if not text:
            return CognitivePlan(rewritten_text=None,
                                 weights=dict(DEFAULT_WEIGHTS), degraded=False)
        prompt = (f'用户查询: "{text}"\n'
                  f'是否附带查询图片: {"是" if has_image else "否"}')
        try:
            raw = self.llm.chat(prompt, SYSTEM_PROMPT)
            d = _extract_json(raw)
            if d is None:
                raise ValueError("LLM 未返回可解析 JSON")
            needs_rag = bool(d.get("needs_rag", False)) or any(h in text for h in RAG_HINTS)
            return CognitivePlan(
                rewritten_text=(str(d.get("rewritten_text") or "").strip() or None),
                tags=_clean_tags(d.get("tags")),
                media_type=_clean_media_type(d.get("media_type")),
                weights=_clean_weights(d.get("weights")),
                needs_rag=needs_rag,
            )
        except Exception as e:
            print(f"[Cognitive] 意图分析降级（原始文本直用）: {type(e).__name__}: {e}")
            return CognitivePlan(
                rewritten_text=text, tags=[], media_type=None,
                weights=dict(DEFAULT_WEIGHTS),
                needs_rag=any(h in text for h in RAG_HINTS),
                degraded=True,
            )

    async def aanalyze(self, user_text: str, has_image: bool = False) -> CognitivePlan:
        return await asyncio.to_thread(self.analyze, user_text, has_image)

    # ---------------- 组装增强请求 ----------------
    def build_search_request(self, plan: CognitivePlan, original_req: dict) -> SearchRequest:
        src = original_req or {}

        # filters：不修改调用方传入的 dict
        filters = dict(src.get("filters") or {})
        # 用户显式写了标签表达式时以表达式为准：AI 提取的标签只作展示，
        # 不再并进 tags_any —— 否则会被 compile_filters 以 AND 追加，
        # 把用户写好的 `cat OR dog` 意外收窄成「还要命中 AI 标签」。
        if filters.get("tag_expr"):
            merged_tags = [str(t).strip() for t in (filters.get("tags_any") or [])
                           if str(t).strip()]
        else:
            merged_tags = list(dict.fromkeys(
                [str(t).strip() for t in (filters.get("tags_any") or []) if str(t).strip()]
                + list(plan.tags)))
        if merged_tags:
            filters["tags_any"] = merged_tags
        if plan.media_type:
            filters["media_type"] = plan.media_type
        if filters.get("mode") not in ("prefilter", "channel", "both"):
            filters.pop("mode", None)

        # fusion：原始权重 + 计划权重
        fusion = dict(src.get("fusion") or {})
        base_w = dict(DEFAULT_WEIGHTS)
        base_w.update({k: float(v) for k, v in (fusion.get("weights") or {}).items()
                       if k in KNOWN_CHANNELS})
        base_w.update(plan.weights or {})
        if src.get("face_image"):                 # 明确以脸搜脸，保证 face 不被压成 0
            base_w["face"] = max(base_w.get("face", 1.0), 1.0)
        if src.get("visual_image"):
            base_w["visual"] = max(base_w.get("visual", 1.0), 1.0)
        fusion["weights"] = base_w
        if not isinstance(fusion.get("rrf_k"), int):
            fusion.pop("rrf_k", None)

        text = (plan.rewritten_text or src.get("semantic_text") or "").strip() or None
        visual = src.get("visual_image") or None
        face = src.get("face_image") or None

        if not any([text, visual, face, merged_tags, filters.get("media_type"),
                    filters.get("tag_expr"), filters.get("tags_all"),
                    filters.get("has_mosaic") is not None,
                    filters.get("duration_gte") is not None,
                    filters.get("duration_lte") is not None]):
            raise ValueError("智能搜索需要至少一个有效输入（文本 / 图片 / 标签 / 过滤条件）")

        kwargs = dict(
            semantic_text=text, visual_image=visual, face_image=face,
            filters=Filters(**filters) if filters else None,
            fusion=FusionSpec(**fusion),
            top_k=int(src.get("top_k") or 20),
        )
        # 透传展示层参数，避免智能模式悄悄改变折叠/限流行为
        if isinstance(src.get("per_asset_limit"), int):
            kwargs["per_asset_limit"] = src["per_asset_limit"]
        if src.get("face_granularity") in ("face", "asset"):
            kwargs["face_granularity"] = src["face_granularity"]
        if isinstance(src.get("fold"), dict):
            kwargs["fold"] = src["fold"]
        return SearchRequest(**kwargs)

    # ---------------- RAG 总结 ----------------
    async def summarize(self, user_text: str, items: list[dict]) -> str:
        if not items:
            return "未找到任何相关结果。"
        lines = []
        for i, it in enumerate(items[:5], 1):
            title = it.get("title") or it.get("description") or "(无描述)"
            tags = "、".join((it.get("tags") or [])[:6]) or "无标签"
            extra = []
            if it.get("media_type"):
                extra.append(str(it["media_type"]))
            if it.get("node_id"):
                extra.append(f"节点 {it['node_id']}")
            if it.get("timestamp") is not None:
                try:
                    extra.append(f"{float(it['timestamp']):.1f}s")
                except (TypeError, ValueError):
                    pass
            meta = f"（{', '.join(extra)}）" if extra else ""
            lines.append(f"{i}. {title}{meta} 标签: {tags}")

        prompt = (f'用户问题: "{user_text}"\n\n检索到的媒体条目:\n'
                  + "\n".join(lines)
                  + "\n\n请用 2-4 句中文回答用户问题，指出主要场景/主体与数量分布。"
                    "只依据上面给出的信息，不要编造未出现的内容。")
        try:
            return await asyncio.to_thread(
                self.llm.chat, prompt, "你是一个严谨的多媒体库管理员，只依据给定信息回答。")
        except Exception as e:
            return f"(总结生成失败: {type(e).__name__}: {e})"