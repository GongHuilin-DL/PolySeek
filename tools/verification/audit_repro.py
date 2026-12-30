"""逻辑 bug 最小复现（只读验证，不修改项目代码）。

部分部署环境（沙盒 / 网络挂载）不支持 SQLite WAL / LanceDB 原子 rename，
因此用内存 SQLite + 纯 Python 伪 LanceDB 表复现与存储层无关的逻辑路径；
项目根与临时目录均由脚本自身位置 / 系统 tempfile 推导，不依赖绝对路径。
"""
from __future__ import annotations

import asyncio
import datetime
import os
import sys
import tempfile
from pathlib import Path

# 以脚本自身位置推导项目根；临时目录交给系统 tempfile，跨平台可用
ROOT = str(Path(__file__).resolve().parents[2])
sys.path.insert(0, ROOT)
tmp = tempfile.mkdtemp(prefix="polyseek-audit-")
os.environ["MS_DATA_DIR"] = tmp

from app.core.config import settings
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool
import app.infra.db as dbmod
engine = create_engine("sqlite://", poolclass=StaticPool, future=True)
SessionLocal = sessionmaker(bind=engine, expire_on_commit=False, future=True)
dbmod.engine, dbmod.SessionLocal = engine, SessionLocal
from app.infra.models import AnnotationSuggestion, Asset, AssetTag, Base, Tag
from app.infra.triggers import install_sqlite
from app.infra.lancedb_client import upsert_rows
from app.modules.admin.service import delete_asset
from app.modules.search.broker import Broker, NodeResult
from app.modules.search.dsl import Filters, SearchRequest
from app.modules.search.local_node import LocalNodeClient
from app.modules.search.service import SearchService
from tests.fakes import FakeEmbedder, FakeIndex, make_rows


class _Table:
    """实现 upsert_rows / sync_projection / delete_asset 所需的最小表接口。"""
    def __init__(self):
        self.rows = {}

    class _Lance:
        def __init__(self, t):
            self.t = t
        def to_table(self, filter=None, columns=None):
            rows = [dict(r) for r in self.t.rows.values()]
            if filter and "asset_id = '" in filter:
                aid = filter.split("asset_id = '", 1)[1].split("'", 1)[0]
                rows = [r for r in rows if r["asset_id"] == aid]
            if columns:
                rows = [{k: r.get(k) for k in columns} for r in rows]
            class R:
                def to_pylist(self): return rows
            return R()

    def to_lance(self):
        return _Table._Lance(self)

    def merge_insert(self, key):
        return self
    def when_matched_update_all(self):
        return self
    def when_not_matched_insert_all(self):
        return self
    def execute(self, rows):
        for r in rows:
            self.rows[r["vector_id"]] = dict(r)
    def delete(self, where):
        if "asset_id = '" in where:
            aid = where.split("asset_id = '", 1)[1].split("'", 1)[0]
            self.rows = {k: v for k, v in self.rows.items() if v["asset_id"] != aid}
    def count_rows(self):
        return len(self.rows)
    def scan_true(self):
        return [r for r in self.rows.values() if r.get("is_searchable") is True]


mt, ft = _Table(), _Table()
Base.metadata.create_all(engine)
with engine.begin() as conn:
    install_sqlite(conn)

with SessionLocal() as s:
    s.add(Asset(asset_id="A", node_id="n1", media_type="image",
                file_path="/tmp/audit-a.jpg", is_searchable=False))
    s.add(Tag(tag_id="t1", name="海边"))
    s.commit()
    s.add(AssetTag(asset_id="A", tag_id="t1", source="manual"))
    s.commit()

vec = [1.0] + [0.0] * 767
mrow = dict(vector_id="A", asset_id="A", node_id="n1", media_type="image", vector=vec,
            model_version="siglip", timestamp=None, scene_id=None, frame_index=None,
            tags=["海边"], duration=None, has_mosaic=False, is_searchable=True)
frow = dict(vector_id="A_face0", asset_id="A", node_id="n1", media_type="image",
            vector=[1.0] + [0.0] * 511, model_version="buffalo_l@insightface",
            timestamp=None, scene_id=None, frame_index=None, bbox="[0,0,10,10]",
            person_id=None, tags=["海边"], duration=None, has_mosaic=False,
            is_searchable=True)
