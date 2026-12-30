# -*- coding: utf-8 -*-
"""本轮「标注脚本 / LLM 配置 / 前端快捷键」改动的综合验证。

沙盒无 sqlalchemy / fastapi / pydantic-settings / imagehash / torch，
用最小 stub 注入驱动真实业务模块：vlm_backends、llm_manager、annotate_vlm、graceful_exit，
并对 admin.html / llm-config.js / 路由做静态契约检查。
"""
import argparse
import importlib.util
import io
import json
import os
import sys
import tempfile
import time
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TMP = Path(tempfile.mkdtemp(prefix="polyseek-llm-"))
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


# ---------- 包 / 配置 stub ----------
for pkg in ("app", "app.core", "app.infra", "app.modules",
            "app.modules.search", "app.modules.admin", "scripts"):
    m = types.ModuleType(pkg)
    m.__path__ = []
    sys.modules[pkg] = m

from types import SimpleNamespace  # noqa: E402
settings = SimpleNamespace(
    data_dir=TMP, annot_dir=TMP / "annot", samples_dir=TMP / "samples",
    siglip_model_id="google/siglip2-base-patch16-256", model_version="siglip2@hf",
    face_model_version="buffalo_l@insightface", node_id="node-01",
    siglip_dim=768, face_dim=512, embed_device="cpu", api_base_url="http://127.0.0.1:8000")
stub("app.core.config", settings=settings)
stub("imagehash", phash=lambda img: "0" * 16)


class _Q:
    def __init__(self, *a): pass
    def where(self, *a): return self
    def join(self, *a, **k): return self
    def in_(self, *a): return self


class _Res:
    def __init__(self, rows): self.rows = rows
    def scalars(self):
        flat = [r[0] if isinstance(r, tuple) else r for r in self.rows]
        return SimpleNamespace(all=lambda: flat, first=lambda: flat[0] if flat else None)
    def all(self): return self.rows


class _Session:
    calls = []
    def __enter__(self): return self
    def __exit__(self, *a): return False
    def execute(self, q):
        _Session.calls.append(q)
        return _Res([])


stub("sqlalchemy", select=lambda *a, **k: _Q(*a), or_=lambda *a, **k: _Q())
stub("app.infra.db", SessionLocal=_Session)
models = stub("app.infra.models")
for n in ("Asset", "AssetTag", "AuditLog", "Tag", "AnnotationSuggestion"):
    cls = type(n, (), {"__table__": SimpleNamespace(columns={"x": 1})})
    for col in ("asset_id", "file_path", "media_type", "kind", "value", "status", "source", "tag_id", "name"):
        setattr(cls, col, _Q())
    setattr(models, n, cls)

print("=== 1. 真实模块加载 ===")
vlm = load("app/core/vlm.py", "app.core.vlm")
# proxy_support 是纯标准库模块，但 stub 的 app.core 包 __path__=[] 找不到子模块，
# 必须像其它真模块一样显式注册后再加载 vlm_backends / llm_manager。
ps = load("app/core/proxy_support.py", "app.core.proxy_support")
vb = load("app/core/vlm_backends.py", "app.core.vlm_backends")
ge = load("app/core/graceful_exit.py", "app.core.graceful_exit")
lm = load("app/core/llm_manager.py", "app.core.llm_manager")
sys.modules["app.core"].proxy_support = ps
sys.modules["app.core"].vlm_backends = vb
sys.modules["app.core"].graceful_exit = ge
sys.modules["app.core"].llm_manager = lm
av = load("scripts/annotate_vlm.py", "annotate_vlm_verify")
check("5 个真实模块加载成功", all(x is not None for x in (vb, ge, lm, av, vlm)))

print("=== 2. 自定义 provider / API Key / 脱敏 ===")
names = vb.register_provider_specs({"my-cloud": {
    "base_url": "https://api.example.com/v1", "default_model": "model-x",
    "kind": "openai", "api_key": "sk-secret", "note": "自建网关"}})
check("注册自定义 provider", names == ["my-cloud"] and "my-cloud" in vb.PROVIDERS)
check("api_key 注入 key_env 环境变量",
      os.getenv("MY-CLOUD_API_KEY") or os.getenv("MY_CLOUD_API_KEY") or
      os.getenv(vb.PROVIDERS["my-cloud"].key_env) == "sk-secret")
specs = vb.list_provider_specs()
check("list_provider_specs 脱敏（不含密钥值）", "sk-secret" not in json.dumps(specs)
      and specs["my-cloud"]["has_key"] is True)
pool = vb.build_pool(["my-cloud"], api_keys={"my-cloud": "sk-override"},
                     provider_specs={}, concurrency_hint=1)
