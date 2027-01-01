# app/modules/admin/node_tag_rules.py
"""节点标签的规则化识别 + 白名单保护（离线 / UI 共用同一套口径）。

背景：同一个库多次入库时 `--tags` 口径不一致（NodeA / NodeB / node-B /
`node-B ` 带尾空格 / NodeS--faces / NodeC 等），`node_tags.json` 只登记了
"本次运行显式传进来的字面值"，历史变体仍会出现在结果卡片与标签参考里。
逐个枚举这些变体既脆弱又无法覆盖未来新节点，因此改为**按命名规则识别**：

  * 默认规则（Python re.fullmatch + IGNORECASE，作用于规范化后的标签名）：
      `node[-_][a-z0-9]+(?:--[a-z0-9_-]+)*`   → node-A / node-B / node-standalone / node-B--faces
      `node[a-z](?:--[a-z0-9_-]+)*`           → NodeA / NodeB / NodeS / NodeS--faces
    "node"、"nodebook" 之类普通内容标签不会被误伤；用户可自行增删规则。
  * 白名单优先级最高：命中白名单的标签即使被登记为节点标签、或命中规则，也**不隐藏**。
  * `node_tags.json` 仍是登记值的权威来源（enabled=False 时退回旧行为：只隐藏登记值）。

安全边界（与 tag_stats.py 同风格）：
  * 只读 SQLite / 只读已有 JSON；唯一写入是 data_dir/node_tag_rules.json
    （临时文件 + os.replace 原子替换）；
  * 规则 / 白名单数量与长度全部有硬上限，非法正则在保存前被拒绝，
    读取时遇到坏 JSON、非法正则、超长条目一律容错，绝不阻塞检索与统计；
  * 只影响"标签显示 / 标签参考"，**不改任何资产、标签、向量、schema、
    检索谓词与 RRF**；不做任何破坏性的文件 / 版本删除。
"""
from __future__ import annotations

import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path

from app.core.config import settings

RULES_FILENAME = "node_tag_rules.json"

# 默认规则：覆盖已知全部 node tags 变体，且不误伤普通内容标签
DEFAULT_PATTERNS = [
    r"node[-_][a-z0-9]+(?:--[a-z0-9_-]+)*",
    r"node[a-z](?:--[a-z0-9_-]+)*",
]
DEFAULT_ENABLED = True

MAX_PATTERNS = 32
MAX_PATTERN_LEN = 200
MAX_WHITELIST = 256
MAX_WHITELIST_LEN = 64
MAX_TAG_LEN = 128          # 超过此长度的标签名不参与规则匹配（避免畸形输入）
MAX_COLLECT = 20000        # 收集标签名的上限，防止异常库把内存打满


