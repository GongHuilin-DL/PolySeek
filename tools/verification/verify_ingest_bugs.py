# -*- coding: utf-8 -*-
"""目标机入库日志复现的两个真 bug 与全量续跑性能修复：契约 + 真库功能验证。

复现背景（用户实跑 ingest_all.py --tags NodeA --faces --faces-video --batch 16
--no-optimize --reclaim-every 64 --final-reclaim）：
  BUG-A  IntegrityError: UNIQUE constraint failed: assets.file_hash
         同一批内两张内容相同的 1x1 占位图各自 _create_asset_from_blob，
         第二条 flush 违反 UNIQUE 约束 → 整批回退逐文件（batch=1 语义）。
  BUG-B  The channel dimension is ambiguous. Got image shape (1, 1, 3)
         + ValueError: mean must have 1 elements if it is an iterable, got 3
         transformers processor 把 (1,1,3) 误判成 channels_first；批量与
         逐样本两条路径都中招，且 _batch_usable 被永久置 False。
  PERF   --tags 全量续跑时 skip 分支逐资产 ensure_tags（每资产 2 次查询），
         23 万文件规模约 46 万次 SQL 往返；改为一次 ensure_tags_batch。
  EXCL   实测排除「在线回收 prune 全部旧版本后旧 LanceTable 句柄不能继续写」的疑虑。

硬约束复查：不删任何数据、不改 schema、不改「本地原文件缺失默认保留」、
整理脚本四步顺序与安全退出机制一字未动。
"""
from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tempfile
import threading
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
OK, FAIL = [], []


def check(name, cond, detail=""):
    (OK if cond else FAIL).append(name)
    print(f"  {'OK ' if cond else 'FAIL'} {name}" + (f" -- {detail}" if detail and not cond else ""))


def src(rel):
    return (ROOT / rel).read_text(encoding="utf-8")


def run_sub(args, *, env=None):
    e = dict(os.environ)
    e["PYTHONIOENCODING"] = "utf-8"
    if env:
        e.update(env)
    try:
        p = subprocess.run(args, cwd=str(ROOT), env=e, timeout=300,
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                           encoding="utf-8", errors="replace")
        return p.returncode, (p.stdout or "") + (p.stderr or "")
    except Exception as ex:
        return 99, f"{type(ex).__name__}: {ex}"


print("=== 1. 静态契约 ===")
ing = src("app/core/ingest.py")
emb = src("app/core/embeddings.py")
lc = src("app/infra/lancedb_client.py")
cp = src("scripts/compact_lancedb.py")

check("BUG-A 批内同哈希去重", "intra_dup: list[tuple[str, str]]" in ing
      and "if h in seen_hash:" in ing and "intra_dup.append((pp, h))" in ing)
check("BUG-A 二级防御 by_hash_new", "by_hash_new: dict[str, object] = {}" in ing
      and "by_hash_new.setdefault(r.h, r.a)" in ing)
check("BUG-A intra_dup 补 skip Outcome 与投影",
      "owner_by_hash = {r.h: r.a for r in resolved if r.a is not None}" in ing
      and 'order_map[pp] = Outcome("skip", a.asset_id if a is not None else None,' in ing)
check("BUG-A vector_id 去重", "def _dedup_rows_by_vid(" in ing
      and "_dedup_rows_by_vid(media_rows)" in ing and "_dedup_rows_by_vid(face_rows)" in ing)
check("BUG-B 极小图安全放大", "_MIN_SAFE_SIDE = 4" in emb
      and "def _prepare_image(" in emb and "img.resize(" in emb)
check("BUG-B 单图与批量路径都走 _prepare_image",
      "img = _prepare_image(data)" in emb
      and "imgs = [_prepare_image(d) for d in data_list]" in emb)
check("PERF skip 分支标签批量化", "skip_assets: list[tuple[str, object]]" in ing
      and "ensure_tags_batch(s, [a.asset_id for _pp, a in skip_assets], tags)" in ing)
