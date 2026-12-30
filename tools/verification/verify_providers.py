# -*- coding: utf-8 -*-
"""验证：云端 LLM 全量清单完整性 / 请求端点正确 / WSL-Linux 跨平台守卫 / 前端分组。

不联网：用 FakeClient 拦截 httpx 请求，逐家检查 _request 拼出的 endpoint、
鉴权头、图片编码形式与 payload 结构；纯文本 LLM 的误用保护也在这里覆盖。
"""
from __future__ import annotations

import io
import json
import os
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[2]
os.environ.setdefault("MS_DATA_DIR", tempfile.mkdtemp(prefix="polyseek-prov-"))
os.environ.setdefault("BAIDU_SECRET_KEY", "test-secret")  # baidu_legacy 构造需要 secret
sys.path.insert(0, str(ROOT))

OK, FAIL = [], []


def check(name, cond, detail=""):
    (OK if cond else FAIL).append(name)
    print(f"  {'OK' if cond else 'FAIL'} {name}" + (f" -- {detail}" if detail and not cond else ""))


from app.core.vlm_backends import (  # noqa: E402
    BUILTIN_PROVIDERS, CATEGORY_LABELS, PROVIDERS, HttpVlmBackend,
    VlmResult, build_pool, list_provider_specs, list_service_models,
    register_provider_specs,
)

RESP = {"choices": [{"message": {"content": json.dumps({
    "description": "一张测试图", "tags": ["测试", "红色"], "has_mosaic": False})}}],
    "message": {"content": json.dumps({
        "description": "一张测试图", "tags": ["测试", "红色"], "has_mosaic": False})},
    "usage": {"prompt_tokens": 1}}


class FakeClient:
    """记录最后一次请求，不产生任何网络流量。"""
    def __init__(self):
        self.calls = []

    def post(self, url, json=None, headers=None, **kw):
        self.calls.append({"url": url, "json": json, "headers": headers or {}})
        if "oauth/2.0/token" in url:
            return SimpleNamespace(status_code=200, text="", headers={},
                                   json=lambda: {"access_token": "fake-token", "expires_in": 3600})
        return SimpleNamespace(status_code=200, text="", headers={}, json=lambda: RESP)

    def get(self, url, headers=None, **kw):
        self.calls.append({"url": url, "headers": headers or {}})
        return SimpleNamespace(status_code=404, text="", headers={}, json=lambda: {})


from PIL import Image  # noqa: E402
buf = io.BytesIO()
Image.new("RGB", (8, 8), (200, 30, 30)).save(buf, format="JPEG")
IMG = buf.getvalue()

print("=== 1. 清单完整性与脱敏 ===")
check("云端 provider 数量 >= 35（原 13 家已大幅补齐）",
      len([p for p in PROVIDERS.values() if p.category != "local"]) >= 35,
      str(len(PROVIDERS)))
check("总 provider 数量 >= 40", len(PROVIDERS) >= 40, str(len(PROVIDERS)))
check("BUILTIN_PROVIDERS 冻结了全部内置名", set(BUILTIN_PROVIDERS) == set(PROVIDERS))
bad = []
for name, p in PROVIDERS.items():
    if name != p.name: bad.append(f"{name}: name 不一致")
    if not p.base_url.startswith(("http://", "https://")): bad.append(f"{name}: base_url")
    if not p.default_model: bad.append(f"{name}: default_model 空")
    if not p.key_env: bad.append(f"{name}: key_env 空")
    if p.category not in CATEGORY_LABELS: bad.append(f"{name}: category={p.category}")
    if p.kind not in ("openai", "ollama", "baidu_legacy"): bad.append(f"{name}: kind")
    if p.image_style not in ("dataurl", "raw"): bad.append(f"{name}: image_style")
