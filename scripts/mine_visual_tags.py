# scripts/mine_visual_tags.py
"""数据驱动挖掘「可视觉检索标签」词表 —— 替代手写 VISUAL / META_TAGS。

原理：
  对每个标签 t，用当前 SigLIP 文本塔编码 → 检索 Top-K → 按资产折叠 →
  看 Top-N 资产里有多少真的带 t（SQLite 为权威）→ 算 P@N / lift / AP@N。
  高 P 且高 lift → 可视觉检索（VISUAL）
  覆盖率极高、lift≈1 → 元标签（META_TAGS）
  其余 → 抽象词，不适合做视觉查询

新增能力：
  1. 评估域过滤：目录 / 子目录 / 文件链接 / 【目录符号链接 & junction】，环路保护
  2. 断点续跑：append-only checkpoint + fsync；Ctrl+C / SIGTERM 安全退出并产出部分结果
  3. 灵活筛选：多根目录、排除目录、glob 白/黑名单、递归开关、深度上限、标签白/黑名单
  4. 大规模友好：分批读取投影、margin 向量采样上限、运行时长预算、仅重算分类

用法:
    set MS_NODE_ID=node-A
    set MS_DATA_DIR=data-a

    # 全库（旧行为）
    python scripts/mine_visual_tags.py --scope-mode all-db --with-margin

    # 只评估某个挂载目录（含目录链接）
    python scripts/mine_visual_tags.py --root data-a\\samples\\external

    # 多根 + 排除 + glob + 不递归
    python scripts/mine_visual_tags.py --root data-a\\samples --root D:\\media ^
        --exclude-dir D:\\media\\private --include-glob "*.jpg" --no-recursive

    # 断点续跑（默认开启）；中断后直接重跑同一命令即可
    python scripts/mine_visual_tags.py --with-margin --max-runtime 600

    # 只用已有 checkpoint 换阈值重新分类，不重跑检索
    python scripts/mine_visual_tags.py --emit-only --min-precision 0.7 --min-lift 2.0

    # 合并多节点，产出保守共享词表
    python scripts/mine_visual_tags.py --merge data-a\\eval\\visual_tags.json ^
                                              data-b\\eval\\visual_tags.json

产物（默认 <MS_DATA_DIR>/eval/）:
    visual_tags.json            完整指标
    visual_tags.md              人工复核报告
    visual_tags_snippet.py      可直接粘贴的 VISUAL / META_TAGS
    visual_tags.checkpoint.jsonl 断点状态（append-only，可安全 tail）
    visual_tags.errors.jsonl    逐标签失败记录
    coverage_report.json        扫描文件 vs DB 资产缺口（--report-missing）
"""
from __future__ import annotations

import argparse
import atexit
import fnmatch
import hashlib
import json
import os
import signal
import sys
import threading
import time
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import numpy as np
from sqlalchemy import func, select

from app.core.config import settings
from app.core.embeddings import SigLIP2Embedder
from app.infra.db import SessionLocal
from app.infra.lancedb_client import connect, ensure_media_table
from app.infra.models import Asset, AssetTag, Tag

IMG_EXT = {".jpg", ".jpeg", ".png", ".webp", ".bmp"}
VID_EXT = {".mp4", ".mov", ".avi", ".mkv", ".webm"}
MEDIA_EXT = IMG_EXT | VID_EXT
DEFAULT_EXCLUDE_DIRS = {
    "lancedb", "annot", "eval", "logs", "__pycache__", ".git", ".idea", ".vscode",
    "node_modules", "$recycle.bin", "system volume information",
}

STOP = threading.Event()
_SIG_COUNT = {"n": 0}


# ==================== 路径与遍历 ====================
def canon(p) -> str:
    s = str(p).replace("\\", "/")
    return s.lower() if os.name == "nt" else s


def real_posix(p: Path) -> str:
    try:
        return p.resolve().as_posix()
    except OSError:
        return p.as_posix()


@dataclass
class ScanResult:
    files: list = field(default_factory=list)
    real_dirs: list = field(default_factory=list)
    dir_links: list = field(default_factory=list)
    cycles: list = field(default_factory=list)
    errors: list = field(default_factory=list)


def _local_scan_tree(root: Path, *, exts: set, follow_links: bool,
                     max_depth: int, exclude_dirs: set) -> ScanResult:
    """自实现遍历：pathlib.rglob / os.walk 默认都不进入目录链接，必须自己走。"""
    res = ScanResult()
    if not root.is_dir():
        res.errors.append((root, "不是目录"))
        return res
    try:
        root_real = root.resolve()
    except OSError as e:
        res.errors.append((root, str(e)))
        return res

    visited = {canon(root_real)}
    stack = [(root, root_real, 0)]
    while stack:
        logical, real, depth = stack.pop()
        if STOP.is_set():
            break
        res.real_dirs.append(real)
        try:
            entries = list(os.scandir(logical))
        except OSError as e:
            res.errors.append((logical, f"{type(e).__name__}: {e}"))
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
                        res.cycles.append((child, child))
                        continue
                    visited.add(k)
                    stack.append((child, child.resolve(), depth + 1))
                    continue
                if e.is_symlink() and e.is_dir(follow_symlinks=True):
                    link = Path(e.path)
                    try:
                        target = link.resolve()
                    except OSError as err:
                        res.errors.append((link, f"链接无法解析: {err}"))
                        continue
                    res.dir_links.append((link, target))
                    if not follow_links or low in exclude_dirs or depth + 1 > max_depth:
                        continue
                    k = canon(target)
                    if k in visited:
                        res.cycles.append((link, target))
                        continue
                    visited.add(k)
                    stack.append((link, target, depth + 1))
                    continue
                if exts and e.is_file(follow_symlinks=True):
                    if Path(e.name).suffix.lower() in exts:
                        res.files.append(Path(e.path))
            except OSError as err:
                res.errors.append((Path(e.path), f"{type(err).__name__}: {err}"))
    return res