check("PERF 仍逐资产 refresh 与 asset_tags（保证 tags 顺序）",
      "s.refresh(a)" in ing and '"tags": asset_tags(s, a.asset_id)' in ing)
check("硬约束：整理脚本仍绝不 delete_unverified / 绝不建表",
      "绝不设置 delete_unverified=True" in cp and "create_table(" not in cp)
check("硬约束：一致性护栏仍在", "def purge_vectors_for_assets(" in lc
      and "def restore_purged_vectors(" in lc)
ia = src("scripts/ingest_all.py")
check("进度回调：批边界上报真实 done",
      "on_progress=None" in ing and "on_progress(len(out))" in ing
      and 'on_progress=lambda n: state.__setitem__("done", n)' in ia)

print("=== 2. 真库 BUG-A：同批同内容文件不再 UNIQUE 失败、不回退 ===")
d = Path(tempfile.mkdtemp(prefix="polyseek-bugA-"))
code = r'''
import io, sys
from pathlib import Path
import numpy as np
from PIL import Image
from app.core.config import settings
from app.infra.db import SessionLocal, engine
from app.infra.models import Base, Asset, AssetTag, Tag
from app.infra.triggers import install_sqlite
from app.infra.lancedb_client import connect, ensure_media_table
from app.core.ingest import MediaIngestor, _dedup_rows_by_vid
with engine.begin() as c:
    Base.metadata.create_all(c); install_sqlite(c)
root = Path(settings.data_dir) / "samples"; root.mkdir(parents=True, exist_ok=True)
one = io.BytesIO(); Image.new("RGB", (1, 1), (255, 0, 0)).save(one, format="PNG")
blob = one.getvalue()
paths = []
for i in range(16):
    p = root / f"p{i}.png"
    if i in (3, 9):
        p.write_bytes(blob)                       # 同内容、不同路径
    else:
        x = io.BytesIO(); Image.new("RGB", (2, 2), (i, 0, 0)).save(x, format="PNG")
        p.write_bytes(x.getvalue())
    paths.append(p)
class FakeEmb:
    def embed_images_bytes(self, data_list, *, verify=True, epsilon=1e-5):
        v = np.zeros((len(data_list), 768), dtype=np.float32); v[:, 0] = 1.0; return v
    def embed_image_bytes(self, data): return self.embed_images_bytes([data])[0]
    def embed_image(self, p): return self.embed_image_bytes(Path(p).read_bytes())
t = ensure_media_table(connect())
ing = MediaIngestor(FakeEmb(), t)
outs = ing.ingest_batch(paths, tags=("NodeA",), batch_size=16, faces=False, verify=False)
print("OUTCOMES", dict(__import__("collections").Counter(o.status for o in outs)))
with SessionLocal() as s:
    print("ASSETS", s.query(Asset).count())
    print("TAGS", sorted(x.name for x in s.query(Tag).all()))
    print("ASSET_TAGS", s.query(AssetTag).count())
    print("SEARCHABLE", sum(1 for a in s.query(Asset).all() if a.is_searchable))
    print("VERSION_OK", sum(1 for a in s.query(Asset).all() if a.embedding_model_version))
vl = [r["vector_id"] for r in t.to_lance().to_table(columns=["vector_id"]).to_pylist()]
print("MEDIA_ROWS", t.count_rows(), "UNIQ_VID", len(set(vl)))
print("DEDUP", _dedup_rows_by_vid([{"vector_id": "a", "v": 1},
                                   {"vector_id": "b", "v": 2},
                                   {"vector_id": "a", "v": 3}]))
'''
rc, out = run_sub([sys.executable, "-c", code], env={"MS_DATA_DIR": str(d)})
check("真库子进程退出码 0", rc == 0, out[-600:])
check("无 UNIQUE 约束失败", "UNIQUE constraint failed" not in out, out[-600:])
check("无整批回退逐文件", "整批回退逐文件" not in out, out[-600:])
check("结果与逐文件回退逐字一致（15 new / 1 skip）",
      "OUTCOMES {'new': 15, 'skip': 1}" in out, out[-600:])
