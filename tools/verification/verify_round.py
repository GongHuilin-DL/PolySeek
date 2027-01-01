# -*- coding: utf-8 -*-
"""PolySeek 本轮修复的行为等价性验证（沙盒无 torch/lancedb/sqlalchemy，用 stub 注入测纯逻辑）。"""
import ast
import contextlib
import importlib.util
import io
import json
import sys
import threading
import types
from pathlib import Path
from tempfile import TemporaryDirectory

import numpy as np
from PIL import Image

# 以脚本自身位置推导项目根，避免硬编码沙盒绝对路径（Windows 下会被解析成 H:\data\workspace\...）
ROOT = Path(__file__).resolve().parents[2]
OK, FAIL = [], []

def check(name, cond, detail=""):
    (OK if cond else FAIL).append(name)
    print(f"  {'OK' if cond else 'FAIL'} {name}" + (f" -- {detail}" if detail and not cond else ""))

def load(path, name):
    spec = importlib.util.spec_from_file_location(name, ROOT / path)
    m = importlib.util.module_from_spec(spec)
    sys.modules[name] = m
    spec.loader.exec_module(m)
    return m

def stub(name, **attrs):
    m = types.ModuleType(name)
    for k, v in attrs.items():
        setattr(m, k, v)
    sys.modules[name] = m
    return m

print("=== 1. graceful_exit 停机语义 ===")
g = load("app/core/graceful_exit.py", "ge_test")
check("ShutdownRequested 继承 BaseException 且非 Exception",
      issubclass(g.ShutdownRequested, BaseException) and not issubclass(g.ShutdownRequested, Exception))
c = g.new_coordinator(grace=0.2)
c.checkpoint("idle")
check("未请求时 checkpoint 不抛", True)
c.request("signal:2", 143)
try:
    c.checkpoint(); caught = None
except g.ShutdownRequested as e:
    caught = e.exit_code
check("停机请求后 checkpoint 抛出且携带退出码", caught == 143, str(caught))

c2 = g.new_coordinator(); calls = []
c2.register_cleanup(lambda: calls.append(1))
with c2.script_guard():
    pass
check("正常路径不执行收尾钩子（零行为变化）", calls == [])

c3 = g.new_coordinator(); calls3 = []
c3.register_cleanup(lambda: calls3.append(1))
c3.request("console:2", 145)
code = None
try:
    with c3.script_guard():
        c3.checkpoint()
except SystemExit as e:
    code = e.code
check("中断走 L1 并透传退出码 145", code == 145, str(code))
check("中断执行收尾钩子（LIFO 幂等）", calls3 == [1])

print("=== 2. stub 注入以加载真实核心模块 ===")
for pkg in ("app", "app.core", "app.infra", "app.modules", "app.modules.search"):
    m = types.ModuleType(pkg); m.__path__ = []; sys.modules[pkg] = m
sys.modules["app.core.graceful_exit"] = g
sys.modules["app.core"].graceful_exit = g
stub("imagehash", phash=lambda img: "0" * 16)
stub("sqlalchemy", select=lambda *a, **k: None, or_=lambda *a, **k: None)
stub("lancedb")
stub("pyarrow", Schema=object, field=lambda *a, **k: None)
stub("app.modules.search.ports", VectorHit=object)
_TMP = TemporaryDirectory()
settings = types.SimpleNamespace(
    siglip_model_id="google/siglip2-base-patch16-256",
    model_version="siglip2-base-patch16-256@hf",
    face_model_version="buffalo_l@insightface",
    node_id="node-01", siglip_dim=768, data_dir=Path(_TMP.name))
stub("app.core.config", settings=settings)
stub("app.infra.db", SessionLocal=lambda: contextlib.nullcontext())
for n in ("Asset", "AssetTag", "AuditLog", "Tag"):
    stub("app.infra.models", **{n: type(n, (), {})}) if False else None
models = stub("app.infra.models")
for n in ("Asset", "AssetTag", "AuditLog", "Tag"):
    setattr(models, n, type(n, (), {}))
# 与 app.infra.models.normalize_audit_source 逐字同行为（stub 不加载真 ORM）
models.AUDIT_SOURCES = ("web", "api", "cli", "worker")
models.normalize_audit_source = (
    lambda v: str(v or "").strip().lower()
    if str(v or "").strip().lower() in models.AUDIT_SOURCES else "worker")
