# scripts/p1_caption_queries.py
"""用 VLM 为 P1 查询集自动填充描述文本（人工只需复核）。

- mixed 类：caption 其 image_asset_id 对应图片
- text  类：确定性采样一张真实图片作种子，caption 后取短语（种子仅溯源，不入查询）
- 从 VlmResult.tags 派生 4-14 字短语；剔除元标签与人名
- 结果缓存到 captions.json，可断点续跑
- 短语碰撞（同质库高发）会尝试备选组合，仍碰撞则保留 todo 交人工

用法:
  python scripts/p1_caption_queries.py --dry-run --limit 3     # 先验证 3 张
  python scripts/p1_caption_queries.py                          # 全量填充
  python scripts/p1_caption_queries.py --device cpu             # 显存不足时
"""
from __future__ import annotations

import sys
import os
import json
import random
import argparse
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import select

from app.core.vlm import MockVlmClient, Qwen25VlClient
from app.infra.db import SessionLocal
from app.infra.models import Asset

OUT = Path("data/eval/p1")
META_TAGS = {"ai标注", "测试", "真实数据", "演示视频", "图片", "照片", "图像", "画面", "作品"}


def norm(t: str) -> str:
    return "".join(t.split()).lower()


def is_person_name(t: str) -> bool:
    """人名启发式：含日文假名，或 2-4 字纯汉字且无场景/属性词。"""
    if any("\u3040" <= c <= "\u30ff" for c in t):
        return True
    visual = ("室内", "室外", "户外", "白天", "夜晚", "特写", "全身", "半身", "背景",
              "制服", "泳装", "和服", "长发", "短发", "微笑", "坐姿", "站姿", "多人",
              "单人", "床", "沙发", "窗", "镜", "浴室", "厨房", "车", "海", "街")
    if 2 <= len(t) <= 4 and not any(v in t for v in visual):
        return True
    return False