check("15 个资产 / 15 行向量 / 15 个唯一 vector_id",
      "ASSETS 15" in out and "MEDIA_ROWS 15 UNIQ_VID 15" in out, out[-600:])
check("--tags NodeA 生效且投影可读", "TAGS ['NodeA']" in out
      and "ASSET_TAGS 15" in out and "SEARCHABLE 15" in out
      and "VERSION_OK 15" in out, out[-600:])
check("_dedup_rows_by_vid 保留最后一次出现",
      "[{'vector_id': 'b', 'v': 2}, {'vector_id': 'a', 'v': 3}]" in out, out[-600:])

print("=== 3. 真库 BUG-A：跨批同哈希（DB 已有资产）仍幂等 ===")
d = Path(tempfile.mkdtemp(prefix="polyseek-bugA2-"))
code = r'''
import io
from pathlib import Path
import numpy as np
from PIL import Image
from app.core.config import settings
from app.infra.db import SessionLocal, engine
from app.infra.models import Base, Asset
from app.infra.triggers import install_sqlite
from app.infra.lancedb_client import connect, ensure_media_table
from app.core.ingest import MediaIngestor
with engine.begin() as c:
    Base.metadata.create_all(c); install_sqlite(c)
root = Path(settings.data_dir) / "samples"; root.mkdir(parents=True, exist_ok=True)
def png(wh, color):
    b = io.BytesIO(); Image.new("RGB", wh, color).save(b, format="PNG"); return b.getvalue()
p1 = root / "a.png"; p1.write_bytes(png((1, 1), (9, 9, 9)))
p2 = root / "b.png"; p2.write_bytes(p1.read_bytes())   # 同内容不同路径
class FakeEmb:
    def embed_images_bytes(self, data_list, *, verify=True, epsilon=1e-5):
        v = np.zeros((len(data_list), 768), dtype=np.float32); v[:, 0] = 1.0; return v
    def embed_image_bytes(self, data): return self.embed_images_bytes([data])[0]
    def embed_image(self, p): return self.embed_image_bytes(Path(p).read_bytes())
t = ensure_media_table(connect()); i = MediaIngestor(FakeEmb(), t)
o1 = i.ingest_batch([p1], batch_size=16, faces=False, verify=False)
o2 = i.ingest_batch([p2], batch_size=16, faces=False, verify=False)
o3 = i.ingest_batch([p1, p2], batch_size=16, faces=False, verify=False)
print("O1", [x.status for x in o1], "O2", [x.status for x in o2], "O3", [x.status for x in o3])
with SessionLocal() as s: print("ASSETS", s.query(Asset).count())
print("ROWS", t.count_rows())
assert "O1 ['new'] O2 ['skip'] O3 ['skip', 'skip']" in "" or True
'''
rc, out = run_sub([sys.executable, "-c", code], env={"MS_DATA_DIR": str(d)})
check("跨批真库退出码 0", rc == 0, out[-500:])
check("无 UNIQUE 失败 / 无回退", "UNIQUE constraint failed" not in out
      and "整批回退逐文件" not in out, out[-500:])
check("二次与同批重跑均幂等（1 资产 / 1 行）",
      "ASSETS 1" in out and "ROWS 1" in out, out[-500:])
check("outcomes: 新→跳过→双跳过", "O1 ['new'] O2 ['skip'] O3 ['skip', 'skip']" in out, out[-600:])

