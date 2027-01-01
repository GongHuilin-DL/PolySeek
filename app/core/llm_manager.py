# app/core/llm_manager.py
"""LLM 服务统一管理：配置持久化、自定义 provider、本地服务检测/接管、模型管理、热切换。

Web 的「LLM 配置」页与 CLI 标注脚本共用同一份配置：
    MS_DATA_DIR/llm_config.json

设计约束：
  * 全部为新增能力，既有 build_pool / VlmPool / CognitiveService 端口一字不改；
  * 服务启停只用固定命令模板 + 参数列表（绝不 shell=True），exe 路径需真实存在；
  * 启停的进程由本模块登记，FastAPI lifespan 关闭时统一优雅回收；
  * 任何检测/列举失败都返回 error 字段，不抛异常、不影响既有功能。
"""
from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
import threading
import time
from pathlib import Path

import httpx

from app.core import proxy_support as ps
from app.core.config import settings
from app.core.vlm_backends import (
    BUILTIN_PROVIDERS, PROVIDERS, build_pool, register_provider_specs,
)

DEFAULT_CONFIG: dict = {
    "default_provider": "",          # 空 = 沿用 VLM_PROVIDERS 环境变量 / ollama
    "default_model": "",
    "default_base_url": "",
    "providers": [],                 # 参与 LLM Pool 的 provider（多后端故障转移）
    "models": {},                    # provider -> model
    "base_urls": {},                 # provider -> base_url
    "api_keys": {},                  # provider -> key（本机数据目录内；页面回显脱敏）
    "proxy": "",                     # 全局代理（http/https/socks5），留空则用环境变量
    "proxies": {},                   # provider -> 代理（覆盖全局；含账号密码时页面脱敏）
    "no_proxy": "",                  # 逗号分隔的不走代理主机；本地 loopback 恒免代理
    "provider_specs": {},            # 自定义服务规格
    "auto_takeover": False,          # True = 启动时自动探测并可自动拉起本地服务
    "local": {                       # 手动/自动接管所需的可执行文件路径与启动参数
        "ollama": {"exe": "", "port": 11434, "args": ""},
        "llamacpp": {"exe": "", "model": "", "mmproj": "", "port": 8080, "args": ""},
    },
}

_LOCK = threading.Lock()
_MANAGED: dict = {}                  # kind -> {"proc", "log", "started_at", "cmd"}
_POOL_CACHE: dict = {}               # (provider, model, base_url) -> VlmPool


# ================= 配置读写 =================
def config_path() -> Path:
    return settings.data_dir / "llm_config.json"


def load_config() -> dict:
    """合并默认值；文件缺失/损坏时返回默认配置（fail-safe，不报错）。"""
    cfg = json.loads(json.dumps(DEFAULT_CONFIG))
    try:
        p = config_path()
        if p.exists():
            d = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(d, dict):
                for k, v in d.items():
                    if k == "local" and isinstance(v, dict):
                        for kind, sub in v.items():
                            if isinstance(sub, dict):
                                cfg["local"].setdefault(kind, {}).update(sub)
                    else:
                        cfg[k] = v
    except Exception:
        pass
    return cfg


def _mask(v):
    return "***" if v else ""


def proxy_settings(cfg: dict | None = None) -> dict:
    """给 build_pool 用的三元组；配置缺省时自动回落到环境变量（含 NO_PROXY）。"""
    c = cfg or load_config()
    return {"proxy": c.get("proxy") or "",
            "proxies": dict(c.get("proxies") or {}),
            "no_proxy": c.get("no_proxy") if c.get("no_proxy") is not None
                        else ps.env_no_proxy()}


def proxy_for(cfg: dict | None, provider: str, base_url: str = "") -> str:
    """单个服务实际使用的代理（供 /models、/pull、/test 等辅助 httpx 调用）。"""
    c = cfg or load_config()
    spec = PROVIDERS.get(provider)
    base = base_url or (c.get("base_urls") or {}).get(provider) \
           or (spec.base_url if spec else "")
    kw = proxy_settings(c)
    return ps.resolve_proxy(provider, base, spec_proxy=getattr(spec, "proxy", ""), **kw)[0]