try:                                    # 优先复用项目内实现，缺失则用本地版
    from app.core.fs_walk import scan_tree as _proj_scan_tree
except Exception:
    _proj_scan_tree = None


def scan_tree(root: Path, *, exts: set, follow_links: bool,
              max_depth: int, exclude_dirs: set) -> ScanResult:
    if _proj_scan_tree is not None:
        try:
            r = _proj_scan_tree(root, exts=exts, follow_links=follow_links,
                                max_depth=max_depth, exclude_dirs=exclude_dirs)
            return ScanResult(list(r.files), list(r.real_dirs), list(r.dir_links),
                              list(r.cycles), list(r.errors))
        except Exception:
            pass
    return _local_scan_tree(root, exts=exts, follow_links=follow_links,
                            max_depth=max_depth, exclude_dirs=exclude_dirs)


def match_any(path_str: str, patterns: list) -> bool:
    if not patterns:
        return True
    s = canon(path_str)
    return any(fnmatch.fnmatch(s, canon(p)) or fnmatch.fnmatch(Path(s).name, canon(p))
               for p in patterns)


# ==================== 评估域 ====================
def resolve_scope(args) -> tuple[set | None, dict, list]:
    """返回 (scope_asset_ids | None, scope_info, missing_files)。None = 全库。"""
    if args.scope_mode == "all-db":
        return None, {"mode": "all-db"}, []

    exts = set()
    if args.media_type in ("image", "all"):
        exts |= IMG_EXT
    if args.media_type in ("video", "all"):
        exts |= VID_EXT

    roots = args.root or [settings.samples_dir]
    excl = {e.lower() for e in DEFAULT_EXCLUDE_DIRS}
    max_depth = 0 if args.no_recursive else args.max_depth

    all_files, links, cycles, errors = [], [], [], []
    for r in roots:
        rp = Path(r)
        print(f"扫描 {rp}  recursive={not args.no_recursive} "
              f"follow_links={not args.no_follow_links} max_depth={max_depth}")
        res = scan_tree(rp, exts=exts, follow_links=not args.no_follow_links,
                        max_depth=max_depth, exclude_dirs=excl)
        all_files.extend(res.files)
        links.extend(res.dir_links)
        cycles.extend(res.cycles)
        errors.extend(res.errors)
        if STOP.is_set():
            break

    # 去重（同一真实文件可经多条链接到达）
    uniq: dict[str, Path] = {}
    for p in all_files:
        uniq.setdefault(canon(real_posix(p)), p)

    ex_dirs = [canon(real_posix(Path(d))) for d in args.exclude_dir]
    kept: dict[str, Path] = {}
    for k, p in uniq.items():
        rp = canon(real_posix(p))
        if any(rp == d or rp.startswith(d.rstrip("/") + "/") for d in ex_dirs):
            continue
        if args.include_glob and not match_any(rp, args.include_glob):
            continue
        if args.exclude_glob and match_any(rp, args.exclude_glob):
            continue
        kept[k] = p
    if args.limit_files:
        kept = dict(list(sorted(kept.items()))[: args.limit_files])

    print(f"  文件候选 {len(all_files)} → 去重 {len(uniq)} → 过滤后 {len(kept)}")
    if links:
        print(f"  目录链接 {len(links)} 个"
              f"{'（已进入）' if not args.no_follow_links else '（已跳过）'}")
        for lk, tg in links[:10]:
            print(f"    {lk} → {tg}")
    if cycles:
        print(f"  ⚠ 环路 {len(cycles)} 处，已跳过")
    if errors:
        print(f"  ⚠ 访问失败 {len(errors)} 处（前 3）")
        for p, m in errors[:3]:
            print(f"    {p}: {m}")

    with SessionLocal() as s:
        rows = s.execute(select(Asset.asset_id, Asset.file_path)).all()
    scope, missing = set(), []
    by_path = {canon(fp): aid for aid, fp in rows}
    for k, p in kept.items():
        aid = by_path.get(canon(real_posix(p)))
        if aid:
            scope.add(aid)
        else:
            missing.append(str(p))

    info = {"mode": "files", "roots": [str(Path(r)) for r in roots],
            "recursive": not args.no_recursive,
            "follow_links": not args.no_follow_links,
            "max_depth": max_depth, "exclude_dir": args.exclude_dir,
            "include_glob": args.include_glob, "exclude_glob": args.exclude_glob,
            "n_files_scanned": len(kept), "n_assets_in_scope": len(scope),
            "n_missing_in_db": len(missing),
            "dir_links": [[str(a), str(b)] for a, b in links],
            "n_cycles": len(cycles), "n_scan_errors": len(errors)}
    print(f"  命中 DB 资产 {len(scope)} | 未入库文件 {len(missing)}")
    if missing:
        print("  提示: 未入库文件不参与评估，先跑 "
              "python scripts/ingest_all.py <目录> --tags <标签>")
    return scope, info, missing


