# app/modules/admin/llm_router.py
"""LLM 配置页 API：provider/模型/本地服务/接管/热切换/连通性测试。

全部为新增端点（/api/admin/llm/*），不改动任何既有路由。
"""
from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from app.core import llm_manager as lm
from app.core.vlm_backends import BUILTIN_PROVIDERS, list_provider_specs, list_service_models

router = APIRouter(prefix="/api/admin/llm", tags=["admin-llm"])


class ConfigPatch(BaseModel):
    default_provider: str | None = None
    default_model: str | None = None
    default_base_url: str | None = None
    providers: list[str] | None = None
    models: dict | None = None
    base_urls: dict | None = None
    api_keys: dict | None = None
    proxy: str | None = None
    proxies: dict | None = None
    no_proxy: str | None = None
    provider_specs: dict | None = None
    auto_takeover: bool | None = None
    local: dict | None = None


class ProviderSpecIn(BaseModel):
    name: str
    base_url: str
    default_model: str = "local"
    kind: str = "openai"                 # openai | ollama
    image_style: str = "dataurl"         # dataurl | raw
    key_env: str | None = None
    api_key: str | None = None
    key_required: bool | None = None
    note: str = "自定义服务"
    proxy: str | None = None          # 该服务专属代理（如自建海外网关）


class ServiceIn(BaseModel):
    kind: str = Field(..., pattern="^(ollama|llamacpp)$")


class PullIn(BaseModel):
    provider: str = "ollama-native"
    model: str


class TestIn(BaseModel):
    provider: str | None = None
    model: str | None = None
    base_url: str | None = None


@router.get("/providers")
def providers():
    """内置 + 自定义 provider 规格（脱敏），供页面下拉框。"""
    cfg = lm.load_config()
    lm.register_provider_specs(cfg.get("provider_specs"))
    return {"providers": list_provider_specs(),
            "selection": lm.effective_selection(cfg),
            "auto_takeover": bool(cfg.get("auto_takeover"))}


@router.get("/config")
def get_config():
    return lm.sanitize_config()


@router.post("/config")
def set_config(patch: ConfigPatch):
    """局部更新配置（未提供的字段保持不变）；api_keys 传 "***" 表示保持原值。"""
    d = patch.model_dump(exclude_none=True)
    return lm.save_config(d)


@router.post("/config/provider")
def add_provider(spec: ProviderSpecIn):
    """注册任意 OpenAI 兼容 / Ollama 兼容服务（含自建云端 LLM API）。"""
    name = spec.name.strip()
    if not name or not spec.base_url.strip():
        raise HTTPException(400, detail="name 与 base_url 不能为空")
    if name in BUILTIN_PROVIDERS:
        raise HTTPException(400, detail=f"{name} 是内置 provider，请用其它名称；"
                                        "内置服务的模型/地址可在上方默认配置里覆盖")
    cfg = lm.load_config()
    specs = dict(cfg.get("provider_specs") or {})
    d = spec.model_dump()
    d.pop("name")
    specs[name] = d
    cfg = lm.save_config({"provider_specs": specs})
    return {"ok": True, "name": name, "config": cfg}


@router.delete("/config/provider/{name}")
def remove_provider(name: str):
    cfg = lm.load_config()
    specs = dict(cfg.get("provider_specs") or {})
    if name not in specs:
        raise HTTPException(404, detail="自定义 provider 不存在")
    specs.pop(name)
    # 必须用替换语义：save_config 默认是合并，仅传「少一个 key 的 dict」删不掉已有规格
    lm.save_config({"provider_specs": specs}, replace_provider_specs=True)
    return {"ok": True, "removed": name}


@router.get("/detect")
def detect():
    """自动探测本地 ollama / llama.cpp 安装与服务状态（含用户手动配置的路径）。"""
    return lm.service_status()


@router.get("/models")
def models(provider: str = "ollama", base_url: str | None = None,
           api_key: str | None = None):
    cfg = lm.load_config()
    lm.register_provider_specs(cfg.get("provider_specs"))
    bu = base_url or (cfg.get("base_urls") or {}).get(provider)
    key = api_key or (cfg.get("api_keys") or {}).get(provider)
    return list_service_models(provider, base_url=bu, api_key=key,
                               proxy=lm.proxy_for(cfg, provider, bu))


@router.post("/service/start")
def start_service(body: ServiceIn):
    return lm.start_service(body.kind)


@router.post("/service/stop")
def stop_service(body: ServiceIn):
    return lm.stop_service(body.kind)


@router.post("/service/autotakeover")
def auto_takeover():
    return lm.auto_takeover_if_enabled()


@router.post("/pull")
def pull_model(body: PullIn):
    return lm.pull_model(body.provider, body.model)


@router.post("/apply")
def apply(request: Request):
    """按当前配置热切换 LLM Pool（智能搜索立即生效，无需重启服务）。"""
    try:
        return lm.apply_to_app(request.app)
    except Exception as e:
        raise HTTPException(400, detail=f"{type(e).__name__}: {e}")


@router.post("/test")
def test(body: TestIn):
    return lm.test_chat(body.provider, body.model, body.base_url)


@router.get("/status")
def status(request: Request):
    pool = getattr(request.app.state, "llm_pool", None)
    return {"pool_ready": pool is not None,
            "backends": [b.label for b in pool.backends] if pool else [],
            "detected": lm.detect_local(),
            "selection": lm.effective_selection(),
            "proxy": lm.proxy_status(),
            "auto_takeover": bool(lm.load_config().get("auto_takeover"))}
