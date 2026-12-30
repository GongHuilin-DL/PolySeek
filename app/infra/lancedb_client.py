# app/infra/lancedb_client.py
import json
import os
import time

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
    rows = tbl.to_lance().to_table(filter=f"asset_id = {sql_lit(asset_id)}").to_pylist()
    for r in rows:
        r.update(tags=tags, duration=duration, has_mosaic=has_mosaic, is_searchable=is_searchable)
    if rows:
        upsert_rows(tbl, rows)


# ================= 批量投影同步（Q1 / Q2）=================
def sql_lit(v) -> str:
    """LanceDB/DataFusion 字符串字面量：单引号加倍，杜绝注入（与 admin._sql_in 同口径）。"""
    return "'" + str(v).replace("'", "''") + "'"


def _sql_str_list(values) -> str:
    return ", ".join(sql_lit(v) for v in values)


def _projection_current(r: dict) -> dict:
    """与 sync_projection 写入的 4 个标量列逐一对应（不做排序，严格比较）。"""
    return {"tags": r.get("tags"), "duration": r.get("duration"),
            "has_mosaic": r.get("has_mosaic"), "is_searchable": r.get("is_searchable")}


def sync_projections(tbl, updates: dict, *, batch: int = 500) -> int:
    """批量版 sync_projection：N 次「按 asset_id 全行读 + merge_insert」→ 1 次批量读 + 分块写。

    updates: {asset_id: {"tags":..., "duration":..., "has_mosaic":..., "is_searchable":...}}
    与逐资产版本写入的目标值完全相同；额外做 Q2 漂移检测：4 个标量列已等于目标值的行
    不参与 upsert（no-op 写本来就不改行值，跳过只是少生成碎片）。

    返回实际回写的行数。检索路径、行值、向量数值一律不变。
    """
    if not updates:
        return 0
    ids = list(updates)
    rows: list[dict] = []
    chunk = max(1, int(batch))
    for i in range(0, len(ids), chunk):
        part = ids[i:i + chunk]
        try:
            rows.extend(tbl.to_lance().to_table(
                filter=f"asset_id IN ({_sql_str_list(part)})").to_pylist())
        except Exception:
            # 旧 SDK 不支持 IN 谓词时回退逐资产读，语义不变
            for aid in part:
                rows.extend(tbl.to_lance().to_table(
                    filter=f"asset_id = {sql_lit(aid)}").to_pylist())

    fixed: list[dict] = []
    for r in rows:
        want = updates.get(r["asset_id"])
        if want is None:
            continue
        target = {"tags": want["tags"], "duration": want["duration"],
                  "has_mosaic": want["has_mosaic"], "is_searchable": want["is_searchable"]}
        # 严格比较（含 tags 顺序）：只有完全相等才跳过，绝不会因为比较而少写/改值
        if _projection_current(r) == target:
            continue
        r.update(target)
        fixed.append(r)

    for i in range(0, len(fixed), chunk):
        upsert_rows(tbl, fixed[i:i + chunk])
    return len(fixed)


# ================= optimize 跨进程时间窗节流（Q5-B）=================
_OPTIMIZE_STATE = ".optimize_state.json"


def _optimize_state_path():
    return settings.data_dir / _OPTIMIZE_STATE


def _read_optimize_state() -> dict:
    """损坏 / 缺失 / 类型异常 → 空 dict（fail-safe：随后会执行 optimize）。"""
    try:
        p = _optimize_state_path()
        if not p.exists():
            return {}
        d = json.loads(p.read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _mark_optimized(key: str, now: float) -> None:
    """原子写（os.replace）；只更新自己的 key，减少并发丢失更新的影响。"""
    p = _optimize_state_path()
    tmp = p.with_name(p.name + f".tmp.{os.getpid()}")
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        state = _read_optimize_state()
        state[key] = now
        tmp.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, p)
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except Exception:
            pass


def maybe_optimize(tbl, *, min_interval: float = 0, key: str | None = None,
                   print_skip: bool = True) -> bool:
    """距上次成功 optimize 不足 min_interval 秒则跳过；否则执行并登记时间。

    min_interval <= 0 时精确等价于现状（无条件 optimize）。
    key 默认取表名；状态文件位于 MS_DATA_DIR 内、每节点一份（已确认接受）。
    fail-safe：状态缺失/损坏/时钟回拨 → 一律执行 optimize，绝不因状态问题漏整理。
    optimize 只做物理碎片合并，不改任何行值、不改检索结果。
    """
    interval = float(min_interval or 0)
    tbl_key = key or getattr(tbl, "name", None)
    if interval > 0 and tbl_key:
        last = _read_optimize_state().get(str(tbl_key))
        now = time.time()
        if isinstance(last, (int, float)) and 0 <= now - last < interval:
            if print_skip:
                print(f"[SKIP] optimize({tbl_key})：距上次 {now - last:.0f}s < {interval:.0f}s")
            return False
    try:
        tbl.optimize()
    except Exception:
        # 与既有调用点一致：optimize 失败不是致命错误；失败则不登记，下次还会尝试
        raise
    if tbl_key:
        _mark_optimized(str(tbl_key), time.time())
    return True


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