# -*- coding: utf-8 -*-
"""端到端 stub 等价性验证：逐文件 ingest() 与批量 ingest_batch() 的最终数据快照对比。

沙盒无 SQLAlchemy/LanceDB/torch，这里用最小可用的 fake ORM / fake Lance 表驱动真实
app/core/ingest.py 的两条代码路径，验证「行值、标量列、向量、审计、跳过语义」一致。
"""
import importlib.util, io, json, sys, types, uuid
from pathlib import Path
from tempfile import TemporaryDirectory
import numpy as np
from PIL import Image

# 以脚本自身位置推导项目根，避免硬编码沙盒绝对路径（Windows 下会被解析成 H:\data\workspace\...）
ROOT = Path(__file__).resolve().parents[2]
def load(path, name):
    spec = importlib.util.spec_from_file_location(name, ROOT / path)
    m = importlib.util.module_from_spec(spec); sys.modules[name] = m
    spec.loader.exec_module(m); return m
def stub(name, **attrs):
    m = types.ModuleType(name)
    for k, v in attrs.items(): setattr(m, k, v)
    sys.modules[name] = m; return m

# ---------- 表达式 stub ----------
class Cond:
    def __init__(self, op, col, val): self.op, self.col, self.val = op, col, val
    def __or__(self, other): return Cond("or", "", [self, other])
class Col:
    def __init__(self, name): self.name = name
    def __eq__(self, v): return Cond("eq", self.name, v)
    def in_(self, v): return Cond("in", self.name, list(v))
    def ilike(self, v): return Cond("ilike", self.name, v)
def or_(*cs): return Cond("or", "", list(cs))
class Query:
    def __init__(self, cols): self.cols = cols; self.cond = None
    def where(self, *cs): self.cond = Cond("and", "", list(cs)) if len(cs) > 1 else (cs[0] if cs else None); return self
    def join(self, *a, **k): return self
def select(*cols): return Query(cols)
class Model:
    def __init__(self, **kw): self.__dict__.update(kw)
def mkmodel(name, cols):
    m = type(name, (Model,), {})
    for c in cols: setattr(m, c, Col(name + "." + c))
    return m
Asset = mkmodel("Asset", ["asset_id","node_id","media_type","file_path","file_hash",
                          "perceptual_hash","title","description","duration","resolution",
                          "has_mosaic","is_searchable","embedding_model_version","created_at","updated_at"])
Tag = mkmodel("Tag", ["tag_id","name","category"])
AssetTag = mkmodel("AssetTag", ["asset_id","tag_id","source","confidence"])
AuditLog = mkmodel("AuditLog", ["id","operator","action","target_ids","source"])

# ---------- fake 存储 ----------
class Store:
    def __init__(self):
        self.assets, self.tags, self.links, self.audit = {}, {}, [], []
        self.commits = 0
    def clone(self):
        import copy
        c = Store()
        c.assets = {k: copy.deepcopy(v) for k, v in self.assets.items()}
        c.tags = {k: copy.deepcopy(v) for k, v in self.tags.items()}
        c.links = list(self.links); c.audit = copy.deepcopy(self.audit)
        return c

def match(c, obj):
    if c is None: return True
    if c.op == "or": return any(match(x, obj) for x in c.val)
    if c.op == "and": return all(match(x, obj) for x in c.val)
    v = getattr(obj, c.col.split(".")[-1], None)
    if c.op == "eq": return v == c.val
    if c.op == "in": return v in c.val
    if c.op == "ilike": return True
    return True

class Result:
    def __init__(self, rows): self.rows = rows
    def scalars(self):
        flat = [r[0] if isinstance(r, tuple) else r for r in self.rows]
        return types.SimpleNamespace(all=lambda: flat, first=lambda: flat[0] if flat else None)
    def all(self): return self.rows
    def first(self): return self.rows[0] if self.rows else None