b = pool.backends[0]
check("build_pool 应用 api_keys / 自定义 base_url / model",
      b.api_key == "sk-override" and b.base_url == "https://api.example.com/v1"
      and b.model == "model-x")
check("内置 provider 未被覆盖", "ollama" in vb.PROVIDERS and "openai" in vb.PROVIDERS)

print("=== 3. 批量推理端口（单次多图请求 + 解析 + 降级） ===")
class FakeResp:
    def __init__(self, payload, status=200):
        self.status_code, self._payload, self.text, self.headers = status, payload, json.dumps(payload), {}
    def json(self): return self._payload

class FakeHttp:
    def __init__(self, arr):
        self.arr = arr; self.posts = []
    def post(self, endpoint, payload=None, headers=None, **kw):
        self.posts.append((endpoint, payload))
        d = [{"description": f"desc{i}", "tags": [f"t{i}"], "has_mosaic": False}
             for i in range(len(self.arr))]
        content = json.dumps(d, ensure_ascii=False)
        return FakeResp({"choices": [{"message": {"content": content}}],
                         "usage": {"total_tokens": 42}})

fake = FakeHttp([b"a", b"b", b"c"])
spec = vb.PROVIDERS["my-cloud"]
b2 = vb.HttpVlmBackend(spec, model="model-x", api_key="sk-x", http=fake)
imgs = []
from PIL import Image  # noqa: E402
for c in ("red", "green", "blue"):
    buf = io.BytesIO(); Image.new("RGB", (24, 24), c).save(buf, format="JPEG"); imgs.append(buf.getvalue())
rs = b2.caption_batch(imgs)
check("caption_batch 一次请求返回 N 个结果", len(fake.posts) == 1 and len(rs) == 3)
check("caption_batch 结果字段正确", [r.description for r in rs] == ["desc0", "desc1", "desc2"]
      and rs[2].tags == ["t2"])
check("caption_batch 记录 raw/usage", b2.last_raw and b2.last_usage.get("total_tokens") == 42)


class BadHttp(FakeHttp):
    def post(self, endpoint, payload=None, headers=None, **kw):
        return FakeResp({"choices": [{"message": {"content": "not json"}}]})


b3 = vb.HttpVlmBackend(spec, api_key="sk-x", http=BadHttp([]))
try:
    b3.caption_batch(imgs[:2]); raised = False
except vb.BackendUnavailable:
    raised = True
check("响应不是 JSON 数组 → 抛错供上层降级", raised)
try:
    vb.HttpVlmBackend._parse_batch('[{"description":"a","tags":[]},{"description":"b","tags":[]}]', 3)
    raised = False
except vb.BackendUnavailable:
    raised = True
check("数组长度不符 → 抛错供上层降级", raised)

class FailBackend:
    label = "bad/model"
    last_raw, last_usage = "", {}
    def caption_batch(self, xs): raise vb.BackendUnavailable("unsupported")
    def caption(self, x): return vb.VlmResult(description="fallback", tags=["t"], has_mosaic=False)
    def chat(self, *a, **k): return "ok"

class GoodBackend(FailBackend):
    label = "good/model"
    def caption_batch(self, xs): return [vb.VlmResult(description="batched", tags=["t"]) for _ in xs]

p = vb.VlmPool([FailBackend(), GoodBackend()])
r = p.caption_batch(imgs[:2])
check("VlmPool.caption_batch 故障转移到下一后端", len(r) == 2 and r[0].description == "batched")

print("=== 4. llm_manager 配置 / 检测 / 命令模板 ===")
cfg = lm.load_config()
check("默认配置 fail-safe", isinstance(cfg, dict) and cfg["auto_takeover"] is False)
out = lm.save_config({"default_provider": "ollama", "default_model": "qwen2.5vl:7b",
                      "api_keys": {"openai": "sk-abc"}, "auto_takeover": True})
check("配置原子落盘 MS_DATA_DIR/llm_config.json", lm.config_path().exists())
check("返回视图脱敏 api_keys", out["api_keys"]["openai"] == "***")
check("落盘保留真实 key（供 CLI/服务使用）",
      json.loads(lm.config_path().read_text(encoding="utf-8"))["api_keys"]["openai"] == "sk-abc")
lm.save_config({"api_keys": {"openai": "***"}})
check("传 *** 保持原值不变",
      json.loads(lm.config_path().read_text(encoding="utf-8"))["api_keys"]["openai"] == "sk-abc")
