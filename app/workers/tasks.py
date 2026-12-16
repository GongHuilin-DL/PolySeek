from pathlib import Path
from app.workers.queue import task

@task("vlm_annotate")
def vlm_annotate(payload: dict, ctx):
    from app.infra.models import Asset
    asset_id = payload["asset_id"]
    with ctx.session_factory() as s:
        a = s.get(Asset, asset_id)
        if a is None:
            raise ValueError(f"asset not found: {asset_id}")
        path = a.file_path
    data = Path(path).read_bytes()
    result = ctx.vlm.caption(data)
    return ctx.annotation.suggest_from_vlm(asset_id, result)