# app/core/face_cluster.py
"""人脸身份聚类：使用 DBSCAN 对人脸嵌入进行无监督聚类。
嵌入从 LanceDB face_vectors 读取，聚类结果写入 SQLite faces.person_id。
"""
from __future__ import annotations

import numpy as np
from sklearn.cluster import DBSCAN
from sqlalchemy import select

from app.core import graceful_exit as graceful
from app.infra.db import SessionLocal
from app.infra.lancedb_client import _sql_str_list, connect, ensure_face_table, upsert_rows
from app.infra.models import Face

def cluster_faces(
    eps: float = 0.6,
    min_samples: int = 2,
    metric: str = "cosine",
) -> dict[str, str]:
    """对人脸嵌入进行 DBSCAN 聚类。"""
    # 1. 从 LanceDB 读取所有人脸嵌入
    db = connect()
    tbl = ensure_face_table(db)
    row_count = tbl.count_rows()
    
    if row_count < min_samples:
        print(f"人脸数量不足 ({row_count} < {min_samples})，跳过聚类")
        return {}
    
    print(f"从 LanceDB 加载 {row_count} 个人脸嵌入...")
    
    # S9：只读必要列，避免把 512 维之外的全表列读进 pandas；行顺序严格保持
    rows = tbl.to_lance().to_table(columns=["vector_id", "vector"]).to_pylist()
    # 关键：schema 字段名是 vector_id（注释说 = face_id）
    face_ids = [r["vector_id"] for r in rows]
    embeddings = np.array([r["vector"] for r in rows])
    
    graceful.checkpoint("face_cluster:loaded")
    
    # 2. 归一化（如果还没归一化）
    norms = np.linalg.norm(embeddings, axis=1, keepdims=True)
    embeddings = embeddings / (norms + 1e-8)
    
    # 3. DBSCAN 聚类
    print(f"运行 DBSCAN (eps={eps}, min_samples={min_samples}, metric={metric})...")
    clusterer = DBSCAN(eps=eps, min_samples=min_samples, metric=metric)
    labels = clusterer.fit_predict(embeddings)
    graceful.checkpoint("face_cluster:dbscan")
    
    # 4. 生成 person_id
    import uuid
    unique_labels = set(labels)
    n_clusters = len([l for l in unique_labels if l >= 0])
    n_noise = list(labels).count(-1)
    
    print(f"聚类结果: {n_clusters} 个身份, {n_noise} 个噪声点")
    
    label_to_person = {}
    for label in unique_labels:
        if label >= 0:
            person_id = f"person_{uuid.uuid4().hex[:8]}"
            label_to_person[label] = person_id
    
    # 5. 映射 face_id -> person_id
    face_to_person = {}
    for face_id, label in zip(face_ids, labels):
        if label >= 0:
            face_to_person[face_id] = label_to_person[label]
        else:
            face_to_person[face_id] = None
    
    return face_to_person