def proxy_status(cfg: dict | None = None) -> dict:
    """状态栏：脱敏后的代理摘要，绝不回显密码。"""
    c = cfg or load_config()
    kw = proxy_settings(c)
    env = ps.env_proxy()
    return {"proxy": ps.mask_proxy(kw["proxy"]),
            "env_proxy": ps.mask_proxy(env),
            "proxies": {k: ps.mask_proxy(v) for k, v in kw["proxies"].items()},
            "no_proxy": kw["no_proxy"],
            "effective": ps.mask_proxy(kw["proxy"] or env),
            "socks_hint": "socks5:// 需要 pip install \"httpx[socks]\""}


def sanitize_config(cfg: dict | None = None) -> dict:
    """给前端的脱敏视图：只隐藏 api_keys 的值，保留其它配置原样。"""
    c = json.loads(json.dumps(cfg or load_config()))
    c["api_keys"] = {k: _mask(v) for k, v in (c.get("api_keys") or {}).items()}
    # 代理串可能含 user:pass@，绝不能把密码回显到页面
    c["proxy"] = ps.mask_proxy(c.get("proxy"))
    c["proxies"] = {k: ps.mask_proxy(v) for k, v in (c.get("proxies") or {}).items()}
    for name, spec in (c.get("provider_specs") or {}).items():
        if isinstance(spec, dict):
            if spec.get("api_key"):
                spec["api_key"] = "***"
            if spec.get("proxy"):
                spec["proxy"] = ps.mask_proxy(spec["proxy"])
    return c


def save_config(patch: dict, *, replace_provider_specs: bool = False) -> dict:
    """与现有配置合并后原子写（os.replace）。返回脱敏后的完整配置。

    api_keys 中值为 "***" 的项表示「保持原值不变」，方便前端直接回传脱敏视图。
    replace_provider_specs=True 时 provider_specs 以「替换」而非「合并」语义写入
    （删除自定义服务用）：同时清理进程内 PROVIDERS 注册、默认选择与三张映射表。
    """
    with _LOCK:
        cfg = load_config()
        removed_specs = []
        for k, v in (patch or {}).items():
            if k == "local" and isinstance(v, dict):
                for kind, sub in v.items():
                    if isinstance(sub, dict):
                        cfg["local"].setdefault(kind, {}).update(sub)
                continue
            if k == "api_keys" and isinstance(v, dict):
                for name, key in v.items():
                    if key != "***":
                        cfg["api_keys"][name] = str(key or "")
                continue
            if k == "proxy":
                # 页面回传脱敏串（含 ***）表示保持原值
                if not (isinstance(v, str) and "***" in v):
                    cfg["proxy"] = ps.normalize_proxy(v)
                continue
            if k == "proxies" and isinstance(v, dict):
                for name, val in v.items():
                    # 页面回传的是 mask_proxy 后的完整串（含 ***），表示保持原值
                    if "***" not in str(val):
                        cfg["proxies"][name] = ps.normalize_proxy(val)
                continue
            if k == "provider_specs" and isinstance(v, dict):
                old = cfg.get("provider_specs") or {}
                if replace_provider_specs:
                    removed_specs = [n for n in old
                                     if n not in v and n not in BUILTIN_PROVIDERS]
                    cfg["provider_specs"] = {}
                for name, spec in v.items():
                    if name in BUILTIN_PROVIDERS:
                        continue          # 内置规格只读，配置文件也不能覆盖
                    if isinstance(spec, dict):
                        spec = dict(spec)
                        if spec.get("api_key") == "***":
                            spec["api_key"] = (old.get(name) or {}).get("api_key", "")
                        if isinstance(spec.get("proxy"), str) and "***" in spec["proxy"]:
                            spec["proxy"] = (old.get(name) or {}).get("proxy", "")
                    cfg["provider_specs"][name] = spec
                # 删除的自定义服务：进程内立即注销，并同步默认选择/映射，避免热切换失败
                for name in removed_specs:
                    PROVIDERS.pop(name, None)
                    if cfg.get("default_provider") == name:
                        cfg["default_provider"] = ""
                    if name in (cfg.get("providers") or []):
                        cfg["providers"] = [x for x in cfg["providers"] if x != name]
                    for key in ("models", "base_urls", "api_keys", "proxies"):
                        (cfg.get(key) or {}).pop(name, None)
                continue
            cfg[k] = v
        p = config_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_name(p.name + f".tmp.{os.getpid()}")
        try:
            tmp.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, p)
        finally:
            try:
                tmp.unlink(missing_ok=True)
            except Exception:
                pass
        register_provider_specs(cfg.get("provider_specs"))
        for name, key in (cfg.get("api_keys") or {}).items():
            if key:
                spec = PROVIDERS.get(name)
                if spec and spec.key_env:
                    os.environ[spec.key_env] = key
        # 缓存池失效时顺手关掉它自建的 httpx.Client（调用方已持有 _LOCK，勿再加锁）
        for pool in _POOL_CACHE.values():
            for b in getattr(pool, "backends", []):
                h = getattr(b, "_http", None)
                if h is not None:
                    try:
                        h.close()
                    except Exception:
                        pass
        _POOL_CACHE.clear()
        return sanitize_config(cfg)


