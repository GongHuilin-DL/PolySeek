# scripts/show_settings.py
"""打印当前进程实际生效的配置 —— 多节点隔离的验收探针。
用法: python scripts/show_settings.py
"""
import os
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.core.config import settings

print("=== 进程内 MS_* 环境变量 ===")
found = {k: v for k, v in os.environ.items() if k.startswith("MS_")}
print("  " + (str(found) if found else "（无，全部走默认值 / .env）"))

print("\n=== 隔离关键字段（必须与预期一致）===")
print(f"  node_id      = {settings.node_id!r}")
print(f"  data_dir     = {settings.data_dir!r}")
print(f"  sqlite_path  = {settings.sqlite_path}")
print(f"  lancedb_dir  = {settings.lancedb_dir}")
print(f"  annot_dir    = {settings.annot_dir}")

print("\n=== 联邦配置 ===")
print(f"  remote_nodes(raw) = {settings.remote_nodes!r}")
print(f"  node_urls         = {settings.node_urls}")
print(f"  is_broker         = {settings.is_broker}")
print(f"  node_timeout      = {settings.node_timeout}")

print("\n=== 路径存在性 ===")
for name, p in (("meta.db", settings.sqlite_path),
                ("lancedb", settings.lancedb_dir)):
    print(f"  {name:10s} exists={p.exists()}  {p}")

print("\n=== 模型/检索参数 ===")
for k in ("siglip_model_id", "siglip_dim", "embed_device",
          "top_k_per_channel", "face_dim", "face_pick"):
    print(f"  {k:20s} = {getattr(settings, k)!r}")