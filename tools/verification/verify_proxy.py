# -*- coding: utf-8 -*-
"""验证：海外云端 LLM 的代理支持（配置 / CLI / 池分组 / 脱敏 / 免代理 / 回退）。

不联网：用真实配置模块 + 真实 httpx.Client 构造（只建连接池不发请求）+
打桩 httpx.get 记录参数，覆盖从前端契约到 build_pool 分组的全链路。
"""
from __future__ import annotations

import importlib.util
import json
import os
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[2]
TMP = Path(tempfile.mkdtemp(prefix="polyseek-proxy-"))
os.environ["MS_DATA_DIR"] = str(TMP)
for k in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy",
          "ALL_PROXY", "all_proxy", "NO_PROXY", "no_proxy",
          "VLM_PROXY", "VLM_PROXIES", "VLM_NO_PROXY"):
    os.environ.pop(k, None)
sys.path.insert(0, str(ROOT))

OK, FAIL = [], []


def check(name, cond, detail=""):
    (OK if cond else FAIL).append(name)
    print(f"  {'OK' if cond else 'FAIL'} {name}" + (f" -- {detail}" if detail and not cond else ""))


from app.core import llm_manager as lm  # noqa: E402
from app.core import proxy_support as ps  # noqa: E402
from app.core import vlm_backends as vb  # noqa: E402

print("=== 1. 归一化 / 脱敏 / NO_PROXY 语义 ===")
check("裸地址补 http://", ps.normalize_proxy("127.0.0.1:7890") == "http://127.0.0.1:7890")
check("已有 scheme 保留", ps.normalize_proxy("socks5://u:p@h:1080") == "socks5://u:p@h:1080")
check("空值归一为空", ps.normalize_proxy(None) == "" and ps.normalize_proxy("  ") == "")
check("账号密码被掩码", ps.mask_proxy("http://user:secret@proxy.example.com:8080")
      == "http://user:***@proxy.example.com:8080")
check("无凭据代理不被破坏", ps.mask_proxy("http://127.0.0.1:7890") == "http://127.0.0.1:7890")
check("掩码后不含密码", "secret" not in ps.mask_proxy("http://user:secret@h:1"))
check("loopback 判定", ps.is_loopback("http://127.0.0.1:11434/v1")
      and ps.is_loopback("http://localhost:8080") and not ps.is_loopback("https://api.openai.com"))
check("NO_PROXY 精确/后缀/通配",
      ps.in_no_proxy("https://api.internal.example.com/v1", "localhost,.internal.example.com")
      and ps.in_no_proxy("http://127.0.0.1:11434", "127.0.0.1")
      and ps.in_no_proxy("https://anything.com", "*")
      and not ps.in_no_proxy("https://api.openai.com/v1", "localhost,.example.org"))

print("=== 2. 优先级与环境变量 ===")
os.environ["HTTPS_PROXY"] = "http://env-proxy:3128"
check("env 代理被读取且归一", ps.env_proxy() == "http://env-proxy:3128")
r = ps.resolve_proxy("openai", "https://api.openai.com/v1")
check("无配置时回落 env", r == ("http://env-proxy:3128", "env"), str(r))
r = ps.resolve_proxy("openai", "https://api.openai.com/v1", proxy="http://cfg:8080")
check("全局配置优先于 env", r == ("http://cfg:8080", "config:proxy"), str(r))
r = ps.resolve_proxy("openai", "https://api.openai.com/v1", proxy="http://cfg:8080",
                     proxies={"openai": "http://per:9999"})
check("provider 级覆盖全局", r == ("http://per:9999", "provider:openai"), str(r))
r = ps.resolve_proxy("openai", "https://api.openai.com/v1", proxy="http://cfg:8080",
                     no_proxy="api.openai.com")
check("no_proxy 命中即直连", r == ("", "no_proxy"), str(r))
r = ps.resolve_proxy("openai", "https://api.openai.com/v1", proxy="http://cfg:8080",
                     proxies={"openai": "http://per:9999"}, no_proxy="api.openai.com")
check("provider 显式代理优先于 no_proxy", r == ("http://per:9999", "provider:openai"), str(r))
r = ps.resolve_proxy("ollama-native", "http://127.0.0.1:11434", proxy="http://cfg:8080")
check("本地服务恒免代理（防全局代理劫持）", r == ("", "loopback"), str(r))
os.environ["NO_PROXY"] = "api.openai.com"
r = ps.resolve_proxy("openai", "https://api.openai.com/v1", proxy="http://cfg:8080")
check("env NO_PROXY 生效", r == ("", "no_proxy"), str(r))
os.environ.pop("NO_PROXY")
kw = ps.client_kwargs("http://cfg:8080")
check("client_kwargs 显式代理 + trust_env=False",
      kw == {"proxy": "http://cfg:8080", "trust_env": False}, str(kw))