class Session:
    def __init__(self, store): self.store = store; self.new = set()
    def __enter__(self): return self
    def __exit__(self, *a): return False
    def get(self, cls, key): return self.store.assets.get(key)
    def add(self, obj):
        st = self.store
        if isinstance(obj, Asset):
            st.assets[obj.asset_id] = obj
            for k, v in (("has_mosaic", False), ("is_searchable", False),
                         ("embedding_model_version", None), ("duration", None)):
                if k not in obj.__dict__: obj.__dict__[k] = v
        elif isinstance(obj, Tag): st.tags[obj.tag_id] = obj
        elif isinstance(obj, AssetTag):
            pair = (obj.asset_id, obj.tag_id)
            if pair not in st.links:
                st.links.append(pair)
                st.links.sort()      # 模拟 (asset_id, tag_id) 主键索引顺序
            a = st.assets.get(obj.asset_id)
            if a is not None: a.is_searchable = True   # 模拟触发器
        elif isinstance(obj, AuditLog): st.audit.append(dict(obj.__dict__))
    def flush(self): pass
    def refresh(self, a): pass
    def commit(self): self.store.commits += 1
    def rollback(self): pass
    def execute(self, q):
        st, cols = self.store, q.cols
        c0 = cols[0]
        if c0 is Asset:
            return Result([a for a in st.assets.values() if match(q.cond, a)])
        if c0 is Tag:
            return Result([t for t in st.tags.values() if match(q.cond, t)])
        names = [c.name.split(".")[-1] for c in cols] if isinstance(c0, Col) else []
        if cols and isinstance(c0, Col):
            owner = c0.name.split(".")[0]
            if owner == "AssetTag" and names == ["asset_id", "tag_id"]:
                return Result([(a, t) for a, t in st.links
                               if match(q.cond, AssetTag(asset_id=a, tag_id=t))])
            if owner == "AssetTag" and names == ["tag_id"]:
                return Result([(t,) for a, t in st.links
                               if match(q.cond, AssetTag(asset_id=a, tag_id=t))])
            if owner == "AssetTag" and names == ["asset_id", "name"]:
                return Result([(a, st.tags[t].name) for a, t in st.links if t in st.tags])
            if owner == "Tag" and names == ["name"]:
                # asset_tags(): select(Tag.name).join(AssetTag,...).where(asset_id=...)
                return Result([(st.tags[t].name,) for a, t in st.links
                               if match(q.cond, AssetTag(asset_id=a, tag_id=t)) and t in st.tags])
            if owner == "Asset" and names == ["file_path"]:
                return Result([(a.file_path,) for a in st.assets.values() if match(q.cond, a)])
        return Result([])

class FakeLance:
    def __init__(self, rows): self.rows = rows
    def to_table(self, filter=None, columns=None):
        ids = set()
        if filter and "asset_id IN (" in filter:
            body = filter.split("asset_id IN (", 1)[1].rstrip(")").split(", ")
            ids = {x.strip().strip("'").replace("''", "'") for x in body}
        elif filter and "asset_id = '" in filter:
            ids = {filter.split("asset_id = '", 1)[1].rstrip("'")}
        out = [dict(r) for r in self.rows if not ids or r.get("asset_id") in ids]
        if columns:
            out = [{k: r.get(k) for k in columns} for r in out]
        return types.SimpleNamespace(to_pylist=lambda: out)
class FakeTable:
    def __init__(self, name, data): self.name, self.data = name, data
    def to_lance(self): return FakeLance(self.data["rows"])
    def merge_insert(self, key):
        b = types.SimpleNamespace()
        b.when_matched_update_all = lambda: b
        b.when_not_matched_insert_all = lambda: b
        b.execute = lambda rows: self._upsert(rows)
        return b
    def _upsert(self, rows):
        idx = {r["vector_id"]: i for i, r in enumerate(self.data["rows"])}
        for r in rows:
            if r["vector_id"] in idx: self.data["rows"][idx[r["vector_id"]]] = dict(r)
            else:
                idx[r["vector_id"]] = len(self.data["rows"]); self.data["rows"].append(dict(r))
        self.data["writes"] += 1
    def delete(self, where):
        if "asset_id = '" in where:
            aid = where.split("asset_id = '", 1)[1].rstrip("'")
            self.data["rows"] = [r for r in self.data["rows"] if r.get("asset_id") != aid]
    def count_rows(self): return len(self.data["rows"])
    def optimize(self): pass
    def list_indices(self): return []

# ---------- 加载真实 ingest 模块 ----------
for pkg in ("app","app.core","app.infra","app.modules","app.modules.search"):
    m = types.ModuleType(pkg); m.__path__ = []; sys.modules[pkg] = m
