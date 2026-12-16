# scripts/annotate_glm.py
"""智谱云端批量图像标注：缓存优先 / 断点续跑 / 并发限流 / 预览-应用两段式。

产物:
  data/annot/glm_cache.jsonl   每资产一条（model/raw/usage/ts），评测的权威冻结产物
  data/annot/glm_report.json   汇总与标签词频

用法:
  $env:ZHIPU_API_KEY="你的key"
  python scripts/annotate_glm.py --limit 1                      # 验通
  python scripts/annotate_glm.py --limit 5                      # 看质量
  python scripts/annotate_glm.py --concurrency 3                # 全量
  python scripts/annotate_glm.py --apply                        # 缓存 → AI 建议(proposed)
  python scripts/annotate_glm.py --fill-queries                 # 缓存 → 填 P1 查询文本
"""
from __future__ import annotations

import sys
import json
import time
import uuid
import random
import argparse
import threading
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
import httpx
from sqlalchemy import select

from app.core.glm_vlm import GlmVlmClient, GlmFatal, GlmBlocked
from app.infra.db import SessionLocal
from app.infra.models import Asset, AnnotationSuggestion

CACHE_DIR = Path("data/annot")
# META_TAGS = {"ai标注", "测试", "真实数据", "演示视频", "图片", "照片", "图像", "画面", "作品"}
# VISUAL_WORDS = ("室内", "室外", "户外", "白天", "夜晚", "特写", "全身", "半身", "背景", "制服",
#                 "泳装", "和服", "长发", "短发", "微笑", "坐姿", "站姿", "多人", "单人",
#                 "床", "沙发", "窗", "镜", "浴室", "厨房", "车", "海", "街")
META_TAGS = {
    "ai标注", "测试", "真实数据", "演示视频", "图片", "照片", "图像", "画面", "作品",
    "截图", "封面", "示例", "样本", "预览", "缩略图", "原图", "壁纸", "头像",
    "插图", "表情包", "素材", "练习", "作业", "测试图", "参考图", "无意义", "重复",
}

VISUAL = (
    # 场景
    "室内", "室外", "户外", "白天", "夜晚", "办公室", "餐厅", "教室", "健身房",
    "森林", "山", "雪", "田野", "花园", "阳台", "走廊", "楼梯", "停车场", "机场",
    "车站", "商场", "超市", "酒吧", "夜店", "体育场", "泳池", "操场", "教堂", "寺庙", "桥",
    # 构图/景别
    "特写", "全身", "半身", "背景", "远景", "中景", "近景", "俯视", "仰视",
    "侧拍", "背影", "剪影", "逆光", "黑白", "彩色",
    # 人物属性
    "长发", "短发", "微笑", "坐姿", "站姿", "多人", "单人", "男性", "女性",
    "老人", "儿童", "戴眼镜", "帽子", "口罩", "胡须", "纹身", "耳环", "化妆",
    # 姿态动作
    "走路", "跑步", "躺", "拥抱", "牵手", "亲吻", "跳舞", "做饭", "吃饭",
    "看书", "开车", "游泳", "健身", "瑜伽",
    # 服装
    "制服", "泳装", "和服", "西装", "衬衫", "连衣裙", "裤子", "外套", "睡衣",
    "丝袜", "高跟鞋", "靴子",
    # 物件场景
    "床", "沙发", "窗", "镜", "浴室", "厨房", "车", "海", "街", "手机", "电脑",
    "书", "桌子", "椅子", "台灯", "电视", "花",
)


def load_cache(path: Path) -> dict:
    if not path.exists():
        return {}
    out = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            r = json.loads(line)
            out[(r["asset_id"], r["model"])] = r
    return out


def phrase_of(tags, desc, max_terms=3):
    tags = [t for t in (tags or [])
            if t and t not in META_TAGS and len(t) <= 8
            and not any("\u3040" <= c <= "\u30ff" for c in t)
            and not (2 <= len(t) <= 4 and not any(v in t for v in VISUAL_WORDS))]
    for combo in (tags[:max_terms], tags[1:max_terms + 1], tags[:2], tags[:1]):
        p = " ".join(dict.fromkeys(combo)).strip()
        if p:
            return p
    d = (desc or "").strip()
    for sep in ("。", "，", "；", ",", "."):
        d = d.split(sep)[0]
    return d.strip()[:14]