check("client_kwargs 无代理 = 直连且不受 env 干扰",
      ps.client_kwargs(None) == {"proxy": None, "trust_env": False})
os.environ.pop("HTTPS_PROXY")
check("env 清空后无代理", ps.resolve_proxy("openai", "https://api.openai.com/v1") == ("", "none"))

print("=== 3. 自定义规格的专属代理 / 脱敏清单 ===")
names = vb.register_provider_specs({"my-oversea": {
    "base_url": "https://gw.example.com/v1", "default_model": "model-x",
    "kind": "openai", "api_key": "sk-secret",
    "proxy": "socks5://u:pw@proxy.example.com:1080"}})
check("自定义规格注册成功", names == ["my-oversea"])
check("规格持有归一化代理", vb.PROVIDERS["my-oversea"].proxy == "socks5://u:pw@proxy.example.com:1080")
spec_list = vb.list_provider_specs()
check("清单含 has_proxy 且脱敏", spec_list["my-oversea"]["has_proxy"] is True
      and "pw@" not in json.dumps(spec_list["my-oversea"])
      and "***" in spec_list["my-oversea"]["proxy"], str(spec_list["my-oversea"]))
check("清单不泄露 api_key", "sk-secret" not in json.dumps(spec_list))
r = ps.resolve_proxy("my-oversea", "https://gw.example.com/v1",
                     spec_proxy=vb.PROVIDERS["my-oversea"].proxy)
check("spec_proxy 作为 provider 级生效", r[1] == "provider:my-oversea", str(r))
check("内置 provider 仍受保护",
      vb.register_provider_specs({"ollama": {"base_url": "http://evil"}}) == [])

print("=== 4. 配置读写 / 脱敏 / 掩码保持 ===")
check("DEFAULT_CONFIG 含 3 个代理键",
      {"proxy", "proxies", "no_proxy"} <= set(lm.DEFAULT_CONFIG))
cfg = lm.load_config()
check("load_config 合并出代理键", all(k in cfg for k in ("proxy", "proxies", "no_proxy")))
saved = lm.save_config({"proxy": "http://user:pw@cfg-proxy:8080",
                        "proxies": {"openai": "socks5://u:p@socks:1080"},
                        "no_proxy": "localhost,.internal"})
check("sanitize_config 掩码全局代理", "pw@" not in saved["proxy"] and "***" in saved["proxy"], saved["proxy"])
check("sanitize_config 掩码 provider 级代理",
      "p@" not in saved["proxies"]["openai"] and "***" in saved["proxies"]["openai"])
raw = json.loads(lm.config_path().read_text(encoding="utf-8"))
check("落盘保留真实凭据（供运行时使用）", "user:pw@" in raw["proxy"])
check("归一化写入", raw["proxies"]["openai"].startswith("socks5://"))
# 页面回传脱敏视图：值含 *** → 保持原值，绝不把 *** 写进真实配置
again = lm.save_config({"proxy": saved["proxy"], "proxies": saved["proxies"],
                        "provider_specs": saved["provider_specs"]})
raw2 = json.loads(lm.config_path().read_text(encoding="utf-8"))
check("页面回传脱敏视图不覆盖真实代理", raw2["proxy"] == raw["proxy"]
      and raw2["proxies"] == raw["proxies"], str(raw2["proxy"]))
check("proxy_settings 返回配置三元组",
      set(lm.proxy_settings(raw2)) == {"proxy", "proxies", "no_proxy"})
check("proxy_for 用配置解析", lm.proxy_for(raw2, "openai", "https://api.openai.com/v1")
      == "socks5://u:p@socks:1080")
check("proxy_for 本地服务直连", lm.proxy_for(raw2, "ollama-native", "http://127.0.0.1:11434") == "")
st = lm.proxy_status(raw2)
check("proxy_status 全字段脱敏",
      "pw@" not in json.dumps(st) and "p@" not in json.dumps(st) and st["effective"], str(st))

print("=== 5. build_pool 按代理分组 ===")
os.environ["OPENAI_API_KEY"] = "k-openai"
os.environ["ANTHROPIC_API_KEY"] = "k-anthropic"
pool = vb.build_pool(["ollama-native", "openai", "anthropic"],
                     proxies={"openai": "http://p1:8080", "anthropic": "http://p1:8080"},
                     proxy="http://global:3128")
by_label = {b.name: b for b in pool.backends}
check("三个后端全部构建（含本地）", len(by_label) == 3, str(list(by_label)))
h_local = by_label["ollama-native"]._http
h_o = by_label["openai"]._http
h_a = by_label["anthropic"]._http
check("本地服务 client 无代理 mount", not h_local._mounts, str(h_local._mounts))
check("云端 client 有代理 mount", bool(h_o._mounts) and bool(h_a._mounts))
check("相同代理串共享连接池（不浪费连接）", h_o is h_a)
check("不同代理串互不串味", h_local is not h_o)
check("backend 记录归一化代理", by_label["openai"].proxy == "http://p1:8080")
for b in pool.backends:
    b._http.close()
