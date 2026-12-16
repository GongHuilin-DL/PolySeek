# scripts/diagnose_bbox.py
"""诊断人脸 bbox 数据：确认人脸框画不出的根因。"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import httpx
from app.infra.lancedb_client import connect, ensure_face_table

BASE = "http://127.0.0.1:8000"


def main():
    # 1. LanceDB face_vectors 的 bbox 填充情况
    tbl = ensure_face_table(connect())
    df = tbl.to_pandas()
    print(f"=== LanceDB face_vectors: {len(df)} 行 ===")
    if "bbox" in df.columns:
        non_null = df["bbox"].notna() & (df["bbox"].astype(str).str.strip() != "")
        print(f"bbox 非空: {non_null.sum()} / {len(df)}")
        for s in df[non_null]["bbox"].head(3).tolist():
            print(f"  样本: {repr(s)[:120]}")
        if non_null.sum() == 0:
            print("  ⚠ bbox 全为空 → 需要重新入库人脸（入库时写入 bbox）")
    else:
        print("  ⚠ face_vectors 没有 bbox 列")

    if "person_id" in df.columns:
        print(f"person_id 非空: {df['person_id'].notna().sum()} / {len(df)}")

    # 2. /api/admin/persons 返回的 bbox
    print("\n=== GET /api/admin/persons ===")
    try:
        r = httpx.get(f"{BASE}/api/admin/persons", timeout=30)
        data = r.json()
        if data:
            p0 = data[0]
            print(f"第一个身份 {p0['person_id']}, face_count={p0['face_count']}")
            f0 = p0.get("faces", [{}])[0] if p0.get("faces") else {}
            print(f"  faces[0].bbox      = {repr(f0.get('bbox'))[:120]}")
            print(f"  faces[0].file_path = {f0.get('file_path')}")
        else:
            print("  ⚠ 返回空列表")
    except Exception as e:
        print(f"  ⚠ 请求失败: {e}")


if __name__ == "__main__":
    main()