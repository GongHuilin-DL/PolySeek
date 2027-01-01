# -*- coding: utf-8 -*-
"""全项目数据操作审查（入库 / watchdog / 整理清理）修复的契约 + 真库功能验证。

覆盖本轮 6 类修复：
  1. 在线回收 _fragment_count 由 list_versions() 枚举改 O(1) get_version；
  2. 看门狗审计 source="watcher" 违反 CHECK 导致审计静默丢失 → 归一化；
  3. 清理脚本「先 commit 再删向量且吞失败」→ 备份/删/ commit/失败补偿协议；
  4. dedup_assets 丢弃重复资产上的标注成果 → 合并迁移 + 投影同步；
  5. 删旧行失败被吞后仍写新行（幽灵/重复向量）→ 失败即中断保留旧数据；
  6. save_clusters 全表 upsert 且会在子集调用时清空历史 person_id → 限定范围 + 漂移检测。

另含硬约束复查：本地原文件缺失的数据默认保留、整理脚本绝不建表/删行/
delete_unverified、安全退出检查点未被改动。
"""
from __future__ import annotations

import ast
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
OK, FAIL = [], []


def check(name, cond, detail=""):
    (OK if cond else FAIL).append(name)
    print(f"  {'OK ' if cond else 'FAIL'} {name}" + (f" -- {detail}" if detail and not cond else ""))


def src(rel):
    return (ROOT / rel).read_text(encoding="utf-8")


def run_sub(args, *, cwd=None, env=None):
    """子进程 stdout 一律收敛为 str（Windows GBK / None / bytes 兜底）。"""
    e = dict(os.environ)
    e["PYTHONIOENCODING"] = "utf-8"
    if env:
        e.update(env)
    try:
        p = subprocess.run(args, cwd=str(cwd or ROOT), env=e, timeout=300,
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                           encoding="utf-8", errors="replace")
        out = (p.stdout or "") + (p.stderr or "")
        return p.returncode, out
    except Exception as ex:
        return 99, f"{type(ex).__name__}: {ex}"


print("=== 1. 静态契约：6 类修复点 ===")
lc = src("app/infra/lancedb_client.py")
md = src("app/infra/models.py")
ing = src("app/core/ingest.py")
fc = src("app/core/face_cluster.py")
co = src("scripts/cleanup_orphan_assets.py")
pm = src("scripts/probe_media.py")
da = src("scripts/dedup_assets.py")
cp = src("scripts/compact_lancedb.py")
w = src("app/core/watcher.py")

check("修复1 _fragment_count 走 O(1) get_version",
      'gv = getattr(ds, "get_version", None)' in lc
      and 'vs = tbl.list_versions()          # 旧 SDK 回退' in lc)
check("修复1 _fragment_count 兼容字符串 metadata",
      'isinstance(f, str) and f.isdigit()' in lc)
check("修复1 不设置 delete_unverified=True",
      not any(isinstance(n, ast.Call) and
              any(k.arg == "delete_unverified" and isinstance(k.value, ast.Constant)
                  and k.value.value is True for k in n.keywords)
              for n in ast.walk(ast.parse(lc))))
check("修复2 models 有白名单与归一化函数",
      "AUDIT_SOURCES = (\"web\", \"api\", \"cli\", \"worker\")" in md
      and "def normalize_audit_source(" in md)
check("修复2 CHECK 约束由同一常量生成",
      '",".join("\'" + x + "\'" for x in AUDIT_SOURCES)' in md)
check("修复2 _audit 与 audit_many 均归一化",
      ing.count("normalize_audit_source(source)") >= 2)
check("修复3 公共护栏 purge/restore 存在",
      "def purge_vectors_for_assets(" in lc and "def restore_purged_vectors(" in lc)
check("修复3 护栏只按 asset_id、不 stat 原文件",
      "不 stat 本地原文件" in lc and "asset_id IN" in lc)
check("修复3 三个清理脚本都接入护栏",
      all("purge_vectors_for_assets" in s and "restore_purged_vectors(backup)" in s
          for s in (co, pm, da)))
check("修复3 删向量在 SQLite commit 之前",
      all(s.index("purge_vectors_for_assets") < s.index("s.commit()") for s in (co, pm, da)))
check("修复3 commit 失败补偿且不吞异常",
      all("except Exception:\n            restore_purged_vectors(backup)\n            raise" in s
          for s in (co, pm, da)))
