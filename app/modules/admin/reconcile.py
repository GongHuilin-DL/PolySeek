# app/modules/admin/reconcile.py
"""目录—数据库对账核心 + 文件系统宇宙构建（脚本与 Web 端点共用）。

双模式：
  health   只逐资产 stat —— O(n_db)，秒级，回答"DB 记录是否都指向真实文件"
  coverage 链接感知全盘扫描 + stat —— O(n_fs)，分钟级，回答"还有多少没入库"

两个关注点必须分开：
  db_missing_file → stat 权威判定（数据不一致 = 故障）
  fs_orphan       → 扫描差集（未入库积压 = 待办，不是故障）

⚠ 排除集只包含【本系统自身产物目录】+【调用方显式指定】。
   绝不按目录名推断内容价值 —— cache/thumbs 等可能是完全有效的媒体数据。

Windows 两个硬限制：
  1. pathlib.rglob / os.walk 默认都不进入目录符号链接 / junction
  2. junction 的链接名与目标目录名往往不同（如 pachong_whos.tv_cache → .../cache），
     因此显式排除必须同时匹配【链接名】和【目标路径的每一段】
"""
from __future__ import annotations

import os
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

IMG_EXT = {".jpg", ".jpeg", ".png", ".webp", ".bmp"}
VID_EXT = {".mp4", ".mov", ".avi", ".mkv", ".webm"}
MEDIA_EXT = IMG_EXT | VID_EXT

# 只排除 PolySeek 自己产出的目录，不含任何内容目录名
SYSTEM_EXCLUDE_DIRS = {
    "lancedb", "annot", "eval", "logs", "reconcile", "__pycache__",
    ".git", ".idea", ".vscode", "node_modules",
    "$recycle.bin", "system volume information",
}

# 向后兼容别名（不再含 cache/thumbnails 等内容目录）
DEFAULT_EXCLUDE_DIRS = set(SYSTEM_EXCLUDE_DIRS)


# ==================== 路径工具 ====================
def path_parts(p) -> set:
    """路径按 / 切段并小写 —— 用于跨平台一致的段级排除判定。"""
    return {x for x in str(p).replace("\\", "/").lower().split("/") if x}


def key(p) -> str:
    """路径归一化键：统一正斜杠；Windows 大小写不敏感。"""
    s = str(p).replace("\\", "/").rstrip("/")
    return s.lower() if os.name == "nt" else s


def real_posix(p: Path) -> str:
    try:
        return p.resolve().as_posix()
    except OSError:
        return p.as_posix()


def resolve_exclude(exclude_dirs=None) -> set:
    """系统产物目录恒排除 + 调用方显式指定。合并而非替换。

    不做任何"内容价值"推断：要不要排除某个内容目录，完全由调用方决定。
    """
    excl = set(SYSTEM_EXCLUDE_DIRS)
    if exclude_dirs:
        excl |= {str(x).strip().lower() for x in exclude_dirs if str(x).strip()}
    return excl


def aggregate_by_dir(paths, depth: int = 4) -> list[dict]:
    """按前 depth 段路径归并 —— 看清积压集中在哪些目录，便于分批入库。"""
    c: Counter = Counter()
    for p in paths:
        parts = str(p).replace("\\", "/").split("/")
        c["/".join(parts[:max(1, depth)])] += 1
    return [{"dir": d, "count": n} for d, n in c.most_common(80)]


def aggregate_by_ext(paths) -> list[dict]:
    """按扩展名归并 —— 数据驱动地决定"先图片后视频"之类的分批策略。"""
    c: Counter = Counter()
    for p in paths:
        ext = Path(str(p)).suffix.lower() or "(无扩展名)"
        c[ext] += 1
    out = []
    for e, n in c.most_common():
        kind = "image" if e in IMG_EXT else ("video" if e in VID_EXT else "other")
        out.append({"ext": e, "count": n, "kind": kind})
    return out


# ==================== 纯函数：三类差异 ====================
def reconcile(db_assets: list, fs_files, *, orphan_limit: int = 0,
              aggregate_depth: int = 4, island_limit: int = 0) -> dict:
    """db_assets: [{asset_id, file_path, is_searchable, media_type}, ...]
    fs_files:   磁盘上存在的文件路径集合

    orphan_limit / island_limit = 0 表示不截断（脚本导 CSV 用）；
    Web 端传 200 之类，避免几十万条路径塞进 JSON。

    路径比对做归一化，避免 Windows 大小写 / 分隔符差异造成假差异。
    """
    db_by_key: dict = {}
    for a in db_assets:
        db_by_key.setdefault(key(a["file_path"]), a)
    fs_list = list(fs_files)
    fs_keys = {key(f) for f in fs_list}

    orphan: dict = {}
    for f in fs_list:
        k = key(f)
        if k not in db_by_key:
            orphan.setdefault(k, f)
    orphan_paths = sorted(orphan.values())
    n_orphan = len(orphan_paths)
    shown = orphan_paths[:orphan_limit] if orphan_limit > 0 else orphan_paths

    islands_all = [a for a in db_assets if not a["is_searchable"]]
    n_island = len(islands_all)
    islands = islands_all[:island_limit] if island_limit > 0 else islands_all

    return {
        "db_missing_file": [a for a in db_assets if key(a["file_path"]) not in fs_keys],
        "fs_orphan": shown,
        "fs_orphan_count": n_orphan,
        "fs_orphan_truncated": n_orphan > len(shown),
        "fs_orphan_by_dir": aggregate_by_dir(orphan_paths, aggregate_depth),
        "fs_orphan_by_ext": aggregate_by_ext(orphan_paths),
        "islands": islands,
        "islands_count": n_island,
        "islands_truncated": n_island > len(islands),
    }


