# app/modules/admin/tag_stats.py
"""离线标签统计：扫描 SQLite 权威标签 + 可选 Lance 投影，持久化 JSON 供 UI 参考。

口径（与检索一致）：
  * 主表 tags（已注册标签）LEFT JOIN asset_tags → 每个标签的资产数（频数）；
  * node_tags 来自 data_dir/node_tags.json（由 ingest_all.py --tags 累积写入）；
  * pending_tags 为 annotation_suggestions 中 status=proposed 且 kind=tag 的值，
    只作参考，不计入主标签集合；
  * --include-lance 额外扫描两表 tags 投影列，输出与 SQLite 的差异项，
    用于排查「SQLite 有标签但检索谓词没命中」的投影漂移（大库较慢，默认关闭）。

安全：只读数据库；唯一写入是 data_dir/tag_stats.json（临时文件 + os.replace 原子替换）。
"""
from __future__ import annotations

import json
import os
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy import func, select

from app.core.config import settings
from app.infra.db import SessionLocal
from app.infra.models import AnnotationSuggestion, AssetTag, Tag

FILENAME = "tag_stats.json"
NODE_TAGS_FILENAME = "node_tags.json"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def stats_path() -> Path:
    return settings.data_dir / FILENAME


def node_tags_path() -> Path:
    return settings.data_dir / NODE_TAGS_FILENAME


def read_node_tags() -> list[str]:
    """坏 JSON / 非列表 / 非字符串元素一律容错，绝不阻塞统计。"""
    p = node_tags_path()
    if not p.is_file():
        return []
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    items = raw.get("tags", []) if isinstance(raw, dict) else raw
    if not isinstance(items, list):
        return []
    return sorted({str(x).strip() for x in items if str(x).strip()})


def merge_node_tags(tags) -> list[str]:
    """ingest_all 调用：累积 --tags 值到 node_tags.json（原子写、去重、不改其它内容）。

    失败只返回 False 由调用方告警；绝不影响入库主流程。
    """
    p = node_tags_path()
    old = read_node_tags()
    merged = sorted(set(old) | {str(t).strip() for t in (tags or []) if str(t).strip()})
    if merged == old:
        return old
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(".json.tmp")
        tmp.write_text(json.dumps({"tags": merged, "updated_at": _now()},
                                  ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, p)
        return merged
    except OSError:
        return old


def _lance_tag_counts() -> tuple[Counter, str | None]:
    """可选：扫描两表 tags 投影列。任何异常返回 (空 Counter, 错误说明)。"""
    out = Counter()
    err = None
    try:
        # 只读：绝不调用 ensure_*_table（它们在表不存在时会 create_table），
        # 否则一次"统计"会凭空建出空表，与「只读数据库」的承诺相悖。
        from app.infra.lancedb_client import connect, list_table_names
        db = connect()
        names = {getattr(n, "name", None) or str(n) for n in list_table_names(db)}
        for name in ("media_vectors", "face_vectors"):
            if name not in names:
                continue
            tbl = db.open_table(name)
            try:
                arrow = tbl.to_lance().to_table(columns=["tags"])
            except Exception:
                arrow = tbl.to_lance().to_table()
            for r in arrow.to_pylist():
                for t in (r.get("tags") or []):
                    out[str(t)] += 1
    except Exception as e:
        err = f"{type(e).__name__}: {e}"
    return out, err


def build_stats(*, include_lance: bool = False, top: int = 0) -> dict:
    """返回统计字典；不写文件。top=0 表示全部。"""
    counts: dict[str, int] = {}
    categories: dict[str, str] = {}
    with SessionLocal() as s:
        rows = s.execute(
            select(Tag.name, Tag.category, func.count(AssetTag.asset_id))
            .outerjoin(AssetTag, AssetTag.tag_id == Tag.tag_id)
            .group_by(Tag.name, Tag.category)).all()
        for name, category, n in rows:
            counts[str(name)] = int(n or 0)
            if category:
                categories[str(name)] = str(category)
        pending = Counter(
            str(x) for x in s.execute(
                select(AnnotationSuggestion.value)
                .where(AnnotationSuggestion.kind == "tag",
                       AnnotationSuggestion.status == "proposed")).scalars().all())
    items = [{"name": k, "count": v, "category": categories.get(k)}
             for k, v in sorted(counts.items(), key=lambda x: (-x[1], x[0]))]
    if top and top > 0:
        items = items[:int(top)]

    # 节点标签：登记值 + 命名规则命中 - 白名单保护（延迟导入，保持 stub 注入加载兼容）
    try:
        from app.modules.admin import node_tag_rules as ntr
        view = ntr.classify(sorted(counts))
    except Exception as e:
        view = {"enabled": False, "error": f"{type(e).__name__}: {e}",
                "node_tags": read_node_tags(), "patterns": [], "whitelist": [],
                "whitelist_keys": [], "rule_matched": [], "total_tags": len(counts)}
    out = {
        "generated_at": _now(),
        "source": "sqlite:tags LEFT JOIN asset_tags",
        "data_dir": str(settings.data_dir),
        "node_id": settings.node_id,
        "total_tags": len(counts),
        "total_links": int(sum(counts.values())),
        "node_tags": view["node_tags"],
        "node_tag_rules": view,
        "pending_tags": [{"name": k, "count": v}
                         for k, v in sorted(pending.items(), key=lambda x: (-x[1], x[0]))[:200]],
        "tags": items,
    }
    if include_lance:
        lc, err = _lance_tag_counts()
        out["lance"] = {
            "available": err is None,
            "error": err,
            "total_tags": len(lc),
            "only_in_lance": sorted(set(lc) - set(counts))[:200],
            "only_in_sqlite": sorted(set(counts) - set(lc))[:200],
            "row_tag_links": int(sum(lc.values())),
        }
    return out


def write_stats(data: dict, path: Path | None = None) -> Path:
    """原子写；目标目录不存在则创建。"""
    p = Path(path) if path else stats_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, p)
    return p


