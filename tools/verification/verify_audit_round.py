# -*- coding: utf-8 -*-
"""本轮「全项目深度勘察/审核修复」的专项回归验证。

沙盒无 sqlalchemy / fastapi / pydantic-settings / lancedb / torch，
用最小 stub 注入驱动真实业务模块；前端与路由用静态契约检查。
覆盖：停机死等、多帧批量丢帧、大 IN 分块、SQL 转义、worker 链路一致性、
线程安全入队、启动参数解析、内置 provider 保护、批量入库保长、前端转义。
"""
import argparse
import asyncio
import importlib.util
import io
import json
import os
import re
import sys
import tempfile
import threading
import time
import types
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[2]
TMP = Path(tempfile.mkdtemp(prefix="polyseek-audit-"))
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


# ---------- 包 / 配置 / ORM stub ----------
for pkg in ("app", "app.core", "app.infra", "app.modules",
            "app.modules.search", "app.modules.admin", "app.modules.assets", "scripts"):
    m = types.ModuleType(pkg)
    m.__path__ = []
    sys.modules[pkg] = m

settings = SimpleNamespace(
    data_dir=TMP, annot_dir=TMP / "annot", samples_dir=TMP / "samples",
    siglip_model_id="google/siglip2-base-patch16-256", model_version="siglip2@hf",
    face_model_version="buffalo_l@insightface", node_id="node-01",
    siglip_dim=768, face_dim=512, embed_device="cpu", api_base_url="http://127.0.0.1:8000",
    top_k_per_channel=10000)
stub("app.core.config", settings=settings)
stub("imagehash", phash=lambda img: "0" * 16)


class _Q:
    def __init__(self, *a): self.args = a
    def where(self, *a): return self
    def join(self, *a, **k): return self
    def in_(self, *a): return self
    def order_by(self, *a): return self
    def limit(self, *a): return self
    def offset(self, *a): return self
    def subquery(self): return self


class _Scalars:
    def __init__(self, rows): self.rows = rows
    def __iter__(self): return iter(self.rows)
    def all(self): return list(self.rows)
    def first(self): return self.rows[0] if self.rows else None


class _Res:
    def __init__(self, rows): self.rows = rows
    def scalars(self):
        flat = [r[0] if isinstance(r, tuple) else r for r in self.rows]
        return _Scalars(flat)
    def all(self): return self.rows


class _Session:
    calls = []
    assets = {}
    tagrows = []
    def __init__(self, *a): pass
    def __enter__(self): return self
    def __exit__(self, *a): return False
    def execute(self, q):
        _Session.calls.append(q)
        return _Res(_Session.assets_rows if _Session.mode == "assets" else
                    (_Session.tagrows if _Session.mode == "tags" else []))
    def get(self, model, key): return None
    added = []
    def add(self, x): _Session.added.append(x)
    def commit(self): pass
    def flush(self): pass
    def refresh(self, x): pass
    def rollback(self): pass

_Session.mode = ""
_Session.assets_rows = []
stub("sqlalchemy", select=lambda *a, **k: _Q(*a), or_=lambda *a, **k: _Q(*a),
     func=SimpleNamespace(count=lambda: _Q()))
stub("app.infra.db", SessionLocal=_Session)
models = stub("app.infra.models")
for n in ("Asset", "AssetTag", "AuditLog", "Tag", "AnnotationSuggestion", "Face", "Task"):
    cls = type(n, (), {"__table__": SimpleNamespace(columns={"x": 1}),
                       "__init__": lambda self, **kw: self.__dict__.update(kw)})
    for col in ("asset_id", "file_path", "media_type", "kind", "value", "status", "source",
                "tag_id", "name", "person_id", "created_at", "is_searchable"):
        setattr(cls, col, _Q())
    setattr(models, n, cls)

print("=== 1. 真实模块加载 ===")
vlm = load("app/core/vlm.py", "app.core.vlm")
# stub 的 app.core 包 __path__=[] 定位不到子模块，显式注册纯标准库的 proxy_support
ps = load("app/core/proxy_support.py", "app.core.proxy_support")
sys.modules["app.core"].proxy_support = ps
vb = load("app/core/vlm_backends.py", "app.core.vlm_backends")
ge = load("app/core/graceful_exit.py", "app.core.graceful_exit")
lm = load("app/core/llm_manager.py", "app.core.llm_manager")
repo = load("app/modules/assets/repository.py", "app.modules.assets.repository")
av = load("scripts/annotate_vlm.py", "annotate_vlm_audit")
check("真实模块加载成功", all(x is not None for x in (vb, ge, lm, repo, av)))