def build_summary(result: dict, db_assets: list, fs_files, *,
                  coverage_checked: bool = True) -> dict:
    """脚本与 Web 端点共用，保证 summary 口径完全一致。"""
    n_fs = len(fs_files) if isinstance(fs_files, (set, frozenset)) else len(set(fs_files))
    n_orphan = result.get("fs_orphan_count", len(result["fs_orphan"]))
    return {
        "total_db_assets": len(db_assets),
        "total_fs_files": n_fs,
        "db_missing_file_count": len(result["db_missing_file"]),
        "fs_orphan_count": n_orphan,
        "fs_orphan_truncated": result.get("fs_orphan_truncated", False),
        "islands_count": result.get("islands_count", len(result["islands"])),
        "islands_truncated": result.get("islands_truncated", False),
        "coverage_checked": coverage_checked,
        # 语义分离：故障 vs 待办
        "inconsistent_count": len(result["db_missing_file"]),
        "backlog_count": (n_orphan if coverage_checked else None),
    }


# ==================== 链接感知遍历 ====================
def _local_scan(root: Path, *, follow_links: bool, max_depth: int,
                exclude_dirs: set) -> dict:
    """自实现 os.scandir 遍历：显式跟随目录链接 / junction + realpath 环路保护。"""
    out = {"files": set(), "dir_links": [], "dir_links_excluded": [],
           "cycles": [], "errors": []}
    if not root.is_dir():
        out["errors"].append((str(root), "不是目录"))
        return out
    try:
        root_real = root.resolve()
    except OSError as e:
        out["errors"].append((str(root), str(e)))
        return out

    if path_parts(root_real) & exclude_dirs:
        out["dir_links_excluded"].append((str(root), str(root_real)))
        return out

    visited = {key(root_real)}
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
                # ---- 真实目录（非链接）----
                if e.is_dir(follow_symlinks=False):
                    if low in exclude_dirs or depth + 1 > max_depth:
                        continue
                    child = Path(e.path)
                    k = key(child.resolve())
                    if k in visited:
                        out["cycles"].append((str(child), str(child)))
                        continue
                    visited.add(k)
                    stack.append((child, depth + 1))
                    continue

                # ---- 目录符号链接 / junction ----
                if e.is_symlink() and e.is_dir(follow_symlinks=True):
                    link = Path(e.path)
                    try:
                        target = link.resolve()
                    except OSError as err:
                        out["errors"].append((str(link), f"链接无法解析: {err}"))
                        continue
                    out["dir_links"].append((str(link), str(target)))

                    # ★ 链接名 OR 目标路径任意一段命中排除集，即跳过
                    hit = (low in exclude_dirs) or bool(path_parts(target) & exclude_dirs)
                    if hit:
                        out["dir_links_excluded"].append((str(link), str(target)))
                        continue
                    if not follow_links or depth + 1 > max_depth:
                        continue

                    k = key(target)
                    if k in visited:
                        out["cycles"].append((str(link), str(target)))
                        continue
                    visited.add(k)
                    stack.append((link, depth + 1))
                    continue

                # ---- 文件（含文件符号链接，follow 到真实文件）----
                if e.is_file(follow_symlinks=True):
                    if Path(e.name).suffix.lower() in MEDIA_EXT:
                        out["files"].add(real_posix(Path(e.path)))
            except OSError as err:
                out["errors"].append((e.path, f"{type(err).__name__}: {err}"))
    return out


try:                                    # 项目内若有通用 walker，可复用
    from app.core.fs_walk import scan_tree as _proj_scan
except Exception:
    _proj_scan = None


def collect_scanned(roots, *, follow_links=True, max_depth=40,
                    exclude_dirs=None, prefer_local=True) -> tuple[set, dict]:
    """扫描入库根，返回真实路径集合 + 扫描元信息。

    prefer_local=True 用本模块 walker：显式排除能在【遍历层】生效（真正少扫文件），
    通用 walker 只做 basename 匹配，需靠后续路径过滤兜底。
    """
    excl = resolve_exclude(exclude_dirs)
    files: set = set()
    links, links_excl, cycles, errors = [], [], [], []

    for r in roots:
        rp = Path(r)
        used_local = prefer_local or _proj_scan is None
        if not used_local:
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
        links_excl += o["dir_links_excluded"]
        cycles += o["cycles"]
        errors += o["errors"]

    return files, {
        "roots": [str(Path(r)) for r in roots],
        "follow_links": follow_links, "max_depth": max_depth,
        "exclude_applied": sorted(excl),
        "n_scanned_raw": len(files),
        "n_scanned": len(files),
        "dir_links": links,
        "dir_links_excluded": links_excl,
        "n_cycles": len(cycles), "n_errors": len(errors),
        "errors": errors[:50],
    }