check("修复4 dedup 有 merge_asset_metadata",
      "def merge_asset_metadata(" in da and "annotation_suggestions" in da
      and "asset_relations" in da and "merge_plan" in da)
check("修复4 dedup 不迁移 faces（face_id 即 vector_id）",
      "faces             → 不迁移" in da)
check("修复4 dedup commit 后同步保留资产投影",
      "sync_projections_all(tbl, ftbl, updates)" in da)
check("修复5 _video_rows 删除失败抛异常",
      "raise RuntimeError(f\"清理旧视频帧失败（已保留旧数据）:" in ing)
check("修复5 _replace_face_rows 删除失败抛异常",
      "raise RuntimeError(f\"清理旧人脸行失败" in ing)
check("修复5 _del_old 回退逐条失败也抛异常",
      "raise RuntimeError(\n                            f\"{label} 清理旧行失败" in ing)
check("修复6 save_clusters 只处理映射覆盖的行",
      "ids = [v for v in face_to_person if v in existing]" in fc)
check("修复6 save_clusters 有漂移检测",
      "if r.get(\"person_id\") == want:" in fc and "fixed.append(r)" in fc)

print("=== 2. 硬约束复查：原文件缺失默认保留 / 整理安全 ===")
check("watcher 默认 rescan_delete=False", "rescan_delete=False" in w)
check("watcher 逐条 stat 复核 + 空扫描不删",
      "stat_confirmed = set()" in w and "elif not found and known:" in w)
check("cleanup_orphan_assets 默认预览", '"--apply"' in co and "if not args.apply:" in co)
check("probe_media 默认排除原文件缺失",
      'b["error"] != MISSING_REASON' in pm and '"--purge-missing"' in pm)
check("整理脚本绝不建表 / 不改 schema", "绝不建表" in cp and "create_table(" not in cp)
check("整理脚本禁用 delete_unverified=True",
      "绝不设置 delete_unverified=True" in cp)
check("安全退出检查点仍在", "graceful.checkpoint(" in ing and "script_guard" in cp)

# ============== 真库功能验证 ==============
print("=== 3. 真 SQLite：看门狗审计不再静默丢失 ===")
d = Path(tempfile.mkdtemp(prefix="polyseek-review-audit-"))
code = r'''
import sys
from sqlalchemy import select
from app.infra.db import SessionLocal
from app.infra.models import Base, AuditLog, normalize_audit_source
from app.infra.triggers import install_sqlite
from app.core.ingest import _audit, audit_many
from app.infra.db import engine
with engine.begin() as c:
    Base.metadata.create_all(c); install_sqlite(c)
_audit("watcher", "ingest", "aid-1", "watcher")
_audit("watcher", "move", "aid-2", "watcher")
audit_many([("watcher", "ingest", "aid-3", "watcher"),
            ("cli", "ingest", "aid-4", "cli")])
with SessionLocal() as s:
    rows = s.execute(select(AuditLog)).scalars().all()
    print("AUDIT_ROWS", len(rows))
    for r in rows:
        print("AUDIT", r.action, r.source, r.target_ids)
assert normalize_audit_source("watcher") == "worker"
assert normalize_audit_source("cli") == "cli"
'''
rc, out = run_sub([sys.executable, "-c", code], env={"MS_DATA_DIR": str(d)})
check("真库审计子进程退出码 0", rc == 0, out[-400:])
check("4 条审计全部落库（旧实现会 0 条）", out.count("AUDIT ") == 4,
      f"实际 {out.count('AUDIT ')} 条")
check("watchdog 来源归一化为 worker（CHECK 合法）", out.count("worker") >= 3)
check("AUDIT_ROWS 为 4", "AUDIT_ROWS 4" in out)

