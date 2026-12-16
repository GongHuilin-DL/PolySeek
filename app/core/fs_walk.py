# app/core/fs_walk.py
"""符号链接感知的文件发现 / 监听根构建 / 文件稳定性判定。

Windows 平台两个硬限制（本模块存在的理由）：
  1. pathlib.rglob() 与 os.walk(followlinks=False) 都不进入「目录符号链接 / junction」
  2. ReadDirectoryChangesW 的 bWatchSubtree 不穿透 reparse point
     → 必须为每个链接目标单独安排监听

环路保护：以 realpath 的 normcase 作为已访问键，链接指向祖先目录时直接跳过。
"""
from __future__ import annotations

import os
import time
from dataclasses import dataclass, field
from pathlib import Path

IMG_EXT = {".jpg", ".jpeg", ".png", ".webp", ".bmp"}
VID_EXT = {".mp4", ".mov", ".avi", ".mkv", ".webm"}
MEDIA_EXT = IMG_EXT | VID_EXT

DEFAULT_EXCLUDE_DIRS = {
    "lancedb", "annot", "eval", "__pycache__", ".git", ".idea", ".vscode",
    "node_modules", "$recycle.bin", "system volume information",
}


def canon(p: str | Path) -> str:
    """路径规范化键：Windows 大小写不敏感，统一小写 + 正斜杠。"""
    s = str(p).replace("\\", "/")
    return s.lower() if os.name == "nt" else s


def real_key(p: str | Path) -> str:
    try:
        return canon(Path(p).resolve())
    except OSError:
        return canon(p)


def is_link_dir(p: str | Path) -> bool:
    """目录链接（symlink 或 junction）判定。"""
    try:
        pp = Path(p)
        return pp.is_symlink() and pp.is_dir()
    except OSError:
        return False


@dataclass
class ScanResult:
    files: list[Path] = field(default_factory=list)
    real_dirs: list[Path] = field(default_factory=list)
    dir_links: list[tuple[Path, Path]] = field(default_factory=list)  # (逻辑链接, 真实目标)
    cycles: list[tuple[Path, Path]] = field(default_factory=list)
    errors: list[tuple[Path, str]] = field(default_factory=list)

    @property
    def n_files(self) -> int:
        return len(self.files)


def scan_tree(root: str | Path, *,
              exts: set[str] | None = None,
              follow_links: bool = True,
              max_depth: int = 40,
              exclude_dirs: set[str] | None = None,
              want_files: bool = True) -> ScanResult:
    """单次遍历，同时产出媒体文件清单、真实目录清单、目录链接清单。

    Args:
        exts: 允许的扩展名（小写，含点）；None 表示不收集文件
        follow_links: 是否进入目录符号链接 / junction
        max_depth: 最大递归深度（根为 0）
        want_files: False 时只收集目录信息（构建监听根用，省内存）
    """
    root = Path(root)
    res = ScanResult()
    exts = {e.lower() for e in (exts or set())}
    excl = {e.lower() for e in (DEFAULT_EXCLUDE_DIRS if exclude_dirs is None else exclude_dirs)}

    if not root.is_dir():
        res.errors.append((root, "不是目录"))
        return res

    try:
        root_real = root.resolve()
    except OSError as e:
        res.errors.append((root, str(e)))
        return res

    visited: set[str] = {real_key(root_real)}
    stack: list[tuple[Path, Path, int]] = [(root, root_real, 0)]

    while stack:
        logical, real, depth = stack.pop()
        res.real_dirs.append(real)
        try:
            entries = list(os.scandir(logical))
        except OSError as e:
            res.errors.append((logical, f"{type(e).__name__}: {e}"))
            continue

        for e in entries:
            name_lower = e.name.lower()
            try:
                # ---- 目录（真实目录，非链接）----
                if e.is_dir(follow_symlinks=False):
                    if name_lower in excl or depth + 1 > max_depth:
                        continue
                    child = Path(e.path)
                    k = real_key(child)
                    if k in visited:
                        res.cycles.append((child, child))
                        continue
                    visited.add(k)
                    stack.append((child, child.resolve(), depth + 1))
                    continue

                # ---- 目录链接 / junction ----
                if e.is_symlink() and e.is_dir(follow_symlinks=True):
                    link = Path(e.path)
                    try:
                        target = link.resolve()
                    except OSError as err:
                        res.errors.append((link, f"链接无法解析: {err}"))
                        continue
                    res.dir_links.append((link, target))
                    if not follow_links:
                        continue
                    if name_lower in excl or depth + 1 > max_depth:
                        continue
                    k = canon(target)
                    if k in visited:
                        res.cycles.append((link, target))
                        continue
                    visited.add(k)
                    stack.append((link, target, depth + 1))
                    continue

                # ---- 文件（含文件符号链接，follow 到真实文件）----
                if want_files and exts and e.is_file(follow_symlinks=True):
                    if Path(e.name).suffix.lower() in exts:
                        res.files.append(Path(e.path))
            except OSError as err:
                res.errors.append((Path(e.path), f"{type(err).__name__}: {err}"))

    res.files.sort(key=lambda p: canon(p))
    return res


def prune_nested(roots: list[Path]) -> list[Path]:
    """去掉被其它根覆盖的子目录（recursive 监听已包含子树）。"""
    uniq: dict[str, Path] = {}
    for r in roots:
        try:
            uniq[canon(r.resolve())] = r.resolve()
        except OSError:
            continue
    ordered = sorted(uniq.values(), key=lambda p: len(canon(p)))
    kept: list[Path] = []
    for r in ordered:
        rc = canon(r)
        if any(rc == canon(k) or rc.startswith(canon(k).rstrip("/") + "/") for k in kept):
            continue
        kept.append(r)
    return kept


def build_watch_roots(root: str | Path, *, follow_links: bool = True,
                      max_depth: int = 40) -> tuple[list[Path], ScanResult]:
    """监听根 = 根目录真实路径 + 每个目录链接的真实目标，再去重剪枝。"""
    res = scan_tree(root, follow_links=follow_links, max_depth=max_depth, want_files=False)
    candidates = [Path(root)] + [t for _link, t in res.dir_links]
    return prune_nested(candidates), res


def wait_stable(p: str | Path, *, stable_for: float = 1.5,
                timeout: float = 180.0, poll: float = 0.4) -> bool:
    """等待文件写入完成：大小 + mtime 连续 stable_for 秒不变，且可读。

    大文件拷贝 / 下载中会持续触发 modified，2 秒防抖远远不够。
    """
    p = Path(p)
    deadline = time.monotonic() + timeout
    last = None
    stable_since = None
    while time.monotonic() < deadline:
        try:
            st = p.stat()
            cur = (st.st_size, st.st_mtime_ns)
        except OSError:
            return False
        now = time.monotonic()
        if cur != last:
            last, stable_since = cur, now
        elif stable_since is not None and now - stable_since >= stable_for:
            if cur[0] <= 0:
                last, stable_since = None, None   # 空文件，继续等
                time.sleep(poll)
                continue
            try:
                with p.open("rb") as f:
                    f.read(1)
                return True
            except OSError:
                last, stable_since = None, None
        time.sleep(poll)
    return False