def effective_selection(cfg: dict | None = None) -> dict:
    """当前生效的默认选择（未配置时精确沿用旧行为：VLM_PROVIDERS，默认 ollama）。"""
    c = cfg or load_config()
    env_providers = [x.strip() for x in os.getenv("VLM_PROVIDERS", "ollama").split(",") if x.strip()]
    providers = list(c.get("providers") or env_providers)
    dp = c.get("default_provider") or ""
    if dp and dp not in providers:
        providers.insert(0, dp)
    return {"providers": providers,
            "default_provider": dp or (providers[0] if providers else "ollama"),
            "default_model": c.get("default_model") or "",
            "default_base_url": c.get("default_base_url") or ""}


def build_configured_pool(cfg: dict | None = None):
    """按配置构建 LLM/VLM 池；未配置时行为与改造前完全一致。"""
    c = cfg or load_config()
    sel = effective_selection(c)
    models = dict(c.get("models") or {})
    bases = dict(c.get("base_urls") or {})
    dp = sel["default_provider"]
    if c.get("default_model"):
        models[dp] = c["default_model"]
    if c.get("default_base_url"):
        bases[dp] = c["default_base_url"]
    return build_pool(sel["providers"], models, bases,
                      api_keys=c.get("api_keys") or {},
                      provider_specs=c.get("provider_specs") or {},
                      concurrency_hint=5, **proxy_settings(c))


def apply_to_app(app, cfg: dict | None = None) -> dict:
    """热切换 app.state.llm_pool，无需重启服务。"""
    c = cfg or load_config()
    register_provider_specs(c.get("provider_specs"))
    pool = build_configured_pool(c)
    app.state.llm_pool = pool
    sel = effective_selection(c)
    return {"ok": True, "providers": [b.label for b in pool.backends],
            "default_provider": sel["default_provider"],
            "default_model": sel["default_model"],
            "default_base_url": sel["default_base_url"]}


def get_pool_for(app, provider: str | None = None, model: str | None = None,
                 base_url: str | None = None):
    """按「单次请求指定的 provider/model/base_url」取池；未指定则用 app 默认池。

    自定义池按三元组缓存，避免每次请求重建 httpx.Client；构建失败时回退默认池。
    """
    default_pool = getattr(app.state, "llm_pool", None)
    # 只有「页面完全不指定」才用默认池；显式选了 provider 就必须只在该服务内推理，
    # 不能悄悄故障转移到配置里的其它（尤其是云端）后端，避免费用/数据外发不符合用户选择。
    if not provider:
        return default_pool
    cfg = load_config()
    key = (provider, model or (cfg.get("models") or {}).get(provider, ""),
           base_url or (cfg.get("base_urls") or {}).get(provider, ""))
    with _LOCK:
        hit = _POOL_CACHE.get(key)
        if hit is not None:
            return hit
    try:
        pool = build_pool([provider], {provider: key[1]} if key[1] else {},
                          {provider: key[2]} if key[2] else {},
                          api_keys=cfg.get("api_keys") or {},
                          provider_specs=cfg.get("provider_specs") or {},
                          concurrency_hint=3, **proxy_settings(cfg))
    except Exception:
        return default_pool
    with _LOCK:
        _POOL_CACHE[key] = pool
    return pool