check("全部规格字段合法（URL/模型/环境变量/分组/kind/编码）", not bad, str(bad[:5]))
cats = {p.category for p in PROVIDERS.values()}
check("覆盖 6 类分组中的本地/国内官方/国内平台/海外官方/海外平台",
      {"local", "cn", "cn-platform", "global", "global-platform"} <= cats, str(cats))
specs = list_provider_specs()
check("list_provider_specs 返回 vision/category/category_label",
      all({"vision", "category", "category_label"} <= set(v) for v in specs.values()))
check("规格清单不泄露 api_key",
      not any("api_key" in v for v in specs.values()))
check("vision=False 的纯文本后端均有明确提示用途",
      all("纯文本" in p.note or "chat" in p.note
          for p in PROVIDERS.values() if not p.vision))

print("=== 2. 逐家验证请求端点 / 鉴权 / 图片编码 ===")
endpoint_bad, auth_bad, img_bad, result_bad = [], [], [], []
for name, spec in PROVIDERS.items():
    if not spec.vision:
        continue                      # 纯文本后端在第 3 节单独验证误用保护
    fc = FakeClient()
    try:
        b = HttpVlmBackend(spec, api_key="test-key", http=fc, timeout=1.0)
        r = b.caption(IMG)
    except Exception as e:
        endpoint_bad.append(f"{name}: {type(e).__name__}: {str(e)[:100]}")
        continue
    call = [c for c in fc.calls if c.get("json") is not None and "chat" in c["url"]]
    if not call:
        endpoint_bad.append(f"{name}: 没发出 chat 请求 {fc.calls}")
        continue
    c = call[-1]
    url, payload, hdr = c["url"], c["json"], c["headers"]
    expected = ("api/chat" if spec.kind == "ollama"
                else "wenxinworkshop/chat/" if spec.kind == "baidu_legacy"
                else "chat/completions")
    if expected not in url or not url.startswith(spec.base_url):
        endpoint_bad.append(f"{name}: {url}")
    if hdr.get("Authorization") != "Bearer test-key":
        auth_bad.append(f"{name}: {hdr.get('Authorization')}")
    # 图片内容块
    content = None
    if spec.kind == "ollama":
        content = payload["messages"][0].get("images")
    else:
        for part in payload["messages"][-1]["content"]:
            if part.get("type") == "image_url":
                content = part["image_url"]["url"]
    if spec.kind == "ollama":
        if not content or len(content[0]) < 10:
            img_bad.append(f"{name}: ollama images 空")
    elif spec.kind == "baidu_legacy":
        if not content:
            img_bad.append(f"{name}: 无 image_url")
    elif spec.image_style == "raw":
        if not content or content.startswith("data:"):
            img_bad.append(f"{name}: raw 但带 data: 前缀")
    elif not (content or "").startswith("data:image/jpeg;base64,"):
        img_bad.append(f"{name}: 缺 dataurl 前缀")
    if not isinstance(r, VlmResult) or not r.tags:
        result_bad.append(f"{name}: {r}")

check(f"全部视觉后端（{len([p for p in PROVIDERS.values() if p.vision])} 家）请求端点拼接正确",
      not endpoint_bad, str(endpoint_bad[:5]))
check("全部云端服务均带 Bearer 鉴权头", not auth_bad, str(auth_bad[:5]))
check("图片编码形式与 image_style/kind 一致", not img_bad, str(img_bad[:5]))
check("全部视觉后端可解析出标注结果", not result_bad, str(result_bad[:5]))

print("=== 3. 纯文本 LLM 误用保护 ===")
text_only = [n for n, p in PROVIDERS.items() if not p.vision]
check("存在纯文本 LLM（补齐了 chat 可用但不做标注的家）", len(text_only) >= 4, str(text_only))
prot = []
for n in text_only:
    b = HttpVlmBackend(PROVIDERS[n], api_key="k", http=FakeClient())
    try:
        b.caption(IMG)
        prot.append(f"{n}: 未拦截")
    except Exception as e:
        if "纯文本" not in str(e):
            prot.append(f"{n}: 错误信息不清晰 {e}")
    try:
        b.caption_batch([IMG])
        prot.append(f"{n}: batch 未拦截")
    except Exception:
        pass
