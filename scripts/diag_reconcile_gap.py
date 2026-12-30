# scripts/diag_reconcile_gap.py
"""区分「文件真的没了」与「对账扫描看不见」，顺带检查向量缺失/孤儿。"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import select
from app.core.config import settings
from app.infra.db import SessionLocal
from app.infra.models import Asset
from app.infra.lancedb_client import connect, ensure_media_table


def norm(s) -> str:
    return str(s).replace("\\", "/").lower().rstrip("/")


root = norm(settings.data_dir.resolve())
with SessionLocal() as s:
    rows = s.execute(select(Asset.asset_id, Asset.file_path,
                            Asset.embedding_model_version)).all()

n = len(rows)
exists = outside = nover = 0
s_out, s_missing = [], []
for aid, fp, ver in rows:
    p = Path(fp)
    if p.is_file():
        exists += 1
    elif len(s_missing) < 5:
        s_missing.append((aid[:8], fp))
    k = norm(p)
    if not (k == root or k.startswith(root + "/")):
        outside += 1
        if len(s_out) < 5:
            s_out.append((aid[:8], fp))
    if not ver:
        nover += 1

tbl = ensure_media_table(connect())
vec_ids = {r["asset_id"] for r in
           tbl.to_lance().to_table(columns=["asset_id"]).to_pylist()}
db_ids = {r[0] for r in rows}

print("=" * 70)
print(f"  data_dir = {settings.data_dir.resolve()}")
print(f"  DB 资产总数        : {n}")
print(f"  文件【真实存在】   : {exists}   ← 关键指标")
print(f"  路径在 data_dir 之外: {outside}")
print(f"  未置向量版本(未入库): {nover}")
print(f"  DB 有但 Lance 无向量: {len(db_ids - vec_ids)}")
print(f"  Lance 有但 DB 无资产: {len(vec_ids - db_ids)}  (孤儿向量)")
print("=" * 70)

if s_out:
    print("data_dir 之外的样本：")
    for a, f in s_out:
        print(f"  {a}  {f}")
if s_missing:
    print("真正找不到文件的样本：")
    for a, f in s_missing:
        print(f"  {a}  {f}")

print("\n判读：")
if exists == n and outside > 0:
    print("  ✅ 文件全部存在，只是不在 data_dir 扫描范围内 → 对账误报，数据没问题")
elif exists == n:
    print("  ✅ 文件全部存在 → 对账误报（很可能是 rglob 不跟随目录链接）")
elif exists < n:
    print(f"  ⚠ 有 {n - exists} 个文件真的不可达 → 检查盘符/挂载/是否被移动")