# scripts/compact_lancedb.py
"""PolySeek LanceDB 原地整理（路线 B）：清理旧版本文件 + 合并小 fragment。

设计前提（与用户确认的 4 条硬约束对齐）：
  1. 不动任何行值、向量、标量列、表结构、索引集合、SQLite 元数据；
  2. **只删除不被最新 manifest 引用的旧版本文件**，当前版本数据文件全程不动；
  3. 写操作全部是 Lance 的原子 manifest 提交：中断时当前版本仍可读可写；
  4. 全程走 graceful.script_guard()（Windows CTRL_CLOSE/LOGOFF/SHUTDOWN 回调只 set
     标志、4 秒宽限），checkpoint 落在每个原子步骤边界。

用法（务必按顺序，每步都可重复运行 / 可中断后 --resume）：
    python scripts/compact_lancedb.py --step inspect
    python scripts/compact_lancedb.py --step fingerprint
    # 停服 / 停入库 / 停 watcher / 确认无其它 reader 之后：
    python scripts/compact_lancedb.py --step cleanup  --i-have-stopped-all-writers
    python scripts/compact_lancedb.py --step compact  --i-have-stopped-all-writers
    python scripts/compact_lancedb.py --step reclaim  --i-have-stopped-all-writers
    python scripts/compact_lancedb.py --step verify
    # 或一次做完（仍需显式确认）：
    python scripts/compact_lancedb.py --step all --i-have-stopped-all-writers

    --step inspect / fingerprint / verify 都是只读（verify 只读库 + 写报告文件），
    任何时刻中断都不会动数据库。

★ 本地原文件策略（与项目全局数据操作约束一致）：
  **本地原文件缺失（可能删除、移动、重命名、外置盘临时掉线）的数据一律默认保留**。
  本脚本只做「LanceDB 旧版本文件/碎片」的物理整理，从不 stat 本地原文件用于删除，
  从不删 SQLite 行、标量投影、向量行或磁盘文件，也**不建表/不改 schema**（只读打开）。
  --check-files 仅做只读计数写进 inspect.json 报告，绝不作为删除依据。

为什么是 cleanup → compact → reclaim 三步（实测确认的必要顺序）：
  1. cleanup：删除旧版本的 transaction 文件 / 已不被任何版本引用的 data files，
     以删除为主、几乎不需要额外空间，先腾出 compact 的临时写入空间；
  2. compact：把当前版本仍引用的 64637 个小 data files 合并成少量大文件。
     注意**这些小文件在 compact 前属于当前版本，cleanup 不会删它们**；
     compact 之后它们才变成「不再被新 manifest 引用」，磁盘占用此时不降反略升；
  3. reclaim：再跑一次 cleanup，删掉这 64637 个旧 data files —— 238GB 的大头在这一步释放。
     compact 需要约等于当前表大小（≥458 MB，稳妥按 ≥2 GB 估算）的临时写入空间，
     故必须放在第 1 步之后，才不会撞上「剩余空间 5%」。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sys
import time
from datetime import timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.core import graceful_exit as graceful
from app.core.config import settings
from app.infra.lancedb_client import connect, list_table_names

STATE_FILE = "compact_state.json"          # 位于 MS_DATA_DIR，与 .optimize_state.json 同类
REPORT_DIR = "compact_reports"             # 人类可读的只读报告，不进入 lancedb/
SAMPLE_QUERIES = 8
SAMPLE_ROWS = 128


# ---------------- 基础工具 ----------------

def _state_path() -> Path:
    return Path(settings.data_dir) / STATE_FILE


def _read_state() -> dict:
    p = _state_path()
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _write_state(d: dict) -> None:
    """原子写：临时文件 + os.replace；损坏回退由 _read_state 兜住。"""
    p = _state_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(json.dumps(d, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, p)


def _report_path(name: str) -> Path:
    p = Path(settings.data_dir) / REPORT_DIR
    p.mkdir(parents=True, exist_ok=True)
    return p / name


def _sha(obj) -> str:
    return hashlib.sha256(json.dumps(obj, ensure_ascii=False, sort_keys=True,
                                    separators=(",", ":")).encode("utf-8")).hexdigest()


def _dir_bytes(p: Path) -> int:
    """统计目录占用：单次 os.scandir 递归。

    Windows 上 FindFirstFile/FindNextFile 已把文件大小放进目录枚举结果，
    DirEntry.stat() 几乎零成本；原实现 rglob + is_file() + stat() 会为每个
    文件多做一次 stat。22 万版本 + 6 万 data files 的外置盘上，这个差别是
    几十万次随机小 IO。用显式栈避免递归深度问题，输出与原实现逐字相同。
    """
    total = 0
    stack = [Path(p)]
    while stack:
        d = stack.pop()
        try:
            with os.scandir(d) as it:
                for e in it:
                    try:
                        if e.is_dir(follow_symlinks=False):
                            stack.append(Path(e.path))
                        else:
                            total += e.stat(follow_symlinks=False).st_size
                    except OSError:
                        pass
        except OSError:
            pass
    return total


def _disk(path: Path) -> dict:
    try:
        u = shutil.disk_usage(str(path))
        return {"total_gb": round(u.total / 1e9, 2), "used_gb": round(u.used / 1e9, 2),
                "free_gb": round(u.free / 1e9, 2), "free_pct": round(100 * u.free / u.total, 2)}
    except Exception as e:
        return {"error": f"{type(e).__name__}: {str(e)[:120]}"}


def _lancedb_dir() -> Path:
    return Path(settings.lancedb_dir) if hasattr(settings, "lancedb_dir") else Path(settings.data_dir) / "lancedb"


def _frag(tbl) -> dict:
    """只读体检：拿版本数与当前 manifest 的 fragment 统计。

    ★ 性能修复：原实现用 tbl.list_versions() 枚举**全部**版本，223726 个版本
    在 USB-SATA 外置盘上要花数小时；且 _one_table 每个写步骤会调 2~3 次、
    两张表 × 四步 → 整套整理被同样的元数据风暴反复拖慢。
    LanceDataset.get_version()（无参）只读当前 manifest，count_versions()
    是 O(1)；实测两者与 list_versions() 的输出字段逐字一致：
        tbl.version == ds.count_versions() == len(tbl.list_versions())
        ds.get_version()["metadata"] == tbl.list_versions()[-1]["metadata"]
    旧 SDK 无这些方法时自动回退原 list_versions() 路径，语义不变。
    """
    out = {"table_version": int(getattr(tbl, "version", 0) or 0)}
    try:
        ds = tbl.to_lance()
        cv = getattr(ds, "count_versions", None)
        gv = getattr(ds, "get_version", None)
        md = None
        if callable(cv) and callable(gv):
            out["version_count"] = int(cv())
            v = gv()
            if isinstance(v, dict):
                md = v.get("metadata") or {}
        else:
            vs = tbl.list_versions()          # 旧 SDK 回退
            out["version_count"] = len(vs)
            if vs:
                md = vs[-1].get("metadata") or {}
        if md:
            for k in ("total_fragments", "total_data_files", "total_deletion_files",
                      "total_files_size", "total_rows"):
                if k in md:
                    out[k] = md[k]
    except Exception as e:
        out["probe_error"] = f"{type(e).__name__}: {str(e)[:120]}"
    return out


def _open_table(db, name: str):
    """只读打开已存在的表；整理脚本**绝不建表/不改 schema**。"""
    try:
        return db.open_table(name) if name in list_table_names(db) else None
    except Exception:
        return None


def missing_file_stats() -> dict:
    """可选统计【本地原文件缺失】的资产数（只读、仅报告，绝不删除）。

    这类数据可能只是被删除/移动/重命名或外置盘临时掉线，整理时一律保留：
    本脚本不据此删除任何 SQLite 行、标量投影或向量行。
    """
    out = {"checked": True, "n_db_assets": 0, "n_missing_file": 0, "sample": []}
    try:
        from sqlalchemy import create_engine, text
        eng = create_engine(f"sqlite:///{Path(settings.sqlite_path).resolve()}")
        with eng.connect() as c:
            paths = [r[0] for r in c.execute(text("SELECT file_path FROM assets"))]
        out["n_db_assets"] = len(paths)
        for fp in paths:
            try:
                if not Path(fp).is_file():
                    out["n_missing_file"] += 1
                    if len(out["sample"]) < 10:
                        out["sample"].append(fp)
            except OSError:
                out["n_missing_file"] += 1
    except Exception as e:
        out = {"checked": False, "error": f"{type(e).__name__}: {str(e)[:150]}"}
    return out


def _capabilities(tbl) -> dict:
    """运行时探测 API（用户环境 lancedb 0.41.0，沙盒 0.42.1，不硬编码版本）。"""
    import inspect
    cap = {}
    for name in ("cleanup_old_versions", "compact_files", "optimize", "list_versions"):
        f = getattr(tbl, name, None)
        cap[name] = bool(f)
        if f:
            try:
                cap[name + "_sig"] = str(inspect.signature(f))
            except Exception:
                pass
    return cap


# ---------------- 只读体检 ----------------

def step_inspect(args) -> int:
    db = connect()
    tbl = _open_table(db, "media_vectors")
    ftbl = _open_table(db, "face_vectors")
    if tbl is None:
        print("✗ media_vectors 表不存在，整理脚本不会建表；请先运行入库流程。")
        return 2
    ldir = _lancedb_dir()
    # ★ 只遍历一次目录：原实现 _dir_bytes() 被调两遍，等于把几十万次 stat 做两次
    dir_bytes = _dir_bytes(ldir)
    info = {
        "schema": "polyseek-compact-inspect/1",
        "at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "data_dir": str(Path(settings.data_dir).resolve()),
        "lancedb_dir": str(ldir.resolve()),
        "lancedb_bytes": dir_bytes,
        "lancedb_gb": round(dir_bytes / 1e9, 2),
        "disk": _disk(ldir),
        "media": {"rows": tbl.count_rows(), "fragment": _frag(tbl), "capabilities": _capabilities(tbl)},
        "face": ({"rows": ftbl.count_rows(), "fragment": _frag(ftbl),
                  "capabilities": _capabilities(ftbl)} if ftbl is not None else None),
        "state": _read_state(),
        "local_file_policy": {
            "default": "本地原文件缺失（删除/移动/重命名/掉线）的数据一律保留",
            "script_never": ["stat 用于删除", "删除 SQLite 行", "删除标量投影",
                             "删除向量行", "删除磁盘文件", "建表或改 schema"],
        },
        "missing_file_stats": missing_file_stats() if args.check_files else
                              {"checked": False, "reason": "未指定 --check-files（默认不 stat）"},
    }
    out = _report_path("inspect.json")
    out.write_text(json.dumps(info, ensure_ascii=False, indent=2), encoding="utf-8")
    print("== 只读体检（未写数据库）==")
    print(f"  data_dir     : {info['data_dir']}")
    print(f"  lancedb 目录 : {info['lancedb_dir']}  占用 {info['lancedb_gb']:.2f} GB")
    print(f"  磁盘         : 空闲 {info['disk'].get('free_gb', '?')} GB "
          f"({info['disk'].get('free_pct', '?')}%)")
    for k in ("media", "face"):
        v = info[k]
        if not v:
            continue
        f = v["fragment"]
        print(f"  {k:<6}: rows={v['rows']} version={f['table_version']} "
              f"versions={f.get('version_count', '?')} "
              f"fragments={f.get('total_fragments', '?')} "
              f"data_files={f.get('total_data_files', '?')} "
              f"deletion_files={f.get('total_deletion_files', '?')}")
        c = v["capabilities"]
        print(f"          API: cleanup_old_versions={c.get('cleanup_old_versions')} "
              f"compact_files={c.get('compact_files')} optimize={c.get('optimize')}")
    mf = info["missing_file_stats"]
    if mf.get("checked"):
        print(f"  本地原文件缺失资产: {mf['n_missing_file']}/{mf['n_db_assets']} "
              f"→ 一律保留（只是删除/移动/重命名/掉线的可能，整理不碰它们）")
    else:
        print("  本地原文件缺失的数据默认保留（不 stat 用于删除、不删任何行/文件；"
              "加 --check-files 可只读统计）")
    print(f"\n报告: {out}")
    print("提示：下一步运行 --step fingerprint 生成校验指纹；执行写操作前必须停服并显式确认。")
    return 0


# ---------------- 只读指纹（不是备份，只有几 KB）----------------

def _fingerprint_one(tbl, label: str, index) -> dict:
    n = tbl.count_rows()
    # vector_id 全量排序哈希：能发现任何一行丢失/新增/改名
    ids = tbl.search().select(["vector_id"]).limit(n).to_arrow().column("vector_id").to_pylist()
    ids_sorted = sorted(str(x) for x in ids)
    # 抽样向量字节哈希：能发现向量数值被改动
    arrow = tbl.to_arrow()
    vec_col = arrow.column("vector").combine_chunks()
    d = vec_col.type.list_size
    import numpy as np
    vals = np.asarray(vec_col.values.to_numpy(), dtype=np.float32).reshape(n, d)
    step = max(1, n // SAMPLE_ROWS)
    picks = list(range(0, n, step))[:SAMPLE_ROWS]
    vec_hash = hashlib.sha256(np.ascontiguousarray(vals[picks]).tobytes()).hexdigest()
    # 标量列抽样（含 tags / is_searchable，覆盖投影同步成果）
    scalar = {}
    for c in ("asset_id", "media_type", "has_mosaic", "is_searchable", "duration", "tags"):
        if c in arrow.schema.names:
            col = arrow.column(c).to_pylist()
            scalar[c] = _sha([str(col[i]) for i in picks])
    # 真实检索结果指纹：整理前后 top-100 的 ID 序列必须逐字一致
    from app.infra.lancedb_client import LanceVectorIndex
    idx = LanceVectorIndex(tbl)
    rng = np.random.default_rng(17)
    qs = rng.choice(n, size=min(SAMPLE_QUERIES, n), replace=False)
    unit = vals / np.where(np.linalg.norm(vals, axis=1) == 0, 1,
                           np.linalg.norm(vals, axis=1))[:, None]
    search = []
    for i in qs:
        hits = idx.search(np.asarray(unit[int(i)], dtype=np.float32),
                          where="is_searchable = true", limit=100)
        search.append([h.vector_id for h in hits])
    return {"rows": n, "dimension": d, "vector_id_sha256": _sha(ids_sorted),
            "sampled_vector_sha256": vec_hash, "sampled_rows": picks,
            "scalar_sha256": scalar, "search_top100": search,
            "search_top100_sha256": _sha(search)}


def step_fingerprint(args) -> int:
    db = connect()
    tbl = _open_table(db, "media_vectors")
    ftbl = _open_table(db, "face_vectors")
    if tbl is None:
        print("✗ media_vectors 表不存在，整理脚本不会建表；请先运行入库流程。")
        return 2
    fp = {"schema": "polyseek-compact-fingerprint/1",
          "at": time.strftime("%Y-%m-%d %H:%M:%S"),
          "data_dir": str(Path(settings.data_dir).resolve()),
          "tables": {"media_vectors": _fingerprint_one(tbl, "media", None)}}
    if ftbl is not None and ftbl.count_rows():
        fp["tables"]["face_vectors"] = _fingerprint_one(ftbl, "face", None)
    # SQLite 元数据计数（标注建议、标签、关系都属于「未走完入库流程」的数据）
    try:
        from sqlalchemy import create_engine, text
        eng = create_engine(f"sqlite:///{Path(settings.sqlite_path).resolve()}")
        fp["sqlite"] = {}
        with eng.connect() as c:
            for t in ("assets", "asset_tags", "tags",
                      "annotation_suggestions", "asset_relations"):
                try:
                    fp["sqlite"][t] = int(c.execute(text(f"SELECT count(*) FROM {t}")).scalar())
                except Exception as te:
                    fp["sqlite"][t] = f"不可用: {type(te).__name__}"
    except Exception as e:
        fp["sqlite_error"] = f"{type(e).__name__}: {str(e)[:150]}"
    out = _report_path("fingerprint_before.json")
    out.write_text(json.dumps(fp, ensure_ascii=False, indent=2), encoding="utf-8")
    print("== 只读指纹（校验清单，不是备份，不写数据库）==")
    for name, v in fp["tables"].items():
        print(f"  {name}: rows={v['rows']} D={v['dimension']} "
              f"ids_sha={v['vector_id_sha256'][:16]}… vec_sha={v['sampled_vector_sha256'][:16]}… "
              f"search_sha={v['search_top100_sha256'][:16]}…")
    print(f"  sqlite: {fp.get('sqlite', fp.get('sqlite_error'))}")
    print(f"报告: {out}")
    print("整理后运行 --step verify 会重新计算并逐字段比对。")
    return 0


# ---------------- 前置护栏 ----------------

def _require_stopped(args) -> int:
    if not args.i_have_stopped_all_writers:
        print("✗ 拒绝执行写操作：必须显式加 --i-have-stopped-all-writers")
        print("  前提：uvicorn / ingest_all.py / run_watcher.py / sweep.bat / 任何基准脚本 全部已停止。")
        print("  cleanup_old_versions(0) 会让仍持有旧版本句柄的 reader/writer 失败。")
        return 2
    # 尽力扫描其它可能占用本数据目录的 python 进程（只告警，不误杀）
    try:
        import psutil
        me = os.getpid()
        root = str(Path(settings.data_dir).resolve()).lower()
        suspects = []
        for p in psutil.process_iter(["pid", "name", "cmdline"]):
            try:
                if p.pid == me:
                    continue
                cl = " ".join(p.info.get("cmdline") or []).lower()
                if root in cl or ("uvicorn" in cl and "app.main" in cl) or \
                   any(x in cl for x in ("run_watcher.py", "ingest_all.py", "sweep.bat")):
                    suspects.append({"pid": p.pid, "name": p.info.get("name"),
                                     "cmd": cl[:200]})
            except Exception:
                pass
        if suspects:
            print("⚠️  检测到可能仍在访问本数据目录的进程：")
            for s in suspects:
                print(f"    pid={s['pid']} {s['name']}: {s['cmd']}")
            if not args.force:
                print("✗ 请先停止它们；确认是误报再加 --force。")
                return 3
    except ImportError:
        print("  (psutil 不可用，跳过进程扫描；请自行确认已停服)")
    return 0


def _cleanup_call(tbl, cap: dict) -> str:
    """优先 cleanup_old_versions(0)；否则 optimize(cleanup_older_than=0)；
    绝不设置 delete_unverified=True（跳过未验证文件是安全护栏）。"""
    errors = []
    if cap.get("cleanup_old_versions"):
        try:
            stats = tbl.cleanup_old_versions(older_than=timedelta(0))
            return f"cleanup_old_versions(0): {str(stats)[:300]}"
        except (ImportError, AttributeError, TypeError) as e:
            # pylance 未安装 / 旧 SDK 无该方法：这类「能力不可用」才允许回退
            errors.append(f"cleanup_old_versions: {type(e).__name__}: {str(e)[:150]}")
    sig = cap.get("optimize_sig", "")
    if cap.get("optimize") and "cleanup_older_than" in sig:
        try:
            tbl.optimize(cleanup_older_than=timedelta(0))
            return "optimize(cleanup_older_than=0)"
        except (ImportError, AttributeError, TypeError) as e:
            errors.append(f"optimize: {type(e).__name__}: {str(e)[:150]}")
    raise RuntimeError("无法清理旧版本：" + " | ".join(errors or ["API 不存在"]) +
                       "。请确认已安装 pylance（用户环境 0.41.0 已带 pylance 15.0.0），"
                       "或升级 lancedb；绝不静默跳过。")


def _compact_call(tbl, cap: dict) -> str:
    errors = []
    if cap.get("compact_files"):
        try:
            stats = tbl.compact_files()
            return f"compact_files(): {str(stats)[:300]}"
        except (ImportError, AttributeError, TypeError) as e:
            errors.append(f"compact_files: {type(e).__name__}: {str(e)[:150]}")
    if cap.get("optimize"):
        try:
            tbl.optimize()
            return "optimize()"
        except (ImportError, AttributeError, TypeError) as e:
            errors.append(f"optimize: {type(e).__name__}: {str(e)[:150]}")
    raise RuntimeError("无法合并碎片：" + " | ".join(errors or ["API 不存在"]) +
                       "。请确认 pylance 可用；绝不静默跳过。")


def _one_table(db, name: str, step: str, args) -> dict:
    tbl = _open_table(db, name)
    if tbl is None:
        return {"table": name, "skipped": True, "reason": "表不存在（整理脚本绝不建表）"}
    n_before = tbl.count_rows()
    if not n_before:
        return {"table": name, "skipped": True, "reason": "空表"}
    cap = _capabilities(tbl)
    frag_before = _frag(tbl)
    t0 = time.perf_counter()
    if step in ("cleanup", "reclaim"):
        detail = _cleanup_call(tbl, cap)
    else:
        detail = _compact_call(tbl, cap)
    # 重新打开表，确保拿到新 manifest（compaction 后旧句柄可能仍指旧版本）
    try:
        db2 = connect()
        tbl2 = _open_table(db2, name)
        if tbl2 is None:
            raise RuntimeError("整理后表消失")
        n_after = tbl2.count_rows()
        frag_after = _frag(tbl2)
    except Exception:
        n_after, frag_after = tbl.count_rows(), _frag(tbl)
    return {"table": name, "rows_before": n_before, "rows_after": n_after,
            "rows_unchanged": n_before == n_after,
            "fragment_before": frag_before, "fragment_after": frag_after,
            "detail": detail, "elapsed_s": round(time.perf_counter() - t0, 2)}


def _write_step(step: str, args) -> int:
    rc = _require_stopped(args)
    if rc:
        return rc
    state = _read_state()
    # reclaim 是 compact 之后的第二次清理，状态 key 独立，不受首次 cleanup 登记影响
    state_key = "cleanup_after_compact" if step == "reclaim" else step
    if state.get(state_key, {}).get("done") and not args.resume_force:
        print(f"== {step} 已登记完成（{state[state_key].get('at')}），跳过。")
        print("   如需强制重跑加 --resume-force；操作本身幂等，重跑不会破坏数据。")
        return 0
    graceful.checkpoint(f"compact_lancedb:{step}:pre")
    ldir = _lancedb_dir()
    before = {"lancedb_gb": round(_dir_bytes(ldir) / 1e9, 2), "disk": _disk(ldir)}
    print(f"== {step} 开始 ==  lancedb={before['lancedb_gb']:.2f} GB, "
          f"空闲={before['disk'].get('free_gb', '?')} GB")
    if step == "compact":
        # compact 需要额外临时空间；cleanup 应已先释放
        free = before["disk"].get("free_gb")
        if isinstance(free, (int, float)) and free < 2:
            print(f"✗ 空闲仅 {free} GB，compact 需要 ≥2 GB 临时写入空间；"
                  f"请先完成 --step cleanup。")
            return 4
    db = connect()
    rec = {"at": time.strftime("%Y-%m-%d %H:%M:%S"), "step": step,
           "before": before, "tables": []}
    for name in ("media_vectors", "face_vectors"):
        print(f"  → {name} ...")
        r = _one_table(db, name, step, args)
        rec["tables"].append(r)
        graceful.checkpoint(f"compact_lancedb:{step}:{name}")
        if r.get("skipped"):
            print(f"    跳过: {r['reason']}")
        else:
            print(f"    rows {r['rows_before']} → {r['rows_after']} "
                  f"(unchanged={r['rows_unchanged']}) "
                  f"fragments {r['fragment_before'].get('total_fragments', '?')} → "
                  f"{r['fragment_after'].get('total_fragments', '?')} "
                  f"耗时 {r['elapsed_s']}s")
            print(f"    {r['detail']}")
            if not r["rows_unchanged"]:
                print("✗ 行数变化，立即停止；请检查后人工介入。")
                return 5
    after = {"lancedb_gb": round(_dir_bytes(ldir) / 1e9, 2), "disk": _disk(ldir)}
    rec["after"] = after
    print(f"== {step} 完成 ==  lancedb {before['lancedb_gb']:.2f} → {after['lancedb_gb']:.2f} GB, "
          f"空闲 {before['disk'].get('free_gb', '?')} → {after['disk'].get('free_gb', '?')} GB")
    out = _report_path(f"{step}_report.json")
    out.write_text(json.dumps(rec, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"报告: {out}")
    state[state_key] = {"done": True, "at": rec["at"], "report": str(out)}
    _write_state(state)
    graceful.checkpoint(f"compact_lancedb:{state_key}:post")
    return 0


# ---------------- 验证 ----------------

def step_verify(args) -> int:
    p = _report_path("fingerprint_before.json")
    if not p.is_file():
        print("✗ 缺少整理前指纹 fingerprint_before.json，无法做等价性比对。")
        return 2
    before = json.loads(p.read_text(encoding="utf-8"))
    db = connect()
    tbl = _open_table(db, "media_vectors")
    ftbl = _open_table(db, "face_vectors")
    if tbl is None:
        print("✗ media_vectors 表不存在，无法验证。")
        return 2
    after = {"at": time.strftime("%Y-%m-%d %H:%M:%S"), "tables": {}}
    after["tables"]["media_vectors"] = _fingerprint_one(tbl, "media", None)
    if ftbl is not None and ftbl.count_rows():
        after["tables"]["face_vectors"] = _fingerprint_one(ftbl, "face", None)
    try:
        from sqlalchemy import create_engine, text
        eng = create_engine(f"sqlite:///{Path(settings.sqlite_path).resolve()}")
        after["sqlite"] = {}
        with eng.connect() as c:
            for t in ("assets", "asset_tags", "tags",
                      "annotation_suggestions", "asset_relations"):
                try:
                    after["sqlite"][t] = int(c.execute(text(f"SELECT count(*) FROM {t}")).scalar())
                except Exception as te:
                    after["sqlite"][t] = f"不可用: {type(te).__name__}"
    except Exception as e:
        after["sqlite_error"] = f"{type(e).__name__}: {str(e)[:150]}"
    ldir = _lancedb_dir()
    after["lancedb_gb"] = round(_dir_bytes(ldir) / 1e9, 2)
    after["disk"] = _disk(ldir)
    after["fragment_media"] = _frag(tbl)
    after["fragment_face"] = _frag(ftbl) if ftbl is not None else None

    checks = []
    def ck(label, ok, detail=""):
        checks.append({"check": label, "ok": bool(ok), "detail": detail})
        print(f"  {'OK ' if ok else 'FAIL'} {label}" + (f"  {detail}" if detail else ""))

    print("== 整理后等价性验证 ==")
    for name, b in before["tables"].items():
        a = after["tables"].get(name)
        ck(f"{name} 存在", a is not None)
        if not a:
            continue
        ck(f"{name} 行数一致", a["rows"] == b["rows"], f"{b['rows']} → {a['rows']}")
        ck(f"{name} 维度一致", a["dimension"] == b["dimension"])
        ck(f"{name} vector_id 全量集合一致",
           a["vector_id_sha256"] == b["vector_id_sha256"])
        ck(f"{name} 抽样向量字节一致",
           a["sampled_vector_sha256"] == b["sampled_vector_sha256"],
           "抽样行位置相同" if a["sampled_rows"] == b["sampled_rows"] else "抽样位置不同(行数变化)")
        for col, h in b["scalar_sha256"].items():
            ck(f"{name} 标量列 {col} 一致", a["scalar_sha256"].get(col) == h)
        ck(f"{name} 真实检索 top-100 逐字一致",
           a["search_top100_sha256"] == b["search_top100_sha256"])
    if "sqlite" in before and "sqlite" in after:
        for t, n in before["sqlite"].items():
            ck(f"SQLite {t} 计数一致", after["sqlite"].get(t) == n,
               f"{n} → {after['sqlite'].get(t)}")
    f = after["fragment_media"]
    print(f"\n  media_vectors 当前 fragments={f.get('total_fragments', '?')}, "
          f"deletion_files={f.get('total_deletion_files', '?')}, "
          f"lancedb={after['lancedb_gb']:.2f} GB, 空闲={after['disk'].get('free_gb', '?')} GB")
    failed = [c for c in checks if not c["ok"]]
    report = {"schema": "polyseek-compact-verify/1", "checks": checks,
              "passed": len(checks) - len(failed), "failed": len(failed),
              "after": after}
    out = _report_path("verify_report.json")
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n结论: {report['passed']} 通过 / {report['failed']} 失败  报告: {out}")
    if failed:
        print("✗ 存在不一致，请勿继续入库；保留现场并反馈。")
        return 6
    print("✓ 数据等价性通过。可进入性能评估（stage0 --full --repeat 2）。")
    return 0


# ---------------- 入口 ----------------

def main() -> int:
    ap = argparse.ArgumentParser(description="PolySeek LanceDB 原地整理（路线 B）")
    ap.add_argument("--step", default="inspect",
                    choices=["inspect", "fingerprint", "cleanup", "compact", "reclaim",
                             "verify", "all"])
    ap.add_argument("--i-have-stopped-all-writers", action="store_true",
                    help="显式确认已停止 uvicorn / ingest_all / run_watcher / 基准脚本")
    ap.add_argument("--force", action="store_true",
                    help="进程扫描报疑似占用时，确认是误报后跳过该护栏")
    ap.add_argument("--resume-force", action="store_true",
                    help="忽略状态文件中已完成的登记，强制重跑该步骤（操作幂等）")
    ap.add_argument("--check-files", action="store_true",
                    help="inspect 时额外只读统计本地原文件缺失的资产数（仅报告，绝不用于删除）")
    args = ap.parse_args()

    with graceful.script_guard():
        if args.step == "inspect":
            return step_inspect(args)
        if args.step == "fingerprint":
            return step_fingerprint(args)
        if args.step == "verify":
            return step_verify(args)
        if args.step in ("cleanup", "compact", "reclaim"):
            return _write_step(args.step, args)
        # all：硬顺序。cleanup 腾空间 → compact 合并 → reclaim 删掉 compact 后
        # 不再被新 manifest 引用的 64637 个旧 data files（238GB 的大头在这一步释放）
        for s in ("cleanup", "compact", "reclaim"):
            rc = _write_step(s, args)
            if rc:
                return rc
        return step_verify(args)


if __name__ == "__main__":
    sys.exit(main())