upsert_rows(mt, [mrow])
upsert_rows(ft, [frow])

print("=" * 72)
print("[BUG A] soft 删除是否同步投影列（检索可见性）")
print("  before: media.is_searchable =", list(mt.rows.values())[0]["is_searchable"],
      "| is_searchable=true 行 =", len(mt.scan_true()))
delete_asset(SessionLocal, mt, "A", "soft", "audit", ft)
print("  after : media.is_searchable =", list(mt.rows.values())[0]["is_searchable"],
      "| is_searchable=true 行 =", len(mt.scan_true()))
print("  after : face.is_searchable  =", list(ft.rows.values())[0]["is_searchable"],
      "| is_searchable=true 行 =", len(ft.scan_true()))
with SessionLocal() as s:
    print("  SQLite is_searchable =", s.get(Asset, "A").is_searchable)

print("=" * 72)
print("[BUG B] browse 模式经 Broker 后是否按 recency 排序")


def hydrate_recency(fused, segments_by_asset=None, browse=False, face_catalog=None):
    created = {"A": "2026-01-01", "C": "2026-02-01"}  # C 更新，与 rrf_score 顺序相反
    items = [{"asset_id": f.asset_id, "node_id": f.node_id, "media_type": f.media_type,
              "rrf_score": round(f.rrf_score, 6), "created_at": created.get(f.asset_id, ""),
              "sources": [], "segment": {"segment_key": "asset"}} for f in fused]
    if browse:
        items.sort(key=lambda it: (it["created_at"], it["asset_id"]), reverse=True)
    return items


f = Filters(tags_any=["海边"])
svc = SearchService(FakeEmbedder(), FakeIndex(make_rows(), scan_filters=f),
                    hydrate_recency, top_k_per_channel=10)
req = SearchRequest(filters=f)
direct = asyncio.run(svc.search(req))
print("  service 直出顺序:", [i["asset_id"] for i in direct["items"]], "browse=", direct["browse"])
broker = Broker([LocalNodeClient("n1", svc)])
merged = asyncio.run(broker.run(req))
print("  broker  返回顺序:", [i["asset_id"] for i in merged["items"]], "browse=", merged["browse"])

print("=" * 72)
print("[BUG C] 联邦模式 invalid_image 客户端错误是否被吞")


class ErrClient:
    node_id = "remote-A"
    async def run(self, req):
        return NodeResult(node_id="remote-A",
                          client_error={"code": "invalid_image", "detail": "base64 解码失败"})


try:
    out = asyncio.run(Broker([ErrClient()]).run(SearchRequest(semantic_text="x")))
    print("  未抛错，items =", out["items"], "degraded =", out["degraded"])
except Exception as e:
    print("  抛出:", type(e).__name__, str(e))

print("=" * 72)
print("[BUG D] 人脸重入库：检测不到脸时是否残留旧 face 向量")
from app.core.ingest import MediaIngestor

p = Path(tmp) / "audit-a.jpg"
p.write_bytes(b"fake-image")


class NoFaceFE:
    def detect_faces(self, data):
        return []


ing = MediaIngestor(FakeEmbedder(), mt, face_embedder=NoFaceFE(), face_tbl=ft)
with SessionLocal() as s:
    a = s.get(Asset, "A")
    n = ing._faces_image(p, a, ["海边"])
print("  重入库检测人脸数:", n, "| face_vectors 行数:", ft.count_rows())

print("=" * 72)
print("[BUG E] approve_all_ai.py 把 datetime 写入 String 列")
with SessionLocal() as s:
    s.add(AnnotationSuggestion(suggestion_id="s1", asset_id="A", kind="tag",
                               value="夜晚", source="ai", status="proposed"))
    s.commit()
    sg = s.get(AnnotationSuggestion, "s1")
    sg.reviewed_at = datetime.datetime.utcnow()
    try:
        s.commit()
        print("  写入成功，值 =", repr(s.execute(select(AnnotationSuggestion.reviewed_at)).scalar()))
    except Exception as e:
        print("  写入失败:", type(e).__name__, str(e)[:200])

print("=" * 72)
print("临时数据目录:", tmp)
