# app/modules/search/ports.py
"""检索编排层的端口定义与数据类型。
编排层（service / fusion / postprocess / channels）只依赖本文件的类型与协议，
不依赖 LanceDB / SQLAlchemy / transformers 的具体实现 —— 这是可替换适配器的边界。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Protocol, Sequence


@dataclass(frozen=True)
class VectorHit:
    """向量索引中的一条命中（图片一条；视频帧一条，携带时间/场景信息）。
    tags / duration / has_mosaic 是 T-s 过滤投影列（与 SQLite 同步），
    供 FilterChannel 计算标签命中率。
    """
    vector_id: str
    asset_id: str
    node_id: str
    media_type: str                       # image | video
    score: float                          # cosine 相似度（1 - distance）；T-s 通道为标签命中率
    timestamp: float | None = None        # 秒；视频帧时间码，图片为 None
    scene_id: str | None = None           # PySceneDetect 场景标识；图片为 None
    frame_index: int | None = None
    tags: tuple = ()                      # 过滤投影：元组（frozen 可哈希）
    duration: float | None = None
    has_mosaic: bool = False
    bbox: str | None = None


@dataclass
class ChannelSource:
    """一条命中在某通道的召回来源：通道名 + 该通道内名次 + 该通道分数。
    UI 的“命中来源标注”与“仅由该通道召回”过滤直接消费此结构。
    """
    channel: str                          # visual | semantic | filter | face
    rank: int                             # 1 起
    score: float


@dataclass
class ChannelResult:
    channel: str
    hits: list[VectorHit] = field(default_factory=list)   # 已按 score 降序
    elapsed_ms: float = 0.0
    error: str | None = None              # 单通道故障不拖垮整体（部分失败语义）


@dataclass(frozen=True)
class Segment:
    """折叠后的一个匹配片段（排名单位）。
    视频：一个场景簇；图片：segment_key 恒为 'asset'。
    """
    segment_key: str                      # scene_id（优先）或时间簇键或 'asset'
    timestamp: float | None               # 代表帧时间码
    score: float                          # 代表帧分数
    scene_id: str | None = None
    frame_index: int | None = None
    frame_count: int = 1
    face_id: str | None = None
    bbox: str | None = None


@dataclass
class FoldedHit:
    """折叠结果：一个片段 = 一个排名位置。"""
    node_id: str
    asset_id: str
    media_type: str
    segment: Segment
    rep: VectorHit                        # 簇内最高分代表帧（原始命中）
    frames: list[VectorHit] = field(default_factory=list)   # 簇内全部命中帧，信息不丢弃


@dataclass
class FusedHit:
    """RRF 融合后的结果条目。融合键 = (node_id, asset_id, segment_key)。"""
    node_id: str
    asset_id: str
    media_type: str
    segment_key: str
    rrf_score: float
    sources: list[ChannelSource] = field(default_factory=list)
    best: VectorHit | None = None         # 各通道中分数最高的代表帧
    segment: Segment | None = None        # 当前最佳片段描述


class VectorIndex(Protocol):
    """向量索引端口：LanceDB（现在）/ pgvector（未来）各自实现。"""

    def search(self, vector: Sequence[float], *, where: str, limit: int) -> list[VectorHit]:
        """向量 ANN + prefilter；score = 1 - cosine 距离。"""
        ...

    def scan(self, *, where: str, limit: int) -> list[VectorHit]:
        """纯标量扫描（T-s 通道），不触发任何向量计算。"""
        ...


class Embedder(Protocol):
    """嵌入端口：SigLIP 2（现在）/ 微调或替换模型（未来）各自实现。"""

    def embed_image_bytes(self, data: bytes) -> Sequence[float]:
        ...

    def embed_text(self, text: str) -> Sequence[float]:
        ...