lm.config_path().write_text("{bad", encoding="utf-8")
check("配置文件损坏 → 回退默认不抛异常", isinstance(lm.load_config(), dict))
os.environ["VLM_PROVIDERS"] = "ollama,dashscope"
sel = lm.effective_selection({"providers": [], "default_provider": "",
                              "default_model": "", "default_base_url": ""})
check("未配置 provider 时沿用环境变量", sel["providers"] == ["ollama", "dashscope"])
del os.environ["VLM_PROVIDERS"]

# 本地探测（stub HTTP 200）
orig_get = vb.httpx.get
vb.httpx.get = lambda url, **kw: FakeResp({"models": [{"name": "qwen2.5vl:7b"}]})
d = lm.detect_local(lm.load_config())
check("detect_local 返回 ollama/llamacpp 两项", set(d) == {"ollama", "llamacpp"})
check("探测结果含服务状态/端点/自动接管字段",
      all(k in d["ollama"] for k in ("found", "exe", "version", "service_running",
                                     "endpoint", "auto_takeover", "managed", "auto_detected")))
r = vb.list_service_models("ollama-native", base_url="http://127.0.0.1:11434")
check("list_service_models 能读 ollama /api/tags", r.get("models") == ["qwen2.5vl:7b"])
vb.httpx.get = orig_get

exe = TMP / "fake-ollama.exe"; exe.write_text("binary", encoding="utf-8")
cmd = lm._build_command("ollama", {"local": {"ollama": {"exe": str(exe), "args": ""}}})
check("服务命令为参数列表且无 shell", isinstance(cmd, list) and cmd[0] == str(exe) and cmd[1] == "serve")
try:
    lm._build_command("llamacpp", {"local": {"llamacpp": {"exe": str(exe), "model": "no.gguf"}}})
    c2 = False
except ValueError:
    c2 = True
check("模型路径不存在时拒绝启动（防误操作）", c2)

print("=== 5. 标注脚本：断点续跑 / 视频抽帧 / 批量 / 安全退出 ===")
cachep = TMP / "annot" / "cache.jsonl"
cachep.parent.mkdir(parents=True, exist_ok=True)
cachep.write_text(
    '{"asset_id":"A","status":"ok","file_path":"/m/a.jpg"}\n'
    '{bad json\n'
    '{"status":"failed"}\n'
    '{"asset_id":"A","status":"ok","file_path":"/m/a2.jpg","tags":["t"]}\n', encoding="utf-8")
c = av.load_cache(cachep)
check("load_cache 跳过坏行/缺 id 行且同 id 取最新",
      set(c) == {"A"} and c["A"]["file_path"] == "/m/a2.jpg")
check("kv / env_kv 解析", av.kv(["a=1", "b=2"]) == {"a": "1", "b": "2"})
img = imgs[0]
class A:
    def __init__(self, aid, path, mt="image"):
        self.asset_id, self.file_path, self.media_type = aid, str(path), mt
ip = TMP / "a.jpg"; ip.write_bytes(img)
check("图片 media_bytes 直读原字节", av.media_bytes(ip, A("A", ip)) == [img])

import cv2  # noqa: E402
vp = TMP / "clip.avi"
writer = cv2.VideoWriter(str(vp), cv2.VideoWriter_fourcc(*"MJPG"), 10, (48, 48))
for i in range(30):
    import numpy as np
    fr = np.full((48, 48, 3), (i * 7) % 255, dtype=np.uint8)
    writer.write(fr)
writer.release()
frames = av.media_bytes(vp, A("V", vp, "video"), 3)
check("视频 media_bytes 抽出 N 个代表帧", vp.exists() and len(frames) == 3)
check("抽出的帧是 PIL 可打开的 JPEG",
      all(Image.open(io.BytesIO(f)).size == (48, 48) for f in frames))
merged = av._merge_results([vb.VlmResult("d1", ["a", "b"], False),
                            vb.VlmResult("d2", ["b", "c"], True)])
check("多帧结果合并保序去重", merged == ("d1", ["a", "b", "c"], True))

_Session.calls = []
av._valid_asset_ids([f"id{i}" for i in range(1201)])
check("_valid_asset_ids 分块 IN（20 万资产不炸 SQLite 变量上限）", len(_Session.calls) == 3)

# ---- do_annotate 端到端（fake pool / fake assets） ----
class FakePool:
    def __init__(self, mode="batch"):
        self.stats = {"fake": {"ok": 0, "blocked": 0, "fail": 0}}
        self.last_backend, self.last_raw, self.last_usage = "fake/model", "{}", {}
        self.mode, self.n_caption, self.n_batch = mode, 0, 0
        self.stop_at = None
    def caption(self, data):
        self.n_caption += 1
        if self.stop_at == self.n_caption:
            ge.coordinator().request("console:2", 145)
        return vb.VlmResult("d", ["t1", "t2"], False)
    def caption_batch(self, datas):
        self.n_batch += 1
        if self.mode == "bad-batch":
            raise vb.BackendUnavailable("unsupported")
        return [vb.VlmResult("bd", ["t1"], False) for _ in datas]