print("=== 4. 真 LanceDB：O(1) fragment 判据 + 清理护栏备份/恢复 ===")
d = Path(tempfile.mkdtemp(prefix="polyseek-review-lance-"))
code = r'''
import numpy as np
from app.core.config import settings
from app.infra.lancedb_client import (
    connect, ensure_media_table, ensure_face_table, upsert_rows,
    _fragment_count, purge_vectors_for_assets, restore_purged_vectors)
t = ensure_media_table(connect())
f = ensure_face_table(connect(), 512)
b = dict(node_id="n", media_type="image", model_version="v", timestamp=None,
         scene_id=None, frame_index=None, tags=[], duration=None,
         has_mosaic=False, is_searchable=True)
for k in range(12):
    upsert_rows(t, [dict(b, asset_id=f"a{k}", vector_id=f"a{k}",
                         vector=np.zeros(768, dtype=np.float32).tolist())])
    upsert_rows(f, [dict(b, asset_id=f"a{k}", vector_id=f"f{k}",
                         vector=np.zeros(512, dtype=np.float32).tolist())])
old_md = t.list_versions()[-1]["metadata"]
new_md = t.to_lance().get_version()["metadata"]
print("FRAG_EQUAL", old_md == new_md, _fragment_count(t))
assert old_md == new_md and _fragment_count(t) == 12
# 模拟 SQLite commit 失败：删向量后补偿写回
bk = purge_vectors_for_assets((t, f), ["a0", "a1", "a2"])
def ids(tbl):
    return sorted(r["asset_id"] for r in
                  tbl.to_lance().to_table(columns=["asset_id"]).to_pylist())
print("AFTER_PURGE", ids(t), ids(f))
assert len(ids(t)) == 9 and len(ids(f)) == 9
assert len(bk) == 2 and all(len(rows) == 3 for _t, rows in bk)
restore_purged_vectors(bk)
print("AFTER_RESTORE", ids(t), ids(f))
assert len(ids(t)) == 12 and len(ids(f)) == 12
# 向量字节也须原样恢复
r0 = t.to_lance().to_table(filter="asset_id = 'a0'").to_pylist()[0]
assert len(r0["vector"]) == 768
print("REVIEW_LANCE_OK")
'''
rc, out = run_sub([sys.executable, "-c", code], env={"MS_DATA_DIR": str(d)})
check("真库 lance 子进程退出码 0", rc == 0, out[-500:])
check("get_version metadata 与 list_versions 一致", "FRAG_EQUAL True 12" in out)
check("purge 精确删除两表 3 个资产的行", "AFTER_PURGE" in out and "a0" not in out.split("AFTER_PURGE")[1].split("\n")[0])
check("备份含两表各 3 行且 restore 完整恢复", "REVIEW_LANCE_OK" in out)

print("=== 5. 真库端到端：cleanup_orphan_assets --apply ===")
d = Path(tempfile.mkdtemp(prefix="polyseek-review-orphan-"))
setup = r'''
import numpy as np, os
from pathlib import Path
from app.core.config import settings
from app.infra.db import SessionLocal, engine
from app.infra.models import Base, Asset
from app.infra.triggers import install_sqlite
from app.infra.lancedb_client import connect, ensure_media_table, ensure_face_table, upsert_rows
with engine.begin() as c:
    Base.metadata.create_all(c); install_sqlite(c)
t = ensure_media_table(connect()); f = ensure_face_table(connect(), 512)
b = dict(node_id="n", media_type="image", model_version="v", timestamp=None,
         scene_id=None, frame_index=None, tags=[], duration=None,
         has_mosaic=False, is_searchable=True)
root = Path(settings.data_dir) / "samples"; root.mkdir(parents=True, exist_ok=True)
with SessionLocal() as s:
    for k in range(6):
        p = root / f"p{k}.jpg"
        # p0/p1 故意不建文件 → 本地原文件缺失
        if k >= 2: p.write_bytes(b"x")
        s.add(Asset(asset_id=f"a{k}", node_id="n", media_type="image",
                    file_path=p.resolve().as_posix(), file_hash=f"h{k}"))
        s.flush()
        upsert_rows(t, [dict(b, asset_id=f"a{k}", vector_id=f"a{k}",
                             vector=np.zeros(768, dtype=np.float32).tolist())])
        upsert_rows(f, [dict(b, asset_id=f"a{k}", vector_id=f"f{k}",
                             vector=np.zeros(512, dtype=np.float32).tolist())])
    s.commit()
print("SETUP_OK")
'''
rc, out = run_sub([sys.executable, "-c", setup], env={"MS_DATA_DIR": str(d)})
check("orphan 场景构造成功", rc == 0, out[-400:])
rc0, out0 = run_sub([sys.executable, "scripts/cleanup_orphan_assets.py"],
                    env={"MS_DATA_DIR": str(d)})
check("默认预览退出码 0 且声明保留", rc0 == 0 and "默认保留" in out0, out0[-400:])
verify = r'''
from app.infra.db import SessionLocal
from app.infra.models import Asset
from app.infra.lancedb_client import connect, ensure_media_table, ensure_face_table
with SessionLocal() as s:
    print("DB_ASSETS", len(s.query(Asset).all()))
for t in (ensure_media_table(connect()), ensure_face_table(connect(), 512)):
    print("VEC", t.count_rows())
'''
rc, out = run_sub([sys.executable, "-c", verify], env={"MS_DATA_DIR": str(d)})
check("预览后 6 个资产 / 两表各 6 行均未动",
      "DB_ASSETS 6" in out and out.count("VEC 6") == 2, out[-300:])