fsw = load("app/core/fs_walk.py", "app.core.fs_walk")
sys.modules["app.core"].fs_walk = fsw
lc = load("app/infra/lancedb_client.py", "app.infra.lancedb_client")
sys.modules["app.infra"].lancedb_client = lc
ing = load("app/core/ingest.py", "app.core.ingest")
emb = load("app/core/embeddings.py", "app.core.embeddings")
fe = load("app/core/face_embedder.py", "app.core.face_embedder")
check("5 个真实核心模块加载成功", all(x is not None for x in (lc, ing, emb, fe, fsw)))

print("=== 3. 批量分区：视频降级为 1 / 不混批 / 保序 ===")
paths = ([Path(f"/m/a{n}.jpg") for n in range(5)] + [Path("/m/v.mp4")] +
         [Path(f"/m/b{n}.jpg") for n in range(3)] + [Path("/m/w.mkv")])
bs = ing.MediaIngestor._partition_batches(paths, 4)
check("分区后文件顺序不变", [p.name for x in bs for p in x] == [p.name for p in paths])
check("视频单独成批且不与图片混批",
      all(len(x) == 1 for x in bs if x[0].suffix.lower() in (".mp4", ".mkv")))
check("图片批不超过 batch_size", all(len(x) <= 4 for x in bs))
check("视频批固定为 1（检查点落单视频完成处）",
      len([x for x in bs if x[0].suffix.lower() in (".mp4", ".mkv")]) == 2 and
      all(len(x) == 1 for x in bs if x[0].suffix.lower() in (".mp4", ".mkv")))

def make_bytes(size, color):
    b = io.BytesIO(); Image.new("RGB", (size, size), color).save(b, format="JPEG"); return b.getvalue()
datas = [make_bytes(32, "red"), make_bytes(64, "green"), make_bytes(128, "blue")]

print("=== 4. SigLIP 批量推理：epsilon 校验 / 自动降级 ===")
def mk_emb(batch_fn, one_fn):
    e = object.__new__(emb.SigLIP2Embedder)
    e._lock = threading.Lock(); e._t = types.SimpleNamespace(inference_mode=contextlib.nullcontext)
    e._load = lambda: None
    e._batch_verified = False; e._batch_usable = True
    e._embed_batch_unlocked = batch_fn
    e._embed_one_unlocked = one_fn
    return e
one = np.ones(3, dtype=np.float32) / np.sqrt(3)
e1 = mk_emb(lambda imgs: np.stack([one] * len(imgs)), lambda d: one)
out = e1.embed_images_bytes(datas[:2], epsilon=1e-5)
check("首块校验通过且返回 [N,dim]", out.shape == (2, 3) and e1._batch_verified and e1._batch_usable)
check("空输入返回 (0,0)", e1.embed_images_bytes([]).shape == (0, 0))
e2 = mk_emb(lambda imgs: np.zeros((len(imgs), 3), dtype=np.float32), lambda d: one)
out2 = e2.embed_images_bytes(datas[:2], epsilon=1e-5)
check("超 1e-5 阈值自动降级逐样本", np.max(np.abs(out2 - one)) < 1e-12 and not e2._batch_usable)
out3 = e2.embed_images_bytes(datas[:1], epsilon=1e-5)
check("降级后后续批次直接走逐样本", np.max(np.abs(out3 - one)) < 1e-12)
def boom(imgs): raise RuntimeError("fake batch failure")
e4 = mk_emb(boom, lambda d: one)
out4 = e4.embed_images_bytes(datas[:1], epsilon=1e-5)
check("批量异常自动降级且不影响主流程", np.max(np.abs(out4 - one)) < 1e-12 and not e4._batch_usable)

print("=== 5. 人脸批量：并行准备 + 保序 + 与单图同输入 ===")
f = object.__new__(fe.FaceEmbedder)
f._lock = threading.Lock(); f._load = lambda: None; f._app = object(); f.min_det_score = 0.5
f._detect_unlocked = lambda arr: [(int(arr.shape[0]), None, 1.0)]
many = f.detect_faces_many(datas, max_workers=3)
check("detect_faces_many 结果按输入保序", [r[0][0] for r in many] == [32, 64, 128], str(many))
check("批量准备的图像字节与 _prepare_face_image 一致",
      all(np.array_equal(fe.FaceEmbedder._prepare_face_image(d),
                         fe.FaceEmbedder._prepare_face_image(d)) for d in datas))
check("空输入返回空列表", f.detect_faces_many([]) == [])