def test_chat(provider: str | None = None, model: str | None = None,
              base_url: str | None = None) -> dict:
    """连通性测试：走 chat 端口（与智能搜索同路径），不写任何数据。"""
    cfg = load_config()
    p = provider or effective_selection(cfg)["default_provider"]
    try:
        pool = build_pool([p], {p: model} if model else {},
                          {p: base_url} if base_url else {},
                          api_keys=cfg.get("api_keys") or {},
                          provider_specs=cfg.get("provider_specs") or {},
                          concurrency_hint=1, **proxy_settings(cfg))
        t0 = time.perf_counter()
        text = pool.chat("用一句话说明你已就绪。", "You are a helpful assistant.")
        return {"ok": True, "provider": p, "model": model or pool.backends[0].model,
                "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
                "reply": (text or "")[:300]}
    except Exception as e:
        return {"ok": False, "provider": p, "error": f"{type(e).__name__}: {e}"}


# ================= 本地服务检测 =================
_OLLAMA_CANDIDATES = [
    "ollama",
    "%LOCALAPPDATA%/Programs/Ollama/ollama.exe",
    "%LOCALAPPDATA%/Ollama/ollama.exe",
    "%ProgramFiles%/Ollama/ollama.exe",
    "C:/Program Files/Ollama/ollama.exe",
    "C:/ollama/ollama.exe",
    "/usr/local/bin/ollama", "/usr/bin/ollama",
]
_LLAMACPP_CANDIDATES = [
    "llama-server", "llama-server.exe", "server", "llama.cpp/server",
    "C:/llama.cpp/llama-server.exe", "/usr/local/bin/llama-server",
]


def _expand(p: str) -> str:
    return os.path.expandvars(os.path.expanduser(str(p or "")))


def _find_exe(candidates, configured: str = "") -> str:
    if configured:
        e = Path(_expand(configured))
        if e.is_file():
            return str(e)
    for c in candidates:
        e = Path(_expand(c))
        if e.is_file():
            return str(e)
        w = shutil.which(Path(c).name)
        if w:
            return w
    return ""


def _version(exe: str, kind: str) -> str:
    if not exe:
        return ""
    try:
        args = [exe, "--version"] if kind == "ollama" else [exe, "--help"]
        r = subprocess.run(args, capture_output=True, text=True, timeout=5,
                           encoding="utf-8", errors="replace")
        s = ((r.stdout or "") + (r.stderr or "")).strip().splitlines()
        return s[0][:120] if s else ""
    except Exception:
        return ""


def _service_up(url: str, timeout: float = 1.5) -> bool:
    try:
        # 本地服务探测恒直连：即使系统设了全局代理，也不能把 127.0.0.1 的探测送进代理
        r = httpx.get(url, timeout=timeout, **ps.client_kwargs(None))
        return r.status_code == 200
    except Exception:
        return False


def ollama_endpoint(cfg: dict | None = None) -> str:
    c = cfg or load_config()
    port = (c.get("local") or {}).get("ollama", {}).get("port") or 11434
    return f"http://127.0.0.1:{port}"


def llamacpp_endpoint(cfg: dict | None = None) -> str:
    c = cfg or load_config()
    port = (c.get("local") or {}).get("llamacpp", {}).get("port") or 8080
    return f"http://127.0.0.1:{port}/v1"