ge = load("app/core/graceful_exit.py", "app.core.graceful_exit")
sys.modules["app.core"].graceful_exit = ge
stub("imagehash", phash=lambda img: f"phash-{img.size[0]}x{img.size[1]}")
sqla = stub("sqlalchemy", select=select, or_=or_)
sqla.orm = types.ModuleType("sqlalchemy.orm")
stub("lancedb"); stub("pyarrow", Schema=object, field=lambda *a, **k: None)
stub("app.modules.search.ports", VectorHit=object)
_TMP = TemporaryDirectory()
settings = types.SimpleNamespace(
    siglip_model_id="google/siglip2-base-patch16-256",
    model_version="siglip2-base-patch16-256@hf",
    face_model_version="buffalo_l@insightface", node_id="node-01", siglip_dim=768,
    data_dir=Path(_TMP.name))
stub("app.core.config", settings=settings)
lc = load("app/infra/lancedb_client.py", "app.infra.lancedb_client")
_AUDIT_SOURCES = ("web", "api", "cli", "worker")
def _norm_src(v):
    s = str(v or "").strip().lower()
    return s if s in _AUDIT_SOURCES else "worker"
models = stub("app.infra.models", Asset=Asset, Tag=Tag, AssetTag=AssetTag,
              AuditLog=AuditLog, AUDIT_SOURCES=_AUDIT_SOURCES,
              normalize_audit_source=_norm_src)
stub("app.infra.db", SessionLocal=lambda: None)
fsw = load("app/core/fs_walk.py", "app.core.fs_walk"); sys.modules["app.core"].fs_walk = fsw
ing = load("app/core/ingest.py", "app.core.ingest")
ing.select, ing.or_ = select, or_

# ---------- fake 模型 ----------
def vec_of(data):
    v = np.array([1.0, 2.0, 3.0], dtype=np.float32) + (data[0] % 7) * 0.01
    return v / np.linalg.norm(v)
class FakeEmbedder:
    def embed_image(self, p): return self.embed_image_bytes(Path(p).read_bytes())
    def embed_image_bytes(self, d): return vec_of(d)
    def embed_images_bytes(self, ds, **kw): return np.stack([vec_of(d) for d in ds])
    def embed_text(self, t): return vec_of(t.encode())
class FakeFace:
    def detect_faces(self, d):
        return [(np.array([0.1, 0.2, 0.3], dtype=np.float32), [1, 2, 3, 4], 0.9)] if len(d) > 100 else []
    def detect_faces_many(self, ds, **kw): return [self.detect_faces(d) for d in ds]

# ---------- 运行环境 ----------
class Env:
    def __init__(self, store=None, media=None, face=None):
        import copy
        self.store = store or Store()
        self.media = copy.deepcopy(media) if media else {"rows": [], "writes": 0}
        self.face = copy.deepcopy(face) if face else {"rows": [], "writes": 0}
        self.tbl = FakeTable("media_vectors", self.media)
        self.ftbl = FakeTable("face_vectors", self.face)
        self.session = Session(self.store)
        ing.SessionLocal = lambda: self.session
        self.ingestor = ing.MediaIngestor(FakeEmbedder(), self.tbl,
                                          face_embedder=FakeFace(), face_tbl=self.ftbl,
                                          operator="cli", source="cli")
    def snap(self):
        # 归一化随机 uuid：以 file_path / tag name 作为稳定标识，便于两组独立运行对比
        assets = sorted([dict(a.__dict__) for a in self.store.assets.values()],
                        key=lambda d: d["file_path"])
        tags = sorted([dict(t.__dict__) for t in self.store.tags.values()],
                      key=lambda d: d["name"])
        amap = {a["asset_id"]: a["file_path"] for a in assets}
        tmap = {t["tag_id"]: t["name"] for t in tags}
        def na(x): return amap.get(x, x)
        def nv(v):
            for aid, fp in amap.items():
                if v == aid or (isinstance(v, str) and v.startswith(str(aid) + "_")):
                    return fp + v[len(str(aid)):]
            return v
        def norm_row(r):
            d = {k: v for k, v in r.items()}
            if "asset_id" in d: d["asset_id"] = na(d["asset_id"])
            if "vector_id" in d: d["vector_id"] = nv(d["vector_id"])
            return d
        def sort(rows): return sorted([norm_row(r) for r in rows], key=lambda r: r["vector_id"])
        audit = []
        for d in self.store.audit:
            e = dict(d)
            try: e["target_ids"] = json.dumps([na(x) for x in json.loads(e["target_ids"])])
            except Exception: pass
            audit.append(e)
        return {
            "assets": [{k: (na(v) if k == "asset_id" else v) for k, v in a.items()}
                       for a in assets],
            "tags": [{"name": t["name"]} for t in tags],
            "links": sorted((na(a), tmap.get(t, t)) for a, t in self.store.links),
            "audit": sorted(audit, key=lambda d: (d["action"], d["target_ids"])),
            "media": sort(self.media["rows"]),
            "face": sort(self.face["rows"]),
        }

