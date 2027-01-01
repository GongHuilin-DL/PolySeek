# app/modules/search/dsl.py
"""查询 DSL：前端四卡（T-s / T-c / V / F）的查询意图模型（POST /api/search 请求体）。
决策锁定：
- T-s 三种模式（ADR-08）：prefilter 硬约束 / channel 独立召回 / both（默认）
- 折叠参数：t_cluster_seconds、use_scene_id
- per_asset_limit：每个资产最多展示的片段数（0=不限），展示层策略，对应 ES field collapse 语义
"""
from typing import Literal

from pydantic import BaseModel, Field, field_validator, model_validator

from app.modules.search.tag_expr import MAX_EXPR_LEN, TagExprError, parse as parse_tag_expr


class Filters(BaseModel):
    """T-s 结构化条件（第 2 步实装）。全部可空；mode 不算条件。"""
    tags_all: list[str] = Field(default_factory=list)      # 全部命中 → array_has_all
    tags_any: list[str] = Field(default_factory=list)      # 任一命中 → array_has_any
    tag_expr: str | None = Field(default=None, max_length=MAX_EXPR_LEN)  # 布尔表达式（见 tag_expr.py）
    duration_gte: float | None = None                      # 秒
    duration_lte: float | None = None
    has_mosaic: bool | None = None
    media_type: Literal["image", "video"] | None = None
    mode: Literal["prefilter", "channel", "both"] = "both"

    @field_validator("tag_expr")
    @classmethod
    def _check_tag_expr(cls, v):
        if v is None or not v.strip():
            return None
        try:
            parse_tag_expr(v)          # 只解析、不执行；非法表达式在入口即 422
        except TagExprError as e:
            raise ValueError(f"标签表达式不合法: {e}") from e
        return v

    def is_empty(self) -> bool:
        return not (self.tags_all or self.tags_any or self.tag_expr or self.media_type
                    or self.has_mosaic is not None
                    or self.duration_gte is not None or self.duration_lte is not None)


class FusionSpec(BaseModel):
    """加权 RRF：score = Σ w_c / (rrf_k + rank_c)。
    rrf_k 默认 60，对齐 Elasticsearch rank_constant / Milvus RRFRanker；
    可调区间对齐 Milvus 推荐域。权重 ≤ 0 视为关闭该通道参与融合。
    """
    weights: dict[str, float] = Field(
        default_factory=lambda: {"visual": 1.0, "semantic": 1.0, "filter": 1.0, "face": 1.0})
    rrf_k: int = Field(default=60, ge=1, le=16384)


class FoldSpec(BaseModel):
    """视频帧折叠参数（检索编排层后处理器，后端无关）。"""
    t_cluster_seconds: float = Field(default=30.0, gt=0)   # 无 scene_id 时的时间邻近阈值
    use_scene_id: bool = True                              # 有 scene_id 时以场景边界聚类


class SearchRequest(BaseModel):
    """至少启用一个通道；未实装通道由编译器显式拒绝（channel_not_ready），不静默忽略。"""
    filters: Filters | None = None                                              # T-s
    semantic_text: str | None = Field(default=None, min_length=1, max_length=512)  # T-c
    visual_image: str | None = None      # V：base64 / dataURL；upload_ref 第 4 步
    face_image: str | None = None        # F：第 3 步实装
    face_granularity: Literal["face", "asset"] = "asset"   # 粒度 A/B，第 3 步实装
    fusion: FusionSpec = Field(default_factory=FusionSpec)
    # top_k: int = Field(default=50, ge=1, le=500)           # 最终返回数（≈ ES size）
    top_k: int = Field(20, ge=1, le=10000)   # 管理面板召回上限最高 10000
    fold: FoldSpec = Field(default_factory=FoldSpec)
    per_asset_limit: int = Field(default=1, ge=0)          # 0 = 不限

    @model_validator(mode="after")
    def _at_least_one_channel(self):
        enabled = [
            self.filters is not None and not self.filters.is_empty(),
            bool(self.semantic_text and self.semantic_text.strip()),
            bool(self.visual_image),
            bool(self.face_image),
        ]
        if not any(enabled):
            raise ValueError("至少启用一个查询通道")
        return self