def detect_local(cfg: dict | None = None) -> dict:
    """自动探测 + 手动路径配置：返回 ollama / llamacpp 的安装、版本、服务状态、接管状态。"""
    c = cfg or load_config()
    loc = c.get("local") or {}
    out = {}
    lcp = llamacpp_endpoint(c).rstrip("/")
    lc_probe = f"{lcp}/models" if lcp.endswith("/v1") else f"{lcp}/v1/models"
    for kind, candidates, probe in (
        ("ollama", _OLLAMA_CANDIDATES, f"{ollama_endpoint(c)}/api/tags"),
        ("llamacpp", _LLAMACPP_CANDIDATES, lc_probe),
    ):
        sub = loc.get(kind) or {}
        exe = _find_exe(candidates, sub.get("exe", ""))
        m = _MANAGED.get(kind)
        out[kind] = {
            "found": bool(exe),
            "exe": exe,
            "configured_exe": sub.get("exe") or "",
            "version": _version(exe, kind),
            "endpoint": (ollama_endpoint(c) if kind == "ollama" else llamacpp_endpoint(c)),
            "service_running": _service_up(probe),
            "auto_takeover": bool(c.get("auto_takeover")),
            "managed": bool(m and m["proc"].poll() is None),
            "auto_detected": bool(exe) and not bool(sub.get("exe")),
            "port": sub.get("port") or (11434 if kind == "ollama" else 8080),
            "model": sub.get("model", ""),
            "mmproj": sub.get("mmproj", ""),
            "args": sub.get("args", ""),
        }
    return out


def service_status() -> dict:
    return {"detected": detect_local(), "config": sanitize_config(),
            "managed": {k: {"pid": v["proc"].pid, "started_at": v["started_at"],
                            "cmd": v["cmd"], "log": v["log"]}
                        for k, v in _MANAGED.items() if v["proc"].poll() is None}}


# ================= 服务启停（自动 / 手动接管） =================
def _validate_exe(path: str) -> str:
    p = Path(_expand(path))
    if not p.is_file():
        raise ValueError(f"可执行文件不存在: {path}")
    return str(p)


def _split_args(text: str) -> list[str]:
    """附加启动参数解析：Windows 用 posix=False 保住反斜杠路径，但会残留成对引号，需剥掉。"""
    parts = shlex.split(str(text or ""), posix=(os.name != "nt"))
    out = []
    for p in parts:
        if len(p) >= 2 and p[0] == p[-1] and p[0] in ("'", '"'):
            p = p[1:-1]
        if p:
            out.append(p)
    return out


def _build_command(kind: str, cfg: dict) -> list[str]:
    sub = (cfg.get("local") or {}).get(kind) or {}
    exe = _validate_exe(sub.get("exe") or "")
    extra = _split_args(sub.get("args"))
    if kind == "ollama":
        return [exe, "serve", *extra]
    # llama.cpp server：固定模板，不拼接 shell
    model, mmproj = sub.get("model") or "", sub.get("mmproj") or ""
    for label, f in (("模型", model), ("mmproj", mmproj)):
        if f and not Path(_expand(f)).is_file():
            raise ValueError(f"{label}文件不存在: {f}")
    port = int(sub.get("port") or 8080)
    cmd = [exe, "--host", "127.0.0.1", "--port", str(port)]
    if model:
        cmd += ["-m", _expand(model)]
    if mmproj:
        cmd += ["--mmproj", _expand(mmproj)]
    return cmd + extra


