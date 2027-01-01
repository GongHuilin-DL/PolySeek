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
    """标签/元数据变更后调用：只改标量列，向量原样回写，不重算嵌入。

    磁盘优化：4 个标量列已等于目标值的行跳过 upsert。no-op 的 merge_insert
    本来就不改任何行值，但会产生新 version 与 data file；跳过它不改变结果语义，
    只减少入库/批准期间的冗余版本与磁盘占用。严格比较含 tags 顺序。
    """
    rows = tbl.to_lance().to_table(filter=f"asset_id = {sql_lit(asset_id)}").to_pylist()
    target = _projection_current(dict(tags=tags, duration=duration,
                                      has_mosaic=has_mosaic, is_searchable=is_searchable))
    fixed = []
    for r in rows:
        if _projection_current(r) == target:
            continue
        r.update(tags=tags, duration=duration,
                 has_mosaic=has_mosaic, is_searchable=is_searchable)
        fixed.append(r)
    if fixed:
        upsert_rows(tbl, fixed)


# ================= 批量删除（减少逐资产 delete 产生的 version） =================
def delete_where_in(tbl, column: str, values, *, batch: int = 500) -> int:
    """N 次「逐值 delete」→ ceil(N/batch) 次「column IN (...)」delete。

    删除的目标行集合与逐条 delete 完全一致（IN 只是把同一批谓词合并），
    但 Lance 每次 delete 会提交一个新 version；批量化把 version 数从 N 降到
    ceil(N/batch)，显著减少 manifest / deletion 小文件。列裁剪与字面量转义
    复用 _sql_str_list（单引号加倍，杜绝注入）。

    旧 SDK 不支持 IN 谓词时按值逐条回退，语义严格不变。返回实际执行的
    delete 语句条数（便于基准与诊断，不是被删行数）。
    """
    # 列名会直接拼进谓词，只允许已知标识符，杜绝任何形式的谓词注入
    if column not in ("asset_id", "vector_id"):
        raise ValueError(f"delete_where_in 不支持的列: {column}")
    vals = list(dict.fromkeys(str(v) for v in values))
    if not vals:
        return 0
    chunk = max(1, int(batch))
    n = 0
    for i in range(0, len(vals), chunk):
        part = vals[i:i + chunk]
        pred = f"{column} IN ({_sql_str_list(part)})"
        try:
            tbl.delete(pred)
            n += 1
            continue
        except Exception as e_in:
            # 只有「IN 谓词不被支持」才允许回退逐值。用第一个值做一次探测：
            # 逐值 delete 能成功说明是能力问题；否则把原始异常原样抛出，
            # 避免把「磁盘满 / 表被占用」误判成语法问题后重试 500 次。
            first = part[0]
            try:
                tbl.delete(f"{column} = {sql_lit(first)}")
            except Exception:
                raise e_in
            n += 1
            for v in part[1:]:
                tbl.delete(f"{column} = {sql_lit(v)}")
                n += 1
    return n


# ================= 批量清理的一致性护栏 =================
def purge_vectors_for_assets(tbls, asset_ids, *, batch: int = 500) -> list:
    """删除多张向量表中属于 asset_ids 的所有行，并返回可恢复的完整行备份。

    给「清理/去重/体检」脚本用的一致性协议（与 admin.service.delete_asset 同口径）：
        备份 → 删向量 → SQLite commit → 失败则 restore_purged_vectors 补偿写回
    这样无论 commit 失败还是向量删除失败，都不会留下
    「SQLite 已删、向量残留（F 通道仍可召回幽灵人脸）」或
    「向量已删、SQLite 回滚」的单向漂移。

    只按 asset_id 匹配，不 stat 本地原文件、不删任何 SQLite 行、不动磁盘文件。
    任一张表的删除失败都会抛异常（调用方据此不提交 SQLite），绝不静默吞掉。
    """
    ids = list(dict.fromkeys(str(a) for a in asset_ids))
    backup: list = []
    if not ids:
        return backup
    chunk = max(1, int(batch))
    for tbl in tbls:
        if tbl is None:
            continue
        rows: list[dict] = []
        for i in range(0, len(ids), chunk):
            part = ids[i:i + chunk]
            flt = f"asset_id IN ({_sql_str_list(part)})"
            try:
                got = tbl.to_lance().to_table(filter=flt).to_pylist()
            except Exception:
                # 旧 SDK 不支持 IN 谓词时逐资产读回，语义不变
                got = []
                for aid in part:
                    got.extend(tbl.to_lance().to_table(
                        filter=f"asset_id = {sql_lit(aid)}").to_pylist())
            rows.extend(got)
        if rows:
            backup.append((tbl, rows))
        # delete_where_in 只对有行的表也需要执行：asset 可能只有 F 通道残留
        try:
            delete_where_in(tbl, "asset_id", ids, batch=chunk)
        except Exception:
            # 分块删除可能已成功若干批；先把本表及之前各表已删的行全部写回，
            # 再上抛，绝不留下「删了一半」的不可自愈状态。
            restore_purged_vectors(backup)
            raise
    return backup