def do_annotate(args):
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    cache_path = args.cache
    cache = load_cache(cache_path)

    with SessionLocal() as s:
        q = select(Asset)
        if args.media_type != "all":
            q = q.where(Asset.media_type == args.media_type)
        assets = list(s.execute(q).scalars().all())
        if args.asset_id:
            want = set(args.asset_id)
            assets = [a for a in assets if a.asset_id in want]
        if args.only_missing:
            have = {r for r in s.execute(
                select(AnnotationSuggestion.asset_id)
                .where(AnnotationSuggestion.source == "ai")).scalars().all()}
            assets = [a for a in assets if a.asset_id not in have]

    assets = [a for a in assets if Path(a.file_path).is_file()]
    todo = [a for a in assets if args.force or (a.asset_id, args.model) not in cache]
    if args.limit:
        todo = todo[:args.limit]
    print(f"资产 {len(assets)} | 已缓存 {len(cache)} | 本次待标 {len(todo)} | model={args.model}")
    if not todo:
        print("无待标注资产")
        return

    http = httpx.Client(timeout=args.timeout,
                        limits=httpx.Limits(max_connections=args.concurrency * 2))
    client = GlmVlmClient(model=args.model, max_side=args.max_side,
                          jpeg_quality=args.jpeg_quality, http=http)
    lock = threading.Lock()
    gate = threading.Lock()
    next_slot = [0.0]
    fh = cache_path.open("a", encoding="utf-8")
    stat = Counter()
    tags_freq = Counter()
    t0 = time.perf_counter()

    def work(a):
        if args.min_interval > 0:
            with gate:
                now = time.perf_counter()
                wait = max(0.0, next_slot[0] - now)
                next_slot[0] = max(now, next_slot[0]) + args.min_interval
            if wait:
                time.sleep(wait)
        rec = {"asset_id": a.asset_id, "file_path": a.file_path, "model": args.model,
               "ts": time.strftime("%Y-%m-%dT%H:%M:%S")}
        try:
            r = client.caption(Path(a.file_path).read_bytes())
            rec.update(status="ok" if r.tags else "parse_failed",
                       description=r.description, tags=r.tags, has_mosaic=r.has_mosaic,
                       raw=client.last_raw, usage=client.last_usage)
        except GlmBlocked as e:
            rec.update(status="blocked", error=str(e)[:300])
        except GlmFatal:
            raise
        except Exception as e:
            rec.update(status="failed", error=f"{type(e).__name__}: {e}"[:300])
        return rec

    try:
        with ThreadPoolExecutor(max_workers=args.concurrency) as ex:
            futs = {ex.submit(work, a): a for a in todo}
            for i, fu in enumerate(as_completed(futs), 1):
                a = futs[fu]
                try:
                    rec = fu.result()
                except GlmFatal as e:
                    print(f"\n✗ 致命错误，终止：{e}")
                    print("  请检查 ZHIPU_API_KEY / 账户余额；模型名可试 --model glm-4v-flash")
                    break
                with lock:
                    fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
                    fh.flush()
                    cache[(rec["asset_id"], rec["model"])] = rec
                    stat[rec["status"]] += 1
                    tags_freq.update(rec.get("tags") or [])
                if i % 20 == 0 or i == len(todo):
                    el = time.perf_counter() - t0
                    print(f"  {i}/{len(todo)} | {dict(stat)} | {el:.0f}s | {i/max(el,1e-9):.2f} 张/秒")
                if rec["status"] != "ok":
                    print(f"  [{rec['status']}] {a.asset_id[:8]} {Path(a.file_path).name} "
                          f"{rec.get('error','')[:120]}")
    finally:
        fh.close()
        http.close()

    ok = [r for r in cache.values() if r.get("status") == "ok"]
    report = {"model": args.model, "stat": dict(stat), "cached_ok": len(ok),
              "distinct_tags": len(tags_freq), "top_tags": tags_freq.most_common(50)}
    (CACHE_DIR / "glm_report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n✓ 缓存 → {cache_path}")
    print(f"  本次 {dict(stat)} | 累计可用 {len(ok)} | 不同标签 {len(tags_freq)}")
    print(f"  高频标签: {tags_freq.most_common(20)}")


