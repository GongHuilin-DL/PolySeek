"""查询编译器：DSL → 执行计划（通道任务 + 谓词）。

ADR-08 三模式：
  prefilter : 仅硬约束，不作独立通道
  channel   : 仅独立召回，不硬约束向量通道
  both      : 硬约束 + 独立通道（默认）

补充决策：属性类条件（media_type / duration / has_mosaic）不携带相关性信号，
在 both 模式下不得作为独立召回通道 —— 否则 scan() 的存储顺序会以等权 RRF
注入随机噪声，污染语义/视觉通道的排序。只有标签类条件才有命中率排序语义。
"""
import base64
import binascii
from dataclasses import dataclass

from app.modules.search.dsl import Filters, SearchRequest
from app.modules.search.tag_expr import (
    TagExprError, compile_expr, parse as parse_tag_expr, positive_tags)


class ChannelNotReadyError(Exception):
    def __init__(self, channel: str, step: int):
        self.channel, self.step = channel, step
        super().__init__(f"通道 {channel} 将在第 {step} 步实装")


class InvalidImageError(ValueError):
    pass


MAX_IMAGE_BYTES = 10 * 1024 * 1024


def decode_image_b64(s: str) -> bytes:
    if s.startswith("data:"):
        s = s.split(",", 1)[-1]
    try:
        data = base64.b64decode(s, validate=True)
    except (binascii.Error, ValueError) as e:
        raise InvalidImageError("base64 解码失败") from e
    if not data or len(data) > MAX_IMAGE_BYTES:
        raise InvalidImageError("图片为空或超过 10MB")
    return data


def _lit(s: str) -> str:
    """SQL 字符串字面量：单引号加倍，杜绝注入。"""
    return "'" + str(s).replace("'", "''") + "'"


def _tag_list(tags) -> str:
    return "[" + ", ".join(_lit(t) for t in tags) + "]"


def compile_filters(f: Filters | None) -> str:
    """结构化条件 → LanceDB/DataFusion 谓词（不含 is_searchable）。无条件返回 ''。"""
    if f is None or f.is_empty():
        return ""
    parts = []
    if f.tags_all:
        parts.append(f"array_has_all(tags, {_tag_list(f.tags_all)})")
    if f.tags_any:
        parts.append(f"array_has_any(tags, {_tag_list(f.tags_any)})")
    if f.duration_gte is not None:
        parts.append(f"duration >= {float(f.duration_gte)}")
    if f.duration_lte is not None:
        parts.append(f"duration <= {float(f.duration_lte)}")
    if f.has_mosaic is not None:
        parts.append(f"has_mosaic = {'true' if f.has_mosaic else 'false'}")
    if f.media_type:
        parts.append(f"media_type = {_lit(f.media_type)}")
    if f.tag_expr:
        try:
            expr_sql = compile_expr(parse_tag_expr(f.tag_expr))
        except TagExprError as e:
            # DSL 层已校验，这里是防御性兜底；抛同一异常类型以便 router 归 400
            # 而不是 500，且绝不把异常文本拼进谓词。
            raise TagExprError(f"标签表达式不合法: {e}") from e
        if expr_sql:
            parts.append(expr_sql)
    return " AND ".join(parts)


def _and(*conds: str) -> str:
    return " AND ".join(c for c in conds if c)


@dataclass
class ChannelTask:
    channel: str
    payload: object


@dataclass
class ExecutionPlan:
    tasks: list
    base_where: str        # 向量通道用（both/prefilter 时含条件）
    filter_where: str      # T-s 通道用（恒含条件）
    filter_sql: str
    filters: Filters | None
    browse: bool           # 仅 T-s，无向量通道


def compile_query(req: SearchRequest) -> ExecutionPlan:
    fsql = compile_filters(req.filters)
    mode = req.filters.mode if req.filters else "both"
    hard = bool(fsql) and mode in ("prefilter", "both")

    tasks: list[ChannelTask] = []
    if req.visual_image:
        tasks.append(ChannelTask("visual", decode_image_b64(req.visual_image)))
    if req.semantic_text and req.semantic_text.strip():
        tasks.append(ChannelTask("semantic", req.semantic_text.strip()))
    if req.face_image:
        tasks.append(ChannelTask("face", decode_image_b64(req.face_image)))
    has_vector = bool(tasks)

    # —— 核心修复：区分"相关性信号"与"纯属性约束" ——
    f = req.filters
    # 纯 NOT 表达式（如 !mosaic）不携带相关性信号，不应作为独立召回通道：
    # 其命中行必然不含该标签，命中率打分会全体同分 → 等权 RRF 噪声。
    # 它仍会经 fsql 进入 base_where 做硬约束，语义不丢。
    expr_signal = []
    if f and f.tag_expr:
        try:
            expr_signal = positive_tags(parse_tag_expr(f.tag_expr))
        except TagExprError:
            expr_signal = []
    has_tag_signal = bool(f and (f.tags_all or f.tags_any or expr_signal))

    if mode == "channel":
        as_channel = bool(fsql)          # 唯一生效途径，必须保留
    elif mode == "both":
        as_channel = has_tag_signal      # 属性类已被 prefilter 覆盖，不再重复召回
    else:  # prefilter
        as_channel = False

    if as_channel:
        tasks.append(ChannelTask("filter", req.filters))

    if not tasks and fsql:               # 无向量通道 → 退化为纯浏览
        tasks.append(ChannelTask("filter", req.filters))
        as_channel = True

    return ExecutionPlan(
        tasks=tasks,
        base_where=_and("is_searchable = true", fsql if hard else ""),
        filter_where=_and("is_searchable = true", fsql),
        filter_sql=fsql,
        filters=req.filters,
        browse=as_channel and not has_vector,
    )