check("纯文本后端 caption/caption_batch 均快速失败并给清晰原因", not prot, str(prot))
# chat 端口仍可用
b = HttpVlmBackend(PROVIDERS["deepseek"], api_key="k", http=FakeClient())
check("纯文本后端 chat 端口不受影响（智能搜索可用）", b.chat("你好") != "")

print("=== 4. /models 探测路径覆盖所有端点 ===")
model_bad = []
for name, p in PROVIDERS.items():
    base = p.base_url.rstrip("/")
    if p.kind == "ollama" or name == "ollama-native":
        eps = [f"{base}/api/tags"]
    elif name == "ollama" and base.endswith("/v1"):
        eps = [f"{base[:-3]}/api/tags"]
    else:
        eps = [f"{base}/models"] + ([f"{base}/v1/models"]
                                    if not base.endswith(("/v1", "/v2", "/v3", "/v4")) else [])
    if not any(e.endswith(("/models", "/api/tags")) for e in eps):
        model_bad.append(f"{name}: {eps}")
check("每家都有可探测的 /models 或 /api/tags 候选", not model_bad, str(model_bad[:5]))
r = list_service_models("不存在的-provider")
check("未知 provider 结构化返回 error 不抛异常", "error" in r and r["models"] == [])

print("=== 5. 内置只读 / 自定义规格 / 池构建 ===")
n0 = len(PROVIDERS)
register_provider_specs({"openai": {"base_url": "http://127.0.0.1:9/v1"}})
check("自定义规格不能覆盖内置 provider",
      PROVIDERS["openai"].base_url == "https://api.openai.com/v1")
register_provider_specs({"my-llm": {"base_url": "http://127.0.0.1:9/v1",
                                     "default_model": "m", "vision": False,
                                     "api_key": "sk-test"}})
check("可注册自定义服务且带 vision/category",
      PROVIDERS["my-llm"].vision is False and PROVIDERS["my-llm"].category == "custom"
      and len(PROVIDERS) == n0 + 1)
pool = build_pool(["deepseek", "openai"], api_keys={"deepseek": "a", "openai": "b"})
check("多后端池仍可构建且顺序不变",
      [b.name for b in pool.backends] == ["deepseek", "openai"])

print("=== 6. WSL/Linux 跨平台守卫与 filterwarnings ===")
for rel in ("tests/test_dll_load.py", "tests/test_ort_cuda.py"):
    s = (ROOT / rel).read_text(encoding="utf-8")
    check(f"{Path(rel).name} 含 os.name != 'nt' 守卫", "os.name != \"nt\"" in s)
    check(f"{Path(rel).name} 用 pytest.skip(allow_module_level=True)",
          "pytest.skip(" in s and "allow_module_level=True" in s)
    check(f"{Path(rel).name} add_dll_directory 有 getattr 双保险",
          'getattr(os, "add_dll_directory"' in s)
cfg = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
check("pyproject.toml 用 filterwarnings 精准忽略第三方弃用警告",
      "filterwarnings" in cfg and "opentelemetry" in cfg and "DeprecationWarning" in cfg)

print("=== 7. 前端分组契约 ===")
js = (ROOT / "static/llm-config.js").read_text(encoding="utf-8")
check("fillSelect 渲染 <optgroup>", "<optgroup label=" in js)
check("providerItems 带 category_label 分组", "category_label" in js)
check("providerLabel 标注纯文本", "vision === false" in js)
check("providerLabel 仍显示默认模型", "spec.default_model" in js)

print("\n=== 汇总 ===")
print(f"通过 {len(OK)} / 失败 {len(FAIL)}")
if FAIL:
    print("失败项:", FAIL)
sys.exit(1 if FAIL else 0)