def save_clusters(face_to_person: dict[str, str | None], *, batch: int = 500):
    """将聚类结果保存到数据库。
    face_to_person 的 key 是 vector_id（LanceDB），需要通过 asset_id 关联到 SQLite faces 表。
    """
    # 1. 从 LanceDB 读取 vector_id -> asset_id 映射
    db = connect()
    tbl = ensure_face_table(db)
    # S9：只读 2 列做映射，不再把整表（含向量）读入 pandas
    vec_to_asset = {r["vector_id"]: r["asset_id"] for r in
                    tbl.to_lance().to_table(columns=["vector_id", "asset_id"]).to_pylist()}
    
    # 2. 按 asset_id 分组，统计每个资产下的人脸数
    asset_face_counts = {}
    for vec_id, person_id in face_to_person.items():
        asset_id = vec_to_asset.get(vec_id)
        if asset_id is None:
            continue
        if asset_id not in asset_face_counts:
            asset_face_counts[asset_id] = {"total": 0, "clustered": 0}
        asset_face_counts[asset_id]["total"] += 1
        if person_id is not None:
            asset_face_counts[asset_id]["clustered"] += 1
    
    # 3. 由于 SQLite faces 表没有 vector_id，我们用 asset_id 维度保存
    # 简单方案：给每个 asset 的所有人脸统一分配 person_id（按出现最多的 person_id）
    # 但这会丢失同一张图多人脸的情况
    
    # 更精确方案：在 SQLite faces 表里按 bbox 匹配
    # 但 faces 表里目前没有 embedding，无法直接匹配
    
    # 实用方案：把 person_id 信息存到 asset 的 description 字段（临时方案）
    # 或者：在 SQLite faces 表里插入新记录（以 vector_id 为 face_id）
    
    # 推荐方案：把 vector_id 当作 face_id 插入 faces 表
    with SessionLocal() as s:
        for vec_id, person_id in face_to_person.items():
            asset_id = vec_to_asset.get(vec_id)
            if asset_id is None:
                continue
            # 检查是否已存在
            existing = s.get(Face, vec_id)
            if existing is None:
                # 新建记录（用 vector_id 作为 face_id）
                s.add(Face(
                    face_id=vec_id,
                    asset_id=asset_id,
                    bbox=None,
                    timestamp=None,
                    model_version="buffalo_l",
                    person_id=person_id,
                ))
            else:
                existing.person_id = person_id
        s.commit()
    
        # —— 同步 person_id 到 LanceDB face_vectors（S9：按 vector_id 分块） ——
        # ★ 两处修复：
        #   1) 原实现遍历【表内全部 vector_id】，对每行写 face_to_person.get(...)。
        #      一旦传入的是聚类子集（增量/限定范围），表内其余行的 person_id
        #      会被写成 None —— 清空历史身份聚类，且与 SQLite faces 表不一致。
        #      现在只处理本次映射覆盖、且确实存在于表中的 vector_id。
        #   2) 原实现无条件 upsert 全部行（含 512 维向量），8 万行会重写整表、
        #      每批一个新 version/fragment。现在做漂移检测：person_id 已等于
        #      目标值的行不写，既减少额外磁盘占用，也不动无关行。
        db = connect()
        tbl = ensure_face_table(db)
        existing = {r["vector_id"] for r in
                    tbl.to_lance().to_table(columns=["vector_id"]).to_pylist()}
        ids = [v for v in face_to_person if v in existing]
        size = max(1, int(batch))
        total = 0
        for i in range(0, len(ids), size):
            graceful.checkpoint("face_cluster:chunk")
            part = ids[i:i + size]
            rows = tbl.to_lance().to_table(
                filter=f"vector_id IN ({_sql_str_list(part)})").to_pylist()
            fixed = []
            for r in rows:
                want = face_to_person.get(r["vector_id"])
                if r.get("person_id") == want:
                    continue
                r["person_id"] = want
                fixed.append(r)
            if fixed:
                upsert_rows(tbl, fixed)
                total += len(fixed)
        print(f"✓ LanceDB person_id 已同步 ({total} 行变更 / {len(ids)} 行参与聚类)")

    n_clustered = sum(1 for pid in face_to_person.values() if pid is not None)
    print(f"✓ 保存聚类结果: {n_clustered}/{len(face_to_person)} 个人脸已分配身份")

def get_person_stats() -> dict:
    """获取身份聚类统计信息。"""
    with SessionLocal() as s:
        faces = s.execute(select(Face)).scalars().all()
    
    person_counts = {}
    for f in faces:
        pid = f.person_id
        if pid is not None:
            person_counts[pid] = person_counts.get(pid, 0) + 1
    
    return {
        "total_faces": len(faces),
        "clustered_faces": sum(person_counts.values()),
        "n_persons": len(person_counts),
        "person_distribution": sorted(person_counts.values(), reverse=True),
    }