def mk_args(**kw):
    d = dict(cache=cachep, cache_skip_status="", limit=0, force=False, only_missing=False,
             media_type="all", asset_id=[], video_frames=1, concurrency=3,
             batch_size=4, no_batch_request=False, providers="", model=[], base_url=[],
             api_key=[], rpm=[], provider_config="", max_side=1024, jpeg_quality=85,
             timeout=5.0, max_retries=1, max_tags=6, apply=False)
    d.update(kw)
    return argparse.Namespace(**d)

assets = [A(f"id{i}", ip) for i in range(6)]
orig = (av.pick_assets, av.make_pool, av.load_cache, av.CACHE_DIR)
av.pick_assets = lambda a: assets
av.CACHE_DIR = cachep.parent
fp = FakePool()
av.make_pool = lambda a, cfg=None: fp
cachep.write_text("", encoding="utf-8")
av.do_annotate(mk_args())
lines = [json.loads(x) for x in cachep.read_text(encoding="utf-8").splitlines() if x.strip()]
check("batch_size=4 两组共 6 条缓存记录", len(lines) == 6 and fp.n_batch == 2)
check("批量请求记录带 batch 标记且状态 ok", all(r.get("batch") and r["status"] == "ok" for r in lines))
check("报告写出且含 interrupted=false",
      (cachep.parent / "vlm_report.json").exists() and
      json.loads((cachep.parent / "vlm_report.json").read_text(encoding="utf-8"))["interrupted"] in (False, None))

# 断点续跑：已有 6 条 ok，第二次不应再推理
fp2 = FakePool(); av.make_pool = lambda a, cfg=None: fp2
av.do_annotate(mk_args())
check("断点续跑跳过已处理资产（零重复推理）", fp2.n_caption == 0 and fp2.n_batch == 0)
check("缓存行数不变", len([x for x in cachep.read_text(encoding="utf-8").splitlines() if x.strip()]) == 6)
# force 应重算
fp3 = FakePool(); av.make_pool = lambda a, cfg=None: fp3
av.do_annotate(mk_args(force=True))
check("--force 忽略缓存强制重算", fp3.n_batch == 2)
# no-batch-request：逐张语义
cachep.write_text("", encoding="utf-8")
fp4 = FakePool(); av.make_pool = lambda a, cfg=None: fp4
av.do_annotate(mk_args(batch_size=2, no_batch_request=True))
check("--no-batch-request 精确回到逐张推理", fp4.n_batch == 0 and fp4.n_caption == 6)
check("逐张模式记录不带 batch 标记",
      all(not r.get("batch") for r in [json.loads(x) for x in cachep.read_text(encoding="utf-8").splitlines() if x.strip()]))
# 批量失败自动降级逐张
cachep.write_text("", encoding="utf-8")
fp5 = FakePool("bad-batch"); av.make_pool = lambda a, cfg=None: fp5
av.do_annotate(mk_args())
check("批量请求失败自动降级逐张（不丢任务）", fp5.n_batch >= 1 and fp5.n_caption == 6)
check("降级后记录无 batch 标记",
      all(not r.get("batch") for r in [json.loads(x) for x in cachep.read_text(encoding="utf-8").splitlines() if x.strip()]))

# 安全退出（L1）：中途收到 console:2 → ShutdownRequested → script_guard 收尾 + 退出码
cachep.write_text("", encoding="utf-8")
fp6 = FakePool(); fp6.stop_at = 2; av.make_pool = lambda a, cfg=None: fp6
exit_code = None
try:
    with ge.script_guard():
        av.do_annotate(mk_args(batch_size=3, no_batch_request=True))
except SystemExit as e:
    exit_code = e.code
check("中断走 L1 且透传退出码 145", exit_code == 145)
remain = [json.loads(x) for x in cachep.read_text(encoding="utf-8").splitlines() if x.strip()]
check("中断后缓存全部为完整 JSON 行（无半行）", len(remain) == len([x for x in cachep.read_text(encoding="utf-8").splitlines() if x.strip()]))
check("中断后已推理成果已落盘", len(remain) >= 1 and all(r["status"] == "ok" for r in remain))
rep = json.loads((cachep.parent / "vlm_report.json").read_text(encoding="utf-8"))
check("收尾钩子写出 interrupted=true 报告", rep["interrupted"] is True)
av.pick_assets, av.make_pool, av.load_cache, av.CACHE_DIR = orig