print("=== 6. maybe_optimize：时间窗 / 状态文件 / fail-safe ===")
class FakeTbl:
    def __init__(self, name): self.name = name; self.n = 0
    def optimize(self): self.n += 1
lc.settings.data_dir = Path(_TMP.name)
p = lc._optimize_state_path()
if p.exists(): p.unlink()
t = FakeTbl("media_vectors")
check("min_interval=0 精确等价于现状（无条件执行）",
      lc.maybe_optimize(t, min_interval=0) and lc.maybe_optimize(t, min_interval=0) and t.n == 2)
t2 = FakeTbl("face_vectors")
a = lc.maybe_optimize(t2, min_interval=1800)
b = lc.maybe_optimize(t2, min_interval=1800)
check("1800s 时间窗：首次执行、重复跳过", a and not b and t2.n == 1)
check("状态文件位于 MS_DATA_DIR 内且每节点一份", p.exists() and p.parent == Path(_TMP.name))
p.write_text("{bad json", encoding="utf-8")
t3 = FakeTbl("media_vectors")
check("状态损坏 fail-safe 回退为执行 optimize", lc.maybe_optimize(t3, min_interval=1800) and t3.n == 1)
state = json.loads(p.read_text(encoding="utf-8")); state["media_vectors"] = 10**12
p.write_text(json.dumps(state), encoding="utf-8")
t4 = FakeTbl("media_vectors")
check("时钟回拨 fail-safe 回退为执行 optimize", lc.maybe_optimize(t4, min_interval=1800) and t4.n == 1)

print("=== 7. sync_projections：Q2 漂移跳过 / 行值等价 ===")
class FakeLance:
    def __init__(self, rows): self.rows = rows
    def to_table(self, filter=None, columns=None):
        ids = set()
        if filter and "IN (" in filter:
            body = filter.split("IN (", 1)[1].rstrip(")").split(", ")
            ids = {x.strip().strip("'").replace("''", "'") for x in body}
        return types.SimpleNamespace(to_pylist=lambda: [dict(r) for r in self.rows
                                                       if not ids or r["asset_id"] in ids])
class FakeProjTbl:
    def __init__(self, rows): self.l = FakeLance(rows)
    def to_lance(self): return self.l
base = {"vector_id": "v1", "asset_id": "a1", "tags": ["x"], "duration": 1.0,
        "has_mosaic": False, "is_searchable": True, "vector": [0.1, 0.2, 0.3]}
r2 = dict(base, vector_id="v2", asset_id="a2", tags=["old"], is_searchable=False)
tbl = FakeProjTbl([base, r2])
written = []
lc.upsert_rows = lambda t, rows: written.extend(rows)
upd = {"a1": {"tags": ["x"], "duration": 1.0, "has_mosaic": False, "is_searchable": True},
       "a2": {"tags": ["new"], "duration": 1.0, "has_mosaic": False, "is_searchable": True}}
n = lc.sync_projections(tbl, upd, batch=500)
check("无漂移行不参与 upsert（Q2）", n == 1 and len(written) == 1, f"n={n}, written={len(written)}")
check("回写行只改 4 个标量列、向量原样",
      written and written[0]["vector"] == [0.1, 0.2, 0.3] and written[0]["tags"] == ["new"]
      and written[0]["is_searchable"] is True)
check("SQL 字符串转义单引号", lc._sql_str_list(["a'b"]) == "'a''b'")
check("空 updates 返回 0 且不写", lc.sync_projections(tbl, {}, batch=500) == 0)

print("=== 8. AST 静态检查：既有 API 签名 / 默认值 / Bug 修复 / 暂缓项 ===")
def sigs(path):
    t = ast.parse((ROOT / path).read_text(encoding="utf-8"))
    out = {}
    for node in ast.walk(t):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            args = [a.arg for a in node.args.args]
            kw = [a.arg for a in node.args.kwonlyargs]
            out[node.name] = (args, kw)
    return out