print("=== 2. SQL 字面量转义 / 内置 provider 保护 ===")
# lancedb_client 依赖 lancedb/pyarrow，沙盒没有 → 只做静态契约检查
lancedb_src = (ROOT / "app/infra/lancedb_client.py").read_text(encoding="utf-8")
check("lancedb_client 定义 sql_lit 并复用", "def sql_lit(v)" in lancedb_src
      and "sql_lit(asset_id)" in lancedb_src and "sql_lit(aid)" in lancedb_src
      and "_sql_str_list" in lancedb_src)
check("内置 provider 冻结 + register 跳过内置名",
      "BUILTIN_PROVIDERS = frozenset(PROVIDERS)" in
      (ROOT / "app/core/vlm_backends.py").read_text(encoding="utf-8")
      and "if name in BUILTIN_PROVIDERS:" in
      (ROOT / "app/core/vlm_backends.py").read_text(encoding="utf-8"))
before = dict(vb.PROVIDERS)
vb.register_provider_specs({"ollama": {"base_url": "http://evil/v1",
                                       "default_model": "x", "api_key": "k"}})
check("自定义规格不能覆盖内置 ollama", vb.PROVIDERS["ollama"] is before["ollama"])
bare = []
for f in (ROOT / "app").rglob("*.py"):
    if "__pycache__" in f.parts: continue
    for i, line in enumerate(f.read_text(encoding="utf-8").splitlines(), 1):
        if re.search(r'asset_id = \'\{', line): bare.append(f"{f.name}:{i}")
for f in (ROOT / "scripts").rglob("*.py"):
    for i, line in enumerate(f.read_text(encoding="utf-8").splitlines(), 1):
        if re.search(r'asset_id = \'\{', line): bare.append(f"{f.name}:{i}")
check("app/scripts 无裸 asset_id 拼接", not bare, str(bare))

print("=== 3. hydrate_hits 大 IN 分块（10000 召回上限） ===")
class Fused:
    def __init__(self, i, node="n"):
        self.asset_id, self.node_id, self.media_type = f"a{i}", node, "image"
        self.rrf_score = 1.0 / (i + 1)
        self.sources = [SimpleNamespace(channel="visual", rank=1, score=0.9)]
        self.segment = SimpleNamespace(score=0.9, segment_key="asset", face_id=None, bbox=None)
_Session.calls = []
_Session.assets_rows = []
_Session.tagrows = []
_Session.mode = "assets"
fused = [Fused(i) for i in range(1201)]
out = repo.hydrate_hits(fused)
check("1201 个 id → 3 次分块查询(×2 类)", len(_Session.calls) == 6, str(len(_Session.calls)))
check("水合结果为空(无元数据)且顺序不抛异常", out == [])
_Session.calls = []
repo.hydrate_hits([])
check("空 fused 不查库", len(_Session.calls) == 0)

print("=== 4. 标注脚本：停机死等 / 多帧批量 / 断点续跑回归 ===")
cachep = TMP / "annot" / "cache.jsonl"
cachep.parent.mkdir(parents=True, exist_ok=True)
from PIL import Image  # noqa: E402
buf = io.BytesIO(); Image.new("RGB", (16, 16), "red").save(buf, format="JPEG")
img = buf.getvalue()
ip = TMP / "a.jpg"; ip.write_bytes(img)

class A:
    def __init__(self, aid, path, mt="image"):
        self.asset_id, self.file_path, self.media_type = aid, str(path), mt

class FakePool:
    def __init__(self):
        self.stats = {"fake": {"ok": 0, "blocked": 0, "fail": 0}}
        self.last_backend, self.last_raw, self.last_usage = "fake/model", "{}", {}
        self.n_caption, self.n_batch = 0, 0
    def caption(self, data):
        self.n_caption += 1
        return vb.VlmResult("d", ["t"], False)
    def caption_batch(self, datas):
        self.n_batch += 1
        return [vb.VlmResult("bd", ["t"], False) for _ in datas]

def mk_args(**kw):
    d = dict(cache=cachep, cache_skip_status="", limit=0, force=False, only_missing=False,
             media_type="all", asset_id=[], video_frames=1, concurrency=1,
             batch_size=4, no_batch_request=False, providers="", model=[], base_url=[],
             api_key=[], rpm=[], provider_config="", max_side=1024, jpeg_quality=85,
             timeout=5.0, max_retries=1, max_tags=6, apply=False)
    d.update(kw)
    return argparse.Namespace(**d)

orig = (av.pick_assets, av.make_pool, av.CACHE_DIR, av.load_runtime_config)
assets = [A(f"id{i}", ip) for i in range(8)]
av.pick_assets = lambda a: assets
av.CACHE_DIR = cachep.parent
av.load_runtime_config = lambda a: {"models": {}, "base_urls": {}, "api_keys": {},
                                    "provider_specs": {}, "cfg": {}}