# ==================== 数据加载 ====================
def resolve_text_encoder(embedder):
    for name in ("embed_text", "embed_query_text", "encode_text"):
        fn = getattr(embedder, name, None)
        if callable(fn):
            return fn, name
    avail = [m for m in dir(embedder) if not m.startswith("_")]
    raise SystemExit(f"✗ embedder 无文本编码方法。可用方法: {avail}")


def load_ground_truth(source: str, scope: set | None):
    """SQLite 权威：asset_id -> 标签集合；tag -> 覆盖资产数。流式读取。"""
    amap: dict[str, set] = defaultdict(set)
    with SessionLocal() as s:
        q = (select(AssetTag.asset_id, Tag.name)
             .join(Tag, Tag.tag_id == AssetTag.tag_id))
        if source != "all":
            q = q.where(AssetTag.source == source)
        try:
            stream = s.execute(q.execution_options(stream_results=True, yield_per=5000))
        except Exception:
            stream = s.execute(q)
        for aid, name in stream:
            if not name:
                continue
            if scope is not None and aid not in scope:
                continue
            amap[aid].add(name)
    freq: dict[str, int] = defaultdict(int)
    for tags in amap.values():
        for t in tags:
            freq[t] += 1
    return dict(amap), dict(freq)


def load_retrievable(tbl, where: str, scope: set | None):
    """只取 asset_id / tags 两列，分批累积，避免大库一次性物化全部行。"""
    proj: dict[str, set] = defaultdict(set)
    lance = tbl.to_lance()
    batches = None
    try:
        batches = lance.scanner(columns=["asset_id", "tags"], filter=where).to_reader()
    except Exception:
        batches = None

    def feed(aids, taglists):
        for aid, tg in zip(aids, taglists):
            if scope is not None and aid not in scope:
                continue
            proj[aid].update(tg or ())

    if batches is not None:
        for b in batches:
            d = b.to_pydict()
            feed(d.get("asset_id") or [], d.get("tags") or [])
            if STOP.is_set():
                break
    else:
        d = lance.to_table(columns=["asset_id", "tags"], filter=where).to_pydict()
        feed(d.get("asset_id") or [], d.get("tags") or [])
    return dict(proj)


def db_signature() -> dict:
    with SessionLocal() as s:
        return {
            "n_assets": int(s.execute(select(func.count()).select_from(Asset)).scalar() or 0),
            "n_asset_tags": int(s.execute(select(func.count()).select_from(AssetTag)).scalar() or 0),
        }


def load_margin_vectors(tbl, where: str, sample_ids: set):
    """只为预选样本资产载入向量，内存有界。"""
    vecs, order = [], []
    seen = set()
    lance = tbl.to_lance()
    try:
        reader = lance.scanner(columns=["asset_id", "vector"], filter=where).to_reader()
        it = (b.to_pydict() for b in reader)
    except Exception:
        it = [lance.to_table(columns=["asset_id", "vector"], filter=where).to_pydict()]
    for d in it:
        for aid, v in zip(d.get("asset_id") or [], d.get("vector") or []):
            if aid in seen or aid not in sample_ids:
                continue
            seen.add(aid)
            vecs.append(v)
            order.append(aid)
        if STOP.is_set() or len(seen) >= len(sample_ids):
            break
    if not vecs:
        return None, None
    V = np.asarray(vecs, dtype=np.float32)
    V /= (np.linalg.norm(V, axis=1, keepdims=True) + 1e-12)
    return V, order


# ==================== 指标 ====================
def ap_at_k(rel: list, n_pos: int, k: int) -> float:
    denom = min(n_pos, k)
    if denom <= 0:
        return 0.0
    got, acc = 0, 0.0
    for i, r in enumerate(rel, 1):
        if r:
            got += 1
            acc += got / i
    return acc / denom


def collapse_assets(hits) -> list:
    best: dict[str, float] = {}
    for h in hits:
        if h.asset_id not in best or h.score > best[h.asset_id]:
            best[h.asset_id] = h.score
    return [a for a, _ in sorted(best.items(), key=lambda kv: -kv[1])]


def classify(coverage, base_rate, precision, lift, args) -> str:
    if coverage < args.min_assets:
        return "skip"
    if base_rate >= args.meta_coverage:
        return "meta"
    if precision >= args.min_precision and lift >= args.min_lift:
        return "visual"
    if precision >= args.min_precision * 0.6 and lift >= args.min_lift * 0.7:
        return "weak"
    return "abstract"


# ==================== 断点 ====================
def fingerprint(args, where: str, scope_info: dict) -> str:
    """只覆盖影响检索结果的参数；阈值变化不必重跑。"""
    payload = {
        "model": settings.siglip_model_id, "dim": settings.siglip_dim,
        "node": settings.node_id, "data_dir": str(settings.data_dir),
        "top_k": args.top_k, "top_n": args.top_n, "where": where,
        "source": args.source, "media_type": args.media_type,
        "templates": args.template, "scope": scope_info,
    }
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()[:16]