# ==================== 逐资产 stat 核验 ====================
def stat_check(db_assets: list, *, workers: int = 8) -> tuple[set, list]:
    """返回 (真实存在的 DB 路径集合, 真正不可达的资产清单)。

    stat 是 I/O 密集且释放 GIL，多线程在机械盘/网络盘上收益明显。
    用 map 保序，保证 missing 清单可复现。
    """
    def one(a):
        try:
            return a, Path(a["file_path"]).is_file()
        except OSError:
            return a, False

    if workers > 1 and len(db_assets) >= 200:
        with ThreadPoolExecutor(max_workers=workers) as ex:
            pairs = list(ex.map(one, db_assets))
    else:
        pairs = [one(a) for a in db_assets]

    existing: set = set()
    missing: list = []
    for a, ok in pairs:
        if ok:
            existing.add(a["file_path"])
        else:
            missing.append(a)
    return existing, missing


def external_roots(db_assets: list, data_dir) -> dict:
    """统计落在 data_dir 之外的资产，按前 4 段路径归并 —— 看清依赖了哪些外部挂载。"""
    root_key = key(Path(data_dir).resolve())
    buckets: Counter = Counter()
    n_out = 0
    for a in db_assets:
        k = key(a["file_path"])
        if k == root_key or k.startswith(root_key + "/"):
            continue
        n_out += 1
        parts = a["file_path"].replace("\\", "/").split("/")
        buckets["/".join(parts[:4])] += 1
    return {"n_external": n_out, "buckets": buckets.most_common(30)}


# ==================== 组装 fs_files ====================
def build_fs_universe(db_assets: list, roots, *, mode: str = "health",
                      follow_links=True, max_depth=40, do_stat=True,
                      data_dir=None, exclude_dirs=None,
                      prefer_local=True, stat_workers=8) -> tuple[set, dict]:
    """构造给 reconcile() 用的 fs_files 集合。

    mode=health   → 只 stat，不扫描（fs_orphan 无意义，coverage_checked=False）
    mode=coverage → 扫描 + stat

    fs_files = 扫描到的真实路径 ∪ 真实存在的 DB 路径
      → db_missing_file 恰好等于 stat 失败的资产（免疫扫描范围/链接问题）
      → fs_orphan 只可能是"扫到但没入库"

    ⚠ 排除只作用于【扫描侧】，不作用于【已入库资产】——
      已入库资产始终按 stat 判定存在，不会因为排除而被误报缺失。
    """
    mode = (mode or "health").lower()
    coverage = mode in ("coverage", "full", "scan")
    excl = resolve_exclude(exclude_dirs)

    if coverage:
        scanned, info = collect_scanned(
            roots, follow_links=follow_links, max_depth=max_depth,
            exclude_dirs=exclude_dirs, prefer_local=prefer_local)
    else:
        do_stat = True                      # health 模式必须 stat，否则全判缺失
        scanned, info = set(), {
            "roots": [str(Path(r)) for r in roots],
            "follow_links": follow_links, "max_depth": max_depth,
            "exclude_applied": sorted(excl),
            "n_scanned_raw": 0, "n_scanned": 0,
            "dir_links": [], "dir_links_excluded": [],
            "n_cycles": 0, "n_errors": 0, "errors": [], "scan_skipped": True,
        }

    # 路径级兜底：即使通用 walker 没做链接目标排除，统计口径也正确
    n_before = len(scanned)
    if scanned and excl:
        scanned = {p for p in scanned if not (path_parts(p) & excl)}
    info["n_scanned_raw"] = n_before
    info["n_scanned"] = len(scanned)
    info["n_excluded_by_path"] = n_before - len(scanned)

    db_by_key = {key(a["file_path"]): a["file_path"] for a in db_assets}
    scanned_norm = {db_by_key.get(key(p), p) for p in scanned}

    if do_stat:
        existing, missing = stat_check(db_assets, workers=stat_workers)
    else:
        existing, missing = set(), []
        info["stat_skipped"] = True
        info["warn"] = "未做 stat，DB-FS 判定退回扫描口径，外部挂载可能误报"

    fs_files = scanned_norm | existing
    info.update({
        "mode": mode,
        "coverage_checked": coverage,
        "n_db_assets": len(db_assets),
        "n_db_existing": len(existing),
        "n_db_unreachable": len(missing),
        "db_unreachable": missing[:200],
    })
    if data_dir is not None:
        info["external"] = external_roots(db_assets, data_dir)
    return fs_files, info