# scripts/rebuild_indexes.py
"""删除过期向量索引，重建标量索引。
数据 < 5 万行时不建 IVF_PQ（暴力检索更快更准）；超过后再重建。
每次大批量入库后建议运行一次。"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.core import graceful_exit as graceful
from app.infra.lancedb_client import (
    connect, ensure_media_table, ensure_scalar_indexes,
    maybe_optimize as maybe_optimize_tbl,
)


def main():
    with graceful.script_guard():
        _run()


def _run():
    tbl = ensure_media_table(connect())
    print(f"media_vectors 行数: {tbl.count_rows()}")

    try:
        indices = tbl.list_indices()
    except Exception:
        indices = []

    # Q4：只删向量索引；标量索引保留，由幂等的 ensure_scalar_indexes 补齐缺失项。
    # 最终索引集合与改造前相同，但不再产生「删光 5 个标量索引再重建」的无谓 I/O。
    for idx in indices:
        name = idx.get("name") if isinstance(idx, dict) else getattr(idx, "name", None)
        if not name:
            continue
        cols = (idx.get("columns") if isinstance(idx, dict)
                else getattr(idx, "columns", None))
        col_list = [str(c) for c in (cols if isinstance(cols, (list, tuple)) else [cols])] if cols else []
        itype = str((idx.get("index_type") or idx.get("type") or "")
                    if isinstance(idx, dict) else "")
        is_vector = ("vector" in col_list or
                     any(k in itype.upper() for k in ("IVF", "PQ", "VECTOR")))
        if not is_vector:
            print(f"↺ 保留标量索引: {name}")
            continue
        try:
            tbl.drop_index(name)
            print(f"✓ 已删除索引: {name}")
        except Exception as e:
            print(f"⚠ 删除 {name} 失败: {e}")

    ensure_scalar_indexes(tbl)
    graceful.checkpoint("rebuild_indexes:indexes")
    print("✓ 标量索引已重建")

    try:
        # 收尾兜底：大批量入库后必有一次无条件整理（Q5 不节流本脚本）
        maybe_optimize_tbl(tbl, min_interval=0)
        print("✓ 表已 optimize（合并碎片）")
    except Exception as e:
        print(f"⚠ optimize 跳过: {e}")

    print("\n完成。当前规模走向量暴力检索 + 标量 prefilter，排序恢复精确。")


if __name__ == "__main__":
    main()