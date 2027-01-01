# app/infra/models.py
from datetime import datetime, timezone
from sqlalchemy import String, Text, Float, Boolean, ForeignKey, CheckConstraint, Integer
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

class Base(DeclarativeBase): pass

def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")

# 审计日志来源白名单：与 AuditLog.__table_args__ 的 CHECK 约束同源，避免两处漂移。
# SQLite 的 CHECK 是硬约束，写入不在集合里的值会 IntegrityError；历史上
# MediaIngestor(source="watcher") 的审计全被 _audit() 的 try/except 静默吞掉。
AUDIT_SOURCES = ("web", "api", "cli", "worker")


def normalize_audit_source(v) -> str:
    """把任意来源字符串收敛到 CHECK 允许的集合内（缺省 / 未知 → worker）。

    不改 schema、不改既有合法值；只是杜绝「审计写入违反 CHECK → 被吞掉 →
    看门狗全部审计日志丢失」这类静默失败。
    """
    s = str(v or "").strip().lower()
    return s if s in AUDIT_SOURCES else "worker"

class Asset(Base):
    __tablename__ = "assets"
    asset_id: Mapped[str] = mapped_column(String, primary_key=True)          # uuid
    node_id: Mapped[str] = mapped_column(String, nullable=False)
    media_type: Mapped[str] = mapped_column(String, nullable=False)
    file_path: Mapped[str] = mapped_column(String, nullable=False, unique=True)  # as_posix 绝对路径
    file_hash: Mapped[str | None] = mapped_column(String, unique=True)       # SHA-256
    perceptual_hash: Mapped[str | None] = mapped_column(String)              # pHash
    title: Mapped[str | None] = mapped_column(Text)
    description: Mapped[str | None] = mapped_column(Text)
    duration: Mapped[float | None] = mapped_column(Float)                    # 秒，video only
    resolution: Mapped[str | None] = mapped_column(String)
    has_mosaic: Mapped[bool] = mapped_column(Boolean, default=False)
    is_searchable: Mapped[bool] = mapped_column(Boolean, default=False)      # 只由触发器维护
    embedding_model_version: Mapped[str | None] = mapped_column(String)      # 向量写入成功后才置位
    created_at: Mapped[str] = mapped_column(String, default=_now)
    updated_at: Mapped[str] = mapped_column(String, default=_now, onupdate=_now)
    __table_args__ = (CheckConstraint("media_type IN ('image','video')"),)

class Tag(Base):
    __tablename__ = "tags"
    tag_id: Mapped[str] = mapped_column(String, primary_key=True)
    name: Mapped[str] = mapped_column(String, nullable=False, unique=True)
    category: Mapped[str | None] = mapped_column(String)                     # 可选受控词表

class AssetTag(Base):
    __tablename__ = "asset_tags"
    asset_id: Mapped[str] = mapped_column(ForeignKey("assets.asset_id", ondelete="CASCADE"), primary_key=True)
    tag_id: Mapped[str] = mapped_column(ForeignKey("tags.tag_id", ondelete="CASCADE"), primary_key=True)
    source: Mapped[str] = mapped_column(String, default="manual")
    confidence: Mapped[float | None] = mapped_column(Float)
    __table_args__ = (CheckConstraint("source IN ('manual','ai')"),)

class AssetRelation(Base):
    __tablename__ = "asset_relations"
    from_id: Mapped[str] = mapped_column(ForeignKey("assets.asset_id", ondelete="CASCADE"), primary_key=True)
    to_id: Mapped[str] = mapped_column(ForeignKey("assets.asset_id", ondelete="CASCADE"), primary_key=True)
    relation_type: Mapped[str] = mapped_column(String, primary_key=True)     # frame_of / same_scene / ...
    __table_args__ = (CheckConstraint("from_id <> to_id"),)

class Face(Base):
    __tablename__ = "faces"
    face_id: Mapped[str] = mapped_column(String, primary_key=True)
    asset_id: Mapped[str] = mapped_column(ForeignKey("assets.asset_id", ondelete="CASCADE"), nullable=False)
    bbox: Mapped[str | None] = mapped_column(String)                         # JSON [x1,y1,x2,y2]
    timestamp: Mapped[float | None] = mapped_column(Float)                   # 秒；图片为 null
    model_version: Mapped[str] = mapped_column(String, nullable=False)
    person_id: Mapped[str | None] = mapped_column(String, nullable=True, index=True)  # 新增：身份聚类

class AuditLog(Base):
    __tablename__ = "audit_log"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    operator: Mapped[str | None] = mapped_column(String)
    action: Mapped[str] = mapped_column(String, nullable=False)
    target_ids: Mapped[str | None] = mapped_column(Text)                     # JSON 数组
    before_snapshot: Mapped[str | None] = mapped_column(Text)
    after_snapshot: Mapped[str | None] = mapped_column(Text)
    source: Mapped[str] = mapped_column(String, nullable=False)
    task_id: Mapped[str | None] = mapped_column(String)
    created_at: Mapped[str] = mapped_column(String, default=_now)
    __table_args__ = (CheckConstraint(
        "source IN (" + ",".join("'" + x + "'" for x in AUDIT_SOURCES) + ")"),)

class Task(Base):
    __tablename__ = "tasks"
    task_id: Mapped[str] = mapped_column(String, primary_key=True)
    kind: Mapped[str] = mapped_column(String, nullable=False)      # vlm_annotate | embed | reconcile | ...
    payload: Mapped[str | None] = mapped_column(Text)              # JSON
    status: Mapped[str] = mapped_column(String, default="pending")
    error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[str] = mapped_column(String, default=_now)
    started_at: Mapped[str | None] = mapped_column(String)
    finished_at: Mapped[str | None] = mapped_column(String)
    __table_args__ = (CheckConstraint(
        "status IN ('pending','running','succeeded','failed','cancelled')"),)


class AnnotationSuggestion(Base):
    __tablename__ = "annotation_suggestions"
    suggestion_id: Mapped[str] = mapped_column(String, primary_key=True)
    asset_id: Mapped[str] = mapped_column(ForeignKey("assets.asset_id", ondelete="CASCADE"), nullable=False)
    kind: Mapped[str] = mapped_column(String, nullable=False)      # description | tag
    value: Mapped[str] = mapped_column(Text, nullable=False)
    source: Mapped[str] = mapped_column(String, default="ai")      # ai | human
    status: Mapped[str] = mapped_column(String, default="proposed")  # proposed|approved|rejected
    reviewer: Mapped[str | None] = mapped_column(String)
    created_at: Mapped[str] = mapped_column(String, default=_now)
    reviewed_at: Mapped[str | None] = mapped_column(String)
    __table_args__ = (
        CheckConstraint("kind IN ('description','tag')"),
        CheckConstraint("status IN ('proposed','approved','rejected')"),
    )