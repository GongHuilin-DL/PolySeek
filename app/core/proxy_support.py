# app/core/proxy_support.py
"""HTTP(S)/SOCKS 代理统一解析（云端 LLM 可达性）。

所有 httpx 客户端的构造参数由这里集中产出，避免「配置页设了代理、CLI 没设、
模型列举/连通性测试/拉取模型各走各的」导致国外云端 LLM 时通时不通。

优先级（高 → 低）：
  1. 该 provider 的显式代理：proxies[provider] 或自定义规格的 proxy 字段
  2. 免代理：no_proxy 命中、或 base_url 指向 loopback 本地服务
  3. 全局配置 proxy
  4. 环境变量 HTTPS_PROXY / HTTP_PROXY / ALL_PROXY（NO_PROXY 同时生效）
  5. 无代理

关键设计：
  * 拿到结果后一律 trust_env=False，由本模块完全接管代理决策。否则 httpx 会在
    显式 proxy 之外再读环境变量，导致「本地 ollama 被全局代理劫持」或
    「配置页关掉代理却仍被环境代理接管」这类难以排查的问题。
  * 代理串可带账号密码（http://user:pass@host:port）；sanitize/状态栏一律
    经 mask_proxy() 后再展示，绝不把密码回显到前端或日志。
  * socks5:// 需要 httpx[socks]（pip install "httpx[socks]"），构造失败时
    由调用方给出可读错误，不抛到业务层。
"""
from __future__ import annotations

import os
import re
from urllib.parse import urlsplit

_ENV_PROXY_KEYS = ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy",
                   "ALL_PROXY", "all_proxy")
_ENV_NO_PROXY_KEYS = ("NO_PROXY", "no_proxy")
_SCHEMES = ("http://", "https://", "socks5://", "socks5h://", "socks4://", "socks4a://")
_LOOPBACK = {"localhost", "127.0.0.1", "::1", "[::1]", "0.0.0.0"}


def normalize_proxy(v) -> str:
    """归一化：去空白、无 scheme 时补 http://；空值返回空串。"""
    s = str(v or "").strip()
    if not s:
        return ""
    if not s.lower().startswith(_SCHEMES):
        s = "http://" + s
    return s.rstrip("/") if s.lower().startswith(("http://", "https://")) else s


def mask_proxy(v) -> str:
    """脱敏：http://user:pass@host:port → http://user:***@host:port。"""
    s = str(v or "")
    if not s:
        return ""
    try:
        p = urlsplit(s)
        if p.username:
            host = p.hostname or ""
            if p.port:
                host += f":{p.port}"
            return f"{p.scheme}://{p.username}:***@{host}{p.path}"
    except Exception:
        pass
    return re.sub(r"//([^:/@]+):[^@]*@", r"//\1:***@", s)


def mask_any(v) -> str:
    """给 sanitize_config 用：只有非空才返回 *** 形态的掩码串（保留可辨识度）。"""
    return mask_proxy(v)


def host_of(base_url: str) -> str:
    try:
        return (urlsplit(str(base_url or "")).hostname or "").lower()
    except Exception:
        return ""


def is_loopback(base_url: str) -> bool:
    return host_of(base_url) in _LOOPBACK


def in_no_proxy(base_url: str, no_proxy: str | None = None) -> bool:
    """NO_PROXY 语义：逗号分隔；支持 *、.example.com、host:port、精确 host。"""
    spec = str(no_proxy if no_proxy is not None else env_no_proxy() or "").strip()
    if not spec or spec == "*":
        return bool(spec)
    host = host_of(base_url)
    if not host:
        return False
    for item in (x.strip().lower() for x in spec.split(",")):
        if not item:
            continue
        if item == "*":
            return True
        bare = item.lstrip(".")
        if ":" in bare:            # host:port 形式忽略端口
            bare = bare.rsplit(":", 1)[0]
        if host == bare or host.endswith("." + bare) or bare.endswith(host):
            return True
    return False


def env_proxy() -> str:
    for k in _ENV_PROXY_KEYS:
        v = os.getenv(k, "").strip()
        if v:
            return normalize_proxy(v)
    return ""


def env_no_proxy() -> str:
    for k in _ENV_NO_PROXY_KEYS:
        v = os.getenv(k, "").strip()
        if v:
            return v
    return ""


def resolve_proxy(provider: str = "", base_url: str = "", *,
                  proxy: str | None = None, proxies: dict | None = None,
                  no_proxy: str | None = None, spec_proxy: str = "") -> tuple[str, str]:
    """返回 (代理 URL 或空串, 来源说明)。绝不抛异常。

    provider 级显式代理 > 免代理(no_proxy/本地) > 全局 proxy > 环境变量 > 无。
    """
    per = normalize_proxy((proxies or {}).get(provider) or spec_proxy)
    if per:
        return per, f"provider:{provider}"
    np = str(no_proxy if no_proxy is not None else (env_no_proxy() or ""))
    if in_no_proxy(base_url, np):
        return "", "no_proxy"
    if is_loopback(base_url):
        return "", "loopback"       # 本地 ollama / llama.cpp 默认不走代理
    g = normalize_proxy(proxy)
    if g:
        return g, "config:proxy"
    e = env_proxy()
    if e:
        return e, "env"
    return "", "none"


def client_kwargs(proxy_url: str | None = None) -> dict:
    """给 httpx.Client / httpx.get / httpx.stream 的统一关键字。"""
    return {"proxy": normalize_proxy(proxy_url) or None, "trust_env": False}


def describe(provider: str, base_url: str, resolved: tuple[str, str]) -> str:
    """状态栏用：只显示脱敏后的代理与来源。"""
    url, src = resolved
    return f"{provider}: {mask_proxy(url) or '直连'} ({src})"
