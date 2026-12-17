# app/core/fs_reconcile.py
"""对账的文件系统侧：链接感知扫描 + 逐资产 stat 核验。

设计要点（两个关注点必须分开）：
  db_missing_file → 直接 stat 每个 DB 路径，权威、免疫扫描范围
  fs_orphan       → 扫描入库根（跟随目录链接/junction），减去 DB 路径

Windows 限制：pathlib.rglob / os.walk 默认都不进入目录符号链接，
必须自实现遍历（优先复用 app.core.fs_walk，缺失则用内置回退）。
"""
from __future__ import annotations

import os
from collections import Counter
from pathlib import Path

IMG_EXT = {".jpg", ".jpeg", ".png", ".webp", ".bmp"}
VID_EXT = {".mp4", ".mov", ".avi", ".mkv", ".webm"}
MEDIA_EXT = IMG_EXT | VID_EXT

DEFAULT_EXCLUDE_DIRS = {
    "lancedb", "annot", "eval", "logs", "reconcile", "__pycache__",
    ".git", ".idea", ".vscode", "node_modules",
    "$recycle.bin", "system volume information",
}


def canon(p) -> str:
    s = str(p).replace("\\", "/").rstrip("/")
    return s.lower() if os.name == "nt" else s


def real_posix(p: Path) -> str:
    try:
        return p.resolve().as_posix()
    except OSError:
        return p.as_posix()


# ---------- 链接感知遍历 ----------
def _local_scan(root: Path, *, follow_links: bool, max_depth: int,
                exclude_dirs: set) -> dict:
    out = {"files": set(), "dir_links": [], "cycles": [], "errors": []}
    if not root.is_dir():
        out["errors"].append((str(root), "不是目录"))
        return out
    try:
        root_real = root.resolve()
    except OSError as e:
        out["errors"].append((str(root), str(e)))
        return out

    visited = {canon(root_real)}
    stack = [(root, 0)]
    while stack:
        logical, depth = stack.pop()
        try:
            entries = list(os.scandir(logical))
        except OSError as e:
            out["errors"].append((str(logical), f"{type(e).__name__}: {e}"))
            continue
        for e in entries:
            low = e.name.lower()
            try:
                if e.is_dir(follow_symlinks=False):
                    if low in exclude_dirs or depth + 1 > max_depth:
                        continue
                    child = Path(e.path)
                    k = canon(child.resolve())
                    if k in visited:
                        out["cycles"].append((str(child), str(child)))
                        continue
                    visited.add(k)
                    stack.append((child, depth + 1))
                    continue
                if e.is_symlink() and e.is_dir(follow_symlinks=True):
                    link = Path(e.path)
                    try:
                        target = link.resolve()
                    except OSError as err:
                        out["errors"].append((str(link), f"链接无法解析: {err}"))
                        continue
                    out["dir_links"].append((str(link), str(target)))
                    if not follow_links or low in exclude_dirs or depth + 1 > max_depth:
                        continue
                    k = canon(target)
                    if k in visited:
                        out["cycles"].append((str(link), str(target)))
                        continue
                    visited.add(k)
                    stack.append((link, depth + 1))
                    continue
                if e.is_file(follow_symlinks=True):
                    if Path(e.name).suffix.lower() in MEDIA_EXT:
                        out["files"].add(real_posix(Path(e.path)))
            except OSError as err:
                out["errors"].append((e.path, f"{type(err).__name__}: {err}"))
    return out


try:
    from app.core.fs_walk import scan_tree as _proj_scan
except Exception:
    _proj_scan = None


def collect_scanned(roots, *, follow_links=True, max_depth=40,
                    exclude_dirs=None) -> tuple[set[str], dict]:
    """扫描入库根，返回真实路径集合（跟随目录链接）+ 扫描元信息。"""
    excl = {e.lower() for e in (exclude_dirs or DEFAULT_EXCLUDE_DIRS)}
    files: set[str] = set()
    links, cycles, errors = [], [], []
    for r in roots:
        rp = Path(r)
        if _proj_scan is not None:
            try:
                res = _proj_scan(rp, exts=MEDIA_EXT, follow_links=follow_links,
                                 max_depth=max_depth, exclude_dirs=excl)
                files |= {real_posix(p) for p in res.files}
                links += [(str(a), str(b)) for a, b in res.dir_links]
                cycles += [(str(a), str(b)) for a, b in res.cycles]
                errors += [(str(a), str(b)) for a, b in res.errors]
                continue
            except Exception:
                pass
        o = _local_scan(rp, follow_links=follow_links, max_depth=max_depth,
                        exclude_dirs=excl)
        files |= o["files"]
        links += o["dir_links"]
        cycles += o["cycles"]
        errors += o["errors"]
    return files, {"roots": [str(Path(r)) for r in roots],
                   "follow_links": follow_links, "max_depth": max_depth,
                   "n_scanned": len(files), "dir_links": links,
                   "n_cycles": len(cycles), "n_errors": len(errors),
                   "errors": errors[:50]}


# ---------- 逐资产 stat 核验 ----------
def stat_check(db_assets: list[dict]) -> tuple[set[str], list[dict]]:
    """返回 (真实存在的 DB 路径集合, 真正不可达的资产清单)。"""
    existing: set[str] = set()
    missing: list[dict] = []
    for a in db_assets:
        fp = a["file_path"]
        try:
            ok = Path(fp).is_file()
        except OSError:
            ok = False
        if ok:
            existing.add(fp)
        else:
            missing.append(a)
    return existing, missing


def external_roots(db_assets: list[dict], data_dir: Path) -> dict:
    """统计落在 data_dir 之外的资产，按前 3 段路径归并 —— 看清依赖了哪些外部挂载。"""
    root_key = canon(Path(data_dir).resolve())
    buckets: Counter = Counter()
    n_out = 0
    for a in db_assets:
        k = canon(a["file_path"])
        if k == root_key or k.startswith(root_key + "/"):
            continue
        n_out += 1
        parts = a["file_path"].replace("\\", "/").split("/")
        buckets["/".join(parts[:3])] += 1
    return {"n_external": n_out, "buckets": buckets.most_common(30)}


def build_fs_universe(db_assets: list[dict], roots, *,
                      follow_links=True, max_depth=40,
                      do_stat=True, data_dir: Path | None = None) -> tuple[set[str], dict]:
    """构造给 reconcile() 用的 fs_files 集合。

    fs_files = 扫描到的真实路径 ∪ 真实存在的 DB 路径
      → db_missing_file 恰好等于 stat 失败的资产（正确）
      → fs_orphan 只可能是"扫到但没入库"（正确）
    扫描路径按 DB 已有大小写归一，避免 Windows 大小写差异造成假孤儿。
    """
    scanned, info = collect_scanned(roots, follow_links=follow_links,
                                    max_depth=max_depth)
    db_by_key = {canon(a["file_path"]): a["file_path"] for a in db_assets}
    scanned_norm = {db_by_key.get(canon(p), p) for p in scanned}

    if do_stat:
        existing, missing = stat_check(db_assets)
    else:
        existing, missing = set(), []
        info["stat_skipped"] = True

    fs_files = scanned_norm | existing
    info.update({
        "n_db_assets": len(db_assets),
        "n_db_existing": len(existing),
        "n_db_unreachable": len(missing),
        "db_unreachable": missing[:200],
        "n_fs_orphan_candidates": len(scanned_norm - set(db_by_key.values())),
    })
    if data_dir is not None:
        info["external"] = external_roots(db_assets, data_dir)
    return fs_files, info