rc, out = run_sub([sys.executable, "scripts/cleanup_orphan_assets.py", "--apply"],
                  env={"MS_DATA_DIR": str(d)})
check("apply 退出码 0", rc == 0, out[-500:])
rc, out = run_sub([sys.executable, "-c", verify], env={"MS_DATA_DIR": str(d)})
check("apply 后两表向量与 SQLite 同步删除 2 个缺失资产",
      "DB_ASSETS 4" in out and out.count("VEC 4") == 2, out[-300:])
check("本地磁盘文件未被删除", (d / "samples" / "p2.jpg").exists()
      and (d / "samples" / "p3.jpg").exists())

print("=== 6. 真库端到端：dedup_assets 标注合并 ===")
d = Path(tempfile.mkdtemp(prefix="polyseek-review-dedup-"))
setup = r'''
import numpy as np
from pathlib import Path
from app.core.config import settings
from app.infra.db import SessionLocal, engine
from app.infra.models import (Base, Asset, AssetTag, Tag, AnnotationSuggestion)
from app.infra.triggers import install_sqlite
from app.infra.lancedb_client import connect, ensure_media_table, ensure_face_table, upsert_rows
with engine.begin() as c:
    Base.metadata.create_all(c); install_sqlite(c)
t = ensure_media_table(connect()); f = ensure_face_table(connect(), 512)
b = dict(node_id="n", media_type="image", model_version="v", timestamp=None,
         scene_id=None, frame_index=None, tags=[], duration=None,
         has_mosaic=False, is_searchable=True)
root = Path(settings.data_dir) / "samples"; root.mkdir(parents=True, exist_ok=True)
p = root / "dup.jpg"; p.write_bytes(b"x")
pp = p.resolve().as_posix()
with SessionLocal() as s:
    s.add(Tag(tag_id="t1", name="important")); s.flush()
    # keep 有向量无标注；dup 无向量但有标签/建议（模拟未走完入库流程的标注成果）。
    # 手工拼字符串（不能用 Path，Path 会自动消掉 "/./"）：字符串不同以绕开
    # Asset.file_path 的 unique 约束，但 norm() 的 Path.resolve() 后与 keep 相同
    # → dedup_assets 判定为重复组。
    s.add(Asset(asset_id="keep", node_id="n", media_type="image", file_path=pp,
                file_hash="hk", is_searchable=False))
    s.add(Asset(asset_id="dup", node_id="n", media_type="image",
                file_path=str(root) + "/./dup.jpg", file_hash="hd"))
    s.flush()
    s.add(AssetTag(asset_id="dup", tag_id="t1", source="ai"))
    s.add(AnnotationSuggestion(suggestion_id="s1", asset_id="dup",
                               kind="tag", value="cat", source="ai", status="proposed"))
    s.commit()
    upsert_rows(t, [dict(b, asset_id="keep", vector_id="keep",
                         vector=np.zeros(768, dtype=np.float32).tolist())])
print("SETUP_OK")
'''
rc, out = run_sub([sys.executable, "-c", setup], env={"MS_DATA_DIR": str(d)})
check("dedup 场景构造成功", rc == 0, out[-500:])
rc, out = run_sub([sys.executable, "scripts/dedup_assets.py", "--apply"],
                  env={"MS_DATA_DIR": str(d)})
check("dedup apply 退出码 0", rc == 0, out[-700:])
check("dedup 打印标注迁移统计", "标注迁移:" in out, out[-700:])
verify = r'''
from app.infra.db import SessionLocal
from app.infra.models import Asset, AssetTag, AnnotationSuggestion
from app.infra.lancedb_client import connect, ensure_media_table
with SessionLocal() as s:
    print("ASSETS", sorted(a.asset_id for a in s.query(Asset).all()))
    print("TAGS", [(x.asset_id, x.tag_id) for x in s.query(AssetTag).all()])
    print("SUGG", [(x.suggestion_id, x.asset_id) for x in s.query(AnnotationSuggestion).all()])
    a = s.get(Asset, "keep"); print("SEARCHABLE", a.is_searchable)
print("MEDIA_ROWS", ensure_media_table(connect()).count_rows())
'''
rc, out = run_sub([sys.executable, "-c", verify], env={"MS_DATA_DIR": str(d)})
check("重复资产只剩 keep", "ASSETS ['keep']" in out, out[-400:])
check("dup 上的标签迁移到 keep", "TAGS [('keep', 't1')]" in out, out[-400:])
check("dup 上的建议迁移到 keep", "SUGG [('s1', 'keep')]" in out, out[-400:])
check("迁移标签后 keep 投影/is_searchable 同步", "SEARCHABLE True" in out, out[-400:])
check("keep 的向量未被误删", "MEDIA_ROWS 1" in out, out[-400:])

