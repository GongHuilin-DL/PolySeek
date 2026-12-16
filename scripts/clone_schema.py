# scripts/clone_schema.py
"""从参考库克隆 schema 到当前 MS_DATA_DIR 指向的新库。

只复制结构（表/索引/触发器/视图），不复制任何数据行。
触发器原样搬运 —— 保证 is_searchable 置位逻辑与旧库完全一致，不做任何猜测。

用法:
    set MS_DATA_DIR=data-a
    python scripts/clone_schema.py --dry-run
    python scripts/clone_schema.py
"""
from __future__ import annotations

import argparse
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.core.config import settings

ORDER = {"table": 0, "index": 1, "trigger": 2, "view": 3}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--from-db", type=Path, default=Path("data/meta.db"),
                    help="参考库（结构正确、含触发器的旧库）")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    ref: Path = args.from_db
    tgt: Path = settings.sqlite_path

    print("=" * 64)
    print(f"  参考库(源) = {ref}")
    print(f"  目标库     = {tgt}   [node_id={settings.node_id}]")
    print("=" * 64)

    if not ref.exists():
        print(f"✗ 参考库不存在: {ref}")
        print("  用 --from-db 指定你原来那个有数据的 meta.db")
        sys.exit(1)
    if ref.resolve() == tgt.resolve():
        print("✗ 源库与目标库是同一个文件，拒绝执行（检查 MS_DATA_DIR）")
        sys.exit(1)

    tgt.parent.mkdir(parents=True, exist_ok=True)

    # 源库只读打开，绝不可能误改生产数据
    src = sqlite3.connect(f"file:{ref.as_posix()}?mode=ro", uri=True)
    try:
        objs = src.execute(
            "SELECT type, name, sql FROM sqlite_master "
            "WHERE sql IS NOT NULL AND name NOT LIKE 'sqlite_%'"
        ).fetchall()
    finally:
        src.close()

    objs.sort(key=lambda r: (ORDER.get(r[0], 9), r[1]))
    if not objs:
        print("✗ 参考库里没有任何对象，确认路径是否正确")
        sys.exit(1)

    n_tab = sum(1 for t, _, _ in objs if t == "table")
    n_idx = sum(1 for t, _, _ in objs if t == "index")
    n_trg = sum(1 for t, _, _ in objs if t == "trigger")
    print(f"参考库对象: 表 {n_tab} / 索引 {n_idx} / 触发器 {n_trg}")
    for t, name, _ in objs:
        if t == "trigger":
            print(f"  [触发器] {name}")

    if args.dry_run:
        print("\n(dry-run，未写入)")
        return

    dst = sqlite3.connect(str(tgt))
    try:
        dst.execute("PRAGMA foreign_keys=OFF")
        existing = {r[0] for r in dst.execute("SELECT name FROM sqlite_master")}
        created, skipped = [], []
        for typ, name, sql in objs:
            if name in existing:
                skipped.append(name)
                continue
            dst.execute(sql)
            created.append(f"{typ}:{name}")
        dst.commit()
    finally:
        dst.close()

    print(f"\n✓ 新建 {len(created)} 个对象，跳过已存在 {len(skipped)} 个")
    for c in created:
        print(f"  + {c}")

    # ---- 验证 ----
    chk = sqlite3.connect(str(tgt))
    try:
        tabs = [r[0] for r in chk.execute(
            "SELECT name FROM sqlite_master WHERE type='table' "
            "AND name NOT LIKE 'sqlite_%' ORDER BY name")]
        trgs = [r[0] for r in chk.execute(
            "SELECT name FROM sqlite_master WHERE type='trigger' ORDER BY name")]
        print(f"\n目标库表 ({len(tabs)}): {', '.join(tabs)}")
        print(f"目标库触发器 ({len(trgs)}): {', '.join(trgs) or '（无）'}")
        if "assets" not in tabs:
            print("✗ 缺少 assets 表，克隆失败")
            sys.exit(1)
        if not trgs:
            print("⚠️ 没有触发器！is_searchable 不会自动置位，T-s 通道将召回不到结果。")
            print("   请确认参考库本身是否含触发器。")
        for t in tabs:
            n = chk.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0]
            if n:
                print(f"  ⚠️ {t} 已有 {n} 行（克隆只建结构，不搬数据）")
    finally:
        chk.close()
    print("\n✅ schema 就绪，可以执行入库了")


if __name__ == "__main__":
    main()