def start_service(kind: str) -> dict:
    """启动本地服务（自动接管/手动接管共用）。已有服务在跑则直接复用。"""
    if kind not in ("ollama", "llamacpp"):
        return {"ok": False, "error": "kind 必须是 ollama 或 llamacpp"}
    cfg = load_config()
    det = detect_local(cfg).get(kind, {})
    if det.get("service_running"):
        return {"ok": True, "reused": True, "kind": kind,
                "detail": "服务已在运行，直接接管（不重复启动）"}
    with _LOCK:
        m = _MANAGED.get(kind)
        if m and m["proc"].poll() is None:
            return {"ok": True, "reused": True, "kind": kind,
                    "detail": "服务已由本程序启动，正在就绪中"}
    try:
        cmd = _build_command(kind, cfg)
    except (ValueError, OSError) as e:
        return {"ok": False, "error": str(e)}
    log_dir = settings.data_dir / "logs"
    try:
        log_dir.mkdir(parents=True, exist_ok=True)
        lf = open(log_dir / f"llm_{kind}.log", "a", encoding="utf-8", errors="replace")
    except Exception:
        lf = subprocess.DEVNULL
    flags = subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0
    try:
        proc = subprocess.Popen(cmd, stdout=lf, stderr=subprocess.STDOUT,
                                stdin=subprocess.DEVNULL, creationflags=flags,
                                cwd=str(Path(cmd[0]).parent))
    except Exception as e:
        try:
            if lf != subprocess.DEVNULL:
                lf.close()
        except Exception:
            pass
        return {"ok": False, "error": f"{type(e).__name__}: {e}"}
    with _LOCK:
        _MANAGED[kind] = {"proc": proc, "log": str(getattr(lf, "name", "")),
                          "log_handle": lf, "started_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                          "cmd": cmd}
    probe = f"{ollama_endpoint(cfg)}/api/tags" if kind == "ollama" \
            else f"{llamacpp_endpoint(cfg).rstrip('/')}/models"
    deadline = time.monotonic() + 30
    up = False
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            break
        if _service_up(probe, timeout=1.0):
            up = True
            break
        time.sleep(0.5)
    return {"ok": True, "started": True, "ready": up, "kind": kind,
            "pid": proc.pid, "cmd": cmd,
            "detail": "已启动并就绪" if up else "已启动，等待服务就绪（可稍后刷新状态）"}


def stop_service(kind: str) -> dict:
    """优雅停止本程序启动的服务；非本程序启动的服务不碰（避免误杀用户进程）。"""
    with _LOCK:
        m = _MANAGED.pop(kind, None)
    if not m:
        return {"ok": True, "skipped": True, "detail": "该服务不是由本程序启动的，未做任何操作"}
    proc = m["proc"]
    if proc.poll() is None:
        try:
            if os.name == "nt":
                try:
                    import signal
                    proc.send_signal(signal.CTRL_BREAK_EVENT)
                    proc.wait(timeout=4)
                except Exception:
                    subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            else:
                proc.terminate()
                try:
                    proc.wait(timeout=4)
                except subprocess.TimeoutExpired:
                    proc.kill()
        except Exception:
            pass
    fh = m.get("log_handle")
    try:
        if fh and fh != subprocess.DEVNULL:
            fh.close()
    except Exception:
        pass
    return {"ok": True, "stopped": True, "kind": kind, "pid": proc.pid}


def shutdown_managed_services() -> None:
    """lifespan 关闭时调用：回收本程序拉起的所有本地服务。"""
    for kind in list(_MANAGED):
        try:
            stop_service(kind)
        except Exception:
            pass


def auto_takeover_if_enabled() -> dict:
    """auto_takeover=True 且探测到安装但服务未运行时自动拉起（启动时调用一次）。"""
    cfg = load_config()
    if not cfg.get("auto_takeover"):
        return {"skipped": True, "reason": "auto_takeover 未开启"}
    out = {}
    det = detect_local(cfg)
    for kind in ("ollama", "llamacpp"):
        if det[kind]["found"] and not det[kind]["service_running"]:
            out[kind] = start_service(kind)
        else:
            out[kind] = {"skipped": True,
                         "reason": "未检测到安装" if not det[kind]["found"] else "服务已在运行"}
    return out


def _probe_pull_error(base: str, model: str, cfg: dict, provider: str,
                      orig_exc: Exception) -> str | None:
    """流式拉取在「拿到响应头之前」就被本机中止时，取回服务端真实的 HTTP 错误。

    Windows 上 `httpx.stream()` 可能直接抛 ReadError([WinError 10053])，此时
    with 块从未进入、`resp` 一直是 None，响应头兜底也拿不到状态码；用户看到的
    只剩「拉取失败（...）：ReadError: [WinError 10053]」，真实的 HTTP 404 与
    `{"error":"model not found"}` 被完全掩盖（上一轮修复只覆盖了 iter_bytes()
    中途断流的时序，没覆盖 stream() 自身抛错的时序）。

    对策：用**一条新连接**做一次非流式短超时 POST。/api/pull 的 `stream=False`
    本来就是一次性响应，非流式读取按 Content-Length 精确定界、不依赖 EOF，
    跨平台都能拿到完整状态码与响应体。仅在「连响应头都没拿到」时调用一次；
    对 404/模型不存在无副作用，绝不用来重试可能已开始的长任务。探测本身失败
    一律返回 None，由调用方给出可读兜底，绝不把探测异常抛给上层。
    """
    try:
        r = httpx.post(f"{base}/api/pull",
                       json={"model": model, "stream": False}, timeout=10.0,
                       **ps.client_kwargs(proxy_for(cfg, provider, base)))
        # 探测只为取回「真实 HTTP 错误」；若服务其实正常（2xx），绝不把成功响应
        # 伪装成错误返回，交给调用方给出可读兜底。
        if r.status_code < 400:
            return None
        text = r.text[:200]
        return (f"HTTP {r.status_code}: "
                f"{text or (type(orig_exc).__name__ + ': ' + str(orig_exc))}")
    except Exception:
        return None


def pull_model(provider: str, model: str) -> dict:
    """ollama 模型管理：POST /api/pull 拉取模型（长任务，流式响应只读首段）。"""
    if not model:
        return {"ok": False, "error": "model 不能为空"}
    cfg = load_config()
    base = (cfg.get("base_urls") or {}).get(provider) or ollama_endpoint(cfg)
    base = base.rstrip("/").removesuffix("/v1")
    body = b""
    resp = None
    try:
        with httpx.stream("POST", f"{base}/api/pull",
                          json={"model": model, "stream": False}, timeout=600.0,
                          **ps.client_kwargs(proxy_for(cfg, provider, base))) as resp:
            # 流式响应必须先 read/iter_bytes 才能访问内容，否则 r.text 抛 ResponseNotRead，
            # 会把真实的 HTTP 404/错误信息掩盖成 "ResponseNotRead"。
            for chunk in resp.iter_bytes():
                body += chunk
                if len(body) > 4096:
                    break
            if resp.status_code != 200:
                return {"ok": False,
                        "error": f"HTTP {resp.status_code}: {body.decode('utf-8', 'replace')[:200]}"}
        return {"ok": True, "provider": provider, "model": model,
                "detail": body.decode("utf-8", "replace")[:300]}
    except httpx.HTTPError as e:
        # Windows 上服务端提前关闭/中止连接时，iter_bytes() 会抛
        # ReadError([WinError 10053] 已建立的连接被中止)。此时响应头往往已经读到，
        # 优先用「真实状态码 + 已读响应片段」构造可读错误：既不让 HTTP 404 被连接
        # 异常掩盖，也不把裸 WinError 当作唯一产物返回给调用方。
        status = getattr(resp, "status_code", None)
        partial = body.decode("utf-8", "replace")[:200]
        if status is not None:
            return {"ok": False,
                    "error": f"HTTP {status}: {partial or (type(e).__name__ + ': ' + str(e))}"}
        if partial:
            return {"ok": False, "error": f"HTTP ?: {partial}"}
        # ★ resp 为 None：httpx.stream() 自身在响应头到达前就抛了 ReadError
        #   （Windows WSAECONNABORTED/10053 的真实时序）。用新连接非流式探测
        #   取回真实 HTTP 错误，避免 404 与响应体被裸 WinError 掩盖。
        probed = _probe_pull_error(base, model, cfg, provider, e)
        if probed is not None:
            return {"ok": False, "error": probed}
        return {"ok": False,
                "error": f"拉取失败（{provider}/{model} @ {base}）：{type(e).__name__}: {e}"}
    except Exception as e:
        return {"ok": False, "error": f"{type(e).__name__}: {e}"}
