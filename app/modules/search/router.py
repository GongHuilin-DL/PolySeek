# app/modules/search/router.py
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field, ValidationError
from sse_starlette.sse import EventSourceResponse

from app.core.config import settings
from app.core.face_embedder import NoFaceDetectedError
from app.modules.cognitive.service import CognitiveService
from app.modules.search.broker import Broker
from app.modules.search.compiler import ChannelNotReadyError, InvalidImageError
from app.modules.search.dsl import SearchRequest
from app.modules.search.events import to_sse
from app.modules.search.tag_expr import TagExprError

router = APIRouter(prefix="/api", tags=["search"])

CLIENT_ERRORS = (ChannelNotReadyError, InvalidImageError, NoFaceDetectedError,
                TagExprError, ValidationError)


def get_broker(request: Request) -> Broker:
    state = request.app.state
    broker = getattr(state, "broker", None)
    if broker is not None:
        return broker
    svc = getattr(state, "search_service", None)
    if svc is None:
        raise HTTPException(503, detail={"code": "search_not_ready"})
    from app.modules.search.local_node import LocalNodeClient
    return Broker([LocalNodeClient(settings.node_id, svc)])


def _client_error_response(e: Exception) -> dict:
    if isinstance(e, ChannelNotReadyError):
        return {"code": "channel_not_ready", "channel": e.channel, "available_in_step": e.step}
    if isinstance(e, TagExprError):
        return {"code": "invalid_tag_expr", "detail": str(e)}
    if isinstance(e, ValidationError):
        # 智能模式把 filters(dict) 交给 CognitiveService 再构 Filters，
        # 非法 tag_expr 会在这里抛 ValidationError；必须归 400 而非 500。
        return {"code": "invalid_filters", "detail": str(e)[:500]}
    code = "invalid_image" if isinstance(e, InvalidImageError) else "invalid_face"
    return {"code": code, "detail": str(e)}


# ⚠️ 只能有一个 /search 路由（之前重复定义导致兜底不生效）
@router.post("/search")
async def search(req: SearchRequest, broker: Broker = Depends(get_broker)):
    try:
        return await broker.run(req)
    except CLIENT_ERRORS as e:
        raise HTTPException(400, detail=_client_error_response(e))
    except Exception as e:
        import traceback
        tb = traceback.format_exc()
        print(f"❌ [search] 内部错误:\n{tb}")
        raise HTTPException(500, detail={"error": f"{type(e).__name__}: {e}", "traceback": tb})


@router.post("/search/stream")
async def search_stream(req: SearchRequest, broker: Broker = Depends(get_broker)):
    async def gen():
        try:
            async for name, data in broker.run_stream(req):
                yield to_sse(name, data)
        except CLIENT_ERRORS as e:
            yield to_sse("error", _client_error_response(e))
        except Exception as e:
            import traceback
            tb = traceback.format_exc()
            print(f"❌ [search/stream] 内部错误:\n{tb}")
            yield to_sse("error", {"code": "internal_error",
                                   "detail": f"{type(e).__name__}: {e}"})
    return EventSourceResponse(gen(), media_type="text/event-stream")


# ================= 认知增强 =================
class SmartSearchRequest(BaseModel):
    text: str | None = None
    image: str | None = None
    face_image: str | None = None
    enable_rag: bool = False
    top_k: int = Field(20, ge=1, le=10000)   # 与 SearchRequest / 管理面板召回上限同界
    # 以下为纯新增可选字段：默认 None 时行为与改造前逐字段相同。
    filters: dict | None = None
    per_asset_limit: int | None = None
    face_granularity: str | None = None
    fold: dict | None = None
    # LLM 选择（智能模式用）：不指定时用配置页/环境变量的默认池
    llm_provider: str | None = None
    llm_model: str | None = None
    llm_base_url: str | None = None


def get_cognitive_service(request: Request) -> CognitiveService | None:
    pool = getattr(request.app.state, "llm_pool", None)
    return CognitiveService(pool) if pool else None


def cognitive_for(request: Request, req: "SmartSearchRequest") -> CognitiveService | None:
    """按页面选择的 provider/model/base_url 取池；未选择时走默认池（行为不变）。"""
    from app.core import llm_manager as lm
    pool = lm.get_pool_for(request.app, req.llm_provider, req.llm_model, req.llm_base_url)
    return CognitiveService(pool) if pool else None


@router.post("/smart_search")
async def smart_search(
    req: SmartSearchRequest,
    request: Request,
    broker: Broker = Depends(get_broker),
    cog_default: CognitiveService | None = Depends(get_cognitive_service),
):
    """意图识别 → 动态调权 → 检索 → (可选) RAG 总结"""
    cog = cognitive_for(request, req) if any(
        [req.llm_provider, req.llm_model, req.llm_base_url]) else cog_default
    if not cog:
        raise HTTPException(503, detail={"code": "llm_not_ready",
                                         "detail": "LLM Pool 未初始化"})
    try:
        plan = await cog.aanalyze(req.text or "", has_image=bool(req.image))
        original_req = {
            "semantic_text": req.text,
            "visual_image": req.image,
            "face_image": req.face_image,
            "top_k": req.top_k,
        }
        # 仅在显式传入时透传；None 时与改造前的 dict 完全一致
        for key, value in (("filters", req.filters),
                           ("per_asset_limit", req.per_asset_limit),
                           ("face_granularity", req.face_granularity),
                           ("fold", req.fold)):
            if value is not None:
                original_req[key] = value
        enhanced = cog.build_search_request(plan, original_req)
        result = await broker.run(enhanced)

        ai_summary = None
        if plan.needs_rag or req.enable_rag:
            ai_summary = await cog.summarize(req.text or "描述这些图片",
                                             result.get("items", []))
        return {
            "cognitive_plan": {
                "rewritten_text": plan.rewritten_text,
                "extracted_tags": plan.tags,
                "adjusted_weights": plan.weights,
                "rag_triggered": plan.needs_rag or req.enable_rag,
            },
            "ai_summary": ai_summary,
            "search_result": result,
        }
    except CLIENT_ERRORS as e:
        raise HTTPException(400, detail=_client_error_response(e))
    except Exception as e:
        import traceback
        tb = traceback.format_exc()
        print(f"❌ [smart_search] 内部错误:\n{tb}")
        raise HTTPException(500, detail={"error": f"{type(e).__name__}: {e}", "traceback": tb})