def do_apply(args):
    cache = load_cache(args.cache)
    recs = [r for r in cache.values() if r.get("status") == "ok" and r["model"] == args.model]
    cols = set(AnnotationSuggestion.__table__.columns.keys())
    print(f"AnnotationSuggestion 列: {sorted(cols)}")
    print(f"可用缓存 {len(recs)} 条")

    def mk(aid, kind, value):
        d = {"suggestion_id": str(uuid.uuid4()), "asset_id": aid, "kind": kind,
             "value": value, "source": "ai", "status": "proposed"}
        return AnnotationSuggestion(**{k: v for k, v in d.items() if k in cols})

    n_new = 0
    with SessionLocal() as s:
        exist = {(r.asset_id, r.kind, r.value) for r in
                 s.execute(select(AnnotationSuggestion)).scalars().all()}
        plan = []
        for r in recs:
            aid = r["asset_id"]
            if r.get("description"):
                plan.append((aid, "description", r["description"]))
            for t in (r.get("tags") or [])[:args.max_tags]:
                plan.append((aid, "tag", t))
        plan = [(a, k, v) for a, k, v in plan if (a, k, v) not in exist]
        print(f"待新增建议 {len(plan)} 条（已去重）")
        if not args.apply:
            for a, k, v in plan[:15]:
                print(f"  {a[:8]} {k:11s} {v}")
            print("\n（预览模式，加 --apply 实际写入）")
            return
        for a, k, v in plan:
            s.add(mk(a, k, v))
            n_new += 1
        s.commit()
    print(f"\n✓ 已写入 {n_new} 条 proposed 建议")
    print("  下一步：管理面板「标注审核」批量批准 → 自动同步 LanceDB 投影")


def do_fill_queries(args):
    qp = Path("data/eval/p1/queries.jsonl")
    cache = load_cache(args.cache)
    by_asset = {r["asset_id"]: r for r in cache.values() if r.get("status") == "ok"}
    if not by_asset:
        print("✗ 缓存无可用标注")
        return
    queries = [json.loads(l) for l in qp.read_text(encoding="utf-8").splitlines() if l.strip()]
    pool = sorted(by_asset)
    rnd = random.Random(20261213)
    used = {"".join(q["text"].split()).lower() for q in queries if q.get("text")}
    filled, left = 0, 0
    for q in queries:
        if not q.get("todo"):
            continue
        aid = q.get("image_asset_id")
        if aid not in by_asset:
            aid = rnd.choice(pool)
            q["text_seed_asset_id"] = aid
        r = by_asset[aid]
        p = phrase_of(r.get("tags"), r.get("description"))
        if not p or "".join(p.split()).lower() in used:
            left += 1
            continue
        used.add("".join(p.split()).lower())
        q["text"] = p
        q.pop("todo", None)
        q["text_source"] = "glm"
        q["needs_review"] = True
        filled += 1
        print(f"  {q['id']} ({q['kind']}) → 「{p}」")
    qp.write_text("\n".join(json.dumps(q, ensure_ascii=False) for q in queries) + "\n", encoding="utf-8")
    md = qp.with_name("queries_review.md")
    lines = ["# 查询文本复核（GLM 派生）", ""]
    for q in queries:
        if q.get("needs_review"):
            lines.append(f"- **{q['id']}** ({q['kind']}, {q['split']}) 「{q['text']}」")
        elif q.get("todo"):
            lines.append(f"- **{q['id']}** ⚠ 仍需人工：{q['todo']}")
    md.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"\n✓ 填充 {filled} | 仍待人工 {left} | 复核清单 → {md}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--model", default="glm-4.6v-flash")
    ap.add_argument("--media-type", choices=["image", "video", "all"], default="image")
    ap.add_argument("--cache", type=Path, default=CACHE_DIR / "glm_cache.jsonl")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--asset-id", action="append", default=[])
    ap.add_argument("--concurrency", type=int, default=3)
    ap.add_argument("--min-interval", type=float, default=0.0, help="请求最小间隔秒，限流用")
    ap.add_argument("--max-side", type=int, default=1024)
    ap.add_argument("--jpeg-quality", type=int, default=85)
    ap.add_argument("--timeout", type=float, default=120.0)
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--only-missing", action="store_true")
    ap.add_argument("--max-tags", type=int, default=6)
    ap.add_argument("--apply", action="store_true", help="配合默认模式=写入建议")
    ap.add_argument("--import-only", action="store_true", help="只做缓存→建议导入")
    ap.add_argument("--fill-queries", action="store_true")
    args = ap.parse_args()

    if args.fill_queries:
        do_fill_queries(args)
    elif args.import_only or args.apply:
        do_apply(args)
    else:
        do_annotate(args)


if __name__ == "__main__":
    main()