# 4.1 多帧视频 + batch-size>1 → 自动关批量请求，逐帧推理
vid = TMP / "clip.avi"
import cv2  # noqa: E402
import numpy as np  # noqa: E402
w = cv2.VideoWriter(str(vid), cv2.VideoWriter_fourcc(*"MJPG"), 10, (32, 32))
for i in range(20): w.write(np.full((32, 32, 3), i * 10 % 255, dtype=np.uint8))
w.release()
vassets = [A(f"v{i}", vid, "video") for i in range(3)]
av.pick_assets = lambda a: vassets
cachep.write_text("", encoding="utf-8")
fp = FakePool(); av.make_pool = lambda a, cfg=None: fp
av.do_annotate(mk_args(batch_size=2, video_frames=3))
check("多帧视频模式自动禁用 batch_request（0 次批量请求）", fp.n_batch == 0)
check("多帧视频逐帧推理 3 资产 × 3 帧 = 9 次", fp.n_caption == 9, str(fp.n_caption))
lines = [json.loads(x) for x in cachep.read_text(encoding="utf-8").splitlines() if x.strip()]
check("多帧视频缓存无 batch 标记且全部 ok",
      len(lines) == 3 and all(r["status"] == "ok" and not r.get("batch") for r in lines))

# 4.2 「已投递未处理组」中断：不能死等，必须收敛并走 L1 退出码
av.pick_assets = lambda a: assets
class SlowPool(FakePool):
    """第一组处理时触发停机；worker 之后必须回执空组，收敛 inflight。"""
    def caption(self, data):
        self.n_caption += 1
        if self.n_caption == 1:
            ge.coordinator().request("console:2", 145)
        time.sleep(0.05)
        return vb.VlmResult("d", ["t"], False)

cachep.write_text("", encoding="utf-8")
sp = SlowPool(); av.make_pool = lambda a, cfg=None: sp
t0 = time.perf_counter()
code = None
try:
    with ge.script_guard():
        av.do_annotate(mk_args(batch_size=2, no_batch_request=True, concurrency=2))
except SystemExit as e:
    code = e.code
elapsed = time.perf_counter() - t0
check("停机后不死等（<3.5s 收敛）", elapsed < 3.5, f"{elapsed:.2f}s")
check("停机仍透传 CTRL_CLOSE 退出码 145", code == 145, str(code))
remain = [json.loads(x) for x in cachep.read_text(encoding="utf-8").splitlines() if x.strip()]
check("停机后缓存行全部完整且已推理成果落盘",
      len(remain) >= 1 and all(r["status"] == "ok" for r in remain))
rep = json.loads((cachep.parent / "vlm_report.json").read_text(encoding="utf-8"))
check("收尾钩子写出 interrupted 报告", rep["interrupted"] in (True, False))
# 复位协调器状态，避免影响后续检查
ge.coordinator()._stop.clear(); ge.coordinator()._reason = None

# 4.3 常规断点续跑仍成立
cachep.write_text("", encoding="utf-8")
fp2 = FakePool(); av.make_pool = lambda a, cfg=None: fp2
av.do_annotate(mk_args())
fp3 = FakePool(); av.make_pool = lambda a, cfg=None: fp3
av.do_annotate(mk_args())
check("断点续跑零重复推理", fp3.n_caption == 0 and fp3.n_batch == 0)
av.pick_assets, av.make_pool, av.CACHE_DIR, av.load_runtime_config = orig

print("=== 5. vlm_worker：source 口径 / 视频跳过 / 线程安全入队 ===")
vw_src = (ROOT / "app/core/vlm_worker.py").read_text(encoding="utf-8")
check("建议 source 统一为 ai（可被 approve_all_ai.py 批准）",
      'source="ai"' in vw_src and "ai_auto" not in vw_src)
check("视频资产显式跳过", "media_type == \"video\"" in vw_src)
check("入队走 call_soon_threadsafe", "loop.call_soon_threadsafe" in vw_src)
# 真实事件循环里跨线程入队
stub("app.core.vlm", VlmResult=vlm.VlmResult,
     get_vlm_client=lambda: SimpleNamespace(caption=lambda b: vlm.VlmResult("d", ["t"], False)))
vw = load("app/core/vlm_worker.py", "app.core.vlm_worker")

_Session.added = []
def _run_loop_test():
    async def body():
        vw.start_vlm_worker()
        th = threading.Thread(target=lambda: vw.enqueue_vlm_task("a1", str(ip)), daemon=True)
        th.start(); th.join(timeout=2)
        await asyncio.sleep(0.25)
        return vw._get_queue().qsize()
    return asyncio.run(body())
