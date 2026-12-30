# scripts/doctor.py
"""全链路体检：依赖 → 配置 → 样本 → 元数据库 → 向量库。不改动已有数据。"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import importlib

IMG_EXT = {".jpg", ".jpeg", ".png", ".webp", ".bmp"}


def main():
    print("== 依赖 ==")
    # for m in ("sqlalchemy", "pydantic", "pydantic_settings", "fastapi", "httpx", "pytest",
    #           "lancedb", "pyarrow", "torch", "transformers", "PIL", "imagehash"):
    #     try:
    #         mod = importlib.import_module(m)
    #         print(f"  [OK] {m} {getattr(mod, '__version__', getattr(mod, 'VERSION', '?'))}")
    #     except Exception as e:
    #         print(f"  [缺失] {m} ({type(e).__name__})")

    try:
        import numpy as np
        _ = np.arange(6).reshape(2, 3).sum()
        print(f"  [OK] numpy C-ext 运算正常 {np.__version__}")
    except Exception as e:
        print(f"  [损坏] numpy C-ext: {type(e).__name__}: {e}")
    for m in ("sqlalchemy", "pydantic", "pydantic_settings", "fastapi", "httpx",
              "pytest", "lancedb", "pyarrow", "torch", "transformers", "PIL", "imagehash",
              "insightface", "onnxruntime", "cv2", "onnx"):
        try:
            mod = importlib.import_module(m)
            print(f"  [OK] {m} {getattr(mod, '__version__', getattr(mod, 'VERSION', '?'))}")
        except Exception as e:
            print(f"  [缺失] {m} ({type(e).__name__})")

    print("== ONNX Runtime / 人脸后端 ==")
    try:
        from app.core.ort_runtime import register_dll_dirs, resolve_providers
        dirs = register_dll_dirs()
        if dirs:
            print("  已注册 DLL 目录:", ", ".join(dirs))
        plan = resolve_providers("auto")
        print("  可用 EP:", ", ".join(plan.available_providers) or "(未知)")
        print("  选择:", plan.reason)
        print("  face_ctx_id 应为:", plan.ctx_id,
              "| provider_options:", plan.provider_options)
        if not plan.using_gpu:
            print("  [行动] 若要 GPU 推理：确认装的是 onnxruntime-gpu（与 CUDA/cuDNN 版本匹配），"
                  "必要时设 MS_ORT_DLL_DIRS 指向 cudnn/cublas 所在 bin 目录")
    except Exception as e:
        print("  [错误]", type(e).__name__, e)

    from app.core.config import settings
    print("== 配置 ==")
    print("  data_dir:", settings.data_dir.resolve())
    print("  model:", settings.siglip_model_id, "| dim:", settings.siglip_dim)

    samples = settings.data_dir / "samples"
    imgs = [p for p in samples.rglob("*") if p.suffix.lower() in IMG_EXT] if samples.exists() else []
    print("== 样本 ==")
    print(f"  {samples.resolve()} 图片数={len(imgs)}")
    if not imgs:
        print("  [行动] 放入真实图片，或 python scripts/make_samples.py 生成管线测试图")

    print("== 元数据库 ==")
    try:
        from sqlalchemy import inspect, text
        from app.infra.db import engine
        tables = inspect(engine).get_table_names()
        print("  tables:", ", ".join(tables) or "(无 → 先跑 python scripts/init_db.py)")
        if "assets" in tables:
            with engine.connect() as conn:
                total = conn.execute(text("SELECT count(*) FROM assets")).scalar()
                vis = conn.execute(text("SELECT count(*) FROM assets WHERE is_searchable=1")).scalar()
                emb = conn.execute(text("SELECT count(*) FROM assets WHERE embedding_model_version IS NOT NULL")).scalar()
                trg = conn.execute(text("SELECT count(*) FROM sqlite_master "
                                        "WHERE type='trigger' AND name LIKE 'trg_%'")).scalar()
            print(f"  assets={total} searchable={vis} embedded={emb} triggers={trg}")
    except Exception as e:
        print("  [错误]", type(e).__name__, e)

    print("== 向量库 ==")
    try:
        from app.infra.lancedb_client import connect, list_table_names
        db = connect()
        names = list_table_names(db)
        print("  tables:", names)
        if "media_vectors" in names:
            n = db.open_table("media_vectors").count_rows()
            print("  media_vectors 行数:", n)
            if n == 0:
                print('  [行动] python scripts/ingest.py data/samples --tags 测试 --description "冒烟测试图集"')
        else:
            print("  [行动] media_vectors 不存在 → 运行 ingest")
    except Exception as e:
        print("  [错误]", type(e).__name__, e)


if __name__ == "__main__":
    main()