print("=== 6. 前端 / 路由 / 配置静态契约 ===")
html = (ROOT / "static/admin.html").read_text(encoding="utf-8")
import re  # noqa: E402
opts = [int(x) for x in re.findall(r'<option value="(\d+)"[^>]*>\d+</option>', html)]
want = [200, 500] + list(range(1000, 10001, 500))
check("召回挡位 = 200,500,1000..10000(步长500)", [o for o in opts if o in want] == want
      and max(opts) == 10000)
check("分页器含首页/尾页按钮", "首页</button>" in html and "尾页</button>" in html)
check("buildPager 有快捷键提示", "快捷键 ←/→ 翻页 · Home/End 首尾页" in html)
check("PAGE_NAV 覆盖 4 个页面", all(f"{k}:{{go:" in html for k in
                                      ("search", "assets", "suggestions", "persons")))
check("快捷键按键映射完整", all(k in html for k in
                                 ("e.key==='PageUp'", "e.key==='PageDown'", "e.key==='Home'",
                                  "e.key==='End'", "absolute==='first'", "absolute==='last'")))
check("查看器/播放器打开时不抢快捷键", "viewerOpen" in html and "segment-player').classList" in html)
check("智能搜索请求透传 LLM 选择",
      "reqBody.llm_provider=lp.value" in html and "reqBody.llm_model=lm.value" in html)
check("LLM 配置 tab 与面板存在", 'id="tab-llm"' in html and 'id="panel-llm"' in html)
check("引入 llm-config.js", '<script src="/static/llm-config.js"></script>' in html)
js = (ROOT / "static/llm-config.js").read_text(encoding="utf-8")
for fn in ("initLlmConfig", "refreshLlmStatus", "saveLlmConfig", "refreshLlmModels",
           "refreshSearchLlmModels", "onSearchLlmProviderChange", "testLlmSelection",
           "startLlmService", "stopLlmService", "pullLlmModel", "addLlmProvider",
           "removeLlmProvider", "onLlmProviderChange"):
    check(f"llm-config.js 提供 {fn}", ("window." + fn) in js)
check("配置页覆盖自动/手动接管与路径配置",
      all(x in js for x in ("llm-auto-takeover", "llm-exe-", "collectLocal", "llm-lc-mmproj")))
check("配置页与 CLI 共用 llm_config.json（后端路径）",
      "/api/admin/llm/config" in js and "/api/admin/llm/detect" in js)
dsl = (ROOT / "app/modules/search/dsl.py").read_text(encoding="utf-8")
check("DSL top_k 上限放开到 10000", "le=10000" in dsl)
conf = (ROOT / "app/core/config.py").read_text(encoding="utf-8")
check("每通道上限 ≥10000", "top_k_per_channel: int = 10000" in conf)
rt = (ROOT / "app/modules/admin/llm_router.py").read_text(encoding="utf-8")
for ep in ('/providers', '/config', '/config/provider', '/detect', '/models',
           '/service/start', '/service/stop', '/service/autotakeover', '/pull', '/apply',
           '/test', '/status'):
    check(f"LLM API 端点 {ep}", f'"{ep}"' in rt or f"'{ep}'" in rt)
sr = (ROOT / "app/modules/search/router.py").read_text(encoding="utf-8")
check("smart_search 支持 llm_provider/model/base_url",
      all(x in sr for x in ("llm_provider", "llm_model", "llm_base_url", "cognitive_for")))
main = (ROOT / "app/main.py").read_text(encoding="utf-8")
check("main.py 挂载 LLM 路由 + 关闭回收",
      "llm_admin_router" in main and "shutdown_managed_services" in main)
ex = (ROOT / "scripts/annotate_vlm_ex.py").read_text(encoding="utf-8")
check("annotate_vlm_ex 为兼容薄壳且透传参数",
      "annotate_vlm.main()" in ex and len(ex.splitlines()) < 60)
sw = (ROOT / "scripts/sweep.bat").read_text(encoding="utf-8")
check("sweep 8 步完整且标注显式 --batch-size 1",
      all(f"{i}/8" in sw for i in range(9)) and "--batch-size 1" in sw)
check("sweep 中断退出码透传仍在", "if errorlevel 130" in sw and "exit /b %STOPCODE%" in sw)

print("\n=== 汇总 ===")
print(f"通过 {len(OK)} / 失败 {len(FAIL)}")
if FAIL:
    print("失败项:", FAIL)
sys.exit(1 if FAIL else 0)
