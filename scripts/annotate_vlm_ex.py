# scripts/annotate_vlm_ex.py
"""annotate_vlm.py 的兼容入口（历史 "ex" 加固版）。

历史沿革（重要，避免再被两个近重复文件绕晕）：
  * 原 annotate_vlm_ex.py 是 annotate_vlm.py 的一份 CRLF 复制 + 单处「防御性补丁」：
    do_apply 写入前用 SELECT Asset.asset_id 过滤掉缓存里串台的无效 asset_id，
    且 plan 为空时提前 return；
  * 该防御现已进入规范版（do_apply 的分块 IN 校验 + 空 plan 提前返回），
    规范版另外具备 S2 缓存目录隔离、断点续跑、批量推理、视频抽帧、安全退出、
    自定义 provider / 任意 ollama / llama.cpp / 云端 LLM API 等全部能力；
  * 为避免两份 400 行代码继续各自演化，本文件改为薄壳：**原样透传所有 CLI 参数**
    给规范版 main()，行为等价于「带防御补丁的 annotate_vlm.py 的最新版」。

用法（与历史完全一致，例如）：
  python scripts/annotate_vlm_ex.py --providers ollama --batch-size 16
  python scripts/annotate_vlm_ex.py --apply
  python scripts/annotate_vlm_ex.py --list-providers
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts import annotate_vlm  # noqa: E402


def main():
    annotate_vlm.main()


if __name__ == "__main__":
    main()
