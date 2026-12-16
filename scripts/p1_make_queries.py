# scripts/p1_make_queries.py
"""生成 P1 查询集骨架：分层 + 确定性采样 + 区分度校验。

全自动：image / face / tag / negative
需人工填描述：text / mixed（生成后带 todo 字段，池构建会自动跳过）
用法:
  python scripts/p1_make_queries.py
  python scripts/p1_make_queries.py --seed 20261213 --out data/eval/p1/queries.jsonl
"""
from __future__ import annotations

import sys
import json
import random
import argparse
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from collections import Counter
from sqlalchemy import select

from app.infra.db import SessionLocal
from app.infra.models import Asset, AssetTag, Face, Tag

QUOTA = {"image": 12, "mixed": 14, "text": 12, "tag": 10, "face": 10, "negative": 10}

NEGATIVE_TEXTS = [
    "雪山 滑雪 冬季运动", "电路板 焊点 微距", "手写 数学 公式 黑板",
    "星空 银河 长曝光", "沙漠 骆驼 沙丘", "海底 珊瑚 潜水",
    "显微镜 细胞 切片", "建筑 蓝图 施工图", "农田 收割机 麦浪",
    "化学 实验 烧杯 滴定",
]


def match_count(spec, assets, tags_map):
    n = 0
    for a in assets:
        if spec.get("media_type") and a.media_type != spec["media_type"]:
            continue
        if spec.get("duration_gte") is not None and (a.duration or 0) < spec["duration_gte"]:
            continue
        if spec.get("duration_lte") is not None and (a.duration or 0) > spec["duration_lte"]:
            continue
        tg = set(tags_map.get(a.asset_id, []))
        if spec.get("tags_any") and not (tg & set(spec["tags_any"])):
            continue
        if spec.get("tags_all") and not set(spec["tags_all"]) <= tg:
            continue
        n += 1
    return n


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--seed", type=int, default=20261213)
    ap.add_argument("--out", type=Path, default=Path("data/eval/p1/queries.jsonl"))
    args = ap.parse_args()
    rnd = random.Random(args.seed)

    with SessionLocal() as s:
        assets = list(s.execute(select(Asset)).scalars().all())
        tagrows = s.execute(select(AssetTag.asset_id, Tag.name)
                            .join(Tag, Tag.tag_id == AssetTag.tag_id)).all()
        face_aids = {r for r in s.execute(select(Face.asset_id)).scalars().all()}

    tags_map = {}
    for aid, name in tagrows:
        tags_map.setdefault(aid, []).append(name)
    tag_counts = Counter(name for _, name in tagrows)

    images = [a for a in assets if a.media_type == "image" and Path(a.file_path).is_file()]
    face_images = [a for a in images if a.asset_id in face_aids]
    videos = [a for a in assets if a.media_type == "video"]
    print(f"可用图片 {len(images)} | 含人脸图片 {len(face_images)} | 视频 {len(videos)}")
    print(f"标签分布: {dict(tag_counts)}")

    # —— 区分度合格的 tag/结构化查询（命中 3..200 个资产）——
    cand_specs = [{"tags_any": [t]} for t, c in tag_counts.items() if 3 <= c <= 200]
    cand_specs += [{"media_type": "video"}]
    for lo, hi in [(0, 8), (8, 15), (15, 30), (30, 999)]:
        cand_specs.append({"media_type": "video", "duration_gte": lo, "duration_lte": hi})
    specs = []
    for sp in cand_specs:
        c = match_count(sp, assets, tags_map)
        if 3 <= c <= 200:
            specs.append((sp, c))
    rnd.shuffle(specs)
    specs = specs[:QUOTA["tag"]]
    if len(specs) < QUOTA["tag"]:
        print(f"⚠ 区分度合格的标签/结构化查询只有 {len(specs)} 个（目标 {QUOTA['tag']}）")

    queries, warn = [], []

    def emit(kind, expect, **kw):
        queries.append({"id": f"q{len(queries)+1:03d}", "kind": kind, "expect": expect, **kw})

    for a in rnd.sample(images, min(QUOTA["image"], len(images))):
        emit("image", "some", image_asset_id=a.asset_id,
             notes=f"以图搜图：{Path(a.file_path).name}")

    for a in rnd.sample(images, min(QUOTA["mixed"], len(images))):
        emit("mixed", "some", image_asset_id=a.asset_id, text="",
             todo="填写与该图相关的中文描述（4-12字，避免直接抄文件名）",
             notes=f"混合检索：{Path(a.file_path).name}")

    for i in range(QUOTA["text"]):
        emit("text", "some", text="",
             todo="填写真实业务查询描述（4-12字）", notes=f"纯文本 #{i+1}")

    for sp, c in specs:
        emit("tag", "some", filters={**sp, "mode": "both"}, notes=f"结构化查询，命中 {c} 个资产")

    if len(face_images) >= 1:
        for a in rnd.sample(face_images, min(QUOTA["face"], len(face_images))):
            emit("face", "some", face_image_asset_id=a.asset_id,
                 notes=f"人脸检索：{Path(a.file_path).name}")
    else:
        warn.append("库中无含人脸的图片，face 查询未生成")

    for t in NEGATIVE_TEXTS[:QUOTA["negative"]]:
        emit("negative", "none", text=t, notes="负例：库中应无此内容")

    # —— 按 kind 分层 60/40 拆分 ——
    by_kind = {}
    for q in queries:
        by_kind.setdefault(q["kind"], []).append(q)
    for kind, lst in by_kind.items():
        rnd.shuffle(lst)
        cut = max(1, int(round(len(lst) * 0.6)))
        for i, q in enumerate(lst):
            q["split"] = "dev" if i < cut else "test"

    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text("\n".join(json.dumps(q, ensure_ascii=False) for q in queries) + "\n", encoding="utf-8")

    stat = Counter((q["kind"], q["split"]) for q in queries)
    n_todo = sum(1 for q in queries if q.get("todo"))
    print(f"\n✓ 查询集 → {args.out}  共 {len(queries)} 条")
    for kind in QUOTA:
        d, t = stat[(kind, "dev")], stat[(kind, "test")]
        print(f"  {kind:9s} dev={d:2d} test={t:2d} 合计={d+t:2d}")
    print(f"  dev 总计 {sum(1 for q in queries if q['split']=='dev')} | "
          f"test 总计 {sum(1 for q in queries if q['split']=='test')}")
    print(f"\n⚠ 需人工填写描述: {n_todo} 条（text {QUOTA['text']} + mixed {QUOTA['mixed']}）")
    for w in warn:
        print(f"⚠ {w}")

    md = args.out.with_name("queries_todo.md")
    lines = ["# 待填写查询描述", "",
             "填完后删除该行的 `todo` 字段；池构建会自动跳过带 todo 的查询。", ""]
    for q in queries:
        if q.get("todo"):
            ref = q.get("image_asset_id", "")
            lines.append(f"- **{q['id']}** ({q['kind']}, {q['split']}) {q['todo']}"
                         + (f"  参考资产: `{ref}`" if ref else ""))
    md.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"✓ 待办清单 → {md}")


if __name__ == "__main__":
    main()