class Checkpoint:
    def __init__(self, path: Path, *, enabled: bool, restart: bool, fsync: bool):
        self.path = path
        self.enabled = enabled
        self.fsync = fsync
        self.fh = None
        self.results: dict[str, dict] = {}
        self.header: dict | None = None
        self.bad_lines = 0
        if enabled and path.exists() and not restart:
            self._load()
        if enabled:
            path.parent.mkdir(parents=True, exist_ok=True)
            mode = "w" if (restart or not path.exists()) else "a"
            self.fh = path.open(mode, encoding="utf-8")
            if mode == "w":
                self.results, self.header = {}, None

    def _load(self):
        for line in self.path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                r = json.loads(line)
            except (ValueError, TypeError):
                self.bad_lines += 1      # 崩溃导致的半截尾行，安全跳过
                continue
            if r.get("type") == "header":
                self.header = r
            elif r.get("type") == "result" and r.get("tag"):
                self.results[r["tag"]] = r

    def write(self, obj: dict):
        if not self.enabled or self.fh is None:
            return
        self.fh.write(json.dumps(obj, ensure_ascii=False) + "\n")
        self.fh.flush()
        if self.fsync:
            try:
                os.fsync(self.fh.fileno())
            except OSError:
                pass

    def put_header(self, fp: str, dbsig: dict, args, where: str, scope_info: dict):
        h = {"type": "header", "fingerprint": fp, "db_signature": dbsig,
             "where": where, "scope": scope_info,
             "created_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
             "config": {"top_k": args.top_k, "top_n": args.top_n,
                        "templates": args.template, "source": args.source,
                        "media_type": args.media_type,
                        "model": settings.siglip_model_id}}
        self.header = h
        self.write(h)

    def put_result(self, rec: dict):
        self.results[rec["tag"]] = rec
        self.write({"type": "result", **rec})

    def close(self):
        if self.fh is not None:
            try:
                self.fh.flush()
                self.fh.close()
            except Exception:
                pass
            self.fh = None


# ==================== 安全退出 ====================
def install_signal_handlers():
    def handler(signum, _frame):
        _SIG_COUNT["n"] += 1
        if _SIG_COUNT["n"] == 1:
            STOP.set()
            print("\n⏸ 收到中断信号：完成当前标签后保存进度并产出部分结果…（再按一次强制退出）",
                  flush=True)
        else:
            print("\n✗ 强制退出（checkpoint 已逐条落盘，可直接续跑）", flush=True)
            os._exit(130)
    for name in ("SIGINT", "SIGTERM", "SIGBREAK"):
        sig = getattr(signal, name, None)
        if sig is not None:
            try:
                signal.signal(sig, handler)
            except (ValueError, OSError):
                pass


def atomic_write(path: Path, text: str):
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


