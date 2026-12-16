# scripts/diagnose_search.py
"""检索诊断：索引状态 / 语料构成 / 三种 media_type 对比 / 逐通道分数。
用法:
  python scripts/diagnose_search.py --text "你的查询词" --top-k 2000
  python scripts/diagnose_search.py --image data/samples/xxx.jpg --top-k 2000
"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import argparse
import asyncio
import base64

from app.core.config import settings
from app.core.embeddings import SigLIP2Embedder
from app.infra.lancedb_client import LanceVectorIndex, connect, ensure_media_table
from app.modules.assets.repository import hydrate_hits
from app.modules.search.dsl import Filters, SearchRequest
from app.modules.search.service import SearchService


def show_indices(tbl):
    print("=== media_vectors 索引状态 ===")
    try:
        idxs = tbl.list_indices()
    except Exception as e:
        idxs = []
        print(f"  (读取失败: {e})")
    if not idxs:
        print("  ✓ 无向量索引 → 暴力精确检索（分数可信）")
    for i in idxs:
        if isinstance(i, dict):
            print(f"  ⚠ {i.get('name')} | columns={i.get('columns')} | type={i.get('type')}")
        else:
            print(f"  ⚠ {i}")


def show_corpus(tbl):
    df = tbl.to_pandas()
    print("\n=== 语料构成 ===")
    print(f"  总行数: {len(df)}")
    for mt in ("image", "video"):
        sub = df[df["media_type"] == mt]
        print(f"  {mt}: {len(sub)} 行, {sub['asset_id'].nunique()} 个资产")


async def run(svc, text, img_b64, media_type, top_k, show):
    filters = Filters(media_type=media_type) if media_type else None
    req = SearchRequest(semantic_text=text or None, visual_image=img_b64 or None,
                        filters=filters, top_k=top_k, per_asset_limit=1)
    r = await svc.search(req)
    items = r["items"]
    n_img = sum(1 for it in items if it["media_type"] == "image")
    n_vid = sum(1 for it in items if it["media_type"] == "video")
    print(f"\n--- media_type={media_type or '全部'} top_k={top_k} ---")
    print(f"  返回 {len(items)} 条 (图片 {n_img} / 视频 {n_vid})")
    print(f"  通道召回: {[(c['channel'], c['hits']) for c in r['channels']]}")
    print(f"  filter_sql: {r['filter_sql']}")
    for it in items[:show]:
        print(f"    #{it['rank']} {it['media_type']:5s} score={it.get('score')} "
              f"rrf={it['rrf_score']:.5f} {Path(it['file_path']).name}")
        print(f"        sources={it['sources']}")
        if it["media_type"] == "video" and it.get("segment"):
            seg = it["segment"]
            print(f"        命中帧: t={seg.get('timestamp')}s "
                  f"scene={seg.get('scene_id')} frame_count={seg.get('frame_count')}")
    return items


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--text", default="")
    ap.add_argument("--image", type=Path, default=None)
    ap.add_argument("--top-k", type=int, default=2000)
    ap.add_argument("--show", type=int, default=5)
    args = ap.parse_args()

    tbl = ensure_media_table(connect())
    show_indices(tbl)
    show_corpus(tbl)
    print(f"\n  top_k_per_channel = {settings.top_k_per_channel}")

    embedder = SigLIP2Embedder(settings.siglip_model_id, settings.embed_device)
    svc = SearchService(embedder, LanceVectorIndex(tbl), hydrate_hits,
                        top_k_per_channel=settings.top_k_per_channel,
                        t_cluster_seconds=settings.t_cluster_seconds)

    img_b64 = base64.b64encode(args.image.read_bytes()).decode() if args.image else None

    async def go():
        for mt in (None, "image", "video"):
            await run(svc, args.text, img_b64, mt, args.top_k, args.show)

    asyncio.run(go())


if __name__ == "__main__":
    main()