def read_stats() -> dict | None:
    p = stats_path()
    if not p.is_file():
        return None
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
        return d if isinstance(d, dict) and isinstance(d.get("tags"), list) else None
    except (OSError, ValueError):
        return None


def refresh(*, include_lance: bool = False) -> dict:
    """供 /api/admin/tag-stats/refresh 调用：重扫 + 落盘。"""
    data = build_stats(include_lance=include_lance)
    return {"stats": data, "path": str(write_stats(data))}


# ================= 受控标签词表（供 VLM 标注复用库内已有标签） =================
VOCAB_FILENAME = "tag_vocab.json"
VOCAB_MAX_CHARS = 1200


def _clean_vocab(words) -> list[str]:
    out, seen = [], set()
    for w in words or []:
        s = str(w).strip()
        if not s or len(s) > 64 or "\n" in s or "\r" in s:
            continue
        if any(ord(c) < 32 for c in s) or s in seen:
            continue
        seen.add(s)
        out.append(s)
    return out


def vocab_counts(source: str = "sqlite", *, cache: Path | None = None,
                stats_file: Path | None = None) -> tuple[dict[str, int], str]:
    """返回 {标签: 频数} 与来源说明。任何数据源损坏都返回空词表而非抛错。"""
    source = (source or "none").lower()
    try:
        if source == "sqlite":
            with SessionLocal() as s:
                rows = s.execute(
                    select(Tag.name, func.count(AssetTag.asset_id))
                    .outerjoin(AssetTag, AssetTag.tag_id == Tag.tag_id)
                    .group_by(Tag.name)).all()
            return ({str(n): int(c or 0) for n, c in rows}, "sqlite:tags")
        if source == "stats":
            p = Path(stats_file) if stats_file else stats_path()
            d = json.loads(p.read_text(encoding="utf-8")) if p.is_file() else {}
            return ({str(x["name"]): int(x.get("count") or 0)
                     for x in (d.get("tags") or []) if isinstance(x, dict) and x.get("name")},
                    f"stats:{p}")
        if source == "cache":
            p = Path(cache) if cache else (settings.annot_dir / "vlm_cache.jsonl")
            c: Counter = Counter()
            if p.is_file():
                for line in p.read_text(encoding="utf-8", errors="replace").splitlines():
                    if not line.strip():
                        continue
                    try:
                        r = json.loads(line)
                    except ValueError:
                        continue
                    if r.get("status") == "ok":
                        c.update(_clean_vocab(r.get("tags") or []))
            return (dict(c), f"cache:{p}")
        if source == "file":
            p = Path(stats_file) if stats_file else (settings.annot_dir / VOCAB_FILENAME)
            if not p.is_file():
                return ({}, f"file:{p} (不存在)")
            raw = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                items = raw.get("tags") or []
            else:
                items = raw
            c = Counter()
            for x in items:
                if isinstance(x, dict) and x.get("name"):
                    c[str(x["name"])] += int(x.get("count") or 1)
                elif isinstance(x, str):
                    c[x] += 1
            return (dict(c), f"file:{p}")
    except Exception as e:
        return ({}, f"{source}: 读取失败 {type(e).__name__}: {e}")
    return ({}, source)


def build_vocab(source: str = "none", *, limit: int = 120,
               cache: Path | None = None, stats_file: Path | None = None) -> tuple[list[str], str]:
    """按频数取 Top N 词表（默认 none → 空词表，VLM prompt 逐字不变）。"""
    if source == "none":
        return [], "none"
    counts, origin = vocab_counts(source, cache=cache, stats_file=stats_file)
    items = sorted(counts.items(), key=lambda x: (-x[1], x[0]))
    words, used = [], 0
    for name, _n in items:
        w = _clean_vocab([name])
        if not w or used + len(w[0]) + 1 > VOCAB_MAX_CHARS:
            continue
        words.append(w[0])
        used += len(w[0]) + 1
        if len(words) >= max(1, int(limit)):
            break
    return words, origin


def write_vocab(words: list[str], origin: str = "") -> Path:
    p = settings.annot_dir / VOCAB_FILENAME
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".json.tmp")
    tmp.write_text(json.dumps({"source": origin, "updated_at": _now(),
                               "tags": list(words)}, ensure_ascii=False, indent=2),
                   encoding="utf-8")
    os.replace(tmp, p)
    return p
