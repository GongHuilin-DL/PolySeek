# -*- coding: utf-8 -*-
"""只读路径体检：核对 meta.db 里每个 asset.file_path 当前是否仍指向真实文件。

用在「把已入库媒体移出 samples → 入库新文件 → 复原」这类操作**复原之后**：
复原路径必须与原路径逐字一致（DB 存的是 p.resolve() 的真实路径），
否则预览/对账会长期报 db_missing_file，普通 ingest_all 的 skip 分支不会纠正路径。

用法：
  python scripts/check_paths.py                    # 打印摘要 + 写 data_dir/path_check.json
  python scripts/check_paths.py --show 20         # 额外打印前 20 条
  python scripts/check_paths.py --no-save         # 只打印不落盘

只读数据库；唯一写入是 data_dir/path_check.json（原子替换）。
不修任何行、不删任何文件、不重算向量。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import select

from app.core.config import settings
from app.infra.db import SessionLocal
from app.infra.models import Asset

FILENAME = "path_check.json"


def main() -> int:
    ap = argparse.ArgumentParser(description="只读核对 asset.file_path 是否仍存在")
    ap.add_argument("--show", type=int, default=10, help="打印前 N 条缺失路径")
    ap.add_argument("--no-save", action="store_true", help="不写 path_check.json")
    args = ap.parse_args()

    total = missing = link_missing = 0
    samples: list[dict] = []
    try:
        with SessionLocal() as s:
            # 流式逐行，24 万资产也不把整表拉进内存
            for (fp,) in s.execute(select(Asset.file_path)).yield_per(1000):
                total += 1
                p = Path(fp)
                try:
                    if p.is_file():
                        continue
                except OSError:
                    pass
                missing += 1
                link = p.is_symlink()
                if link:
                    link_missing += 1
                if len(samples) < max(0, args.show):
                    samples.append({"file_path": fp, "is_symlink": link})
    except Exception as e:
        print(f"✗ 体检失败: {type(e).__name__}: {e}")
        return 1

    data = {
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "data_dir": str(settings.data_dir),
        "total_assets": total,
        "missing_paths": missing,
        "missing_symlinks": link_missing,
        "ok": missing == 0,
        "samples": samples,
    }
    print(f"资产 {total} | 路径缺失 {missing}（其中符号链接 {link_missing}）"
          f" | {'✓ 全部回位' if missing == 0 else '⚠ 需核对复原路径'}")
    for x in samples:
        print(f"  {x['file_path']}" + ("  [链接]" if x["is_symlink"] else ""))
    if missing:
        print("提示: DB 存的是 resolve() 后的真实路径；复原必须回到原逻辑路径/链接目标。\n"
              "      ingest_all 的 skip 分支不会纠正 file_path，resync_projection 也不改路径。")

    if not args.no_save:
        try:
            p = settings.data_dir / FILENAME
            p.parent.mkdir(parents=True, exist_ok=True)
            tmp = p.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, p)
            print(f"✓ 已写入 {p}")
        except OSError as e:
            print(f"[WARN] 结果落盘失败（体检结论仍有效）: {type(e).__name__}: {e}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
