# scripts/reconcile.py
"""目录—数据库对账（双模式 + 链接感知 + 逐资产 stat + 进度追踪）。

两个关注点分开看：
  🔴 数据不一致 (DB-FS 缺失)  = 故障，DB 有记录但文件不可达
  🟡 待入库积压 (FS-DB 孤儿)  = 待办，目录里有但还没入库，不是错误

用法:
    set MS_NODE_ID=node-A
    set MS_DATA_DIR=data-a

    python scripts/reconcile.py                        # health：秒级，只核验 DB
    python scripts/reconcile.py --mode coverage        # 全盘扫描 + 类型分布 + ETA
    python scripts/reconcile.py --mode coverage --top-dirs 30
    python scripts/reconcile.py --mode coverage --exclude-dir some_dir
    python scripts/reconcile.py --fail-on-inconsistent # 不一致时退出码 2（供任务计划）

产物（<MS_DATA_DIR>/reconcile/）:
    reconcile.json            摘要 + 截断清单
    reconcile_scan.json       扫描元信息（链接/环路/排除集/错误）
    reconcile_history.jsonl   每次 coverage 的进度快照，用于算速率与 ETA
    db_missing_file.csv       全量
    fs_orphan.csv             全量
    islands.csv               全量
    fs_orphan_by_dir.csv      积压目录分布
    fs_orphan_by_ext.csv      积压类型分布
"""
from __future__ import annotations

import argparse
import csv
import json
import sys
import time
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import select

from app.core.config import settings
from app.infra.db import SessionLocal
from app.infra.models import Asset
from app.modules.admin.reconcile import (
    build_fs_universe, build_summary, reconcile,
)

IMG_EXT = {".jpg", ".jpeg", ".png", ".webp", ".bmp"}
VID_EXT = {".mp4", ".mov", ".avi", ".mkv", ".webm"}


# ==================== 工具 ====================
def agg_ext(paths) -> list[dict]:
    """按扩展名归并，标注 image/video/other。本地计算，不依赖模块版本。"""
    c: Counter = Counter()
    for p in paths:
        c[Path(str(p)).suffix.lower() or "(无扩展名)"] += 1
    out = []
    for e, n in c.most_common():
        kind = "image" if e in IMG_EXT else ("video" if e in VID_EXT else "other")
        out.append({"ext": e, "count": n, "kind": kind})
    return out


def kind_totals(rows: list[dict]) -> dict:
    t = {"image": 0, "video": 0, "other": 0}
    for r in rows:
        t[r["kind"]] = t.get(r["kind"], 0) + r["count"]
    return t


def fmt_dur(hours: float) -> str:
    if hours <= 0:
        return "-"
    if hours < 1:
        return f"{hours * 60:.0f} 分钟"
    if hours < 48:
        return f"{hours:.1f} 小时"
    return f"{hours / 24:.1f} 天"


def load_last_history(path: Path) -> dict | None:
    if not path.exists():
        return None
    last = None
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            r = json.loads(line)
        except (ValueError, TypeError):
            continue          # 崩溃残留的半截行，跳过
        if r.get("mode") == "coverage":
            last = r
    return last