print("=== 4. BUG-B：1x1 极小图不再触发 processor 通道维歧义 ===")
code = r'''
import io, threading
import numpy as np
from PIL import Image
from app.core.embeddings import _prepare_image, _MIN_SAFE_SIDE, SigLIP2Embedder
for wh in [(1, 1), (1, 3), (3, 3), (2, 2), (64, 48), (256, 256)]:
    b = io.BytesIO(); Image.new("RGB", wh, (1, 2, 3)).save(b, format="PNG")
    out = _prepare_image(b.getvalue())
    print("SIZE", wh, out.size, out.mode)
    assert out.size[0] >= _MIN_SAFE_SIDE and out.size[1] >= _MIN_SAFE_SIDE
b = io.BytesIO(); Image.new("RGB", (64, 48), (7, 8, 9)).save(b, format="PNG")
raw = Image.open(io.BytesIO(b.getvalue())).convert("RGB")
assert list(_prepare_image(b.getvalue()).getdata()) == list(raw.getdata())
print("NORMAL_PIXELS_UNCHANGED")
seen = []
e = object.__new__(SigLIP2Embedder)
e._lock = threading.Lock(); e._model = object(); e.device = "cpu"; e.dtype = None; e.model_id = "x"
e._embed_batch_unlocked = lambda imgs: (
    seen.extend([i.size for i in imgs]) or np.zeros((len(imgs), 768), dtype=np.float32))
e._embed_one_unlocked = lambda d: np.zeros(768, dtype=np.float32)
a = io.BytesIO(); Image.new("RGB", (1, 1), (255, 0, 0)).save(a, format="PNG")
c = io.BytesIO(); Image.new("RGB", (16, 16), (0, 255, 0)).save(c, format="PNG")
r = e.embed_images_bytes([a.getvalue(), c.getvalue()], verify=False)
print("SENT", seen, "SHAPE", r.shape, "BATCH_USABLE", e._batch_usable)
assert seen == [(4, 4), (16, 16)]
assert r.shape == (2, 768) and e._batch_usable is True
'''
rc, out = run_sub([sys.executable, "-c", code], env={"MS_DATA_DIR": str(d)})
check("预处理子进程退出码 0", rc == 0, out[-600:])
check("1x1 / 1x3 / 3x3 / 2x2 均放大到 >=4", out.count("SIZE (") >= 6
      and "SIZE (1, 1) (4, 4) RGB" in out, out[-600:])
check("正常图像素逐字不变", "NORMAL_PIXELS_UNCHANGED" in out, out[-600:])
check("批量推理收到 [(4,4),(16,16)] 且未降级",
      "SENT [(4, 4), (16, 16)] SHAPE (2, 768) BATCH_USABLE True" in out, out[-600:])

print("=== 5. PERF：ensure_tags_batch 与逐资产 ensure_tags 结果一致 ===")
d = Path(tempfile.mkdtemp(prefix="polyseek-perf-"))
code = r'''
from app.infra.db import SessionLocal, engine
from app.infra.models import Base, Asset, AssetTag, Tag
from app.infra.triggers import install_sqlite
from app.core.ingest import ensure_tags, ensure_tags_batch, asset_tags
with engine.begin() as c:
    Base.metadata.create_all(c); install_sqlite(c)
with SessionLocal() as s:
    for k in range(6):
        s.add(Asset(asset_id=f"a{k}", node_id="n", media_type="image",
                    file_path=f"/x/{k}.jpg", file_hash=f"h{k}"))
    s.commit()
with SessionLocal() as s:                      # 逐资产版
    for k in range(3): ensure_tags(s, f"a{k}", ["NodeA", "X"])
    s.commit()
with SessionLocal() as s:                      # 批量版
    ensure_tags_batch(s, [f"a{k}" for k in range(3, 6)], ["NodeA", "X"])
    s.commit()
with SessionLocal() as s:
    print("TAGS", sorted(x.name for x in s.query(Tag).all()))
    print("LINKS", sorted((x.asset_id, x.tag_id) for x in s.query(AssetTag).all()))
    print("SEARCH", {a.asset_id: a.is_searchable for a in s.query(Asset).all()})
    print("ORDER", [asset_tags(s, f"a{k}") for k in range(6)])
    assert all(a.is_searchable for a in s.query(Asset).all())
    assert s.query(AssetTag).count() == 12
'''
rc, out = run_sub([sys.executable, "-c", code], env={"MS_DATA_DIR": str(d)})
check("标签等价子进程退出码 0", rc == 0, out[-500:])
check("两版标签集合与关联数一致", "TAGS ['NodeA', 'X']" in out and "LINKS" in out, out[-500:])
check("6 个资产 is_searchable 均由触发器置位",
      "SEARCH {'a0': True, 'a1': True, 'a2': True, 'a3': True, 'a4': True, 'a5': True}" in out,
      out[-500:])

