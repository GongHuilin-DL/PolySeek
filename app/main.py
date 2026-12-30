# app/main.py
"""FastAPI 入口：单机模式 / 联邦网关模式，由 MS_REMOTE_NODES 自动切换。

单机（默认）      : 加载 SigLIP2 + InsightFace + LanceDB，LocalNodeClient
联邦网关          : 只加载 LanceDB 空表（供管理端不报错）+ LLM Pool，RemoteNodeClient
联邦 + 本地混合   : MS_BROKER_INCLUDE_LOCAL=1
"""
from contextlib import asynccontextmanager
import io
import os

from PIL import Image
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from app.core import llm_manager as lm
from app.core.config import settings
from app.core.embeddings import SigLIP2Embedder
from app.core.face_embedder import FaceEmbedder
from app.core.vlm_worker import start_vlm_worker, stop_vlm_worker
from app.infra.lancedb_client import (
    LanceVectorIndex, connect, ensure_face_table, ensure_media_table,
)
from app.modules.admin.llm_router import router as llm_admin_router
from app.modules.admin.router import router as admin_router
from app.modules.assets.repository import hydrate_hits
from app.modules.assets.router import router as assets_router
from app.modules.search.broker import Broker
from app.modules.search.local_node import LocalNodeClient
from app.modules.search.remote_node import RemoteNodeClient
from app.modules.search.router import router as search_router
from app.modules.search.service import SearchService


@asynccontextmanager
async def lifespan(app: FastAPI):
    specs = settings.remote_node_specs
    broker_mode = bool(specs)
    need_local = (not broker_mode) or settings.broker_include_local

    print("=" * 64)
    print(f"  node_id   = {settings.node_id}")
    print(f"  data_dir  = {settings.data_dir}")
    print(f"  meta.db   = {settings.sqlite_path}")
    print(f"  lancedb   = {settings.lancedb_dir}")
    print(f"  mode      = {'联邦网关' if broker_mode else '单机'}"
          f"{' (+本地节点)' if broker_mode and need_local else ''}")
    print("=" * 64)

    # 1. LanceDB（两种模式都建表：网关侧为空表，保证管理端不 500）
    db = connect()
    media_tbl = ensure_media_table(db)
    face_tbl = ensure_face_table(db, settings.face_dim)

    embedder = face_embedder = search_service = None
    if need_local:
        print("⏳ 加载 SigLIP2 / InsightFace ...")
        embedder = SigLIP2Embedder(settings.siglip_model_id, settings.embed_device)
        face_embedder = FaceEmbedder(
            settings.face_model_name, settings.face_ctx_id,
            settings.face_det_size, settings.face_min_det_score,
        )
        search_service = SearchService(
            embedder, LanceVectorIndex(media_tbl), hydrate_hits,
            top_k_per_channel=settings.top_k_per_channel,
            t_cluster_seconds=settings.t_cluster_seconds,
            face_embedder=face_embedder, face_index=LanceVectorIndex(face_tbl),
            face_pick=settings.face_pick,
        )
    else:
        print("🪶 网关瘦身：跳过 SigLIP2 / InsightFace（不占显存内存）")

    # 2. 组装 Broker
    clients, remote_clients = [], []
    for nid, url in specs:
        rc = RemoteNodeClient(nid, url, timeout=settings.node_timeout)
        remote_clients.append(rc)
        clients.append(rc)
        print(f"  🔗 远端节点 {nid} → {url}  (timeout={settings.node_timeout}s)")
    if need_local:
        clients.append(LocalNodeClient(settings.node_id, search_service))
        print(f"  📦 本地节点 {settings.node_id}")

    app.state.search_service = search_service
    app.state.face_embedder = face_embedder
    app.state.broker = Broker(clients)
    app.state.remote_clients = remote_clients
    app.state.mode = "broker" if broker_mode else "standalone"

    # 3. 人脸预热（仅本地节点）
    if face_embedder is not None:
        print("⏳ [Lifespan] 正在预热人脸模型...")
        try:
            buf = io.BytesIO()
            Image.new("RGB", (640, 640), color="red").save(buf, format="JPEG")
            face_embedder.detect_faces(buf.getvalue())
            info = face_embedder.execution_info()
            sessions = info.get("sessions") or {}
            ep = next(iter(sessions.values()), None) if sessions else None
            print(f"✅ [Lifespan] 人脸模型预热完成 | 实际 EP: {ep or '未知'} "
                  f"| 各模型: {sessions}")
            if ep and "CUDAExecutionProvider" not in ep and \
                    getattr(info.get("plan"), "using_gpu", False):
                print("⚠️ [Lifespan] 计划用 GPU 但 session 落到 CPU，检查 CUDA/cuDNN DLL 版本")
        except Exception as e:
            print(f"⚠️ [Lifespan] 人脸模型预热失败: {e}")

    # 4. VLM 异步队列（仅本地节点）
    if need_local:
        start_vlm_worker()

    # 5. LLM Pool（两种模式都要：网关的 /smart_search 依赖它）
    #    配置页保存的 llm_config.json 优先；未配置时精确沿用旧行为（VLM_PROVIDERS，默认 ollama）
    try:
        lm.register_provider_specs(lm.load_config().get("provider_specs"))
        if lm.load_config().get("auto_takeover"):
            print("⏳ [Lifespan] 自动接管本地 LLM 服务...")
            print(f"   {lm.auto_takeover_if_enabled()}")
        sel = lm.effective_selection()
        print(f"⏳ [Lifespan] 初始化 LLM Pool: {sel['providers']}")
        app.state.llm_pool = lm.build_configured_pool()
        print("✅ [Lifespan] LLM Pool 就绪")
    except Exception as e:
        print(f"⚠️ [Lifespan] LLM Pool 初始化失败（智能搜索不可用）: {e}")
        app.state.llm_pool = None

    print("🚀 启动完成")
    yield

    # ---- 关闭 ----
    print("🛑 [Lifespan] 正在关闭...")
    for rc in remote_clients:
        await rc.aclose()
    if need_local:
        await stop_vlm_worker()
    for obj in (embedder, face_embedder):
        if obj is not None and hasattr(obj, "unload"):
            try:
                obj.unload()
            except Exception:
                pass
    lm.shutdown_managed_services()


app = FastAPI(title="media-search", version="0.3.0-federated", lifespan=lifespan)

app.include_router(search_router)
app.include_router(admin_router)
app.include_router(llm_admin_router)
app.include_router(assets_router)

app.mount("/static", StaticFiles(directory="static"), name="static")


@app.get("/")
def root():
    return FileResponse("static/admin.html")


@app.get("/healthz")
def healthz():
    return {
        "ok": True,
        "node_id": settings.node_id,
        "mode": getattr(app.state, "mode", "unknown"),
        "data_dir": str(settings.data_dir),
        "remote_nodes": [{"node_id": n, "url": u} for n, u in settings.remote_node_specs],
        "federated_rrf": settings.federated_rrf,
        "node_timeout": settings.node_timeout,
    }


@app.get("/api/preview")
def preview_file(path: str):
    """本地文件预览（单机模拟时网关与节点同机，路径可直接解析）。"""
    if ".." in path.replace("\\", "/").split("/"):
        raise HTTPException(403, detail="Access denied: Path traversal detected")
    abs_path = os.path.abspath(path)
    if not os.path.exists(abs_path) or not os.path.isfile(abs_path):
        raise HTTPException(404, detail="File not found")
    return FileResponse(abs_path)