def append_history(path: Path, rec: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        f.flush()


def write_csv(path: Path, header: list[str], rows) -> None:
    with path.open("w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(header)
        for r in rows:
            w.writerow(r)


# ==================== 主流程 ====================
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", choices=["health", "coverage"], default="health",
                    help="health=只核验DB(秒级) / coverage=全盘扫描(慢)")
    ap.add_argument("--root", action="append", type=Path, default=[],
                    help="额外扫描根，可重复；默认 <MS_DATA_DIR>/samples")
    ap.add_argument("--exclude-dir", action="append", default=[],
                    help="排除目录名（同时匹配链接名与目标路径各段），可重复")
    ap.add_argument("--no-follow-links", action="store_true",
                    help="不进入目录符号链接 / junction")
    ap.add_argument("--max-depth", type=int, default=40)
    ap.add_argument("--aggregate-depth", type=int, default=4,
                    help="积压目录归并的路径段数")
    ap.add_argument("--top-dirs", type=int, default=15, help="打印前 N 个积压目录")
    ap.add_argument("--no-stat", action="store_true",
                    help="跳过逐资产 stat（DB-FS 判定退回扫描口径，可能误报）")
    ap.add_argument("--json-limit", type=int, default=500,
                    help="JSON 里每类清单最多保留多少条；CSV 始终全量")
    ap.add_argument("--no-history", action="store_true", help="不写进度快照")
    ap.add_argument("--fail-on-inconsistent", action="store_true",
                    help="存在 DB-FS 缺失时以退出码 2 结束（供任务计划告警）")
    ap.add_argument("--quiet", action="store_true", help="只打印摘要")
    args = ap.parse_args()

    roots = args.root or [settings.samples_dir]
    outdir = settings.data_dir / "reconcile"
    hist_path = outdir / "reconcile_history.jsonl"

    print("=" * 72, flush=True)
    print(f"  node_id  = {settings.node_id}   mode = {args.mode}")
    print(f"  data_dir = {settings.data_dir.resolve()}")
    print(f"  扫描根   = {[str(Path(r)) for r in roots]}")
    print(f"  跟随链接 = {not args.no_follow_links}   逐资产 stat = {not args.no_stat}")
    print("=" * 72, flush=True)
    if args.mode == "coverage":
        print("⏳ coverage 需遍历全部挂载目录，大库可能数分钟，请勿重复执行…", flush=True)

    t0 = time.perf_counter()

    with SessionLocal() as s:
        db_assets = [{"asset_id": a.asset_id, "file_path": a.file_path,
                      "is_searchable": bool(a.is_searchable),
                      "media_type": a.media_type}
                     for a in s.execute(select(Asset)).scalars().all()]

    fs_files, info = build_fs_universe(
        db_assets, roots, mode=args.mode,
        follow_links=not args.no_follow_links, max_depth=args.max_depth,
        do_stat=not args.no_stat, data_dir=settings.data_dir,
        exclude_dirs=set(args.exclude_dir) if args.exclude_dir else None)

    # 脚本要全量导 CSV，所以不截断
    result = reconcile(db_assets, fs_files, orphan_limit=0,
                       aggregate_depth=args.aggregate_depth)
    summary = build_summary(result, db_assets, fs_files,
                            coverage_checked=info["coverage_checked"])
    elapsed = time.perf_counter() - t0

    orphans = result["fs_orphan"]
    by_ext = agg_ext(orphans)
    ext_tot = kind_totals(by_ext)
    by_dir = result.get("fs_orphan_by_dir") or []
    db_kind = Counter(a["media_type"] for a in db_assets)
    n_db = len(db_assets)
    n_missing = summary["db_missing_file_count"]
    backlog = summary.get("fs_orphan_count", len(orphans))
    coverage_checked = info["coverage_checked"]

    # ---- 进度 / 速率 / ETA ----
    prev = load_last_history(hist_path) if coverage_checked else None
    rate = eta_h = None
    delta_db = delta_backlog = dt_h = None
    if prev:
        dt_h = max(0.0, (time.time() - float(prev.get("epoch", 0))) / 3600.0)
        delta_db = n_db - int(prev.get("n_db", 0))
        delta_backlog = backlog - int(prev.get("backlog", 0))
        if dt_h > 0 and delta_db > 0:
            rate = delta_db / dt_h
            if backlog > 0:
                eta_h = backlog / rate

    if coverage_checked and not args.no_history:
        append_history(hist_path, {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S"), "epoch": time.time(),
            "mode": args.mode, "node_id": settings.node_id,
            "n_db": n_db, "n_scanned": info["n_scanned"],
            "backlog": backlog, "missing": n_missing,
            "elapsed_s": round(elapsed, 1),
        })

    # ---- 产物 ----
    outdir.mkdir(parents=True, exist_ok=True)
    lim = max(0, args.json_limit)
    (outdir / "reconcile.json").write_text(json.dumps({
        "summary": summary,
        "db_kind": dict(db_kind),
        "backlog_by_ext": by_ext,
        "backlog_kind_totals": ext_tot,
        "fs_orphan_by_dir": by_dir,
        "progress": {"prev_ts": (prev or {}).get("ts"),
                     "delta_db": delta_db, "delta_backlog": delta_backlog,
                     "hours_since_prev": None if dt_h is None else round(dt_h, 3),
                     "assets_per_hour": None if rate is None else round(rate, 1),
                     "eta_hours": None if eta_h is None else round(eta_h, 1)},
        "db_missing_file": result["db_missing_file"][:lim] if lim else result["db_missing_file"],
        "islands": result["islands"][:lim] if lim else result["islands"],
        "fs_orphan_sample": orphans[:lim] if lim else orphans,
        "json_truncated": bool(lim and (len(orphans) > lim
                                        or len(result["islands"]) > lim
                                        or len(result["db_missing_file"]) > lim)),
    }, ensure_ascii=False, indent=2), encoding="utf-8")

    (outdir / "reconcile_scan.json").write_text(
        json.dumps(info, ensure_ascii=False, indent=2), encoding="utf-8")

    write_csv(outdir / "fs_orphan.csv", ["file_path"], ([x] for x in orphans))
    for k in ("db_missing_file", "islands"):
        write_csv(outdir / f"{k}.csv",
                  ["asset_id", "file_path", "is_searchable", "media_type"],
                  ([x["asset_id"], x["file_path"], x["is_searchable"], x["media_type"]]
                   for x in result[k]))
    write_csv(outdir / "fs_orphan_by_dir.csv", ["dir", "count"],
              ([r["dir"], r["count"]] for r in by_dir))
    write_csv(outdir / "fs_orphan_by_ext.csv", ["ext", "kind", "count"],
              ([r["ext"], r["kind"], r["count"]] for r in by_ext))

    # ---- 报告 ----
    print(f"\n耗时 {elapsed:.1f}s")

    applied = info.get("exclude_applied")
    if applied:
        print(f"实际排除目录名 = {', '.join(applied)}")
    else:
        print(f"显式排除 = {args.exclude_dir or '（无）'}")

    links = info.get("dir_links") or []
    if links:
        print(f"\n目录链接 {len(links)} 个" + ("（前 10）：" if not args.quiet else "："))
        if not args.quiet:
            for lk, tg in links[:10]:
                print(f"  {lk} → {tg}")
    links_ex = info.get("dir_links_excluded") or []
    if links_ex:
        print(f"被排除的链接 {len(links_ex)} 个：")
        for lk, tg in links_ex[:10]:
            print(f"  ✗ {lk} → {tg}")
    if info.get("n_cycles"):
        print(f"⚠ 环路/重叠 {info['n_cycles']} 处（已去重跳过，属正常）")
    if info.get("n_errors"):
        print(f"⚠ 访问失败 {info['n_errors']} 处（详见 reconcile_scan.json）")
    if info.get("warn"):
        print(f"⚠ {info['warn']}")

    ext = info.get("external") or {}
    if ext.get("n_external"):
        print(f"\n外部挂载资产 {ext['n_external']} 个（不在 data_dir 内，属正常）：")
        for bucket, n in ext["buckets"][:10]:
            print(f"  {n:6d}  {bucket}")

    print(f"\nDB 资产={n_db}  文件真实存在={info['n_db_existing']}"
          f"  已入库类型: 图片 {db_kind.get('image', 0)} / 视频 {db_kind.get('video', 0)}")
    print(f"🔴 数据不一致 (DB-FS 缺失) = {n_missing}")

    if coverage_checked:
        scanned = info["n_scanned"]
        pct = (n_db / scanned * 100) if scanned else 0.0
        print(f"🟡 待入库积压 (FS-DB 孤儿) = {backlog}   "
              f"[已扫 {scanned} 个文件，入库覆盖 {pct:.2f}%]")

        if by_ext:
            print(f"\n积压类型分布  (图片 {ext_tot['image']} / "
                  f"视频 {ext_tot['video']} / 其它 {ext_tot['other']})：")
            for r in by_ext[:12]:
                print(f"  {r['count']:8d}  {r['ext']:14s} [{r['kind']}]")

        if by_dir and not args.quiet:
            print(f"\n积压目录分布（前 {args.top_dirs}）：")
            for r in by_dir[: args.top_dirs]:
                print(f"  {r['count']:8d}  {r['dir']}")

        if prev:
            print(f"\n入库进度（对比 {prev.get('ts')}，间隔 {fmt_dur(dt_h)}）：")
            print(f"  资产 {delta_db:+d}   积压 {delta_backlog:+d}")
            if rate:
                print(f"  速率 ≈ {rate:.0f} 资产/小时")
                if eta_h:
                    print(f"  按此速率清完积压 ≈ {fmt_dur(eta_h)}")
            else:
                print("  间隔内无新增资产，无法估算速率（watcher 是否在跑？）")
        else:
            print("\n（首次 coverage 快照已记录，下次运行即可给出速率与 ETA）")
    else:
        print("🟡 待入库积压 = 未检查（health 模式不扫描；加 --mode coverage）")

    print(f"孤岛资产 (is_searchable=False) = {summary.get('islands_count', len(result['islands']))}")

    if result["db_missing_file"]:
        print("\n⚠ 真正不可达的资产（前 5）：")
        for x in result["db_missing_file"][:5]:
            print(f"  {x['asset_id'][:8]}  {x['file_path']}")
        print("  → 先检查外接盘/junction 是否掉线，确认后再考虑 cleanup_orphan_assets.py")

    print(f"\n输出 → {outdir}")
    if not args.quiet:
        print("  reconcile.json / reconcile_scan.json / reconcile_history.jsonl")
        print("  db_missing_file.csv / fs_orphan.csv / islands.csv")
        print("  fs_orphan_by_dir.csv / fs_orphan_by_ext.csv")

    if args.fail_on_inconsistent and n_missing > 0:
        sys.exit(2)


if __name__ == "__main__":
    main()