# ==================== 主流程 ====================
def do_mine(args):
    from app.infra.lancedb_client import LanceVectorIndex

    out = args.out or (settings.data_dir / "eval")
    out.mkdir(parents=True, exist_ok=True)
    ckpt_path = args.checkpoint or (out / "visual_tags.checkpoint.jsonl")

    print("=" * 78)
    print(f"  node_id  = {settings.node_id}   data_dir = {settings.data_dir}")
    print(f"  meta.db  = {settings.sqlite_path}")
    print(f"  lancedb  = {settings.lancedb_dir}")
    print(f"  model    = {settings.siglip_model_id}  device={settings.embed_device}")
    print(f"  top_k={args.top_k} top_n={args.top_n} "
          f"min_P={args.min_precision} min_lift={args.min_lift} "
          f"meta_cov={args.meta_coverage}")
    print(f"  out      = {out}")
    print("=" * 78)

    scope, scope_info, missing = resolve_scope(args)
    if scope is not None and not scope:
        print("✗ 评估域内没有任何已入库资产，终止")
        if args.report_missing and missing:
            atomic_write(out / "coverage_report.json",
                         json.dumps({"missing_files": missing}, ensure_ascii=False, indent=2))
        return

    where = "is_searchable = true"
    if args.media_type != "all":
        where += f" AND media_type = '{args.media_type}'"

    dbsig = db_signature()
    fp = fingerprint(args, where, scope_info)
    ck = Checkpoint(ckpt_path, enabled=not args.no_checkpoint,
                    restart=args.restart, fsync=not args.no_fsync)
    if ck.bad_lines:
        print(f"⚠ checkpoint 有 {ck.bad_lines} 行损坏（崩溃残留），已忽略")
    if ck.header and ck.header.get("fingerprint") != fp:
        print("⚠ 检索参数/评估域已变化 → 旧 checkpoint 失效，重新开始")
        ck.close()
        ck = Checkpoint(ckpt_path, enabled=not args.no_checkpoint,
                        restart=True, fsync=not args.no_fsync)
    elif ck.header:
        old = ck.header.get("db_signature") or {}
        if old != dbsig:
            print(f"⚠ DB 已变化 {old} → {dbsig}")
            if args.strict_db:
                print("  --strict-db：丢弃旧 checkpoint，重新开始")
                ck.close()
                ck = Checkpoint(ckpt_path, enabled=not args.no_checkpoint,
                                restart=True, fsync=not args.no_fsync)
            else:
                print("  继续续跑（如需重算请加 --restart）")
        if ck.results:
            print(f"↻ 续跑：checkpoint 已有 {len(ck.results)} 个标签结果")
    if ck.header is None:
        ck.put_header(fp, dbsig, args, where, scope_info)

    amap, freq = load_ground_truth(args.source, scope)
    if not freq:
        print("✗ 评估域内没有任何标签。先 ingest_all --tags 或 annotate_vlm + approve_all_ai")
        ck.close()
        return

    db = connect()
    tbl = ensure_media_table(db)
    if tbl.count_rows() == 0:
        print("✗ media_vectors 为空，先跑 scripts/ingest_all.py")
        ck.close()
        return
    index = LanceVectorIndex(tbl)

    print("读取可召回投影…")
    proj = load_retrievable(tbl, where, scope)
    if not proj:
        print(f"✗ 无可召回资产（where={where}）。检查 is_searchable / resync_projection")
        ck.close()
        return
    retrievable = set(proj)
    n_ret = len(retrievable)
    print(f"可召回资产 {n_ret} | 标签词表 {len(freq)}")

    drift = [{"asset_id": a, "only_db": sorted(amap.get(a, set()) - proj.get(a, set())),
              "only_lance": sorted(proj.get(a, set()) - amap.get(a, set()))}
             for a in retrievable if amap.get(a, set()) != proj.get(a, set())]
    if drift:
        print(f"⚠ {len(drift)} 个资产标签投影漂移 → "
              f"python scripts/resync_projection.py --apply")
        for d in drift[:3]:
            print(f"    {d['asset_id'][:8]} DB独有={d['only_db']} Lance独有={d['only_lance']}")

    pos_sets = {t: {a for a in retrievable if t in amap.get(a, set())} for t in freq}
    cands = sorted((t for t, s in pos_sets.items() if len(s) >= args.min_assets),
                   key=lambda t: (-len(pos_sets[t]), t))
    if args.tags:
        want = set(args.tags)
        cands = [t for t in cands if t in want]
    if args.exclude_tags:
        ban = set(args.exclude_tags)
        cands = [t for t in cands if t not in ban]
    if args.limit:
        cands = cands[: args.limit]
    todo = [t for t in cands if t not in ck.results]
    print(f"候选标签 {len(cands)} | 待处理 {len(todo)} | 模板 {args.template}\n")

    embedder = encode = None
    enc_name = "-"
    V = aids_order = None
    if todo:
        embedder = SigLIP2Embedder(settings.siglip_model_id, settings.embed_device)
        encode, enc_name = resolve_text_encoder(embedder)
        print(f"文本编码端口: {enc_name}")

        if args.with_margin:
            ordered = sorted(retrievable)
            cap = max(1, args.margin_sample)
            if len(ordered) > cap:
                stride = len(ordered) / cap
                sample_ids = {ordered[int(i * stride)] for i in range(cap)}
                print(f"margin 采样: {len(sample_ids)}/{len(ordered)} 资产（等距确定性采样）")
            else:
                sample_ids = set(ordered)
                print(f"margin 载入 {len(sample_ids)} 资产向量")
            V, aids_order = load_margin_vectors(tbl, where, sample_ids)
            if V is None:
                print("[WARN] margin 向量载入失败，跳过该指标")
        print()

    err_fh = (out / "visual_tags.errors.jsonl").open("a", encoding="utf-8")
    deadline = time.monotonic() + args.max_runtime if args.max_runtime else None
    t0, done_now, n_err = time.perf_counter(), 0, 0
    stop_reason = "completed"

    def budget_exceeded():
        return deadline is not None and time.monotonic() >= deadline

    try:
        for i, tag in enumerate(todo, 1):
            if STOP.is_set():
                stop_reason = "interrupted"
                break
            if budget_exceeded():
                stop_reason = "time_budget"
                print("⏱ 达到 --max-runtime 预算，保存进度后退出")
                break

            pos = pos_sets[tag]
            n_pos = len(pos)
            base_rate = n_pos / n_ret
            best, tmpl_errs = None, []
            for tmpl in args.template:
                if STOP.is_set():
                    break
                try:
                    vec = encode(tmpl.format(tag=tag))
                    hits = index.search(vec, where=where, limit=args.top_k)
                except Exception as e:
                    msg = f"{type(e).__name__}: {e}"
                    tmpl_errs.append({"template": tmpl, "error": msg})
                    err_fh.write(json.dumps({"tag": tag, "template": tmpl,
                                             "error": msg,
                                             "ts": time.strftime("%H:%M:%S")},
                                            ensure_ascii=False) + "\n")
                    err_fh.flush()
                    n_err += 1
                    if args.fail_fast:
                        raise
                    continue
                ranked = collapse_assets(hits)[: args.top_n]
                rel = [1 if tag in amap.get(a, set()) else 0 for a in ranked]
                p = (sum(rel) / len(ranked)) if ranked else 0.0
                ap = ap_at_k(rel, n_pos, args.top_n)
                rec_ = sum(rel) / n_pos if n_pos else 0.0
                lift = p / base_rate if base_rate > 0 else 0.0
                cand = {"template": tmpl, "precision": p, "ap": ap, "recall": rec_,
                        "lift": lift, "n_ranked": len(ranked), "n_rows": len(hits)}
                if best is None or (cand["ap"], cand["precision"]) > (best["ap"], best["precision"]):
                    best = cand

            if best is None:
                continue
            if STOP.is_set():
                stop_reason = "interrupted"
                break

            margin = None
            if V is not None:
                try:
                    tv = np.asarray(encode(best["template"].format(tag=tag)), dtype=np.float32)
                    tv /= (np.linalg.norm(tv) + 1e-12)
                    sims = V @ tv
                    mask = np.array([a in pos for a in aids_order], dtype=bool)
                    if mask.any() and (~mask).any():
                        margin = float(sims[mask].mean() - sims[~mask].mean())
                except Exception:
                    pass

            rec = {"tag": tag, "coverage": n_pos, "base_rate": round(base_rate, 4),
                   "precision": round(best["precision"], 4), "ap": round(best["ap"], 4),
                   "recall": round(best["recall"], 4), "lift": round(best["lift"], 3),
                   "margin": None if margin is None else round(margin, 4),
                   "best_template": best["template"],
                   "template_errors": tmpl_errs}
            ck.put_result(rec)
            done_now += 1
            if done_now % args.progress_every == 0 or i == len(todo):
                el = time.perf_counter() - t0
                print(f"  {i}/{len(todo)} | 总进度 {len(ck.results)}/{len(cands)} "
                      f"| {el:.1f}s | {done_now/max(el,1e-9):.2f} 标签/秒 | 错误 {n_err}")
    except KeyboardInterrupt:
        stop_reason = "interrupted"
    finally:
        err_fh.close()

    # ---- 汇总（含 checkpoint 中的历史结果，仅保留本次候选域内的）----
    cand_set = set(cands)
    results = []
    for tag, r in ck.results.items():
        if tag not in cand_set:
            continue
        r = dict(r)
        r["verdict"] = classify(r["coverage"], r["base_rate"],
                                r["precision"], r["lift"], args)
        results.append(r)
    results.sort(key=lambda r: (-r["ap"], -r["precision"], r["tag"]))

    meta = {"node_id": settings.node_id, "data_dir": str(settings.data_dir),
            "model": settings.siglip_model_id, "where": where,
            "n_retrievable": n_ret, "n_db_assets": dbsig["n_assets"],
            "db_signature": dbsig, "scope": scope_info,
            "top_k": args.top_k, "top_n": args.top_n,
            "min_precision": args.min_precision, "min_lift": args.min_lift,
            "meta_coverage": args.meta_coverage, "source": args.source,
            "templates": args.template, "text_encoder": enc_name,
            "drift_assets": len(drift), "fingerprint": fp,
            "partial": stop_reason != "completed" or len(results) < len(cands),
            "stop_reason": stop_reason,
            "n_candidates": len(cands), "n_results": len(results),
            "n_errors": n_err, "margin_sample": args.margin_sample if args.with_margin else 0,
            "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S")}
    ck.close()
    emit(results, args, meta, out)

    if args.report_missing:
        atomic_write(out / "coverage_report.json", json.dumps(
            {"n_missing": len(missing), "missing_files": missing,
             "drift": drift[:200]}, ensure_ascii=False, indent=2))
        print(f"    coverage_report.json     未入库 {len(missing)} / 漂移 {len(drift)}")

    if meta["partial"]:
        print(f"\n⏸ 部分结果（{stop_reason}）。直接重跑同一命令即可续跑；"
              f"或 --emit-only 换阈值重新分类。")
        sys.exit(130 if stop_reason == "interrupted" else 0)


