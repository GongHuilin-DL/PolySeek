# scripts/diagnose_face_port.py
"""打印 F 通道端口契约与适配器实际方法，定位方法名脱节。"""
import sys
import inspect
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.core.face_embedder import FaceEmbedder
from app.modules.search.channels import face as face_mod

print("=== FaceEmbedder 公开方法 ===")
for n, f in inspect.getmembers(FaceEmbedder, predicate=inspect.isfunction):
    if not n.startswith("_"):
        print(f"  {n}{inspect.signature(f)}")

print(f"\n=== face.py 路径 ===\n{face_mod.__file__}")
print("\n=== FaceChannel.__init__ ===")
print(inspect.getsource(face_mod.FaceChannel.__init__))
print("\n=== FaceChannel.run ===")
print(inspect.getsource(face_mod.FaceChannel.run))