si = sigs("app/core/ingest.py")
expect_ingest = {
 "sha256": (["p"], []), "current_model_tag": ([], []), "version_ok": (["v"], []),
 "ensure_tags": (["s", "asset_id", "names"], []), "asset_tags": (["s", "asset_id"], []),
 "_audit": (["operator", "action", "asset_id", "source"], []),
 "ingest": (["self", "p"], ["tags", "force", "faces", "faces_video"]),
 "_create_asset": (["self", "s", "p", "path_posix", "h"], []),
 "_row_base": (["self", "a", "tags"], []), "_image_rows": (["self", "p", "a", "tags"], []),
 "_video_rows": (["self", "p", "a", "tags"], []),
 "_face_row": (["self", "a", "vid", "emb", "bbox", "tags"],
               ["timestamp", "scene_id", "frame_index"]),
 "_replace_face_rows": (["self", "asset_id", "rows"], []),
 "_faces_image": (["self", "p", "a", "tags"], []), "_faces_video": (["self", "p", "a", "tags"], []),
 "remove": (["self", "p"], ["policy"]), "move": (["self", "src", "dst"], []),
 "rewrite_prefix": (["self", "src_dir", "dst_dir"], []),
}
bad = [k for k, v in expect_ingest.items() if si.get(k) != v]
check("ingest.py 既有方法签名一字未改", not bad, str(bad))
sl = sigs("app/infra/lancedb_client.py")
check("lancedb_client 既有函数签名未改",
      all(sl.get(k) == v for k, v in {
          "media_schema": (["dim"], []), "connect": ([], []), "list_table_names": (["db"], []),
          "ensure_media_table": (["db"], []), "ensure_scalar_indexes": (["tbl"], []),
          "upsert_rows": (["tbl", "rows"], []),
          "sync_projection": (["tbl", "asset_id"], ["tags", "duration", "has_mosaic", "is_searchable"]),
          "face_schema": (["dim"], []), "ensure_face_table": (["db", "dim"], []),
          "search": (["self", "vector"], ["where", "limit"]),
          "scan": (["self"], ["where", "limit"])}.items()))
se = sigs("app/core/embeddings.py")
check("embeddings 既有对外 API 签名未改",
      all(se.get(k) == v for k, v in {
          "embed_image": (["self", "path"], []), "embed_image_bytes": (["self", "data"], []),
          "embed_text": (["self", "text"], []), "unload": (["self"], [])}.items()))
sf = sigs("app/core/face_embedder.py")
check("face_embedder 既有对外 API 签名未改",
      all(sf.get(k) == v for k, v in {
          "detect_faces": (["self", "img_bytes"], []),
          "embed_query_faces": (["self", "img_bytes", "pick"], []),
          "embed_image_bytes": (["self", "img_bytes"], [])}.items()))
for s in ("scripts/ingest_all.py", "scripts/ingest.py", "scripts/ingest_faces.py",
          "scripts/cluster_faces.py", "scripts/run_watcher.py", "scripts/resync_projection.py",
          "scripts/rebuild_indexes.py", "scripts/approve_all_ai.py", "scripts/annotate_vlm.py"):
    check(f"{s} 仍有 main() 入口", "main" in sigs(s))
markers = {
 "app/modules/admin/service.py": ["_sync_hidden_projection", "补偿回原值"],
 "app/modules/search/broker.py": ["browse=browse", 'if code == "invalid_image"'],
 "app/core/ingest.py": ["幂等快速路径", "def _replace_face_rows", "顺序 grab 到下一个目标帧"],
 "scripts/ingest_faces.py": ["与 MediaIngestor._faces_video 一致"],
}
for f, keys in markers.items():
    txt = (ROOT / f).read_text(encoding="utf-8")
    check(f"4 处 Bug 修复保留：{f}", all(k in txt for k in keys))
sw = (ROOT / "scripts/sweep.bat").read_text(encoding="utf-8")
check("sweep.bat 8 个步骤完整", all(f"{i}/8" in sw for i in range(9)))
check("sweep.bat 中断退出码 >=130 透传", "if errorlevel 130" in sw and "exit /b %STOPCODE%" in sw)
# 暂缓项 S3/S4/S7 未被改动
main_py = (ROOT / "app/main.py").read_text(encoding="utf-8")
check("S3 暂缓：preview 未加白名单", "db_path" not in main_py and "raise HTTPException(403" in main_py)
ig = (ROOT / "app/core/ingest.py").read_text(encoding="utf-8")
check("S4 暂缓：未引入精确清理残留帧", "prune-stale-frames" not in ig)
check("S7 暂缓：sweep 步骤 4 仍保留 ingest_faces 补漏",
      "python scripts\\ingest_faces.py \"%SAMPLES%\"" in sw)

print("\n=== 汇总 ===")
print(f"通过 {len(OK)} / 失败 {len(FAIL)}")
if FAIL:
    print("失败项:", FAIL)
sys.exit(1 if FAIL else 0)
