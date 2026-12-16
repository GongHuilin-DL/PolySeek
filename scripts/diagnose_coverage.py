# scripts/diagnose_coverage.py
"""诊断召回覆盖率：语料行数 vs 实际可召回行数，定位缺失资产。"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from collections import defaultdict
from sqlalchemy import select

from app.infra.db import SessionLocal
from app.infra.lancedb_client import connect, ensure_media_table
from app.infra.models import Asset


def main():
    tbl = ensure_media_table(connect())
    df = tbl.to_pandas()

    print("=== LanceDB 标量投影分布 ===")
    print(df.groupby(["media_type", "is_searchable"]).size().to_string())

    print("\n=== base_where 实际可召回行数 ===")
    for mt in ("image", "video"):
        n_all = len(df[df["media_type"] == mt])
        n_ok = len(df[(df["media_type"] == mt) & (df["is_searchable"] == True)])
        print(f"  {mt}: 总 {n_all} 行, is_searchable=True {n_ok} 行, 被排除 {n_all - n_ok} 行")

    with SessionLocal() as s:
        assets = {a.asset_id: a for a in s.execute(select(Asset)).scalars().all()}

    print(f"\n=== SQLite 资产总数: {len(assets)} ===")

    stat = defaultdict(lambda: {"rows": 0, "searchable": 0})
    for r in df[df["media_type"] == "video"].to_dict("records"):
        d = stat[r["asset_id"]]
        d["rows"] += 1
        if r.get("is_searchable"):
            d["searchable"] += 1

    print("\n=== 召回不到的视频资产 ===")
    missing = 0
    for aid, d in sorted(stat.items(), key=lambda x: -x[1]["rows"]):
        if d["searchable"] > 0:
            continue
        missing += 1
        a = assets.get(aid)
        if a is None:
            reason = "SQLite 无此 Asset（孤立向量）"
            name = "-"
        else:
            name = Path(a.file_path).name
            flags = []
            if not a.is_searchable:
                flags.append("Asset.is_searchable=False")
            if not Path(a.file_path).is_file():
                flags.append("文件不存在")
            reason = " + ".join(flags) or "标量投影未同步"
        print(f"  {aid[:8]} {d['rows']:3d} 行 | {reason} | {name}")

    print(f"\n合计 {missing} 个视频资产召回不到")


if __name__ == "__main__":
    main()