# -*- coding: utf-8 -*-
r"""离线扫描全库标签并合并统计 → MS_DATA_DIR/tag_stats.json。

用法：
  python scripts/tag_stats.py                      # 扫描 + 落盘 + 打印 Top 20
  python scripts/tag_stats.py --top 50            # 只看 Top 50（文件仍写全量）
  python scripts/tag_stats.py --include-lance     # 额外核对 Lance tags 投影列（大库较慢）
  python scripts/tag_stats.py --out D:\somewhere\tags.json   # 另存一份（默认仍写权威路径）
  python scripts/tag_stats.py --merge-node-tags NodeA,NodeB  # 登记 --tags 节点标签

只读数据库；唯一写入是 JSON 结果文件（临时文件 + 原子替换）。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.core.config import settings
from app.modules.admin import tag_stats as ts


def main() -> int:
    ap = argparse.ArgumentParser(description="全库标签合并统计")
    ap.add_argument("--top", type=int, default=20, help="控制台展示的 Top N（0=全部）")
    ap.add_argument("--include-lance", action="store_true",
                    help="额外扫描 Lance 两表 tags 投影列做一致性核对（慢）")
    ap.add_argument("--out", type=Path, default=None, help="额外另存路径")
    ap.add_argument("--merge-node-tags", default="",
                    help="把逗号分隔的节点标签登记进 node_tags.json（ingest_all 会自动调用）")
    args = ap.parse_args()

    if args.merge_node_tags:
        tags = [x.strip() for x in args.merge_node_tags.split(",") if x.strip()]
        print("节点标签:", ts.merge_node_tags(tags))

    try:
        data = ts.build_stats(include_lance=args.include_lance)
    except Exception as e:
        print(f"✗ 统计失败: {type(e).__name__}: {e}")
        return 1
    try:
        p = ts.write_stats(data)
        print(f"✓ 已写入 {p}")
        if args.out:
            q = ts.write_stats(data, args.out)
            print(f"✓ 另存 {q}")
    except OSError as e:
        print(f"✗ 写入失败（统计结果未落盘）: {type(e).__name__}: {e}")
        return 1

    print(f"生成时间 {data['generated_at']} | 数据源 {data['source']}")
    print(f"共 {data['total_tags']} 个标签 / {data['total_links']} 条资产-标签关联")
    print(f"节点标签: {', '.join(data['node_tags']) or '（未登记）'}")
    print(f"待批准标签建议: {len(data['pending_tags'])} 个（不计入主标签集合）")
    items = data["tags"] if args.top == 0 else data["tags"][:max(0, args.top)]
    print("\n频数 Top:")
    for i, it in enumerate(items, 1):
        cat = f" [{it['category']}]" if it.get("category") else ""
        print(f"  {i:4d}. {it['name']:<30} {it['count']:>8}{cat}")
    if args.include_lance:
        lz = data.get("lance") or {}
        print("\nLance 投影核对:", "可用" if lz.get("available") else f"不可用 {lz.get('error')}")
        if lz.get("available"):
            print(f"  Lance 侧 {lz.get('total_tags')} 个标签 / {lz.get('row_tag_links')} 行级关联")
            print(f"  仅 Lance 有: {lz.get('only_in_lance')[:20]}")
            print(f"  仅 SQLite 有: {lz.get('only_in_sqlite')[:20]}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
