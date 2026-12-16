# scripts/annotate_vlm.py
"""多后端批量图像标注：本地/云端混合、故障转移、断点续跑、预览-应用两段式。
   为了让脚本具备“容错能力”（自动跳过缓存中无效的 asset_id，而不是直接崩溃）

用法:
  python scripts/annotate_vlm.py --list-providers
  python scripts/annotate_vlm.py --providers ollama,dashscope --probe
  python scripts/annotate_vlm.py --providers ollama,dashscope,siliconflow --limit 5
  python scripts/annotate_vlm.py --providers ollama,dashscope --concurrency 3
  python scripts/annotate_vlm.py --import-only          # 预览要写入的建议
  python scripts/annotate_vlm.py --apply                # 写入 proposed 建议
  python scripts/annotate_vlm.py --fill-queries         # 填 P1 查询文本

环境变量:
  VLM_PROVIDERS="ollama,dashscope"
  VLM_MODELS="ollama=qwen2.5vl:7b,dashscope=qwen-vl-max"
  VLM_BASE_URLS="ollama=http://127.0.0.1:11434/v1"
  VLM_RPM="dashscope=60"
  各 provider 的 Key 见 --list-providers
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

import os
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from sqlalchemy import select

from app.core.vlm_backends import (PROVIDERS, VlmPool, build_pool,
                                   BackendFatal, ContentBlocked)
from app.infra.db import SessionLocal
from app.infra.models import Asset, AnnotationSuggestion

CACHE_DIR = Path("data/annot")
# META_TAGS = {"ai标注", "测试", "真实数据", "演示视频", "图片", "照片", "图像", "画面", "作品"}
# VISUAL = ("室内", "室外", "户外", "白天", "夜晚", "特写", "全身", "半身", "背景", "制服", "泳装",
#           "和服", "长发", "短发", "微笑", "坐姿", "站姿", "多人", "单人", "床", "沙发", "窗",
#           "镜", "浴室", "厨房", "车", "海", "街")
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


def kv(pairs: list[str]) -> dict:
    out = {}
    for p in pairs or []:
        if "=" in p:
            k, v = p.split("=", 1)
            out[k.strip()] = v.strip()
    return out


def env_kv(name: str) -> dict:
    return kv([x for x in os.getenv(name, "").split(",") if x.strip()])


def load_cache(path: Path) -> dict:
    if not path.exists():
        return {}
    out = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            r = json.loads(line)
            out[r["asset_id"]] = r      # 一个资产只保留最新成功记录
    return out


def phrase_of(tags, desc, max_terms=3):
    tags = [t for t in (tags or [])
            if t and t not in META_TAGS and len(t) <= 8
            and not any("\u3040" <= c <= "\u30ff" for c in t)
            and not (2 <= len(t) <= 4 and not any(v in t for v in VISUAL))]
    for combo in (tags[:max_terms], tags[1:max_terms + 1], tags[:2], tags[:1]):
        p = " ".join(dict.fromkeys(combo)).strip()
        if p:
            return p
    d = (desc or "").strip()
    for sep in ("。", "，", "；", ",", "."):
        d = d.split(sep)[0]
    return d.strip()[:14]


def make_pool(args) -> VlmPool:
    providers = [x.strip() for x in (args.providers or os.getenv("VLM_PROVIDERS", "")).split(",") if x.strip()]
    if not providers:
        print("✗ 未指定后端：--providers 或 VLM_PROVIDERS")
        sys.exit(2)
    models = {**env_kv("VLM_MODELS"), **kv(args.model)}
    bases = {**env_kv("VLM_BASE_URLS"), **kv(args.base_url)}
    rpms = {k: float(v) for k, v in {**env_kv("VLM_RPM"), **kv(args.rpm)}.items()}
    print(f"后端 {providers} | models={models} | rpm={rpms}")
    return build_pool(providers, models, bases, rpm=rpms,
                      concurrency_hint=args.concurrency, max_side=args.max_side,
                      jpeg_quality=args.jpeg_quality, timeout=args.timeout,
                      max_retries=args.max_retries)


def pick_assets(args):
    with SessionLocal() as s:
        q = select(Asset)
        if args.media_type != "all":
            q = q.where(Asset.media_type == args.media_type)
        assets = list(s.execute(q).scalars().all())
        if args.asset_id:
            want = set(args.asset_id)
            assets = [a for a in assets if a.asset_id in want]
        if args.only_missing:
            have = {r for r in s.execute(select(AnnotationSuggestion.asset_id)
                                         .where(AnnotationSuggestion.source == "ai")).scalars().all()}
            assets = [a for a in assets if a.asset_id not in have]
    return [a for a in assets if Path(a.file_path).is_file()]


def do_probe(args):
    pool = make_pool(args)
    assets = pick_assets(args)
    if not assets:
        print("✗ 无可用图片")
        return
    data = Path(assets[0].file_path).read_bytes()
    print(f"\n探针图片: {Path(assets[0].file_path).name}\n")
    print(f"{'后端':38s} {'状态':10s} {'耗时':>8s}  标签")
    for b in pool.backends:
        t0 = time.perf_counter()
        try:
            r = b.caption(data)
            st = "ok" if r.tags else "parse_fail"
            info = str(r.tags)[:70]
        except ContentBlocked as e:
            st, info = "blocked", str(e)[:70]
        except Exception as e:
            st, info = type(e).__name__, str(e)[:70]
        print(f"{b.label:38s} {st:10s} {(time.perf_counter()-t0)*1000:7.0f}ms  {info}")


def do_annotate(args):
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    cache = load_cache(args.cache)
    assets = pick_assets(args)
    todo = [a for a in assets if args.force or a.asset_id not in cache
            or cache[a.asset_id].get("status") != "ok"]
    if args.limit:
        todo = todo[:args.limit]
    print(f"资产 {len(assets)} | 已成功 {sum(1 for r in cache.values() if r.get('status')=='ok')} "
          f"| 本次待标 {len(todo)}")
    if not todo:
        return
    pool = make_pool(args)

    lock = threading.Lock()
    fh = args.cache.open("a", encoding="utf-8")
    stat, tags_freq = Counter(), Counter()
    t0 = time.perf_counter()
    fatal = [False]

    def work(a):
        rec = {"asset_id": a.asset_id, "file_path": a.file_path,
               "ts": time.strftime("%Y-%m-%dT%H:%M:%S")}
        try:
            r = pool.caption(Path(a.file_path).read_bytes())
            rec.update(status="ok" if r.tags else "parse_failed",
                       backend=pool.last_backend, description=r.description,
                       tags=r.tags, has_mosaic=r.has_mosaic,
                       raw=pool.last_raw, usage=pool.last_usage)
        except ContentBlocked as e:
            rec.update(status="blocked", backend=pool.last_backend, error=str(e)[:300])
        except BackendFatal as e:
            rec.update(status="fatal", error=str(e)[:300])
            fatal[0] = True
        except Exception as e:
            rec.update(status="failed", error=f"{type(e).__name__}: {e}"[:300])
        return rec

    try:
        with ThreadPoolExecutor(max_workers=args.concurrency) as ex:
            futs = {ex.submit(work, a): a for a in todo}
            for i, fu in enumerate(as_completed(futs), 1):
                a = futs[fu]
                rec = fu.result()
                with lock:
                    fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
                    fh.flush()
                    cache[rec["asset_id"]] = rec
                    stat[rec["status"]] += 1
                    tags_freq.update(rec.get("tags") or [])
                if rec["status"] not in ("ok",):
                    print(f"  [{rec['status']}] {a.asset_id[:8]} {Path(a.file_path).name} "
                          f"{rec.get('error','')[:130]}")
                if i % 20 == 0 or i == len(todo):
                    el = time.perf_counter() - t0
                    print(f"  {i}/{len(todo)} | {dict(stat)} | {el:.0f}s | {i/max(el,1e-9):.2f} 张/秒")
                if fatal[0]:
                    print("\n✗ 所有后端不可用，终止")
                    break
    finally:
        fh.close()

    ok = [r for r in cache.values() if r.get("status") == "ok"]
    report = {"stat": dict(stat), "cached_ok": len(ok), "distinct_tags": len(tags_freq),
              "top_tags": tags_freq.most_common(60), "backend_stats": pool.stats}
    (CACHE_DIR / "vlm_report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n✓ 缓存 → {args.cache}")
    print(f"  本次 {dict(stat)} | 累计可用 {len(ok)} | 不同标签 {len(tags_freq)}")
    print(f"  后端统计: {pool.stats}")
    print(f"  高频标签: {tags_freq.most_common(20)}")


def do_apply(args):
    cache = load_cache(args.cache)
    recs = [r for r in cache.values() if r.get("status") == "ok"]
    cols = set(AnnotationSuggestion.__table__.columns.keys())
    print(f"AnnotationSuggestion 列: {sorted(cols)}\n可用缓存 {len(recs)}")

    def mk(aid, kind, value):
        d = {"suggestion_id": str(uuid.uuid4()), "asset_id": aid, "kind": kind,
             "value": value, "source": "ai", "status": "proposed"}
        return AnnotationSuggestion(**{k: v for k, v in d.items() if k in cols})

    with SessionLocal() as s:
        # 🚀 防御性补丁：获取当前库中真实存在的 asset_id，过滤掉串台的脏数据
        from sqlalchemy import select
        from app.infra.models import Asset
        valid_asset_ids = set(s.execute(select(Asset.asset_id)).scalars().all())
        
        original_count = len(recs)
        recs = [r for r in recs if r["asset_id"] in valid_asset_ids]
        invalid_count = original_count - len(recs)
        if invalid_count > 0:
            print(f"⚠️ [防御] 自动跳过 {invalid_count} 条无效建议（asset_id 在当前库中不存在，可能是缓存串台）")
        
        exist = {(r.asset_id, r.kind, r.value) for r in
                 s.execute(select(AnnotationSuggestion)).scalars().all()}
        plan = []
        for r in recs:
            if r.get("description"):
                plan.append((r["asset_id"], "description", r["description"]))
            for t in (r.get("tags") or [])[:args.max_tags]:
                plan.append((r["asset_id"], "tag", t))
        plan = [x for x in plan if x not in exist]
        print(f"待新增建议 {len(plan)} 条（已去重）")
        
        if not plan:
            print("没有有效的新建议可写入。")
            return

        if not args.apply:
            for a, k, v in plan[:15]:
                print(f"  {a[:8]} {k:11s} {v}")
            print("\n（预览模式，加 --apply 实际写入）")
            return
            
        for a, k, v in plan:
            s.add(mk(a, k, v))
        s.commit()
    print(f"\n✓ 已写入 {len(plan)} 条 proposed 建议 → 管理面板批量批准")
    

def do_fill_queries(args):
    qp = Path("data/eval/p1/queries.jsonl")
    cache = load_cache(args.cache)
    by = {k: r for k, r in cache.items() if r.get("status") == "ok"}
    if not by:
        print("✗ 缓存无可用标注")
        return
    queries = [json.loads(l) for l in qp.read_text(encoding="utf-8").splitlines() if l.strip()]
    pool_ids = sorted(by)
    rnd = random.Random(20261213)
    used = {"".join(q["text"].split()).lower() for q in queries if q.get("text")}
    filled = left = 0
    for q in queries:
        if not q.get("todo"):
            continue

        aid = q.get("image_asset_id")
        if q.get("kind") == "mixed":
            if aid not in by:
                left += 1
                continue          # mixed 必须用本图标注，否则文图不一致
        elif aid not in by:
            aid = rnd.choice(pool_ids)
            q["text_seed_asset_id"] = aid

        r = by[aid]
        p = phrase_of(r.get("tags"), r.get("description"))
        if not p or "".join(p.split()).lower() in used:
            left += 1
            continue
        used.add("".join(p.split()).lower())
        q["text"] = p
        q.pop("todo", None)
        q["text_source"] = r.get("backend", "vlm")
        q["needs_review"] = True
        filled += 1
        print(f"  {q['id']} ({q['kind']}) → 「{p}」")
    qp.write_text("\n".join(json.dumps(q, ensure_ascii=False) for q in queries) + "\n", encoding="utf-8")
    md = qp.with_name("queries_review.md")
    lines = ["# 查询文本复核", ""]
    for q in queries:
        if q.get("needs_review"):
            lines.append(f"- **{q['id']}** ({q['kind']}, {q['split']}) 「{q['text']}」")
        elif q.get("todo"):
            lines.append(f"- **{q['id']}** ⚠ 仍需人工：{q['todo']}")
    md.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"\n✓ 填充 {filled} | 仍待人工 {left} | 复核清单 → {md}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--providers", default="")
    ap.add_argument("--model", action="append", default=[], help="provider=model，可重复")
    ap.add_argument("--base-url", action="append", default=[])
    ap.add_argument("--rpm", action="append", default=[], help="provider=每分钟请求上限")
    ap.add_argument("--list-providers", action="store_true")
    ap.add_argument("--probe", action="store_true")
    ap.add_argument("--media-type", choices=["image", "video", "all"], default="image")
    ap.add_argument("--cache", type=Path, default=CACHE_DIR / "vlm_cache.jsonl")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--asset-id", action="append", default=[])
    ap.add_argument("--concurrency", type=int, default=3)
    ap.add_argument("--max-side", type=int, default=1024)
    ap.add_argument("--jpeg-quality", type=int, default=85)
    ap.add_argument("--timeout", type=float, default=120.0)
    ap.add_argument("--max-retries", type=int, default=3)
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--only-missing", action="store_true")
    ap.add_argument("--max-tags", type=int, default=6)
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--import-only", action="store_true")
    ap.add_argument("--fill-queries", action="store_true")
    args = ap.parse_args()

    if args.list_providers:
        print(f"{'provider':16s} {'kind':13s} {'默认 model':38s} {'Key 环境变量':22s} 备注")
        for p in PROVIDERS.values():
            key = p.key_env if p.key_required else "（无需）"
            print(f"{p.name:16s} {p.kind:13s} {p.default_model:38s} {key:22s} {p.note}")
        return
    if args.fill_queries:
        do_fill_queries(args)
    elif args.import_only or args.apply:
        do_apply(args)
    elif args.probe:
        do_probe(args)
    else:
        do_annotate(args)


if __name__ == "__main__":
    main()