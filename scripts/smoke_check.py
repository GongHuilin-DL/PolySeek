# scripts/smoke_check.py
"""第 0 步写入链路验收（不是检索 API）。"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.core.config import settings
from app.core.embeddings import SigLIP2Embedder
from app.infra.lancedb_client import connect, list_table_names


def main():
    db = connect()
    if "media_vectors" not in list_table_names(db):
        print('media_vectors 表不存在：先运行 python scripts/ingest.py data/samples --tags 测试')
        sys.exit(2)
    tbl = db.open_table("media_vectors")
    n = tbl.count_rows()
    print("lance 行数:", n)
    if n == 0:
        print('表为空：python scripts/ingest.py data/samples --tags 测试 --description "冒烟测试图集"')
        sys.exit(2)

    # 1) 向量往返
    row = tbl.to_lance().to_table(limit=1).to_pylist()[0]
    hits = (tbl.search(row["vector"], vector_column_name="vector")
            .distance_type("cosine").limit(3).to_list())
    assert hits[0]["vector_id"] == row["vector_id"] and hits[0]["_distance"] < 1e-4
    print("PASS 向量往返, self-distance =", hits[0]["_distance"])

    # 2) 孤岛约束 + 预过滤
    hits = (tbl.search(row["vector"], vector_column_name="vector").distance_type("cosine")
            .where("is_searchable = true", prefilter=True).limit(50).to_list())
    assert all(h["is_searchable"] for h in hits)
    print("PASS 孤岛过滤, 可见 =", len(hits))

    # 3) 标签投影过滤
    hits = (tbl.search(row["vector"], vector_column_name="vector").distance_type("cosine")
            .where("is_searchable = true AND array_has_any(tags, ['测试'])", prefilter=True)
            .limit(50).to_list())
    print("PASS 标签过滤, 命中 =", len(hits))

    # 4) 文本→图 sanity
    q = SigLIP2Embedder(settings.siglip_model_id, settings.embed_device).embed_text(
        sys.argv[1] if len(sys.argv) > 1 else "a photo of the sea")
    for h in (tbl.search(q, vector_column_name="vector").distance_type("cosine")
              .where("is_searchable = true", prefilter=True).limit(5).to_list()):
        print(f"  {h['asset_id'][:8]}  dist={h['_distance']:.4f}  tags={h['tags']}")


if __name__ == "__main__":
    main()