print("=== 7. save_clusters 子集不清空历史 person_id ===")
d = Path(tempfile.mkdtemp(prefix="polyseek-review-cluster-"))
code = r'''
import numpy as np
from app.core.face_cluster import save_clusters
from app.infra.db import engine, SessionLocal
from app.infra.models import Base, Asset
from app.infra.triggers import install_sqlite
from app.infra.lancedb_client import connect, ensure_face_table, upsert_rows
with engine.begin() as c:
    Base.metadata.create_all(c); install_sqlite(c)   # save_clusters 需要 faces 表
with SessionLocal() as s:                            # faces.asset_id 的 FK 目标
    s.add(Asset(asset_id="a", node_id="n", media_type="image",
                file_path="/nonexistent/a.jpg", file_hash="ha"))
    s.commit()
f = ensure_face_table(connect(), 512)
b = dict(node_id="n", media_type="image", model_version="v", timestamp=None,
         scene_id=None, frame_index=None, tags=[], duration=None,
         has_mosaic=False, is_searchable=True, asset_id="a", person_id="person_old")
for k in range(4):
    upsert_rows(f, [dict(b, vector_id=f"f{k}",
                         vector=np.zeros(512, dtype=np.float32).tolist())])
# 只传子集：旧实现会遍历表内全部 vector_id 并把 f1..f3 的 person_id 写成 None
save_clusters({"f0": "person_new"}, batch=2)
# LanceTable 句柄会缓存版本：save_clusters 内部另开了句柄并提交新 manifest，
# 必须重新 connect/open 才能读到写回结果（与 compact_lancedb._one_table 同口径）
fresh = ensure_face_table(connect(), 512)
rows = {r["vector_id"]: r["person_id"] for r in
        fresh.to_lance().to_table(columns=["vector_id", "person_id"]).to_pylist()}
print("PERSONS", rows)
assert rows["f0"] == "person_new"
assert rows["f1"] == "person_old" and rows["f2"] == "person_old" and rows["f3"] == "person_old"
print("REVIEW_CLUSTER_OK")
'''
rc, out = run_sub([sys.executable, "-c", code], env={"MS_DATA_DIR": str(d)})
check("cluster 子进程退出码 0", rc == 0, out[-600:])
check("子集调用只改目标行、历史 person_id 保留", "REVIEW_CLUSTER_OK" in out, out[-600:])
check("只回写 1 行变更（旧实现会重写 4 行）", "已同步 (1 行变更 / 1 行参与聚类)" in out,
      out[-600:])

print("=== 8. 删除失败不静默：注入 fake tbl ===")
d = Path(tempfile.mkdtemp(prefix="polyseek-review-fail-"))
code = r'''
from app.core.ingest import MediaIngestor
class BadTbl:
    def delete(self, pred): raise OSError("disk full")
    def to_lance(self): raise RuntimeError("unused")
    def merge_insert(self, *a, **k): raise AssertionError("不应写新行")
class E:
    def embed_image(self, p): pass
ing = MediaIngestor(E(), BadTbl())
# _replace_face_rows 删除失败必须抛，绝不继续 upsert
try:
    ing._replace_face_rows("aid", [{"vector_id": "x"}])
    print("NO_RAISE")
except RuntimeError as e:
    print("RAISED", "已保留旧数据" in str(e))
'''
rc, out = run_sub([sys.executable, "-c", code], env={"MS_DATA_DIR": str(d)})
check("fake 子进程退出码 0", rc == 0, out[-400:])
check("删除旧人脸行失败即抛异常、不写新行", "RAISED True" in out, out[-400:])

print("\n=== 汇总 ===")
print(f"通过 {len(OK)} / 失败 {len(FAIL)} / 跳过 0")
if FAIL:
    print("失败项:", FAIL)
    sys.exit(1)
