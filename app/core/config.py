# app/core/config.py
"""全局配置（pydantic-settings）。

⚠️ 所有环境变量必须带 MS_ 前缀（env_prefix="MS_"）。

单机模式（默认）：
    MS_NODE_ID=node-A
    MS_DATA_DIR=data-a

联邦网关模式：
    MS_NODE_ID=broker
    MS_DATA_DIR=data-broker
    MS_REMOTE_NODES=node-A=http://127.0.0.1:8001,node-B=http://127.0.0.1:8002
    MS_NODE_TIMEOUT=120
"""
from __future__ import annotations

import json
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_prefix="MS_", extra="ignore")

    # ---------- 节点身份与数据隔离 ----------
    node_id: str = "node-01"
    data_dir: Path = Path("./data")

    # ---------- 联邦（Broker）----------
    # str 而非 list[str]：兼容 "url1,url2" 与 '["url1","url2"]'，CMD 友好
    # 支持带标签写法 "node-A=http://127.0.0.1:8001"
    remote_nodes: str = ""
    node_timeout: float = 120.0
    broker_include_local: bool = False   # True=网关自己也当一个节点（需加载模型）
    federated_rrf: bool = False          # False=按节点内 rrf_score 归并（默认）
                                         # True=按 rank 做联邦 RRF Σ1/(k+rank)

    # ---------- 图文对齐模型 ----------
    siglip_model_id: str = "google/siglip2-base-patch16-256"
    siglip_dim: int = 768
    embed_device: str = "auto"            # auto | cuda | cpu

    # ---------- 检索编排 ----------
    t_cluster_seconds: float = 30.0
    # 每通道召回上限（不是每次都取满）：需 ≥ UI 最大召回 10000，
    # 否则 4 通道最多约 8000 条唯一结果，10000 挡位形同虚设
    top_k_per_channel: int = 10000
    top_k_final: int = 50

    # ---------- 人脸 ----------
    face_model_name: str = "buffalo_l"
    face_dim: int = 512
    face_ctx_id: str = "auto"
    face_det_size: int = 640
    face_min_det_score: float = 0.5
    face_pick: str = "largest"

    api_base_url: str = "http://127.0.0.1:8000"

    # ================= 派生路径（唯一权威来源）=================
    @property
    def sqlite_path(self) -> Path:
        return self.data_dir / "meta.db"

    @property
    def lancedb_dir(self) -> Path:
        return self.data_dir / "lancedb"

    @property
    def annot_dir(self) -> Path:
        return self.data_dir / "annot"

    @property
    def samples_dir(self) -> Path:
        return self.data_dir / "samples"

    # 兼容旧引用：曾是死字段，现指向真实路径，避免误用
    @property
    def db_path(self) -> str:
        return str(self.sqlite_path)

    @property
    def lancedb_uri(self) -> str:
        return str(self.lancedb_dir)

    # ================= 联邦解析 =================
    @property
    def remote_node_specs(self) -> list[tuple[str, str]]:
        """解析 MS_REMOTE_NODES → [(node_id, base_url), ...]"""
        s = (self.remote_nodes or "").strip()
        if not s:
            return []
        if s.startswith("["):
            try:
                raw_items = [str(x) for x in json.loads(s)]
            except (ValueError, TypeError):
                raw_items = []
        else:
            raw_items = s.split(",")

        out: list[tuple[str, str]] = []
        for raw in raw_items:
            item = raw.strip()
            if not item:
                continue
            label = None
            if "=" in item:
                left, _, right = item.partition("=")
                if "://" in right and "/" not in left and ":" not in left:
                    label, item = left.strip(), right.strip()
            url = item.rstrip("/")
            if not url:
                continue
            auto = url.split("://")[-1].replace(":", "-").replace(".", "-").replace("/", "-")
            out.append((label or f"remote-{auto}", url))
        return out

    @property
    def node_urls(self) -> list[str]:
        return [u for _, u in self.remote_node_specs]

    @property
    def is_broker(self) -> bool:
        return bool(self.remote_node_specs)

    # ================= 模型版本标签 =================
    @property
    def face_model_version(self) -> str:
        return f"{self.face_model_name}@insightface"

    @property
    def model_version(self) -> str:
        return self.siglip_model_id.split("/")[-1] + "@hf"


settings = Settings()