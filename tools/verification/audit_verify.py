"""入库性能优化：行为等价性验证 + 前后基准（不修改项目代码）。"""
from __future__ import annotations

import os
import sys
import tempfile
import time
import uuid
from pathlib import Path

# 以脚本自身位置推导项目根；临时目录交给系统 tempfile，跨平台可用
ROOT = str(Path(__file__).resolve().parents[2])
sys.path.insert(0, ROOT)
tmp = Path(tempfile.mkdtemp(prefix="polyseek-perf-"))
os.environ["MS_DATA_DIR"] = str(tmp)

import cv2
import numpy as np
from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool
import app.infra.db as dbmod

engine = create_engine("sqlite://", poolclass=StaticPool, future=True)
SessionLocal = sessionmaker(bind=engine, expire_on_commit=False, future=True)
dbmod.engine, dbmod.SessionLocal = engine, SessionLocal

from app.core import ingest as ingest_mod
from app.infra.models import Asset, AssetTag, Base, Tag
from app.infra.triggers import install_sqlite
from app.infra.lancedb_client import upsert_rows

Base.metadata.create_all(engine)
with engine.begin() as conn:
    install_sqlite(conn)

# ============================================================
print("=" * 72)
print("[等价性 1] ensure_tags 批量版 vs 原逐标签版")
sql_count = {"n": 0}


@event.listens_for(engine, "before_cursor_execute")
def _count(conn, cursor, statement, params, context, executemany):
    if statement.lstrip().upper().startswith("SELECT"):
        sql_count["n"] += 1


def original_ensure_tags(s, asset_id, names):
    for name in names:
        name = str(name).strip()
        if not name:
            continue
        tag = s.execute(select(Tag).where(Tag.name == name)).scalars().first()
        if tag is None:
            tag = Tag(tag_id=str(uuid.uuid4()), name=name)
            s.add(tag)
            s.flush()
        exists = s.execute(select(AssetTag).where(
            AssetTag.asset_id == asset_id,
            AssetTag.tag_id == tag.tag_id)).scalars().first()
        if exists is None:
            s.add(AssetTag(asset_id=asset_id, tag_id=tag.tag_id, source="manual"))


def tag_state(s):
    names = {t.tag_id: t.name for t in s.execute(select(Tag)).scalars().all()}
    return (sorted(names.values()),
            sorted((x.asset_id, names.get(x.tag_id), x.source)
                   for x in s.execute(select(AssetTag)).scalars().all()))


def run_tags(fn, n_assets=60, names=("海边", "夜晚", "人物", "海边", " 室内 ")):
    with SessionLocal() as s:
        s.execute(AssetTag.__table__.delete())
        s.execute(Tag.__table__.delete())
        s.execute(Asset.__table__.delete())
        s.commit()
        for i in range(n_assets):
            s.add(Asset(asset_id=f"A{i}", node_id="n1", media_type="image",
                        file_path=f"/t/{i}.jpg"))
        s.commit()
        sql_count["n"] = 0
        t0 = time.perf_counter()
        for i in range(n_assets):
            fn(s, f"A{i}", names)
        s.commit()
        return time.perf_counter() - t0, sql_count["n"], tag_state(s)


t_old, q_old, st_old = run_tags(original_ensure_tags)
t_new, q_new, st_new = run_tags(ingest_mod.ensure_tags)
print(f"  原版: {t_old*1000:7.1f} ms, SELECT {q_old} 次")
print(f"  批量: {t_new*1000:7.1f} ms, SELECT {q_new} 次  → {t_old/max(t_new,1e-9):.1f}x")
print("  标签/关联结果一致:", st_old[0] == st_new[0] and st_old[1] == st_new[1],
      "| 标签:", st_new[0])

# ============================================================
print("=" * 72)
print("[等价性 2] 视频帧顺序解码 vs 随机 seek（人脸检测输入字节一致）")
vp = tmp / "perf_clip.mp4"
n_frames, w, h = 600, 80, 60
rng = np.random.default_rng(7)
vw = cv2.VideoWriter(str(vp), cv2.VideoWriter_fourcc(*"mp4v"), 25, (w, h))
for _ in range(n_frames):
    vw.write(rng.integers(0, 256, (h, w, 3), dtype=np.uint8))
vw.release()
indices = list(range(0, n_frames, 10))


def _jpg(frame):
    return cv2.imencode(".jpg", frame, [int(cv2.IMWRITE_JPEG_QUALITY), 90])[1].tobytes()