def restore_purged_vectors(backup: list) -> None:
    """SQLite commit 失败时把 purge_vectors_for_assets 备份的行写回，恢复一致性。"""
    for tbl, rows in backup:
        try:
            upsert_rows(tbl, rows)
        except Exception:
            pass          # 补偿失败也要让原始异常继续上抛，由人工/对账脚本兜底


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


# ================= 双表投影同步（media_vectors + face_vectors）=================
def sync_projection_all(media_tbl, face_tbl, asset_id: str, *,
                        tags, duration, has_mosaic, is_searchable) -> int:
    """逐资产版：把同一份 SQLite 权威投影同步到两张向量表。

    检索的 base_where 恒含 is_searchable = true，且人脸通道同样受该列约束；
    只同步 media_vectors 会让 face_vectors 的 tags/is_searchable 永久漂移
    （批准标签/描述后 F 通道漏召回，soft 隐藏后仍可被召回）。
    face_tbl 为 None 时精确退化为原来的单表行为。
    """
    projection = dict(tags=tags, duration=duration, has_mosaic=has_mosaic,
                      is_searchable=is_searchable)
    for tbl in (media_tbl, face_tbl):
        if tbl is None:
            continue
        sync_projection(tbl, asset_id, **projection)


def sync_projections_all(media_tbl, face_tbl, updates: dict, *, batch: int = 500) -> int:
    """批量版：同一份 updates 同时同步两张表，返回两表实际回写行数之和。

    与 sync_projections 完全复用，逐表独立分块与漂移检测；face_tbl 为 None
    时精确等价于原单表调用。任一表失败都会抛出，由调用方决定补偿/告警。
    """
    total = 0
    for tbl in (media_tbl, face_tbl):
        if tbl is None:
            continue
        total += sync_projections(tbl, updates, batch=batch)
    return total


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


# ================= 入库期在线回收（压低磁盘占用峰值） =================
def _fragment_count(tbl):
    """当前最新 manifest 里的 fragment 数；探测失败返回 None（按阈值处理）。

    ★ 数据/性能双重修复：原实现用 tbl.list_versions() 枚举**全部版本**，
    在 223726 个版本的外置盘上等于把 compact_lancedb.inspect 的「数小时元数据
    风暴」搬进在线回收——每个批边界、每张表都触发一次，启用 --reclaim-every
    反而会让入库彻底卡死。与 scripts/compact_lancedb.py::_frag 同口径：
    LanceDataset.get_version()（无参）只读当前 manifest，是 O(1)；
    实测其 metadata 与 tbl.list_versions()[-1]["metadata"] 逐字一致。
    旧 SDK 无该方法时回退 list_versions()，语义不变。
    metadata 值是字符串（如 '3'），也可能为数值，两种都兼容。
    """
    try:
        ds = tbl.to_lance()
        gv = getattr(ds, "get_version", None)
        if callable(gv):
            v = gv()
            md = v.get("metadata") or {} if isinstance(v, dict) else {}
        else:
            vs = tbl.list_versions()          # 旧 SDK 回退
            md = (vs[-1].get("metadata") or {}) if vs else {}
        f = md.get("total_fragments")
        if isinstance(f, (int, float)):
            return int(f)
        if isinstance(f, str) and f.isdigit():
            return int(f)
    except Exception:
        pass
    return None


