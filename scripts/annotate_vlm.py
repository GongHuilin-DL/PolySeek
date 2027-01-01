# scripts/annotate_vlm.py
"""多后端批量图像/视频标注：本地+云端混合、故障转移、断点续跑、批量推理、安全退出。

用法:
  python scripts/annotate_vlm.py --list-providers
  python scripts/annotate_vlm.py --list-models --providers ollama
  python scripts/annotate_vlm.py --cache-stats
  python scripts/annotate_vlm.py --providers ollama,dashscope --probe
  python scripts/annotate_vlm.py --providers ollama --batch-size 16 --concurrency 4
  python scripts/annotate_vlm.py --providers ollama --media-type video --video-frames 3
  python scripts/annotate_vlm.py --model ollama=qwen2.5vl:7b --base-url ollama=http://127.0.0.1:11434/v1
  python scripts/annotate_vlm.py --providers my-llm --provider-config my_llm.json
  python scripts/annotate_vlm.py --import-only          # 预览要写入的建议
  python scripts/annotate_vlm.py --apply                # 写入 proposed 建议
  python scripts/annotate_vlm.py --fill-queries         # 填 P1 查询文本
  python scripts/annotate_vlm.py --path-prefix D:/media/newset --only-missing \
      --tag-vocab sqlite --tag-vocab-save               # 新子数据集：复用库内已有标签词表

断点续跑：结果以 JSONL 追加写缓存（默认 MS_DATA_DIR/annot/vlm_cache.jsonl），
每个「组」完成即刻 flush；只跳过 status=ok 的 asset_id，失败/被拦截下次自动重试；
--cache-skip-status 可永久跳过某些状态；--only-missing 按已写入的 AI 建议二次过滤。

新子数据集：用 --path-prefix 把范围限定到新目录（可重复/逗号分隔），
--only-missing 只推理还没建议的资产，缓存里 status=ok 的旧资产自动跳过。
--tag-vocab {sqlite,stats,cache,file} 会把库内已有标签按频数取 Top N 注入
VLM prompt，让新数据的标签向既有词表收敛（默认 none=prompt 逐字不变）；
--tag-vocab-save 另存词表到 annot/tag_vocab.json 便于审查与复用。

批量推理：--batch-size N（默认 16）定义每组图片数；
--batch-request（默认随 N>1 开启）把 N 张图合并为一次 HTTP 请求（返回 JSON 数组），
任何不支持/解析失败/长度不符都自动降级逐张推理，绝不丢任务；
--no-batch-request 可强制回到逐张推理（与历史行为逐字一致）。

安全退出：app/core/graceful_exit.py 统一捕获 Ctrl+C / 终端 X / 关机注销；
工作线程为 daemon，缓存由主线程单点追加写并在组边界 flush，
中断时登记收尾钩子关闭句柄 + 写报告 + 立即退出，已推理结果全部落盘，无半成品事务。

环境变量:
  VLM_PROVIDERS="ollama,dashscope"
  VLM_MODELS="ollama=qwen2.5vl:7b,dashscope=qwen-vl-max"
  VLM_BASE_URLS="ollama=http://127.0.0.1:11434/v1"
  VLM_API_KEYS="openai=sk-xxx,siliconflow=sk-yyy"
  VLM_RPM="dashscope=60"
  VLM_PROVIDER_CONFIG="path/to/provider_config.json"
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
from queue import Empty, Queue
from sqlalchemy import select

from app.core import graceful_exit as graceful
from app.core import proxy_support as ps
from app.core import llm_manager as lm
from app.core.config import settings
from app.core.vlm_backends import (
    PROVIDERS, VlmPool, build_pool, register_provider_specs, list_service_models,
    BackendFatal, ContentBlocked,
)
from app.infra.db import SessionLocal
from app.infra.models import Asset, AssetTag, AnnotationSuggestion

# S2：缓存目录跟随 MS_DATA_DIR（settings.annot_dir）；sweep.bat 显式传 --cache 时不受影响
CACHE_DIR = settings.annot_dir
LEGACY_CACHE_DIR = Path("data/annot")

META_TAGS = {
    "ai标注", "测试", "真实数据", "演示视频", "图片", "照片", "图像", "画面", "作品",
    "截图", "封面", "示例", "样本", "预览", "缩略图", "原图", "壁纸", "头像",
    "插图", "表情包", "素材", "练习", "作业", "测试图", "参考图", "无意义", "重复",
}

VISUAL = (
    "室内", "室外", "户外", "白天", "夜晚", "办公室", "餐厅", "教室", "健身房",
    "森林", "山", "雪", "田野", "花园", "阳台", "走廊", "楼梯", "停车场", "机场",
    "车站", "商场", "超市", "酒吧", "夜店", "体育场", "泳池", "操场", "教堂", "寺庙", "桥",
    "特写", "全身", "半身", "背景", "远景", "中景", "近景", "俯视", "仰视",
    "侧拍", "背影", "剪影", "逆光", "黑白", "彩色",
    "长发", "短发", "微笑", "坐姿", "站姿", "多人", "单人", "男性", "女性",
    "老人", "儿童", "戴眼镜", "帽子", "口罩", "胡须", "纹身", "耳环", "化妆",
    "走路", "跑步", "躺", "拥抱", "牵手", "亲吻", "跳舞", "做饭", "吃饭",
    "看书", "开车", "游泳", "健身", "瑜伽",
    "制服", "泳装", "和服", "西装", "衬衫", "连衣裙", "裤子", "外套", "睡衣",
    "丝袜", "高跟鞋", "靴子",
    "床", "沙发", "窗", "镜", "浴室", "厨房", "车", "海", "街", "手机", "电脑",
    "书", "桌子", "椅子", "台灯", "电视", "花",
)


def kv(pairs) -> dict:
    out = {}
    for p in pairs or []:
        if "=" in p:
            k, v = p.split("=", 1)
            out[k.strip()] = v.strip()
    return out


def env_kv(name: str) -> dict:
    return kv([x for x in os.getenv(name, "").split(",") if x.strip()])


def load_cache(path: Path) -> dict:
    """容错读取：单行坏 JSON / 缺 asset_id 自动跳过，不让历史缓存毁掉整轮。"""
    if not path.exists():
        legacy = LEGACY_CACHE_DIR / "vlm_cache.jsonl"
        if legacy.exists() and legacy.resolve() != path.resolve():
            print(f"提示: 使用 legacy 缓存 {legacy}（只读兼容，不搬移/不改写）")
            path = legacy
    if not path.exists():
        return {}
    out, bad = {}, 0
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        if not line.strip():
            continue
        try:
            r = json.loads(line)
            if isinstance(r, dict) and r.get("asset_id"):
                out[r["asset_id"]] = r      # 一个资产只保留最新一条记录
            else:
                bad += 1
        except (json.JSONDecodeError, ValueError):
            bad += 1
    if bad:
        print(f"提示: 缓存中跳过 {bad} 行坏记录（不影响其余 {len(out)} 条续跑）")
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


# ================= 配置合并：Web 配置页 / CLI 参数 / 环境变量 / 自定义 provider 文件 =================
def load_runtime_config(args) -> dict:
    """返回合并后的 models/base_urls/api_keys/provider_specs；CLI > env > 配置文件。"""
    cfg = lm.load_config()
    p = getattr(args, "provider_config", "") or os.getenv("VLM_PROVIDER_CONFIG", "")
    if p:
        try:
            d = json.loads(Path(p).read_text(encoding="utf-8"))
            if isinstance(d, dict):
                # 既支持 {"providers": {...}} 也支持扁平规格
                specs = d.get("providers") if isinstance(d.get("providers"), dict) else d
                for name, spec in (specs or {}).items():
                    if isinstance(spec, dict) and "base_url" in spec:
                        (cfg.setdefault("provider_specs", {}))[name] = spec
                for key in ("models", "base_urls", "api_keys", "rpm", "proxies"):
                    if isinstance(d.get(key), dict):
                        cfg.setdefault(key, {}).update(d[key])
        except Exception as e:
            print(f"⚠ 读取 --provider-config 失败（忽略）: {type(e).__name__}: {e}")
    models = {**(cfg.get("models") or {}), **env_kv("VLM_MODELS"), **kv(args.model)}
    bases = {**(cfg.get("base_urls") or {}), **env_kv("VLM_BASE_URLS"), **kv(args.base_url)}
    keys = {**(cfg.get("api_keys") or {}), **env_kv("VLM_API_KEYS"), **kv(args.api_key)}
    # 代理：CLI > 环境变量 > 配置文件。
    # --proxy URL 是全局默认；--proxy provider=URL 是单服务覆盖（kv 只收带 = 的项）。
    raw_proxy = getattr(args, "proxy", None) or []
    cli_global = next((str(x) for x in raw_proxy if "=" not in str(x)), "")
    per = {n: ps.normalize_proxy(v) for n, v in
           ({**(cfg.get("proxies") or {}), **env_kv("VLM_PROXIES"),
             **kv(raw_proxy)}).items()}
    proxy = ps.normalize_proxy(cli_global or os.getenv("VLM_PROXY", "")
                               or cfg.get("proxy") or "")
    no_proxy = getattr(args, "no_proxy", "") or os.getenv("VLM_NO_PROXY", "") \
               or cfg.get("no_proxy") or ""
    specs = cfg.get("provider_specs") or {}
    register_provider_specs(specs)
    return {"models": models, "base_urls": bases, "api_keys": keys,
            "provider_specs": specs, "cfg": cfg,
            "proxy": proxy, "proxies": per, "no_proxy": no_proxy}


def load_tag_vocab(args) -> list[str]:
    """可选受控词表：默认 --tag-vocab none → 空 list，prompt 与历史逐字一致。

    数据源：
      sqlite 库内 tags 表按资产频数；stats  tag_stats.json；
      cache  本轮 vlm_cache.jsonl 里 status=ok 的标签；file  自定义 JSON/词表文件。
    """
    src = getattr(args, "tag_vocab", "none") or "none"
    if src == "none":
        return []
    # 延迟导入：验证脚本用 stub 注入加载本模块时，真实 admin 包不可用；
    # 词表只是可选增强，任何导入/读取失败都退回「无词表」，绝不阻断标注。
    try:
        from app.modules.admin import tag_stats as tag_stats_mod
    except Exception as e:
        print(f"[tag-vocab] 词表模块不可用，跳过: {type(e).__name__}: {e}")
        return []
    words, origin = tag_stats_mod.build_vocab(
        src, limit=getattr(args, "tag_vocab_limit", 120),
        cache=getattr(args, "cache", None),
        stats_file=getattr(args, "tag_vocab_file", None))
    print(f"[tag-vocab] 来源 {origin} | 词表 {len(words)} 个"
          + (f" | 示例 {', '.join(words[:8])}" if words else "（数据源为空，prompt 保持原样）"))
    if not words:
        return []
    if getattr(args, "tag_vocab_save", False):
        try:
            print(f"[tag-vocab] 已保存 → {tag_stats_mod.write_vocab(words, origin)}")
        except OSError as e:
            print(f"[WARN] 词表保存失败（不影响标注）: {type(e).__name__}: {e}")
    return words


def make_pool(args, cfg: dict | None = None) -> VlmPool:
    cfg = cfg or load_runtime_config(args)
    env_providers = [x.strip() for x in os.getenv("VLM_PROVIDERS", "").split(",") if x.strip()]
    cfg_providers = list((cfg["cfg"].get("providers") or []))
    providers = [x.strip() for x in (args.providers or "").split(",") if x.strip()] \
                or cfg_providers or env_providers \
                or [lm.effective_selection(cfg["cfg"])["default_provider"] or "ollama"]
    rpms = {k: float(v) for k, v in {**env_kv("VLM_RPM"), **kv(args.rpm)}.items()}
    # 代理串可能含账号密码，日志只打脱敏形态
    pxy = f" | proxy={ps.mask_proxy(cfg['proxy']) or ps.mask_proxy(ps.env_proxy())}" \
          if (cfg["proxy"] or cfg["proxies"] or ps.env_proxy()) else ""
    print(f"后端 {providers} | models={cfg['models']} | base_urls={cfg['base_urls']} "
          f"| rpm={rpms}{pxy}")
    extra = {}
    vocab = load_tag_vocab(args)
    if vocab:                      # 空词表不传 kwarg → 与历史调用逐字一致
        extra["tag_vocabulary"] = vocab
    return build_pool(providers, cfg["models"], cfg["base_urls"], rpm=rpms,
                      api_keys=cfg["api_keys"], provider_specs=cfg["provider_specs"],
                      proxy=cfg["proxy"], proxies=cfg["proxies"], no_proxy=cfg["no_proxy"],
                      concurrency_hint=args.concurrency, max_side=args.max_side,
                      jpeg_quality=args.jpeg_quality, timeout=args.timeout,
                      max_retries=args.max_retries, **extra)


def _canon(s) -> str:
    """路径规范化键；stub 注入加载时退回简易实现。"""
    try:
        from app.core.fs_walk import canon
        return canon(s)
    except Exception:
        v = str(s).replace("\\", "/")
        return v.lower() if os.name == "nt" else v


def _prefixes(args) -> list[str]:
    """--path-prefix 可重复、可逗号分隔；统一成 canon 的目录前缀（带尾斜杠）。

    DB 里 asset.file_path 是 ingest() 用 `p.resolve().as_posix()` 存的**绝对真实
    路径**，而命令行常传相对路径（如 `%MS_DATA_DIR%\\samples\\newset`）。
    因此必须 resolve 成同一口径，否则相对前缀永远匹配不上，静默返回 0 个资产。
    目录链接/junction 也会被 resolve 到目标侧，与 DB 口径一致。

    **两个口径都保留**：Windows 的 Path.resolve() 走 `_getfinalpathname`，
    会把 8.3 短名（如 `GONGH~1`）展开成长名、并把链接目标侧化；
    而历史数据、手工导入或外部写入的 DB 行可能是未展开的字面路径。
    只用 resolved 前缀会让这类资产被静默漏标，只用字面前缀又会漏掉
    resolve 后的正式入库路径，因此两者都作为同一目录的等价拼写加入。
    """
    raw = getattr(args, "path_prefix", None) or []
    out = []
    for item in raw:
        for x in str(item).split(","):
            s = str(x).strip().replace("\\", "/").rstrip("/")
            if not s:
                continue
            literal = _canon(s)
            resolved = None
            try:
                resolved = _canon(Path(s).resolve().as_posix())
            except (OSError, RuntimeError) as e:
                print(f"[WARN] --path-prefix 无法解析 {s}: {type(e).__name__}: {e}，按字面匹配")
            for p in (resolved, literal):
                if p:
                    out.append(p + "/")
    return list(dict.fromkeys(out))


def pick_assets(args):
    with SessionLocal() as s:
        q = select(Asset)
        if args.media_type != "all":
            q = q.where(Asset.media_type == args.media_type)
        assets = list(s.execute(q).scalars().all())
        if args.asset_id:
            want = set(args.asset_id)
            assets = [a for a in assets if a.asset_id in want]
        prefs = _prefixes(args)
        if prefs:
            # 精确到目录边界：.../newset 不能误命中 .../newset2
            assets = [a for a in assets
                      if any(_canon(a.file_path).startswith(p) for p in prefs)]
        if getattr(args, "skip_tagged", False):
            tagged = set(s.execute(select(AssetTag.asset_id).distinct()).scalars().all())
            assets = [a for a in assets if a.asset_id not in tagged]
        if args.only_missing:
            have = {r for r in s.execute(select(AnnotationSuggestion.asset_id)
                                         .where(AnnotationSuggestion.source == "ai")).scalars().all()}
            assets = [a for a in assets if a.asset_id not in have]
    return [a for a in assets if Path(a.file_path).is_file()]


def _valid_asset_ids(ids) -> set:
    """分块 IN 查询，规避 SQLite 变量上限（20 万资产时一次 IN 必炸）。"""
    ids = list(dict.fromkeys(ids))
    out = set()
    for i in range(0, len(ids), 500):
        with SessionLocal() as s:
            out |= set(s.execute(select(Asset.asset_id)
                                 .where(Asset.asset_id.in_(ids[i:i + 500]))).scalars().all())
    return out


# ================= 媒体字节：图片直读 / 视频抽代表帧 =================
def media_bytes(p: Path, a, frames: int = 1) -> list[bytes]:
    """返回可喂给 VLM 的 1~N 张 JPEG 字节。

    图片：直接返回原始字节（与历史行为一致）；
    视频：OpenCV 顺序解码 N 个均匀分布的帧并 imencode q90（PIL 兼容），
          这样 800+ 视频也能进入与图片完全相同的标注/缓存/批准链路。
    """
    if a.media_type != "video":
        return [p.read_bytes()]
    import cv2
    cap = cv2.VideoCapture(str(p))
    out = []
    try:
        n = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
        fps = cap.get(cv2.CAP_PROP_FPS) or 25.0
        if n <= 0:
            n = max(1, int((cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0) or fps * 10))
        n = max(n, 1)
        k = max(1, min(8, int(frames)))
        picks = sorted({int(n * (j + 0.5) / k) for j in range(k)})
        idx = 0
        for want in picks:
            while idx <= want:
                if not cap.grab():
                    idx = n + 1
                    break
                idx += 1
            if idx > n:
                break
            ok, frame = cap.retrieve()
            if not ok or frame is None:
                continue
            ok2, buf = cv2.imencode(".jpg", frame, [int(cv2.IMWRITE_JPEG_QUALITY), 90])
            if ok2:
                out.append(buf.tobytes())
    finally:
        cap.release()
    return out


def _merge_results(results):
    """多帧结果合并为一个资产的记录值（保序去重）。"""
    desc, tags, hm = "", [], False
    for r in results:
        if r.description and not desc:
            desc = r.description
        for t in r.tags or []:
            if t not in tags:
                tags.append(t)
        hm = hm or bool(r.has_mosaic)
    return desc, tags[:12], hm


def _rec_of(a, status, *, backend="", description="", tags=None, has_mosaic=False,
            raw="", usage=None, error="", batch=False):
    rec = {"asset_id": a.asset_id, "file_path": a.file_path,
           "ts": time.strftime("%Y-%m-%dT%H:%M:%S"), "status": status,
           "backend": backend, "description": description, "tags": tags or [],
           "has_mosaic": bool(has_mosaic), "raw": raw, "usage": usage or {}}
    if error:
        rec["error"] = str(error)[:300]
    if batch:
        rec["batch"] = True
    return rec


# ================= 探测 / 列举 =================
def do_probe(args):
    cfg = load_runtime_config(args)
    pool = make_pool(args, cfg)
    for p in pool.backends:
        r = list_service_models(p.name, base_url=p.base_url,
                                api_key=(cfg["api_keys"].get(p.name) or None),
                                proxy=lm.proxy_for(cfg, p.name, p.base_url))
        print(f"  {p.label}: 服务模型 {len(r.get('models') or [])} 个 "
              f"{str((r.get('models') or [])[:8])}{' | ' + r['error'] if r.get('error') else ''}")
    assets = pick_assets(args)
    if not assets:
        print("✗ 无可用图片")
        return
    datas = media_bytes(Path(assets[0].file_path), assets[0], args.video_frames)
    if not datas:
        print("✗ 无法取得可标注帧")
        return
    print(f"\n探针媒体: {Path(assets[0].file_path).name}（{len(datas)} 帧）\n")
    print(f"{'后端':38s} {'状态':10s} {'耗时':>8s}  标签")
    for b in pool.backends:
        t0 = time.perf_counter()
        try:
            r = b.caption(datas[0])
            st = "ok" if r.tags else "parse_fail"
            info = str(r.tags)[:70]
        except ContentBlocked as e:
            st, info = "blocked", str(e)[:70]
        except Exception as e:
            st, info = type(e).__name__, str(e)[:70]
        print(f"{b.label:38s} {st:10s} {(time.perf_counter()-t0)*1000:7.0f}ms  {info}")


def do_list_models(args):
    cfg = load_runtime_config(args)
    names = [x.strip() for x in (args.providers or "").split(",") if x.strip()] \
            or [lm.effective_selection(cfg["cfg"])["default_provider"]]
    for name in names:
        spec = PROVIDERS.get(name)
        bu = cfg["base_urls"].get(name) or (spec.base_url if spec else "")
        r = list_service_models(name, base_url=bu, api_key=cfg["api_keys"].get(name),
                                proxy=lm.proxy_for(cfg, name, bu))
        print(f"[{name}] {bu}{' | ' + r['error'] if r.get('error') else ''}")
        for m in r.get("models") or []:
            print(f"  • {m}")
        if r.get("loaded_model"):
            print(f"  当前加载: {r['loaded_model']}")


def do_cache_stats(args):
    cache = load_cache(args.cache)
    stat = Counter(r.get("status", "unknown") for r in cache.values())
    print(f"缓存 {args.cache}: {len(cache)} 条 | {dict(stat)}")
    kinds = Counter(Path(r["file_path"]).suffix.lower() for r in cache.values() if r.get("file_path"))
    print(f"按扩展名: {dict(kinds)}")


# ================= 主标注流程 =================
def do_annotate(args):
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    cache = load_cache(args.cache)
    assets = pick_assets(args)
    skip_status = {x.strip() for x in (args.cache_skip_status or "").split(",") if x.strip()}
    # 断点续跑：已有 status=ok（或显式指定的状态）一律跳过，只推理未成功的资产
    done_status = {"ok"} | skip_status
    todo = [a for a in assets
            if args.force or cache.get(a.asset_id, {}).get("status") not in done_status]
    if args.limit:
        todo = todo[:args.limit]
    bs = max(1, int(args.batch_size))
    # 批量单次请求对「每个资产」只发 1 张图；多帧视频必须走逐帧合并语义，
    # 因此 --video-frames > 1 时自动关闭 batch_request，绝不静默丢帧。
    use_batch_request = bs > 1 and not args.no_batch_request and args.video_frames <= 1
    print(f"资产 {len(assets)} | 缓存 {len(cache)} (ok={sum(1 for r in cache.values() if r.get('status')=='ok')}) "
          f"| 本次待标 {len(todo)} | batch_size={bs} "
          f"batch_request={'on' if use_batch_request else 'off'} "
          f"video_frames={args.video_frames} concurrency={args.concurrency}")
    if not todo:
        return
    cfg = load_runtime_config(args)
    pool = make_pool(args, cfg)

    groups = [todo[i:i + bs] for i in range(0, len(todo), bs)]
    t0 = time.perf_counter()
    stat, tags_freq = Counter(), Counter()
    state = {"done": 0}
    fatal = [False]

    fh = args.cache.open("a", encoding="utf-8")
    task_q: Queue = Queue()
    done_q: Queue = Queue()
    lock = threading.Lock()

    def write_recs(recs):
        """缓存由主线程单点追加，每组一次 flush —— 崩溃/强杀也不会有半行 JSON。"""
        if not recs:
            return
        with lock:
            fh.write("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in recs))
            fh.flush()
        for r in recs:
            cache[r["asset_id"]] = r
            stat[r["status"]] += 1
            tags_freq.update(r.get("tags") or [])
            if r["status"] == "fatal":
                fatal[0] = True
        state["done"] += len(recs)

    def process_group(group):
        """一组资产：一次读盘 → (批量单次请求 | 逐张推理) → 每资产一条 rec。"""
        if graceful.is_stopping():
            return []
        try:
            payloads = [(a, media_bytes(Path(a.file_path), a, args.video_frames)) for a in group]
        except graceful.ShutdownRequested:
            raise
        except Exception as e:
            return [_rec_of(a, "failed", error=f"{type(e).__name__}: {e}") for a in group]
        usable = [(a, frames) for a, frames in payloads if frames]
        out = [_rec_of(a, "failed", error="无法解码出任何帧") for a, frames in payloads if not frames]

        # ---- 真·批量推理：N 张图一次 HTTP 请求；失败自动降级逐张 ----
        if use_batch_request and len(usable) > 1:
            try:
                rs = pool.caption_batch([frames[0] for _a, frames in usable])
                for (a, _frames), r in zip(usable, rs):
                    out.append(_rec_of(
                        a, "ok" if r.tags else "parse_failed",
                        backend=pool.last_backend, description=r.description,
                        tags=r.tags, has_mosaic=r.has_mosaic,
                        raw=pool.last_raw, usage=pool.last_usage, batch=True))
                return out
            except graceful.ShutdownRequested:
                raise
            except Exception:
                # 服务不支持多图 / 返回格式不符 / 网络错误：整组回退逐张，结果语义不变
                pass

        # ---- 逐张推理（历史默认语义，逐帧合并） ----
        for a, frames in usable:
            if graceful.is_stopping():
                break
            try:
                rs = [pool.caption(fb) for fb in frames]
                desc, tags, hm = _merge_results(rs)
                out.append(_rec_of(
                    a, "ok" if tags else "parse_failed",
                    backend=pool.last_backend, description=desc, tags=tags,
                    has_mosaic=hm, raw=pool.last_raw, usage=pool.last_usage))
            except ContentBlocked as e:
                out.append(_rec_of(a, "blocked", backend=pool.last_backend,
                                   error=str(e)))
            except BackendFatal as e:
                out.append(_rec_of(a, "fatal", error=str(e)))
            except graceful.ShutdownRequested:
                raise
            except Exception as e:
                out.append(_rec_of(a, "failed", error=f"{type(e).__name__}: {e}"))
        return out

    def worker():
        while True:
            try:
                group = task_q.get(timeout=0.3)
            except Empty:
                if graceful.is_stopping():
                    return
                continue
            if group is None:
                return
            # 停机后已投递但还没开始处理的组：不推理，但必须回执，
            # 否则主线程的 inflight 永不归零 → 收尾钩子/退出码无法执行（死等）。
            if graceful.is_stopping():
                done_q.put((group, []))
                return
            try:
                done_q.put((group, process_group(group)))
            except graceful.ShutdownRequested:
                done_q.put((group, []))
                return
            except Exception as e:
                done_q.put((group, [_rec_of(a, "failed",
                                            error=f"{type(e).__name__}: {e}") for a in group]))

    workers = [threading.Thread(target=worker, daemon=True, name=f"vlm-w{i}")
               for i in range(max(1, args.concurrency))]
    for w in workers:
        w.start()

    def write_report():
        try:
            ok = sum(1 for r in cache.values() if r.get("status") == "ok")
            report = {"stat": dict(stat), "cached_ok": ok, "distinct_tags": len(tags_freq),
                      "top_tags": tags_freq.most_common(60), "backend_stats": pool.stats,
                      "interrupted": graceful.is_stopping()}
            (CACHE_DIR / "vlm_report.json").write_text(
                json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception:
            pass

    def cleanup():
        """L1 收尾：关句柄 + 写报告；daemon 线程随进程退出，不等待长请求（4s 宽限内完成）。"""
        try:
            fh.flush()
        except Exception:
            pass
        try:
            fh.close()
        except Exception:
            pass
        write_report()
        if graceful.coordinator().stopping:
            # Windows CTRL_CLOSE / 关机注销只有约 4 秒宽限：缓存已 flush，快速退出由 L2 兜底
            try:
                sys.stdout.flush(); sys.stderr.flush()
            except Exception:
                pass

    graceful.register_cleanup(cleanup)

    try:
        idx, inflight = 0, 0
        max_inflight = max(1, args.concurrency)
        stop_since = [None]
        while (idx < len(groups) or inflight > 0) and not fatal[0]:
            if not graceful.is_stopping():
                graceful.checkpoint("annotate_vlm:group-boundary")
            else:
                idx = len(groups)               # 停机：停止投放，只收敛在途组
                if stop_since[0] is None:
                    stop_since[0] = time.perf_counter()
            while idx < len(groups) and inflight < max_inflight and not graceful.is_stopping():
                task_q.put(groups[idx]); idx += 1; inflight += 1
            # 停机后最多等 3s 收在途成果（Windows CTRL_CLOSE 宽限 4s），
            # 超时不再等长 HTTP 请求，缓存已 flush 的部分由 L2 崩溃安全兜底。
            if stop_since[0] is not None and inflight > 0 \
                    and time.perf_counter() - stop_since[0] >= 3.0:
                break
            try:
                group, recs = done_q.get(timeout=0.3)
            except Empty:
                continue
            inflight -= 1
            write_recs(recs)                    # 先落盘，再检查停机 → 已推理成果不丢
            for r in recs:
                if r["status"] not in ("ok",):
                    print(f"  [{r['status']}] {r['asset_id'][:8]} "
                          f"{Path(r['file_path']).name} {r.get('error','')[:130]}")
            if state["done"] % 20 < len(recs) or state["done"] == len(todo):
                el = time.perf_counter() - t0
                print(f"  {state['done']}/{len(todo)} | {dict(stat)} | {el:.0f}s | "
                      f"{state['done']/max(el,1e-9):.2f} 张/秒")
            if fatal[0]:
                print("\n✗ 所有后端不可用，终止")
                break
            # 停机后先把在途组全部收完再抛中断，避免刚推理完的结果来不及落盘
            if not graceful.is_stopping() or inflight == 0:
                graceful.checkpoint("annotate_vlm:group-done")
    finally:
        # 正常完成 / 异常 / 中断都不留句柄；daemon 线程自然退出
        try:
            fh.flush(); fh.close()
        except Exception:
            pass

    write_report()
    print(f"\n✓ 缓存 → {args.cache}")
    print(f"  本次 {dict(stat)} | 累计可用 {sum(1 for r in cache.values() if r.get('status')=='ok')} "
          f"| 不同标签 {len(tags_freq)}")
    print(f"  后端统计: {pool.stats}")
    print(f"  高频标签: {tags_freq.most_common(20)}")


# ================= 应用 / 查询填充 =================
def do_apply(args):
    cache = load_cache(args.cache)
    recs = [r for r in cache.values() if r.get("status") == "ok"]
    valid = _valid_asset_ids([r["asset_id"] for r in recs])
    dropped = len(recs) - sum(1 for r in recs if r["asset_id"] in valid)
    recs = [r for r in recs if r["asset_id"] in valid]
    if dropped:
        print(f"⚠️ [防御] 自动跳过 {dropped} 条无效建议（asset_id 在当前库中不存在）")
    cols = set(AnnotationSuggestion.__table__.columns.keys())
    print(f"AnnotationSuggestion 列: {sorted(cols)}\n可用缓存 {len(recs)}")

    def mk(aid, kind, value):
        d = {"suggestion_id": str(uuid.uuid4()), "asset_id": aid, "kind": kind,
             "value": value, "source": "ai", "status": "proposed"}
        return AnnotationSuggestion(**{k: v for k, v in d.items() if k in cols})

    with SessionLocal() as s:
        plan = []
        for r in recs:
            graceful.checkpoint("annotate_vlm:apply-plan")
            if r.get("description"):
                plan.append((r["asset_id"], "description", r["description"]))
            for t in (r.get("tags") or [])[:args.max_tags]:
                plan.append((r["asset_id"], "tag", t))
        # 大库去重：只按本次涉及的 asset_id 分块查已有建议（200 个一批），
        # 不再一次 SELECT 全表 AnnotationSuggestion（20 万图 × 7 条 ≈ 140 万行内存）。
        # 去重语义与全表查询等价：plan 里的 asset_id 是 exist 查询的唯一作用域。
        exist = set()
        aids = sorted({p[0] for p in plan})
        for i in range(0, len(aids), 200):
            graceful.checkpoint("annotate_vlm:apply-dedup")
            chunk = aids[i:i + 200]
            rows = s.execute(
                select(AnnotationSuggestion.asset_id,
                       AnnotationSuggestion.kind,
                       AnnotationSuggestion.value)
                .where(AnnotationSuggestion.asset_id.in_(chunk))).all()
            exist.update((row[0], row[1], row[2]) for row in rows)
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
            graceful.checkpoint("annotate_vlm:apply")   # 中断 → with 回滚，整批不落库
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
                continue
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


# ================= 入口 =================
def main():
    with graceful.script_guard(
            note_fn=lambda: f"缓存已按组落盘，下次同参数运行自动续跑"):
        _run()


def _run():
    ap = argparse.ArgumentParser()
    ap.add_argument("--providers", default="")
    ap.add_argument("--model", action="append", default=[], help="provider=model，可重复")
    ap.add_argument("--base-url", action="append", default=[], help="provider=URL，可重复")
    ap.add_argument("--api-key", action="append", default=[], help="provider=KEY，可重复")
    ap.add_argument("--provider-config", default="", help="自定义 provider 规格 JSON 文件")
    ap.add_argument("--rpm", action="append", default=[], help="provider=每分钟请求上限")
    ap.add_argument("--proxy", action="append", default=[],
                    help="代理：URL 作全局；provider=URL 作单服务覆盖，可重复（http/https/socks5）")
    ap.add_argument("--no-proxy", default="",
                    help="逗号分隔的不走代理主机；本地 127.0.0.1/localhost 恒免代理")
    ap.add_argument("--list-providers", action="store_true")
    ap.add_argument("--list-models", action="store_true", help="列举服务上可用模型")
    ap.add_argument("--cache-stats", action="store_true", help="只看断点缓存统计，不推理")
    ap.add_argument("--probe", action="store_true")
    ap.add_argument("--media-type", choices=["image", "video", "all"], default="image")
    ap.add_argument("--video-frames", type=int, default=1, help="每个视频抽取的代表帧数(1-8)")
    ap.add_argument("--cache", type=Path, default=CACHE_DIR / "vlm_cache.jsonl")
    ap.add_argument("--cache-skip-status", default="",
                    help="逗号分隔：这些缓存状态也视为已完成（如 blocked,parse_failed）")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--asset-id", action="append", default=[])
    ap.add_argument("--concurrency", type=int, default=3, help="并行组数")
    ap.add_argument("--batch-size", "-B", type=int, default=16,
                    help="每组资产数（默认 16）；1 = 逐张推理（历史语义）")
    ap.add_argument("--no-batch-request", action="store_true",
                    help="关闭多图单次请求（默认随 batch-size>1 开启，失败自动降级逐张）")
    ap.add_argument("--max-side", type=int, default=1024)
    ap.add_argument("--jpeg-quality", type=int, default=85)
    ap.add_argument("--timeout", type=float, default=120.0)
    ap.add_argument("--max-retries", type=int, default=3)
    ap.add_argument("--force", action="store_true", help="忽略缓存强制重算")
    ap.add_argument("--only-missing", action="store_true")
    ap.add_argument("--path-prefix", action="append", default=[],
                    help="只标注指定目录前缀下的资产，可重复/逗号分隔（新子数据集用）")
    ap.add_argument("--skip-tagged", action="store_true",
                    help="跳过已有 asset_tags 的资产（避免与 --only-missing 的口径差）")
    ap.add_argument("--tag-vocab", choices=["none", "sqlite", "stats", "cache", "file"],
                    default="none",
                    help="把库内已有标签作为受控词表注入 VLM prompt（默认 none=行为不变）")
    ap.add_argument("--tag-vocab-limit", type=int, default=120, help="词表最多取多少个高频标签")
    ap.add_argument("--tag-vocab-file", type=Path, default=None,
                    help="--tag-vocab file 的词表路径，或 stats 的 tag_stats.json 路径")
    ap.add_argument("--tag-vocab-save", action="store_true",
                    help="把本次词表保存到 MS_DATA_DIR/annot/tag_vocab.json")
    ap.add_argument("--max-tags", type=int, default=6)
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--import-only", action="store_true")
    ap.add_argument("--fill-queries", action="store_true")
    args = ap.parse_args()
    args.video_frames = max(1, min(8, args.video_frames))

    cfg = load_runtime_config(args)     # 与 Web 的 LLM 配置页共用 llm_config.json
    if args.list_providers:
        print(f"{'provider':20s} {'kind':12s} {'默认 model':38s} {'Key 环境变量':24s} 备注")
        for p in PROVIDERS.values():
            key = p.key_env if p.key_required else "（无需）"
            print(f"{p.name:20s} {p.kind:12s} {p.default_model:38s} {key:24s} {p.note}")
        return
    if args.list_models:
        do_list_models(args)
    elif args.cache_stats:
        do_cache_stats(args)
    elif args.fill_queries:
        do_fill_queries(args)
    elif args.import_only or args.apply:
        do_apply(args)
    elif args.probe:
        do_probe(args)
    else:
        do_annotate(args)


if __name__ == "__main__":
    main()
