# app/infra/lancedb_client.py
import lancedb
import pyarrow as pa

from app.core.config import settings
from app.modules.search.ports import VectorHit


def media_schema(dim: int) -> pa.Schema:
    return pa.schema([
        pa.field("vector_id", pa.string(), nullable=False),
        pa.field("asset_id", pa.string(), nullable=False),
        pa.field("node_id", pa.string(), nullable=False),
        pa.field("media_type", pa.string(), nullable=False),
        pa.field("vector", pa.list_(pa.float32(), dim), nullable=False),
        pa.field("model_version", pa.string(), nullable=False),
        pa.field("timestamp", pa.float64()),
        pa.field("scene_id", pa.string()),
        pa.field("frame_index", pa.int32()),
        pa.field("tags", pa.list_(pa.string())),
        pa.field("duration", pa.float64()),
        pa.field("has_mosaic", pa.bool_()),
        pa.field("is_searchable", pa.bool_()),
    ])


def connect():
    settings.lancedb_dir.mkdir(parents=True, exist_ok=True)
    return lancedb.connect(str(settings.lancedb_dir))


def list_table_names(db) -> list:
    """兼容新旧 SDK：list_tables() 返回分页对象，list() 收集全部；旧版回退 table_names()。"""
    try:
        return list(db.list_tables())
    except Exception:
        return list(db.table_names())


def ensure_media_table(db):
    if "media_vectors" in list_table_names(db):
        return db.open_table("media_vectors")
    return db.create_table("media_vectors", schema=media_schema(settings.siglip_dim))


def ensure_scalar_indexes(tbl):
    """幂等：已建过的列跳过。BTREE=范围 / BITMAP=低基数 / LABEL_LIST=标签列表。"""
    indexed = set()
    try:
        for idx in tbl.list_indices():
            cols = idx.get("columns") if isinstance(idx, dict) else getattr(idx, "columns", None)
            if cols:
                indexed.update(cols if isinstance(cols, (list, tuple)) else [cols])
    except Exception:
        pass
    for col, kind in [("is_searchable", "BITMAP"), ("has_mosaic", "BITMAP"),
                      ("media_type", "BITMAP"), ("duration", "BTREE"), ("tags", "LABEL_LIST")]:
        if col not in indexed:
            tbl.create_scalar_index(col, index_type=kind)


def upsert_rows(tbl, rows: list):
    # ✅ 防御性修复：如果意外传入单个字典，自动包装为列表
    if isinstance(rows, dict):
        rows = [rows]
        
    (tbl.merge_insert("vector_id")
        .when_matched_update_all()
        .when_not_matched_insert_all()
        .execute(rows))


def sync_projection(tbl, asset_id: str, *, tags, duration, has_mosaic, is_searchable):
    """标签/元数据变更后调用：只改标量列，向量原样回写，不重算嵌入。"""
    rows = tbl.to_lance().to_table(filter=f"asset_id = '{asset_id}'").to_pylist()
    for r in rows:
        r.update(tags=tags, duration=duration, has_mosaic=has_mosaic, is_searchable=is_searchable)
    if rows:
        upsert_rows(tbl, rows)


class LanceVectorIndex:
    """VectorIndex 端口的 LanceDB 适配器（检索路径只读）。"""

    def __init__(self, table):
        self._t = table

    @staticmethod
    def _to_hit(r: dict, score: float) -> VectorHit:
        return VectorHit(vector_id=r["vector_id"], asset_id=r["asset_id"], node_id=r["node_id"],
                         media_type=r["media_type"], score=score,
                         timestamp=r.get("timestamp"), scene_id=r.get("scene_id"),
                         frame_index=r.get("frame_index"),
                         tags=tuple(r.get("tags") or ()), duration=r.get("duration"),
                         has_mosaic=bool(r.get("has_mosaic")),
                         bbox=r.get("bbox"))

    def search(self, vector, *, where: str, limit: int):
        # 当前 SDK：distance_type 是链式方法，不是 search() 的关键字参数
        q = self._t.search(list(vector), vector_column_name="vector").distance_type("cosine")
        if where:
            q = q.where(where, prefilter=True)
        return [self._to_hit(r, 1.0 - float(r["_distance"])) for r in q.limit(limit).to_list()]

    def scan(self, *, where: str, limit: int):
        """T-s：query=None → 纯标量扫描（LanceEmptyQueryBuilder），不触发向量计算。"""
        q = self._t.search()
        if where:
            q = q.where(where, prefilter=True)
        return [self._to_hit(r, 0.0) for r in q.limit(limit).to_list()]

def face_schema(dim: int = 512) -> pa.Schema:
    return pa.schema([
        pa.field("vector_id", pa.string(), nullable=False),   # = face_id
        pa.field("asset_id", pa.string(), nullable=False),
        pa.field("node_id", pa.string(), nullable=False),
        pa.field("media_type", pa.string(), nullable=False),
        pa.field("vector", pa.list_(pa.float32(), dim), nullable=False),
        pa.field("model_version", pa.string(), nullable=False),
        pa.field("timestamp", pa.float64()),
        pa.field("scene_id", pa.string()),
        pa.field("frame_index", pa.int32()),
        pa.field("bbox", pa.string()),
        pa.field("person_id", pa.string()),                   # 预留身份聚类，Step 3 为 null
        pa.field("tags", pa.list_(pa.string())),
        pa.field("duration", pa.float64()),
        pa.field("has_mosaic", pa.bool_()),
        pa.field("is_searchable", pa.bool_()),
    ])

def ensure_face_table(db, dim: int = 512):
    if "face_vectors" in list_table_names(db):
        return db.open_table("face_vectors")
    return db.create_table("face_vectors", schema=face_schema(dim))        