# ==================== 仅重算分类 ====================
def do_emit_only(args):
    out = args.out or (settings.data_dir / "eval")
    ckpt_path = args.checkpoint or (out / "visual_tags.checkpoint.jsonl")
    if not ckpt_path.exists():
        print(f"✗ checkpoint 不存在: {ckpt_path}")
        return
    ck = Checkpoint(ckpt_path, enabled=False, restart=False, fsync=False)
    if not ck.results:
        print("✗ checkpoint 内无结果")
        return
    results = []
    for r in ck.results.values():
        r = dict(r)
        r["verdict"] = classify(r["coverage"], r["base_rate"],
                                r["precision"], r["lift"], args)
        results.append(r)
    results.sort(key=lambda r: (-r["ap"], -r["precision"], r["tag"]))
    meta = dict((ck.header or {}).get("config") or {})
    meta.update({"node_id": settings.node_id, "source": "emit-only",
                 "min_precision": args.min_precision, "min_lift": args.min_lift,
                 "meta_coverage": args.meta_coverage,
                 "n_results": len(results), "partial": True,
                 "stop_reason": "emit_only",
                 "fingerprint": (ck.header or {}).get("fingerprint"),
                 "scope": (ck.header or {}).get("scope"),
                 "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S")})
    emit(results, args, meta, out)


