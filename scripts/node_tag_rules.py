# -*- coding: utf-8 -*-
r"""节点标签命名规则 / 白名单的离线管理（与页面「标签参考」共用同一套口径）。

用法：
  python scripts/node_tag_rules.py --show
  python scripts/node_tag_rules.py --add-pattern "node-[a-z]+" --show
  python scripts/node_tag_rules.py --set-patterns "node-[a-z0-9]+,node[a-z]"
  python scripts/node_tag_rules.py --add-whitelist "nodebook,NodeA" --show
  python scripts/node_tag_rules.py --remove-whitelist nodebook --show
  python scripts/node_tag_rules.py --disable / --enable
  python scripts/node_tag_rules.py --reset --show

规则为 Python 正则（fullmatch + IGNORECASE，作用于规范化后的标签名）；
非法正则会被拒绝且不写文件。白名单优先级最高，用于防止误过滤。
只读数据库；唯一写入是 MS_DATA_DIR/node_tag_rules.json（临时文件 + 原子替换）。
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.modules.admin import node_tag_rules as ntr


def _split(s: str) -> list[str]:
    """逗号或换行分隔，去空、去首尾空白。"""
    return [x.strip() for x in str(s or "").replace("\r", "\n").replace(",", "\n").split("\n")
            if x.strip()]


def _show(v: dict) -> None:
    print(f"规则启用: {v['enabled']}  |  规则文件: {ntr.rules_path()}")
    print("命名规则（Python 正则，fullmatch + IGNORECASE）:")
    for i, p in enumerate(v["patterns"], 1):
        print(f"  {i:2d}. {p}")
    if v.get("invalid_patterns"):
        print("  ⚠ 已忽略的非法规则:", "; ".join(v["invalid_patterns"][:3]))
    print(f"白名单: {', '.join(v['whitelist']) or '（空）'}")
    print(f"已登记节点标签(node_tags.json): {', '.join(v['registered']) or '（空）'}")
    print(f"库内标签总数: {v['total_tags']}  |  规则命中: {len(v['rule_matched'])}")
    print(f"应过滤的节点标签 ({len(v['node_tags'])}): {', '.join(v['node_tags']) or '（无）'}")
    print(f"白名单保护的标签: {', '.join(v['whitelisted_protected']) or '（无）'}")
    for d in v["rule_matched_detail"][:20]:
        print(f"  [RULE] {d['name']}  ← {d['pattern']}"
              + ("  (同时为登记值)" if d["registered"] else ""))


def main() -> int:
    ap = argparse.ArgumentParser(description="节点标签命名规则 / 白名单管理")
    ap.add_argument("--show", action="store_true", help="显示规则、命中明细与白名单保护")
    ap.add_argument("--set-patterns", default=None, help="整体替换规则（逗号或换行分隔）")
    ap.add_argument("--add-pattern", default="", help="追加规则（逗号或换行分隔）")
    ap.add_argument("--remove-pattern", default="", help="删除规则（精确匹配）")
    ap.add_argument("--add-whitelist", default="", help="追加白名单标签（逗号或换行分隔）")
    ap.add_argument("--remove-whitelist", default="", help="删除白名单标签（规范化后比对）")
    ap.add_argument("--enable", action="store_true", help="启用规则识别")
    ap.add_argument("--disable", action="store_true", help="关闭规则识别（只按登记值过滤）")
    ap.add_argument("--reset", action="store_true", help="恢复默认规则、清空白名单、启用")
    args = ap.parse_args()

    if args.enable and args.disable:
        print("✗ --enable 与 --disable 不能同时给")
        return 1
    doc = ntr.read_rules()
    changed = False
    if args.reset:
        doc = ntr.default_doc()
        changed = True
    if args.set_patterns is not None:
        try:
            doc["patterns"] = ntr.validate(_split(args.set_patterns))
        except ntr.NodeTagRuleError as e:
            print(f"✗ 规则不合法（未写文件）: {e}")
            return 1
        changed = True
    if args.add_pattern:
        try:
            add = ntr.validate(_split(args.add_pattern))
        except ntr.NodeTagRuleError as e:
            print(f"✗ 规则不合法（未写文件）: {e}")
            return 1
        doc["patterns"] = ntr.validate(list(doc["patterns"]) + add)
        changed = True
    if args.remove_pattern:
        rm = set(_split(args.remove_pattern))
        doc["patterns"] = [p for p in doc["patterns"] if p not in rm]
        changed = True
    if args.add_whitelist or args.remove_whitelist:
        wl = list(doc["whitelist"])
        if args.remove_whitelist:
            rmk = {ntr.key(x) for x in _split(args.remove_whitelist)}
            wl = [x for x in wl if ntr.key(x) not in rmk]
        wl = ntr._clean_whitelist(wl + _split(args.add_whitelist))
        doc["whitelist"] = wl
        changed = True
    if args.enable:
        doc["enabled"] = True
        changed = True
    if args.disable:
        doc["enabled"] = False
        changed = True

    try:
        # --reset 已把 doc 设回 default_doc()，统一走「按 doc 保存」一条路径
        v = (ntr.save_rules(enabled=doc["enabled"], patterns=doc["patterns"],
                            whitelist=doc["whitelist"]) if changed else ntr.view())
    except ntr.NodeTagRuleError as e:
        print(f"✗ 规则不合法（未写文件）: {e}")
        return 1
    except OSError as e:
        print(f"✗ 规则文件写入失败: {type(e).__name__}: {e}")
        return 1
    if changed:
        print(f"✓ 已写入 {ntr.rules_path()}")
    if args.show or not changed:
        _show(v)
    return 0


if __name__ == "__main__":
    sys.exit(main())