def reclaim_old_versions(tbl, *, key: str | None = None,
                         min_fragments: int = 32) -> dict:
    """入库批边界的在线磁盘回收：不改任何行值，只压缩冗余文件。

    核心实测结论（lancedb 0.42.1 / pylance 15.0.0）：
      * 仅 cleanup_old_versions(0) 对「纯新增入库」无效：所有小 fragment 仍被
        当前版本引用，data_files_removed = 0；
      * optimize(cleanup_older_than=timedelta(0)) 一步完成 compact + prune，
        versions 21→1、data files 20→1，且后续可继续写；
      * Lance 官方建议：约每 20 次数据修改或 10 万行调用一次 optimize。

    因此按 fragment 数分级，避免小批量时反复重写全表造成写放大：
      * fragment < min_fragments：只做轻量 cleanup_old_versions(0)（删旧
        transaction / 版本文件，成本极低）；
      * fragment ≥ min_fragments：做 optimize(cleanup_older_than=0)，把小
        fragment 合并并回收旧 data files，压住磁盘占用峰值；
      * 旧 SDK 回退 compact_files() + cleanup_old_versions(0)。

    安全护栏（与 compact_lancedb.py 同口径，且更保守）：
      * 绝不设置 delete_unverified=True（会误删在途 transaction 文件）；
      * 不删除任何行、不重建索引、不触碰 SQLite；
      * 调用方必须保证期间没有其它 reader/writer 持有旧版本句柄（停服/单写入进程）；
      * 任何异常只登记为 ok=False，绝不抛给调用方中断入库。

    返回 dict：ok / detail / mode / fragments_before / fragments_after /
    rows_before / rows_after / rows_unchanged / key。
    """
    from datetime import timedelta
    key = key or getattr(tbl, "name", None) or "table"

    def _rows():
        try:
            return tbl.count_rows()
        except Exception:
            return None

    def _result(ok, mode, detail):
        rows_after = _rows()
        return {"ok": ok, "mode": mode, "detail": detail,
                "fragments_before": frag_before, "fragments_after": _fragment_count(tbl),
                "rows_before": rows_before, "rows_after": rows_after,
                "rows_unchanged": (rows_before == rows_after
                                   if rows_before is not None and rows_after is not None else True),
                "key": key}

    rows_before = _rows()
    frag_before = _fragment_count(tbl)
    need_compact = frag_before is None or frag_before >= max(1, int(min_fragments))

    if need_compact:
        # 一步式：compaction + prune；官方 API，非 deprecated
        try:
            tbl.optimize(cleanup_older_than=timedelta(0))
            return _result(True, "compact+prune", "optimize(cleanup_older_than=0)")
        except Exception as e:
            # 旧 SDK 无 cleanup_older_than 时，用 compact_files + cleanup 两步等价回退
            try:
                tbl.compact_files()
                tbl.cleanup_old_versions(older_than=timedelta(0))
                return _result(True, "compact+prune(fallback)",
                               "compact_files() + cleanup_old_versions(0)")
            except Exception as e2:
                return _result(False, "compact+prune",
                               f"回收跳过: optimize={type(e).__name__}: {str(e)[:120]} | "
                               f"fallback={type(e2).__name__}: {str(e2)[:120]}")
    try:
        stats = tbl.cleanup_old_versions(older_than=timedelta(0))
        return _result(True, "prune-only",
                       f"cleanup_old_versions(0): {str(stats)[:220]}")
    except Exception as e:
        return _result(False, "prune-only", f"回收跳过: {type(e).__name__}: {str(e)[:200]}")


def maybe_reclaim(tbl, *, min_interval: float = 0, key: str | None = None,
                  print_skip: bool = True, min_fragments: int = 32) -> dict | None:
    """距上次成功回收不足 min_interval 秒则跳过；否则执行 reclaim_old_versions。

    min_interval <= 0 表示每次调用都执行（由调用方的「每 N 批」控制频率）。
    状态复用 .optimize_state.json，key 前缀 "reclaim:"，与 optimize 的
    时间窗互不干扰；状态缺失/损坏/时钟回拨一律执行回收（fail-safe）。
    min_fragments 决定是轻量 prune 还是完整 compact+prune。
    回收失败只登记在结果里，绝不抛异常中断入库。
    """
    tbl_key = key or getattr(tbl, "name", None)
    state_key = "reclaim:" + str(tbl_key)
    interval = float(min_interval or 0)
    if interval > 0:
        last = _read_optimize_state().get(state_key)
        now = time.time()
        if isinstance(last, (int, float)) and 0 <= now - last < interval:
            if print_skip:
                print(f"[SKIP] reclaim({tbl_key})：距上次 {now - last:.0f}s < {interval:.0f}s")
            return None
    res = reclaim_old_versions(tbl, key=str(tbl_key), min_fragments=min_fragments)
    if res.get("ok") and tbl_key:
        _mark_optimized(state_key, time.time())
    return res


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