# 全局代理：所有非本地云端走同一个
pool2 = vb.build_pool(["openai", "anthropic"], proxy="http://global:3128")
check("全局代理下云后端共享 client", pool2.backends[0]._http is pool2.backends[1]._http)
check("全局代理 mount 生效", bool(pool2.backends[0]._http._mounts))
for b in pool2.backends:
    b._http.close()
# 非法代理构造失败时可读跳过；VlmPool([]) 沿用既有的「没有可用后端」，
# 上层 llm_manager.get_pool_for / test_chat 已有 except → 默认池/可读错误兜底。
try:
    vb.build_pool(["openai"], proxy="socks5://127.0.0.1:1080")
    socks_ok = False
except vb.BackendFatal as e:
    socks_ok = "没有可用后端" in str(e)
check("socks5 缺依赖时可读失败（上层可回退默认池）", socks_ok)
check("get_pool_for / test_chat 有异常兜底",
      "except Exception:" in (ROOT / "app/core/llm_manager.py").read_text(encoding="utf-8"))

print("=== 6. /models、/pull 等辅助 httpx 调用透传代理 ===")
orig_get = vb.httpx.get
calls = []
vb.httpx.get = lambda url, **kw: (calls.append((url, kw)) or
                                  SimpleNamespace(status_code=200, text="", headers={},
                                                  json=lambda: {"data": [{"id": "gpt-4o-mini"}]}))
r = vb.list_service_models("openai", base_url="https://api.openai.com/v1",
                           api_key="k", proxy="http://p1:8080")
check("list_service_models 走代理", r.get("models") == ["gpt-4o-mini"]
      and calls[0][1].get("proxy") == "http://p1:8080", str(calls))
check("辅助调用也 trust_env=False", calls[0][1].get("trust_env") is False)
vb.httpx.get = orig_get

print("=== 7. CLI / API / 前端契约 ===")
av_src = (ROOT / "scripts/annotate_vlm.py").read_text(encoding="utf-8")
check("CLI 增加 --proxy / --no-proxy",
      '"--proxy"' in av_src and '"--no-proxy"' in av_src)
check("CLI 支持 VLM_PROXY / VLM_PROXIES / VLM_NO_PROXY",
      all(x in av_src for x in ("VLM_PROXY", "VLM_PROXIES", "VLM_NO_PROXY")))
check("make_pool 透传代理三元组",
      all(x in av_src for x in ("proxy=cfg[\"proxy\"]", "proxies=cfg[\"proxies\"]",
                                "no_proxy=cfg[\"no_proxy\"]")))
check("日志打印脱敏代理", "ps.mask_proxy" in av_src)
router_src = (ROOT / "app/modules/admin/llm_router.py").read_text(encoding="utf-8")
check("ConfigPatch 含 3 个代理字段",
      all(x in router_src for x in ("proxy: str | None", "proxies: dict | None",
                                    "no_proxy: str | None")))
check("ProviderSpecIn 含 proxy", "proxy: str | None = None" in router_src)
check("/models 透传 proxy", "proxy=lm.proxy_for" in router_src)
check("/status 返回代理摘要", '"proxy": lm.proxy_status()' in router_src)
html = (ROOT / "static/admin.html").read_text(encoding="utf-8")
check("配置页新增代理卡片与输入框",
      all(x in html for x in ('id="llm-proxy"', 'id="llm-no-proxy"',
                              'id="llm-new-proxy"', "④ 代理与网络")))
js = (ROOT / "static/llm-config.js").read_text(encoding="utf-8")
check("保存配置携带 proxy / no_proxy", "proxy: ($('llm-proxy')" in js
      and "no_proxy: ($('llm-no-proxy')" in js)
check("注册自定义服务携带专属代理", "proxy: ($('llm-new-proxy')" in js)
check("表单回填代理字段", "cfgCache.proxy" in js and "cfgCache.no_proxy" in js)
check("状态栏显示代理", "st.proxy.effective" in js)

print("=== 8. 存量行为等价（未配代理时） ===")
os.environ.pop("HTTPS_PROXY", None)
lm.save_config({"proxy": "", "proxies": {"openai": ""}, "no_proxy": ""})
check("无代理时 resolve 为 none",
      ps.resolve_proxy("openai", "https://api.openai.com/v1", **lm.proxy_settings())[0] == "")
check("无代理时 client_kwargs 仍是直连", ps.client_kwargs(None)["proxy"] is None)
check("test_chat / 配置化池调用带 proxy_settings",
      "**proxy_settings(cfg)" in (ROOT / "app/core/llm_manager.py").read_text(encoding="utf-8"))

print("\n=== 汇总 ===")
print(f"通过 {len(OK)} / 失败 {len(FAIL)}")
if FAIL:
    print("失败项:", FAIL)
sys.exit(1 if FAIL else 0)