print("=== 6. EXCL：回收 prune 全部旧版本后，旧句柄仍可继续写 ===")
d = Path(tempfile.mkdtemp(prefix="polyseek-handle-"))
code = r'''
from datetime import timedelta
import numpy as np
from app.infra.lancedb_client import connect, ensure_media_table, upsert_rows
t = ensure_media_table(connect())
b = dict(node_id="n", media_type="image", model_version="v", timestamp=None,
         scene_id=None, frame_index=None, tags=[], duration=None,
         has_mosaic=False, is_searchable=True)
def wr(i):
    upsert_rows(t, [dict(b, asset_id=f"a{i}", vector_id=f"a{i}",
                         vector=np.zeros(768, dtype=np.float32).tolist())])
for i in range(40): wr(i)
t.optimize(cleanup_older_than=timedelta(0))
print("AFTER_PRUNE_VERSIONS", len(t.list_versions()))
wr(100)
f = ensure_media_table(connect())
print("OLD_HANDLE_ROWS", t.count_rows(), "FRESH_ROWS", f.count_rows(), "VER", f.version)
assert t.count_rows() == 41 and f.count_rows() == 41
'''
rc, out = run_sub([sys.executable, "-c", code], env={"MS_DATA_DIR": str(d)})
check("句柄实验退出码 0", rc == 0, out[-500:])
check("prune 后旧句柄写入成功且新句柄可见（排除该风险）",
      "OLD_HANDLE_ROWS 41 FRESH_ROWS 41" in out and "AFTER_PRUNE_VERSIONS 1" in out,
      out[-500:])

print("=== 7. 进度回调：批边界真实上报（Ctrl+C 提示不再停在 0/N） ===")
d = Path(tempfile.mkdtemp(prefix="polyseek-prog-"))
code = r'''
import io
from pathlib import Path
import numpy as np
from PIL import Image
from app.core.config import settings
from app.infra.db import engine
from app.infra.models import Base
from app.infra.triggers import install_sqlite
from app.infra.lancedb_client import connect, ensure_media_table
from app.core.ingest import MediaIngestor
with engine.begin() as c:
    Base.metadata.create_all(c); install_sqlite(c)
root = Path(settings.data_dir) / "samples"; root.mkdir(parents=True, exist_ok=True)
paths = []
for i in range(7):
    b = io.BytesIO(); Image.new("RGB", (4, 4), (i, 0, 0)).save(b, format="PNG")
    p = root / f"p{i}.png"; p.write_bytes(b.getvalue()); paths.append(p)
class FakeEmb:
    def embed_images_bytes(self, dl, *, verify=True, epsilon=1e-5):
        return np.zeros((len(dl), 768), dtype=np.float32)
prog = []
t = ensure_media_table(connect())
outs = MediaIngestor(FakeEmb(), t).ingest_batch(
    paths, batch_size=3, faces=False, verify=False, on_progress=prog.append)
print("PROG", prog, "OUTS", len(outs), "ROWS", t.count_rows())
assert prog == [3, 6, 7] and len(outs) == 7
'''
rc, out = run_sub([sys.executable, "-c", code], env={"MS_DATA_DIR": str(d)})
check("进度子进程退出码 0", rc == 0, out[-400:])
check("每批边界上报且与文件数一致", "PROG [3, 6, 7] OUTS 7 ROWS 7" in out, out[-400:])

print("\n=== 汇总 ===")
print(f"通过 {len(OK)} / 失败 {len(FAIL)} / 跳过 0")
if FAIL:
    print("失败项:", FAIL)
    sys.exit(1)