def phrases(res, max_terms: int):
    """产出候选短语，按优先级。"""
    tags = [t for t in (res.tags or [])
            if t and t not in META_TAGS and not is_person_name(t) and len(t) <= 8]
    seen = set()
    for combo in (tags[:max_terms], tags[1:max_terms + 1], tags[:2], tags[2:4], tags[:1]):
        p = " ".join(dict.fromkeys(combo)).strip()
        if p and norm(p) not in seen:
            seen.add(norm(p))
            yield p
    desc = (res.description or "").strip()
    if desc:
        for sep in ("。", "，", "；", ",", "."):
            desc = desc.split(sep)[0]
        d = desc.strip()[:14]
        if d and norm(d) not in seen:
            yield d


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--queries", type=Path, default=OUT / "queries.jsonl")
    ap.add_argument("--cache", type=Path, default=OUT / "captions.json")
    ap.add_argument("--model-id", default="Qwen/Qwen2.5-VL-7B-Instruct")
    ap.add_argument("--device", default="auto")
    ap.add_argument("--max-terms", type=int, default=3)
    ap.add_argument("--seed", type=int, default=20261213)
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--allow-mock", action="store_true", help="仅联调管路，产物不可用于评测")
    args = ap.parse_args()

    if os.getenv("MOCK_VLM") and not args.allow_mock:
        print("✗ 检测到 MOCK_VLM 环境变量。Mock 标签恒定会毁掉评测集。")
        print("  请 unset MOCK_VLM，或加 --allow-mock 仅做管路联调。")
        sys.exit(2)

    queries = [json.loads(l) for l in args.queries.read_text(encoding="utf-8").splitlines() if l.strip()]
    with SessionLocal() as s:
        assets = {a.asset_id: a for a in s.execute(select(Asset)).scalars().all()}
    images = sorted(aid for aid, a in assets.items()
                    if a.media_type == "image" and Path(a.file_path).is_file())
    if not images:
        print("✗ 库中无可用图片")
        sys.exit(1)

    cache = json.loads(args.cache.read_text(encoding="utf-8")) if args.cache.exists() else {}
    client = MockVlmClient() if args.allow_mock else Qwen25VlClient(args.model_id, args.device)
    print(f"VLM: {'Mock（仅联调）' if args.allow_mock else args.model_id} | device={args.device}")
    print(f"可用图片 {len(images)} | 缓存 {len(cache)} 条\n")

    used = {norm(q["text"]) for q in queries if q.get("text")}
    rnd = random.Random(args.seed)
    targets = [q for q in queries if q.get("todo")]
    if args.limit:
        targets = targets[:args.limit]

    filled, collided, failed = 0, [], []
    for i, q in enumerate(targets, 1):
        qid = q["id"]
        aid = q.get("image_asset_id")
        if not aid:
            aid = rnd.choice(images)
            q["text_seed_asset_id"] = aid
        a = assets.get(aid)
        if a is None or not Path(a.file_path).is_file():
            failed.append((qid, "种子图片不可用"))
            continue

        key = f"{aid}|{'mock' if args.allow_mock else args.model_id}"
        if key in cache:
            res_d = cache[key]
        else:
            try:
                r = client.caption(Path(a.file_path).read_bytes())
                res_d = {"description": r.description, "tags": r.tags, "has_mosaic": r.has_mosaic}
            except Exception as e:
                failed.append((qid, f"{type(e).__name__}: {e}"))
                print(f"[{i}/{len(targets)}] {qid} ✗ {type(e).__name__}: {str(e)[:120]}")
                continue
            cache[key] = res_d
            args.cache.parent.mkdir(parents=True, exist_ok=True)
            args.cache.write_text(json.dumps(cache, ensure_ascii=False, indent=2), encoding="utf-8")

        class R:
            description = res_d.get("description", "")
            tags = res_d.get("tags", [])

        pick = None
        for p in phrases(R(), args.max_terms):
            if norm(p) not in used:
                pick = p
                break
        if pick is None:
            collided.append(qid)
            print(f"[{i}/{len(targets)}] {qid} ⚠ 短语全部碰撞，保留 todo")
            continue

        used.add(norm(pick))
        q["text"] = pick
        q.pop("todo", None)
        q["text_source"] = "vlm-mock" if args.allow_mock else "vlm"
        q["needs_review"] = True
        filled += 1
        print(f"[{i}/{len(targets)}] {qid} ({q['kind']}) → 「{pick}」  tags={R.tags}")

    if not args.dry_run:
        args.queries.write_text("\n".join(json.dumps(q, ensure_ascii=False) for q in queries) + "\n",
                                encoding="utf-8")
        md = args.queries.with_name("queries_review.md")
        lines = ["# 查询文本复核清单", "",
                 "VLM 自动派生，请逐条确认是否贴合真实检索意图；改完把 `needs_review` 删掉。", ""]
        for q in queries:
            if q.get("needs_review"):
                ref = q.get("image_asset_id") or q.get("text_seed_asset_id", "")
                lines.append(f"- **{q['id']}** ({q['kind']}, {q['split']}) 「{q['text']}」  参考: `{ref}`")
            elif q.get("todo"):
                lines.append(f"- **{q['id']}** ({q['kind']}) ⚠ 仍需人工填写：{q['todo']}")
        md.write_text("\n".join(lines) + "\n", encoding="utf-8")
        print(f"\n✓ 查询集 → {args.queries}")
        print(f"✓ 复核清单 → {md}")

    left = sum(1 for q in queries if q.get("todo"))
    print(f"\n填充 {filled} | 碰撞 {len(collided)} {collided} | 失败 {len(failed)}")
    for qid, err in failed:
        print(f"  ✗ {qid}: {err}")
    print(f"剩余待人工 {left} 条")
    if args.allow_mock:
        print("⚠ 本次为 Mock 产物，禁止用于正式评测。")


if __name__ == "__main__":
    main()