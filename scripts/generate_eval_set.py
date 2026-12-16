"""生成基于现有合成数据的评估集。
输出：data/eval/queries.jsonl
每行格式：{"query_type": "visual|text|tag", "query": "...", "relevant": ["asset_id", ...]}
"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import base64
import json

from sqlalchemy import select

from app.infra.db import SessionLocal
from app.infra.models import Asset


def main():
    outdir = Path("data/eval")
    outdir.mkdir(parents=True, exist_ok=True)
    
    with SessionLocal() as s:
        assets = s.execute(select(Asset).where(Asset.media_type == "image")).scalars().all()
    
    queries = []
    
    # 1. 以图搜图：每张图片做一次自检索
    for a in assets:
        img_b64 = base64.b64encode(Path(a.file_path).read_bytes()).decode()
        queries.append({
            "query_type": "visual",
            "query": img_b64,
            "relevant": [a.asset_id]
        })
    
    # 2. 标签检索：用"测试"作为查询词，期望召回所有带"测试"标签的图片
    queries.append({
        "query_type": "tag",
        "query": "测试",
        "relevant": [a.asset_id for a in assets]  # 所有图片都有"测试"标签
    })
    
    # 3. 文本检索：用"测试图片"作为查询词
    queries.append({
        "query_type": "text",
        "query": "测试图片",
        "relevant": [a.asset_id for a in assets]
    })
    
    # 4. 负例查询：用不存在的标签
    queries.append({
        "query_type": "tag",
        "query": "不存在的标签",
        "relevant": []
    })
    
    outpath = outdir / "queries.jsonl"
    with open(outpath, "w", encoding="utf-8") as f:
        for q in queries:
            f.write(json.dumps(q, ensure_ascii=False) + "\n")
    
    print(f"生成 {len(queries)} 条查询 → {outpath}")
    print(f"  - 以图搜图: {len(assets)} 条")
    print(f"  - 标签检索: 1 条")
    print(f"  - 文本检索: 1 条")
    print(f"  - 负例查询: 1 条")


if __name__ == "__main__":
    main()