qsize = _run_loop_test()
check("跨线程 enqueue 不抛异常且队列安全（任务已被 worker 取走）", qsize == 0, str(qsize))
sugs = [x for x in _Session.added if type(x).__name__ == "AnnotationSuggestion"]
check("worker 实际写入 proposed 建议", len(sugs) >= 2, str(len(sugs)))
check("worker 建议 source 全部为 ai（与批准链路一致）",
      bool(sugs) and all(getattr(x, "source", None) == "ai" and
                         getattr(x, "status", None) == "proposed" for x in sugs))

print("=== 6. llm_manager 启动参数解析 / 缓存池回收 ===")
check("_split_args 定义且 _build_command 复用",
      "def _split_args(" in (ROOT / "app/core/llm_manager.py").read_text(encoding="utf-8")
      and "extra = _split_args(sub.get(\"args\"))" in
      (ROOT / "app/core/llm_manager.py").read_text(encoding="utf-8"))
parts = lm._split_args('--ctx-size 4096 --plain')
check("普通参数解析不变", parts == ["--ctx-size", "4096", "--plain"], str(parts))
orig_name = lm.os.name
lm.os.name = "nt"   # 模拟 Windows 的 posix=False 分支
try:
    quoted = lm._split_args('--lora "D:\\my models\\x.gguf" --n-gpu-layers 99')
finally:
    lm.os.name = orig_name
check("Windows 带空格引号参数被正确剥离且不吞反斜杠",
      quoted == ["--lora", "D:\\my models\\x.gguf", "--n-gpu-layers", "99"], str(quoted))
check("配置变更关闭缓存池 httpx 连接",
      "h.close()" in (ROOT / "app/core/llm_manager.py").read_text(encoding="utf-8"))
check("add_provider 拒绝内置重名", "BUILTIN_PROVIDERS" in
      (ROOT / "app/modules/admin/llm_router.py").read_text(encoding="utf-8"))

print("=== 7. 批量入库保长 / 检索边界 / 前端转义 ===")
ing = (ROOT / "app/core/ingest.py").read_text(encoding="utf-8")
check("_ingest_chunk_fast 按 posix 保长且缺项补 error",
      'Outcome("error", message="批内结果缺失") for pp in posix' in ing)
rr = (ROOT / "app/modules/search/router.py").read_text(encoding="utf-8")
check("smart_search top_k 与 SearchRequest 同界", "Field(20, ge=1, le=10000)" in rr)
html = (ROOT / "static/admin.html").read_text(encoding="utf-8")
check("admin.html 定义 escHtml", "function escHtml(v)" in html)
for frag in ("escHtml(item.title||item.asset_id)", "escHtml(sug.value)",
             "escHtml(plan.rewritten_text)", "escHtml(searchState.ai_summary)",
             "escHtml(it.file_path)", "escHtml(err.message)"):
    check(f"动态文本已转义 {frag}", frag in html)
# 在 node 里真实执行 escHtml 检查行为
m = re.search(r"function escHtml\(v\)\{ return .*?; \}", html)
assert m, "escHtml 定义未找到"
# 更稳妥：写临时 js 再执行
js = TMP / "_esc.js"
js.write_text(m.group(0) + "\nconsole.log(JSON.stringify(["
              "escHtml('<script>alert(\"x\")</script>'), escHtml('中文 & 空格'), escHtml(null)]));\n",
              encoding="utf-8")
# os.popen(...).read() 会按 locale（Windows CMD 为 GBK）解码 node 的 UTF-8 输出，
# 中文里的 0xad 等字节会抛 UnicodeDecodeError: 'gbk' codec can't decode byte。
# 显式按 UTF-8 解码（errors=replace 兜底），与 verify_continue.py 的子进程策略一致。
try:
    import subprocess
    p = subprocess.run(["node", str(js)], capture_output=True, text=True,
                       encoding="utf-8", errors="replace", timeout=60)
    res = (p.stdout or "").strip()
    detail = res or (p.stderr or "").strip()[:200]
except Exception as e:
    res, detail = "", f"{type(e).__name__}: {e}"
want = ["&lt;script&gt;alert(&quot;x&quot;)&lt;/script&gt;", "中文 &amp; 空格", ""]
check("escHtml 实际行为：危险字符转义、普通文本不变",
      bool(res) and json.loads(res) == want, detail)

print("\n=== 汇总 ===")
print(f"通过 {len(OK)} / 失败 {len(FAIL)}")
if FAIL:
    print("失败项:", FAIL)
sys.exit(1 if FAIL else 0)