class DU:
    def __init__(self, i): self.i, self.hex = i, f"{i:032x}"
    def __str__(self): return f"0000-0000-0000-{self.i:012d}"
def deterministic_uuid():
    deterministic_uuid.i += 1
    return DU(deterministic_uuid.i)
deterministic_uuid.i = 0
ing.uuid.uuid4 = deterministic_uuid

def jpg(path, size, color):
    b = io.BytesIO(); Image.new("RGB", (size, size), color).save(b, format="JPEG")
    path.write_bytes(b.getvalue())

BASE = Path(_TMP.name)
files = [BASE / f"p{i}.jpg" for i in range(3)]
for i, f in enumerate(files): jpg(f, 32 + i, ("red", "green", "blue")[i])

def run(mode, *, tags=(), force=False, seed=None):
    deterministic_uuid.i = 0
    env = Env(seed.store.clone() if seed else None,
              seed.media if seed else None, seed.face if seed else None)
    if mode == "single":
        outs = [env.ingestor.ingest(p, tags=tags, force=force, faces=True, faces_video=False)
                for p in files]
    else:
        outs = env.ingestor.ingest_batch(files, tags=tags, force=force, faces=True,
                                        faces_video=False, batch_size=2, verify=False)
    return env, outs

print("=== A. 全新库：逐文件 ingest() vs ingest_batch(batch=2) ===")
e1, o1 = run("single")
e2, o2 = run("batch")
s1, s2 = e1.snap(), e2.snap()
for key in s1:
    same = s1[key] == s2[key]
    print(f"  {'OK' if same else 'FAIL'} {key}: {len(s1[key])} 项等价")
    if not same:
        print("    single:", str(s1[key])[:400]); print("    batch :", str(s2[key])[:400])
print(f"  status single={[o.status for o in o1]} batch={[o.status for o in o2]}")
print(f"  Lance 写次数 single media={e1.media['writes']} face={e1.face['writes']} / "
      f"batch media={e2.media['writes']} face={e2.face['writes']}")
print(f"  SQLite commit 次数 single={e1.store.commits} batch={e2.store.commits}")
okA = s1 == s2

print("=== B. 已入库零写入：第二次运行应全 skip ===")
e3, o3 = run("batch", seed=e2)
snap_before, snap_after = e2.snap(), e3.snap()
okB = ([o.status for o in o3] == ["skip"] * 3 and snap_before == snap_after)
print(f"  {'OK' if okB else 'FAIL'} 全 skip 且快照零变化；status={[o.status for o in o3]}")

print("=== C. --force 语义 ===")
e4, o4 = run("batch", force=True, seed=e2)
okC = [o.status for o in o4] == ["repair"] * 3 and e4.snap()["media"] == s2["media"]
print(f"  {'OK' if okC else 'FAIL'} force 触发 repair 且向量不变；status={[o.status for o in o4]}")

print("=== D. tags 场景等价性 ===")
e5, o5 = run("single", tags=("t1", "t2"))
e6, o6 = run("batch", tags=("t1", "t2"))
s5, s6 = e5.snap(), e6.snap()
okD = s5 == s6
print(f"  {'OK' if okD else 'FAIL'} 带标签时 assets/tags/links/media/face/audit 全等价")
if not okD:
    for k in s5:
        if s5[k] != s6[k]:
            print("    差异", k, "长度", len(s5[k]), len(s6[k]))
            for i, (x, y) in enumerate(zip(s5[k], s6[k])):
                if x != y:
                    print("      首个差异 idx", i)
                    print("      single=", str(x)[:600])
                    print("      batch =", str(y)[:600])
                    break
print(f"  is_searchable single={[a['is_searchable'] for a in e5.snap()['assets']]} "
      f"batch={[a['is_searchable'] for a in e6.snap()['assets']]}")

print("\n=== 汇总 ===")
allok = okA and okB and okC and okD
print("端到端等价性:", "全部通过" if allok else "存在不一致")
sys.exit(0 if allok else 1)