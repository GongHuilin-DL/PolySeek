# app/modules/assets/router.py
from pathlib import Path
from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse
from app.infra.db import SessionLocal
from app.infra.models import Asset

router = APIRouter(prefix="/api/assets", tags=["assets"])

@router.get("/{asset_id}/raw")
def raw_file(asset_id: str):
    with SessionLocal() as s:
        a = s.get(Asset, asset_id)
    if a is None:
        raise HTTPException(404, "asset 不存在")
    p = Path(a.file_path)                          # 只服务 DB 登记过的路径，无路径穿越面
    if not p.is_file():
        raise HTTPException(410, "文件缺失，请运行对账")
    return FileResponse(p, filename=p.name)