class NodeTagRuleError(ValueError):
    """规则不合法；由路由层转成 400，不抛 500。"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def rules_path() -> Path:
    return settings.data_dir / RULES_FILENAME


def norm(name) -> str:
    """标签名规范化：去首尾空白 + 折叠内部连续空白（容忍 `node-B ` 这类尾空格）。"""
    return " ".join(str(name if name is not None else "").split())


def key(name) -> str:
    """白名单比对键：只折叠空白，**大小写敏感**。

    大小写不敏感会把内容标签 `nodes` 与节点标签 `NodeS` 混为一谈，
    导致白名单误把节点标签保护下来（真库复测发现）。节点标签的大小写
    差异由忽略大小写的命名规则负责，白名单只做精确例外。
    """
    return norm(name)


def _clean_patterns(patterns) -> tuple[list[str], list[str]]:
    """返回 (合法去重后的规则, 非法规则说明)；不抛异常。"""
    out, bad, seen = [], [], set()
    for p in (patterns or []):
        s = str(p).strip()
        if not s:
            continue
        if len(s) > MAX_PATTERN_LEN:
            bad.append(f"规则过长（>{MAX_PATTERN_LEN}）: {s[:30]!r}")
            continue
        try:
            re.compile(s, re.IGNORECASE)
        except (re.error, ValueError) as e:
            bad.append(f"非法正则 {s[:40]!r}: {e}")
            continue
        if s in seen:
            continue
        seen.add(s)
        out.append(s)
        if len(out) >= MAX_PATTERNS:
            break
    return out, bad


def _clean_whitelist(items) -> list[str]:
    out, seen = [], set()
    for x in (items or []):
        s = norm(x)
        if not s or len(s) > MAX_WHITELIST_LEN or key(s) in seen:
            continue
        seen.add(key(s))
        out.append(s)
        if len(out) >= MAX_WHITELIST:
            break
    return out


def validate(patterns) -> list[str]:
    """保存前校验：非法正则 / 超限 → NodeTagRuleError（路由转 400）。"""
    if patterns is None:
        return []
    if not isinstance(patterns, (list, tuple)):
        raise NodeTagRuleError("patterns 必须是字符串列表")
    if len(patterns) > MAX_PATTERNS:
        raise NodeTagRuleError(f"规则过多（>{MAX_PATTERNS}）")
    clean, bad = _clean_patterns(patterns)
    if bad:
        raise NodeTagRuleError("；".join(bad[:3]))
    return clean


def default_doc() -> dict:
    return {"enabled": DEFAULT_ENABLED,
            "patterns": list(DEFAULT_PATTERNS),
            "whitelist": []}


def read_rules() -> dict:
    """读规则文件；坏 JSON / 类型错误 / 非法正则一律回退默认，绝不抛异常。"""
    p = rules_path()
    if not p.is_file():
        return default_doc()
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default_doc()
    if not isinstance(raw, dict):
        return default_doc()
    clean, bad = _clean_patterns(raw.get("patterns") if raw.get("patterns") is not None
                                 else DEFAULT_PATTERNS)
    return {"enabled": bool(raw.get("enabled", DEFAULT_ENABLED)),
            "patterns": clean or list(DEFAULT_PATTERNS),
            "whitelist": _clean_whitelist(raw.get("whitelist") or []),
            "invalid_patterns": bad}


def save_rules(*, enabled: bool = DEFAULT_ENABLED, patterns=None,
               whitelist=None, reset: bool = False) -> dict:
    """原子写规则文件；返回保存后的规则视图（不写数据库）。"""
    if reset:
        doc = default_doc()
    else:
        doc = {"enabled": bool(enabled),
               "patterns": validate(patterns if patterns is not None else []),
               "whitelist": _clean_whitelist(whitelist or [])}
    p = rules_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".json.tmp")
    tmp.write_text(json.dumps({**doc, "updated_at": _now()},
                              ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, p)
    return view()


def match(name, rules: dict | None = None) -> str | None:
    """返回首个命中的规则；未命中 / 规则关闭 / 超长 / 非法正则 → None。"""
    r = rules if rules is not None else read_rules()
    if not r.get("enabled"):
        return None
    s = norm(name)
    if not s or len(s) > MAX_TAG_LEN:
        return None
    for p in r.get("patterns") or []:
        try:
            if re.fullmatch(p, s, re.IGNORECASE):
                return p
        except (re.error, ValueError, TypeError):
            continue
    return None


def collect_tag_names() -> list[str]:
    """收集库内实际存在的标签名（只读，任何异常都退化为已登记值）。

    来源：SQLite tags 表（权威）、node_tags.json（登记值）、tag_stats.json
    的 tags / pending_tags / lance.only_in_lance（覆盖统计快照与投影漂移项）。
    SQLite 文件不存在时**不连接**（避免 SQLAlchemy 顺手创建空库文件）。
    """
    names: set[str] = set()
    try:
        from app.modules.admin.tag_stats import read_node_tags
        names |= {norm(x) for x in read_node_tags() if norm(x)}
    except Exception:
        pass
    try:
        p = settings.sqlite_path
        if p.is_file():
            from sqlalchemy import select
            from app.infra.db import SessionLocal
            from app.infra.models import Tag
            with SessionLocal() as s:
                for (n,) in s.execute(select(Tag.name)).all():
                    if norm(n):
                        names.add(norm(n))
                    if len(names) >= MAX_COLLECT:
                        break
    except Exception:
        pass
    try:
        from app.modules.admin.tag_stats import read_stats
        d = read_stats() or {}
        for x in (d.get("tags") or []):
            if isinstance(x, dict) and norm(x.get("name")):
                names.add(norm(x["name"]))
        for x in (d.get("pending_tags") or []):
            if isinstance(x, dict) and norm(x.get("name")):
                names.add(norm(x["name"]))
        for x in ((d.get("lance") or {}).get("only_in_lance") or []):
            if norm(x):
                names.add(norm(x))
    except Exception:
        pass
    return sorted(names)[:MAX_COLLECT]


def classify(names=None, rules: dict | None = None) -> dict:
    """给定标签名集合，算出「应隐藏的节点标签」及可解释的命中明细。"""
    r = rules if rules is not None else read_rules()
    from app.modules.admin.tag_stats import read_node_tags
    registered = sorted({norm(x) for x in read_node_tags() if norm(x)})
    all_names = sorted({norm(x) for x in (names if names is not None else collect_tag_names())
                        if norm(x)} | set(registered))
    wl = {key(x) for x in (r.get("whitelist") or [])}
    matched, protected, hidden = [], [], []
    for n in all_names:
        hit = match(n, r)
        is_reg = n in registered
        if (hit or is_reg) and key(n) in wl:
            protected.append(n)
            continue
        if hit:
            matched.append({"name": n, "pattern": hit, "registered": is_reg})
        if hit or is_reg:
            hidden.append(n)
    return {
        "enabled": bool(r.get("enabled")),
        "patterns": list(r.get("patterns") or []),
        "whitelist": list(r.get("whitelist") or []),
        "whitelist_keys": sorted(wl),
        "default_patterns": list(DEFAULT_PATTERNS),
        "registered": registered,
        "rule_matched": [x["name"] for x in matched],
        "rule_matched_detail": matched[:200],
        "whitelisted_protected": protected[:200],
        "node_tags": hidden,
        "total_tags": len(all_names),
        "invalid_patterns": list(r.get("invalid_patterns") or []),
    }


def view() -> dict:
    """供 API / UI 使用的完整视图（真库标签 + 规则 + 命中明细）。"""
    return classify()