# ==================== 合并 ====================
def do_merge(args):
    payloads = []
    for p in args.merge:
        pp = Path(p)
        if not pp.exists():
            print(f"✗ 不存在: {pp}")
            return
        payloads.append(json.loads(pp.read_text(encoding="utf-8")))
    print(f"合并 {len(payloads)} 份: {[p['meta'].get('node_id') for p in payloads]}")
    if any(p["meta"].get("partial") for p in payloads):
        print("⚠ 存在部分结果，合并结论偏保守")

    by_tag = defaultdict(list)
    for pl in payloads:
        for r in pl["results"]:
            by_tag[r["tag"]].append(r)

    merged = []
    for tag, rows in sorted(by_tag.items()):
        judged = [r for r in rows if r.get("verdict") != "skip"]
        if not judged:
            verdict = "skip"
        elif any(r["verdict"] == "meta" for r in judged):
            verdict = "meta"
        elif all(r["verdict"] == "visual" for r in judged):
            verdict = "visual"
        elif any(r["verdict"] == "visual" for r in judged):
            verdict = "weak"
        else:
            verdict = "abstract"
        merged.append({"tag": tag,
                       "coverage": sum(r["coverage"] for r in rows),
                       "base_rate": round(max(r["base_rate"] for r in rows), 4),
                       "precision": round(min(r["precision"] for r in rows), 4),
                       "ap": round(min(r["ap"] for r in rows), 4),
                       "recall": round(min(r["recall"] for r in rows), 4),
                       "lift": round(min(r["lift"] for r in rows), 3),
                       "margin": None,
                       "best_template": judged[0]["best_template"] if judged else "{tag}",
                       "verdict": verdict, "n_nodes": len(rows)})
    merged.sort(key=lambda r: (-r["ap"], -r["precision"], r["tag"]))
    out = args.out or (settings.data_dir / "eval-shared")
    emit(merged, args, {"node_id": "merged",
                        "merged_from": [p["meta"].get("node_id") for p in payloads],
                        "strategy": "visual=全节点通过 / meta=任一节点判定 / 其余降级",
                        "min_precision": args.min_precision, "min_lift": args.min_lift,
                        "n_results": len(merged), "partial": False,
                        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S")}, out)


# ==================== 产物 ====================
def emit(results, args, meta, out: Path):
    out.mkdir(parents=True, exist_ok=True)
    buckets = defaultdict(list)
    for r in results:
        buckets[r["verdict"]].append(r)
    visual = [r["tag"] for r in results if r["verdict"] == "visual"]
    meta_tags = sorted(r["tag"] for r in results if r["verdict"] == "meta")
    weak = [r["tag"] for r in results if r["verdict"] == "weak"]

    print("\n" + "=" * 78)
    print(f"VISUAL {len(visual)} | META {len(meta_tags)} | WEAK {len(weak)} | "
          f"ABSTRACT {len(buckets['abstract'])} | SKIP {len(buckets['skip'])}"
          f"{'   [部分结果]' if meta.get('partial') else ''}")
    print("=" * 78)
    print(f"{'标签':18s} {'覆盖':>5s} {'占比':>7s} {'P@N':>7s} {'lift':>7s} {'AP':>7s}  判定")
    for r in results[:30]:
        print(f"{r['tag']:18s} {r['coverage']:5d} {r['base_rate']:7.3f} "
              f"{r['precision']:7.3f} {r['lift']:7.2f} {r['ap']:7.3f}  {r['verdict']}")

    if args.dry_run:
        print("\n(dry-run，未写文件)")
        return

    atomic_write(out / "visual_tags.json",
                 json.dumps({"meta": meta, "results": results},
                            ensure_ascii=False, indent=2))

    lines = ["# 可视觉检索标签挖掘报告", "",
             "```json", json.dumps(meta, ensure_ascii=False, indent=2), "```", "",
             "| 标签 | 覆盖 | 占比 | P@N | lift | AP | margin | 最佳模板 | 判定 |",
             "|---|---:|---:|---:|---:|---:|---:|---|---|"]
    for r in results:
        mg = "-" if r.get("margin") is None else f"{r['margin']:.3f}"
        lines.append(f"| {r['tag']} | {r['coverage']} | {r['base_rate']:.3f} | "
                     f"{r['precision']:.3f} | {r['lift']:.2f} | {r['ap']:.3f} | "
                     f"{mg} | `{r['best_template']}` | **{r['verdict']}** |")
    lines += ["", "## 判定说明", "",
              "- **visual**：高精确率 + 高 lift → 进 `VISUAL`",
              "- **meta**：覆盖近乎全库、lift≈1，无区分度 → 进 `META_TAGS`",
              "- **weak**：borderline，人工看图复核后决定",
              "- **abstract**：语义抽象，SigLIP 检索不到，别用作查询词",
              "- **skip**：正样本太少，指标不可信", ""]
    if meta.get("partial"):
        lines += [f"> ⏸ **部分结果**（{meta.get('stop_reason')}）："
                  f"{meta.get('n_results')}/{meta.get('n_candidates', '?')} 个标签已完成。"
                  f"重跑同一命令续跑。", ""]
    if meta.get("drift_assets"):
        lines += [f"> ⚠ {meta['drift_assets']} 个资产标签投影漂移，"
                  f"建议先 `python scripts/resync_projection.py --apply` 再重跑。", ""]
    atomic_write(out / "visual_tags.md", "\n".join(lines))

    snip = ["# 由 scripts/mine_visual_tags.py 自动生成，可粘贴到 annotate_vlm*.py",
            f"# node={meta.get('node_id')}  model={meta.get('model', 'merged')}",
            f"# generated_at={meta.get('generated_at')}",
            f"# partial={meta.get('partial')}  stop_reason={meta.get('stop_reason')}",
            f"# 阈值: min_precision={args.min_precision} min_lift={args.min_lift} "
            f"meta_coverage={args.meta_coverage}", "", "META_TAGS = {"]
    snip += [f'    "{t}",' for t in meta_tags]
    snip += ["}", "", "VISUAL = ("]
    snip += [f'    "{t}",' for t in visual]
    snip += [")", ""]
    if weak:
        snip += ["# ↓ 待人工复核（borderline），确认后再加入 VISUAL", "# WEAK_CANDIDATES = ("]
        snip += [f'#     "{t}",' for t in weak]
        snip += ["# )", ""]
    atomic_write(out / "visual_tags_snippet.py", "\n".join(snip))

    print(f"\n✓ 产物 → {out}")
    for n, d in (("visual_tags.json", "完整指标"),
                 ("visual_tags.md", "人工复核报告"),
                 ("visual_tags_snippet.py", "可粘贴 VISUAL / META_TAGS")):
        print(f"    {n:26s} {d}")


# ==================== CLI ====================
def build_parser():
    ap = argparse.ArgumentParser(
        formatter_class=argparse.ArgumentDefaultsHelpFormatter)

    g = ap.add_argument_group("评估域（文件扫描）")
    g.add_argument("--scope-mode", choices=["files", "all-db"], default="files",
                   help="files=按目录扫描限定；all-db=全库（旧行为）")
    g.add_argument("--root", action="append", type=Path, default=[],
                   help="扫描根，可重复；默认 <MS_DATA_DIR>/samples")
    g.add_argument("--exclude-dir", action="append", default=[],
                   help="排除目录（真实路径前缀），可重复")
    g.add_argument("--include-glob", action="append", default=[],
                   help='文件白名单，可重复，如 "*.jpg"')
    g.add_argument("--exclude-glob", action="append", default=[],
                   help="文件黑名单，可重复")
    g.add_argument("--no-recursive", action="store_true", help="只处理根目录当层")
    g.add_argument("--no-follow-links", action="store_true",
                   help="不进入目录符号链接 / junction")
    g.add_argument("--max-depth", type=int, default=40)
    g.add_argument("--limit-files", type=int, default=0)
    g.add_argument("--report-missing", action="store_true",
                   help="输出未入库文件与投影漂移报告")

    g = ap.add_argument_group("检索与指标")
    g.add_argument("--top-k", type=int, default=50, help="ANN 行级召回深度")
    g.add_argument("--top-n", type=int, default=10, help="资产级评估截断 N")
    g.add_argument("--media-type", choices=["image", "video", "all"], default="all")
    g.add_argument("--source", choices=["all", "manual", "ai"], default="all")
    g.add_argument("--template", action="append", default=[],
                   help='查询模板，可重复，如 "{tag}" / "a photo of {tag}"')
    g.add_argument("--templates-file", type=Path, default=None)
    g.add_argument("--with-margin", action="store_true",
                   help="额外算正负样本相似度差")
    g.add_argument("--margin-sample", type=int, default=20000,
                   help="margin 向量最多载入多少资产（内存上限）")

    g = ap.add_argument_group("标签筛选与判定")
    g.add_argument("--tags", nargs="+", default=[], help="只评估这些标签")
    g.add_argument("--exclude-tags", nargs="+", default=[], help="排除这些标签")
    g.add_argument("--tags-file", type=Path, default=None, help="每行一个标签")
    g.add_argument("--limit", type=int, default=0, help="只评估前 N 个标签")
    g.add_argument("--min-assets", type=int, default=2)
    g.add_argument("--min-precision", type=float, default=0.6)
    g.add_argument("--min-lift", type=float, default=1.5)
    g.add_argument("--meta-coverage", type=float, default=0.8)

    g = ap.add_argument_group("断点与运行控制")
    g.add_argument("--checkpoint", type=Path, default=None)
    g.add_argument("--restart", action="store_true", help="忽略旧 checkpoint 重新开始")
    g.add_argument("--no-checkpoint", action="store_true")
    g.add_argument("--no-fsync", action="store_true", help="不逐条 fsync（更快，略降崩溃安全性）")
    g.add_argument("--strict-db", action="store_true",
                   help="DB 变化时丢弃旧 checkpoint")
    g.add_argument("--emit-only", action="store_true",
                   help="只用 checkpoint 换阈值重新分类，不重跑检索")
    g.add_argument("--max-runtime", type=float, default=0,
                   help="运行时长预算（秒），到点保存进度退出；0=不限")
    g.add_argument("--progress-every", type=int, default=10)
    g.add_argument("--fail-fast", action="store_true", help="单标签出错立即终止")

    g = ap.add_argument_group("输出与合并")
    g.add_argument("--out", type=Path, default=None)
    g.add_argument("--dry-run", action="store_true")
    g.add_argument("--merge", nargs="+", default=[],
                   help="合并多份 visual_tags.json，产出保守共享词表")
    return ap


def main():
    args = build_parser().parse_args()

    if not args.template:
        args.template = ["{tag}", "a photo of {tag}"]
    if args.templates_file:
        extra = [l.strip() for l in
                 args.templates_file.read_text(encoding="utf-8").splitlines()
                 if l.strip() and not l.startswith("#")]
        args.template = list(dict.fromkeys(args.template + extra))
    if args.tags_file:
        extra = [l.strip() for l in
                 args.tags_file.read_text(encoding="utf-8").splitlines()
                 if l.strip() and not l.startswith("#")]
        args.tags = list(dict.fromkeys(list(args.tags) + extra))

    install_signal_handlers()
    atexit.register(lambda: STOP.set())

    if args.merge:
        do_merge(args)
    elif args.emit_only:
        do_emit_only(args)
    else:
        do_mine(args)


if __name__ == "__main__":
    main()