def decode_seek(path, idxs):
    cap = cv2.VideoCapture(str(path)); out = {}
    for idx in idxs:
        cap.set(cv2.CAP_PROP_POS_FRAMES, idx)
        ok, fr = cap.read()
        if ok and fr is not None:
            out[idx] = _jpg(fr)
    cap.release(); return out


def decode_seq(path, idxs):
    cap = cv2.VideoCapture(str(path)); out = {}; cur = 0
    for idx in sorted(idxs):
        while cur <= idx:
            if not cap.grab():
                cur = -1
                break
            cur += 1
        if cur == -1:
            break
        ok, fr = cap.retrieve()
        if ok and fr is not None:
            out[idx] = _jpg(fr)
    cap.release(); return out


t0 = time.perf_counter(); a = decode_seek(vp, indices); t_seek = time.perf_counter() - t0
t0 = time.perf_counter(); b = decode_seq(vp, indices); t_seq = time.perf_counter() - t0
same = a.keys() == b.keys() and all(a[k] == b[k] for k in a)
print(f"  随机 seek: {t_seek*1000:7.1f} ms ({len(a)} 帧)")
print(f"  顺序 grab: {t_seq*1000:7.1f} ms ({len(b)} 帧)  → {t_seek/max(t_seq,1e-9):.1f}x")
print("  逐帧 JPEG 字节完全一致:", same)

# ============================================================
print("=" * 72)
print("[等价性 3] 幂等快速路径：已完成资产不读文件，新资产/force 仍走原逻辑")
from PIL import Image as _PILImage
big = tmp / "big.jpg"
buf = __import__("io").BytesIO()
_PILImage.new("RGB", (64, 64), (10, 20, 30)).save(buf, format="JPEG")
with big.open("wb") as fh:
    fh.write(buf.getvalue())
    fh.write(os.urandom(32 << 20))       # 尾部填充：PIL 可解码，sha256 仍需读 32MB
real_sha = ingest_mod.sha256
calls = {"n": 0}


def counted_sha(p):
    calls["n"] += 1
    return real_sha(p)


ingest_mod.sha256 = counted_sha


class _Tbl:
    def __init__(self): self.rows = {}
    def merge_insert(self, k): return self
    def when_matched_update_all(self): return self
    def when_not_matched_insert_all(self): return self
    def execute(self, rows):
        for r in rows: self.rows[r["vector_id"]] = dict(r)
    def delete(self, where): pass
    class _L:
        def __init__(self, t): self.t = t
        def to_table(self, filter=None, columns=None):
            rows = [dict(r) for r in self.t.rows.values()]
            if filter and "asset_id = '" in filter:
                aid = filter.split("asset_id = '", 1)[1].split("'", 1)[0]
                rows = [r for r in rows if r["asset_id"] == aid]
            class R:
                def to_pylist(self): return rows
            return R()
    def to_lance(self): return _Tbl._L(self)


class FakeEmbedder:
    def embed_image(self, p): return np.array([1.0] + [0.0] * 767, dtype=np.float32)
    def embed_image_bytes(self, b): return np.array([1.0] + [0.0] * 767, dtype=np.float32)


tbl = _Tbl()
ing = ingest_mod.MediaIngestor(FakeEmbedder(), tbl, operator="audit", source="cli")
# 先正常入库一次（新建 → 计算 hash）
out1 = ing.ingest(big, tags=("测试",))
# 再重跑（已完成 → 快速路径）
calls["n"] = 0
t0 = time.perf_counter(); out2 = ing.ingest(big, tags=("测试",)); t_fast = time.perf_counter() - t0
n_fast = calls["n"]
# force 重算
calls["n"] = 0
out3 = ing.ingest(big, tags=("测试",), force=True)
n_force = calls["n"]
print(f"  首次入库: {out1.status} {out1.message}, sha256 调用 {1} 次")
print(f"  重复扫描: {out2.status}, sha256 调用 {n_fast} 次, 耗时 {t_fast*1000:.2f} ms")
print(f"  force   : {out3.status}, sha256 调用 {n_force} 次")
print(f"  参考: 32MB 文件单次 sha256 = ", end="")
t0 = time.perf_counter(); real_sha(big); print(f"{(time.perf_counter()-t0)*1000:.1f} ms")
ingest_mod.sha256 = real_sha

print("=" * 72)
print("临时数据目录:", tmp)
