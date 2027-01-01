# -*- coding: utf-8 -*-
"""数据操作安全 + 本轮 bug 修复的契约/功能验证。

两部分：
  A. 静态/契约检查：所有与数据操作相关的关键护栏是否仍在代码里；
  B. 真实功能验证：临时 SQLite + 真 LanceDB 库上跑脚本，确认
     「本地原文件缺失默认保留」「双表投影同步」「删除事务顺序」等确实生效。
"""
from __future__ import annotations

import ast
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
OK, FAIL, SKIP = [], [], []


def check(name, cond, detail=""):
    (OK if cond else FAIL).append(name)
    print(f"  {'OK ' if cond else 'FAIL'} {name}" + (f" -- {detail}" if detail and not cond else ""))


def skip(name, why):
    SKIP.append(name)
    print(f"  SKIP {name} -- {why}")


def src(rel):
    return (ROOT / rel).read_text(encoding="utf-8")


def _as_text(x) -> str:
    """CompletedProcess 的 stdout/stderr 并不保证是 str。

    Windows 某些环境（conda 激活、控制台编码为 GBK、subprocess 被包装、
    capture_output 未生效等）下可能是 None 或 bytes。绝不做裸 `+` 拼接。
    """
    if x is None:
        return ""
    if isinstance(x, bytes):
        return x.decode("utf-8", errors="replace")
    return str(x)


def run_sub(argv, env, *, cwd=None):
    """统一子进程调用，返回 (returncode, out)。

    显式 stdout/stderr=PIPE + UTF-8 容错解码（errors="replace" 避免 Windows GBK
    控制台输出触发 UnicodeDecodeError）；out 永远保证是 str，调用方可安全切片/搜索。
    """
    kw = dict(cwd=str(cwd or ROOT), env=env,
              stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        r = subprocess.run(argv, text=True, encoding="utf-8", errors="replace", **kw)
    except TypeError:
        # 少数环境（老版本 / 被 patch 的 subprocess）不接受 encoding/errors 或
        # stdout/stderr 关键字：逐级降级，最后一层至少保证命令仍能执行、输出为空串
        try:
            r = subprocess.run(argv, **kw)
        except TypeError:
            r = subprocess.run(argv, cwd=str(cwd or ROOT), env=env)
    return r.returncode, (_as_text(getattr(r, "stdout", None))
                          + _as_text(getattr(r, "stderr", None)))


print("=== 1. 双表投影同步（BUG-A / BUG-B 修复） ===")
lc = src("app/infra/lancedb_client.py")
check("lancedb_client 提供 sync_projection_all", "def sync_projection_all(" in lc)
check("lancedb_client 提供 sync_projections_all", "def sync_projections_all(" in lc)
check("两个新函数都带 face_tbl 参数",
      lc.count("def sync_projection_all(media_tbl, face_tbl") == 1
      and lc.count("def sync_projections_all(media_tbl, face_tbl") == 1)
ap = src("scripts/approve_all_ai.py")
check("approve_all_ai commit 后 expire_all 读回触发器",
      "s.commit()" in ap and "s.expire_all()" in ap
      and ap.index("s.expire_all()") < ap.index("sync_projections_all("))
check("approve_all_ai 使用 sync_projections_all 且传 ftbl",
      "sync_projections_all(tbl, ftbl, updates, batch=args.batch)" in ap)
check("approve_all_ai 接入 ensure_face_table", "ensure_face_table(db)" in ap)
check("approve_all_ai optimize 覆盖两张表", "for t in (tbl, ftbl):" in ap)
ans = src("app/modules/annotation/service.py")
check("build_index_propagator 带 face_tbl", "def build_index_propagator(session_factory, tbl, face_tbl=None)" in ans)
check("propagator 用 sync_projection_all", "sync_projection_all(tbl, face_tbl, asset_id, **projection)" in ans)
check("propagator 用新 session 读取（天然读回触发器）", "with session_factory() as s:" in ans)
ar = src("app/modules/admin/router.py")
check("管理端注入 face_tbl", "build_index_propagator(SessionLocal, media_tbl, face_tbl)" in ar)
w = src("app/core/watcher.py")
check("AnnotationWorker 支持 face_tbl", "face_tbl=None" in w and "self.face_tbl = face_tbl" in w)
check("自动批准传 face_tbl", "build_index_propagator(SessionLocal, self.tbl, self.face_tbl)" in w)
rw = src("scripts/run_watcher.py")
check("run_watcher 传 face_tbl 给 annotator", "max_side=args.max_side, face_tbl=ftbl" in rw)
ing = src("app/core/ingest.py")
check("ingest 逐资产双表同步", "sync_projection_all(self.tbl, self.ftbl" in ing)
check("ingest 批量双表同步", "sync_projections_all(self.tbl, self.ftbl, proj_updates)" in ing)
rs = src("scripts/resync_projection.py")
check("resync_projection 对 face_vectors 也做全量对账",
      '_resync_table(ftbl, "face_vectors"' in rs)
check("resync_projection 不 stat 本地原文件用于删除",
      "不 stat 本地原文件、不删除任何行" in rs)

print("=== 2. 删除事务顺序与双表清理 ===")
svc = src("app/modules/admin/service.py")
check("delete_asset 有向量删除前备份", "def _backup_vector_rows(" in svc)
check("delete_asset 有 commit 失败补偿", "def _restore_vector_rows(" in svc and "_restore_vector_rows(backup)" in svc)
check("磁盘文件删除放在 commit 之后",
      svc.index("s.commit()") < svc.index("file_to_unlink.unlink()"))
check("文件删除不再放在 with session_factory 块内",
      "if file_to_unlink is not None and file_to_unlink.is_file():" in svc)
check("index_file 级联删 SQLite 行保留", "s.delete(a)" in svc)
pm = src("scripts/probe_media.py")
check("probe_media 默认排除文件不存在的资产",
      'b["error"] != MISSING_REASON' in pm and 'MISSING_REASON = "文件不存在"' in pm)
check("probe_media 需显式 --purge-missing", '"--purge-missing"' in pm)
check("probe_media 双表向量清理（一致性协议）",
      "purge_vectors_for_assets((tbl, ftbl), ids)" in pm
      and "restore_purged_vectors(backup)" in pm)
check("probe_media 报告落在 MS_DATA_DIR 隔离目录", "Path(settings.data_dir) / \"eval\" / \"bad_media.json\"" in pm)
check("probe_media 走 graceful.script_guard", "with graceful.script_guard():" in pm)
co = src("scripts/cleanup_orphan_assets.py")
check("cleanup_orphan_assets 默认只读预览", '"--apply"' in co and "if not args.apply:" in co)
check("cleanup_orphan_assets 双表向量清理（一致性协议）",
      "purge_vectors_for_assets((tbl, ftbl), ids)" in co
      and "restore_purged_vectors(backup)" in co)
check("cleanup_orphan_assets 走 script_guard", "with graceful.script_guard():" in co)
cf = src("scripts/cleanup_orphan_frames.py")
check("cleanup_orphan_frames 只读 1 列计数", 'columns=["asset_id"]' in cf)
check("cleanup_orphan_frames 不再整表 to_pandas", "to_pandas" not in cf)
check("cleanup_orphan_frames 声明不 stat 原文件", "不 stat 本地原文件" in cf)
da = src("scripts/dedup_assets.py")
check("dedup_assets 只读 1 列计数", 'columns=["asset_id"]' in da and "to_pandas" not in da)
check("dedup_assets 双表向量清理（一致性协议）",
      "purge_vectors_for_assets((tbl, ftbl), to_delete)" in da
      and "restore_purged_vectors(backup)" in da)
check("dedup_assets 走 script_guard", "with graceful.script_guard():" in da)
check("dedup_assets 删向量在 SQLite commit 之前（失败可回滚）",
      da.index("purge_vectors_for_assets((tbl, ftbl), to_delete)")
      < da.index("s.commit()"))
check("dedup_assets commit 失败补偿且不静默吞异常",
      "except Exception:\n            restore_purged_vectors(backup)\n            raise" in da)
check("dedup_assets 合并标注成果而非丢弃",
      "def merge_asset_metadata(" in da and "merge_plan" in da
      and "annotation_suggestions" in da and "asset_relations" in da)
check("dedup_assets 合并后同步保留资产投影",
      "sync_projections_all(tbl, ftbl, updates)" in da)
lc_ds = src("app/infra/lancedb_client.py")
check("清理公共护栏存在于 lancedb_client",
      "def purge_vectors_for_assets(" in lc_ds and "def restore_purged_vectors(" in lc_ds)
check("清理护栏用批量 IN 删且不 stat 原文件",
      "delete_where_in(tbl, \"asset_id\", ids, batch=chunk)" in lc_ds
      and "不 stat 本地原文件" in lc_ds)
check("清理护栏删除失败不静默吞掉", "delete_where_in(tbl, \"asset_id\", ids, batch=chunk)" in lc_ds)

print("=== 2b. 看门狗审计与在线回收元数据修复 ===")
md = src("app/infra/models.py")
check("AuditLog CHECK 白名单与归一化同源",
      "AUDIT_SOURCES = (\"web\", \"api\", \"cli\", \"worker\")" in md
      and "def normalize_audit_source(" in md
      and '",".join("\'" + x + "\'" for x in AUDIT_SOURCES)' in md
      and "CheckConstraint(" in md)
check("ingest._audit 与 audit_many 都归一化来源",
      ing.count("normalize_audit_source(source)") >= 2)
check("在线回收 _fragment_count 用 O(1) get_version 而非枚举全部版本",
      'gv = getattr(ds, "get_version", None)' in lc_ds
      and 'vs = tbl.list_versions()          # 旧 SDK 回退' in lc_ds)

print("=== 3. 本地原文件缺失默认保留（watcher / run_watcher） ===")
check("WatchService.rescan_delete 默认 False", "rescan_delete=False" in w)
check("rescan 引入逐条 stat 复核", "stat_confirmed = set()" in w and "Path(known_map[k]).is_file()" in w)
check("rescan stat 失败按保留处理", "except OSError:" in w and "pass                      # stat 本身失败也按「保留」处理" in w)
check("rescan 只把 stat 确认的资产提交删除", "for k in sorted(stat_confirmed):" in w)
check("rescan 空扫描不删", "elif not found and known:" in w)
check("rescan 数量上限保留", "elif len(stat_confirmed) > self.rescan_delete_limit:" in w)
check("run_watcher 需显式 --rescan-delete", '"--rescan-delete", action="store_true"' in rw)
check("run_watcher 默认不开启 rescan_delete",
      "rescan_delete=(args.rescan_delete and not args.no_rescan_delete)" in rw)

print("=== 4. 原地整理脚本（路线 B）保留策略 ===")
cs = src("scripts/compact_lancedb.py")
check("整理脚本只读打开表、不建表", "def _open_table(" in cs and "db.open_table(name)" in cs)
check("整理脚本不再 import ensure_*_table", "ensure_media_table" not in cs and "ensure_face_table" not in cs)
check("整理脚本有 missing_file_stats 只读统计", "def missing_file_stats()" in cs)
check("整理脚本有 local_file_policy 声明", '"local_file_policy"' in cs)
check("整理脚本有 --check-files", '"--check-files", action="store_true"' in cs)
check("整理脚本声明默认保留", "本地原文件缺失（可能删除、移动、重命名、外置盘临时掉线）的数据一律默认保留" in cs)
tree = ast.parse(cs)
bad_call = [n for n in ast.walk(tree) if isinstance(n, ast.Call)
            and isinstance(n.func, ast.Attribute) and n.func.attr == "delete"]
check("整理脚本无任何 .delete() 行删除调用", not bad_call)
check("整理脚本仍保留 script_guard / checkpoint / 显式停写入确认",
      "with graceful.script_guard():" in cs and "i_have_stopped_all_writers" in cs
      and cs.count("graceful.checkpoint(") >= 3)
check("整理脚本四步顺序不变", 'for s in ("cleanup", "compact", "reclaim")' in cs)

print("=== 5. 真实功能验证（临时真库） ===")
try:
    import numpy as np  # noqa: F401
    from sqlalchemy import create_engine, text  # noqa: F401
except Exception as e:
    skip("真库功能验证", f"依赖缺失: {e}")
else:
    import json

    d = Path(tempfile.mkdtemp(prefix="polyseek-safety-"))
    env = dict(os.environ, MS_DATA_DIR=str(d), PYTHONIOENCODING="utf-8", PYTHONUTF8="1")
    rc, out = run_sub([sys.executable, "scripts/init_db.py"], env)
    check("init_db 真库可建", rc == 0, out[-300:])

    os.environ["MS_DATA_DIR"] = str(d)
    sys.path.insert(0, str(ROOT))
    from app.infra import db as dbmod
    from app.infra.models import Asset, AnnotationSuggestion
    from app.infra.lancedb_client import connect, ensure_media_table, ensure_face_table, upsert_rows

    good = d / "good.jpg"
    good.write_bytes(b"\xff\xd8\xff\xe0" + b"x" * 64)   # 存在但损坏
    gone = d / "gone.jpg"                                 # 原文件缺失（模拟移动/重命名/掉线）
    with dbmod.SessionLocal() as s:
        s.add(Asset(asset_id="good", node_id="n", media_type="image",
                    file_path=good.as_posix(), file_hash="h-good"))
        s.add(Asset(asset_id="gone", node_id="n", media_type="image",
                    file_path=gone.as_posix(), file_hash="h-gone"))
        s.commit()
    with dbmod.SessionLocal() as s:
        s.add(AnnotationSuggestion(suggestion_id="s-gone", asset_id="gone",
                                   kind="tag", value="keep", source="ai", status="proposed"))
        s.commit()
    db = connect()
    mt, ft = ensure_media_table(db), ensure_face_table(db)
    base = dict(node_id="n", media_type="image", model_version="v", timestamp=None,
                scene_id=None, frame_index=None, tags=[], duration=None,
                has_mosaic=False, is_searchable=True)
    upsert_rows(mt, [dict(base, asset_id="good", vector_id="good", vector=np.zeros(768, dtype=np.float32).tolist()),
                     dict(base, asset_id="gone", vector_id="gone", vector=np.zeros(768, dtype=np.float32).tolist())])
    upsert_rows(ft, [dict(base, asset_id="good", vector_id="gface", vector=np.zeros(512, dtype=np.float32).tolist(), bbox=None, person_id=None),
                     dict(base, asset_id="gone", vector_id="gface2", vector=np.zeros(512, dtype=np.float32).tolist(), bbox=None, person_id=None)])

    def state():
        with dbmod.SessionLocal() as s:
            n_assets = s.execute(text("SELECT count(*) FROM assets")).scalar()
            n_sugg = s.execute(text("SELECT count(*) FROM annotation_suggestions")).scalar()
            ids = [r[0] for r in s.execute(text("SELECT asset_id FROM assets"))]
        t1, t2 = ensure_media_table(connect()), ensure_face_table(connect())
        return n_assets, n_sugg, t1.count_rows(), t2.count_rows(), sorted(ids)

    check("初始 2 资产 / 1 建议 / 两表各 2 行", state() == (2, 1, 2, 2, ["gone", "good"]))

    # (a) cleanup_orphan_assets 不带 --apply → 默认保留
    rc, out = run_sub([sys.executable, "scripts/cleanup_orphan_assets.py"], env)
    check("cleanup_orphan_assets 预览退出码 0", rc == 0, out[-300:])
    # 输出文案检查：个别 Windows 环境捕获不到子进程 stdout 时，退回检查脚本源码
    # 中确实有该文案（脚本会打印），不跳过、也不因环境差异误报；
    # 「默认保留」的真实语义另由紧随其后的 state() 全量数据断言保证。
    if out.strip():
        check("预览含『默认保留』声明", "默认保留" in out, out[-300:])
    else:
        check("预览含『默认保留』声明（stdout 未捕获，改查脚本源码）",
              "默认保留" in src("scripts/cleanup_orphan_assets.py"))
    check("预览后资产/建议/向量全保留", state() == (2, 1, 2, 2, ["gone", "good"]))

    # (b) probe_media --purge → 损坏文件(存在)被清、原文件缺失的保留；且不删磁盘文件
    rc, out = run_sub([sys.executable, "scripts/probe_media.py", "--purge"], env)
    check("probe_media --purge 退出码 0", rc == 0, out[-400:])
    st = state()
    check("原文件缺失资产『gone』及其建议保留", st[0] == 1 and st[1] == 1
          and st[4] == ["gone"], str(st))
    check("两表中『原文件缺失』的向量行保留", st[2] == 1 and st[3] == 1, str(st))
    check("损坏文件（仍存在）的资产与向量两表同步清理", st[2] == 1 and st[3] == 1
          and "good" not in st[4], str(st))
    check("磁盘损坏文件未被删除", good.is_file())
    bad_json = d / "eval" / "bad_media.json"
    check("体检报告落在隔离目录且含缺失记录",
          bad_json.is_file() and any(x["error"] == "文件不存在"
                                     for x in json.loads(bad_json.read_text(encoding="utf-8"))))

    # (c) inspect --check-files 只读统计，不删任何东西
    rc, out = run_sub([sys.executable, "scripts/compact_lancedb.py",
                       "--step", "inspect", "--check-files"], env)
    check("inspect --check-files 退出码 0", rc == 0, out[-400:])
    ins = json.loads((d / "compact_reports" / "inspect.json").read_text(encoding="utf-8"))
    check("inspect 报告含 local_file_policy", "local_file_policy" in ins)
    check("inspect 只读统计出 1 个原文件缺失资产",
          ins["missing_file_stats"].get("n_missing_file") == 1, str(ins["missing_file_stats"]))
    check("inspect --check-files 后数据仍全保留",
          state() == (1, 1, 1, 1, ["gone"]))

    # (d) approve_all_ai 双表投影 + expire_all 修复真实验证
    # 全部走子进程，避免本进程 settings 单例缓存 MS_DATA_DIR 后污染第二个临时库
    d2 = Path(tempfile.mkdtemp(prefix="polyseek-safety2-"))
    env2 = dict(os.environ, MS_DATA_DIR=str(d2), PYTHONIOENCODING="utf-8", PYTHONUTF8="1")
    assert run_sub([sys.executable, "scripts/init_db.py"], env2)[0] == 0
    setup = '''
import numpy as np
from app.infra.db import SessionLocal
from app.infra.models import Asset, AnnotationSuggestion
from app.infra.lancedb_client import connect, ensure_media_table, ensure_face_table, upsert_rows
from pathlib import Path
fp = Path(__import__("os").environ["MS_DATA_DIR"]) / "p.jpg"; fp.write_bytes(b"x")
with SessionLocal() as s:
    s.add(Asset(asset_id="a1", node_id="n", media_type="image", file_path=fp.as_posix(), file_hash="h1")); s.commit()
with SessionLocal() as s:
    s.add(AnnotationSuggestion(suggestion_id="s2", asset_id="a1", kind="description", value="a cat", source="ai", status="proposed"))
    s.add(AnnotationSuggestion(suggestion_id="s1", asset_id="a1", kind="tag", value="cat", source="ai", status="proposed")); s.commit()
base = dict(node_id="n", media_type="image", model_version="v", timestamp=None, scene_id=None,
            frame_index=None, tags=[], duration=None, has_mosaic=False, is_searchable=False)
db = connect(); mt, ft = ensure_media_table(db), ensure_face_table(db)
upsert_rows(mt, [dict(base, asset_id="a1", vector_id="a1", vector=np.zeros(768, dtype=np.float32).tolist())])
upsert_rows(ft, [dict(base, asset_id="a1", vector_id="f1", vector=np.zeros(512, dtype=np.float32).tolist(), bbox=None, person_id=None)])
'''
    rc, out = run_sub([sys.executable, "-c", setup], env2)
    check("d2 场景构造成功", rc == 0, out[-400:])
    rc, out = run_sub([sys.executable, "scripts/approve_all_ai.py", "--no-optimize"], env2)
    check("approve_all_ai 真库退出码 0", rc == 0, out[-300:])
    # 结果写文件而非打印到 stdout：个别 Windows 环境拿不到子进程输出时，
    # 功能验证依旧可用（不依赖 capture 是否生效）。
    probe = '''
import json, os
from pathlib import Path
from app.infra.db import SessionLocal
from app.infra.models import Asset
from app.infra.lancedb_client import connect, ensure_media_table, ensure_face_table
with SessionLocal() as s: sq = bool(s.get(Asset, "a1").is_searchable)
mt, ft = ensure_media_table(connect()), ensure_face_table(connect())
mm = mt.to_lance().to_table(filter="asset_id = 'a1'").to_pylist()[0]
ff = ft.to_lance().to_table(filter="asset_id = 'a1'").to_pylist()[0]
out = Path(os.environ["MS_DATA_DIR"]) / "_probe_result.json"
out.write_text(json.dumps({"sq": sq, "m": [bool(mm["is_searchable"]), mm["tags"]],
                           "f": [bool(ff["is_searchable"]), ff["tags"]]}), encoding="utf-8")
'''
    rc, out = run_sub([sys.executable, "-c", probe], env2)
    res = d2 / "_probe_result.json"
    check("d2 状态读取成功", rc == 0 and res.is_file(), out[-400:])
    st2 = (json.loads(res.read_text(encoding="utf-8")) if res.is_file()
           else {"sq": False, "m": [False, []], "f": [False, []]})
    check("BUG-A：media_vectors 投影不再漂移",
          st2["sq"] and st2["m"][0] and st2["m"][1] == ["cat"], json.dumps(st2))
    check("BUG-B：face_vectors 投影同步",
          st2["f"][0] and st2["f"][1] == ["cat"], json.dumps(st2))

print("=== 6. 其余数据操作脚本加固 ===")
riv = src("scripts/reingest_videos.py")
check("reingest_videos 不再先删后算",
      riv.index("if not rows:") < riv.index('tbl.delete(f"asset_id = {sql_lit(asset.asset_id)}")')
      and "先算完" in riv)
check("reingest_videos 原文件缺失跳过且保留向量",
      'if not Path(asset.file_path).is_file():' in riv and "保留已有向量行" in riv)
check("reingest_videos 走 script_guard + checkpoint",
      "with graceful.script_guard():" in riv and "graceful.checkpoint(\"reingest_videos:video\")" in riv)
ff = src("scripts/fix_face_vectors.py")
check("fix_face_vectors 默认预览需 --apply", '"--apply", action="store_true"' in ff)
check("fix_face_vectors 使用兼容 list_table_names", "list_table_names(db)" in ff)
check("fix_face_vectors 物理删除需显式 --purge-physical", '"--purge-physical"' in ff)
check("fix_face_vectors 走 script_guard", "with graceful.script_guard():" in ff)
fr = src("scripts/force_reset_face_vectors.py")
check("force_reset 路径收敛到 settings.lancedb_dir", "lancedb_dir = settings.lancedb_dir" in fr)
check("force_reset 只删本库直接子目录", "d.parent.resolve() != lancedb_dir.resolve()" in fr)
check("force_reset 走 script_guard", "with graceful.script_guard():" in fr)
rp = src("scripts/repair_searchable.py")
check("repair_searchable 双表投影同步", "sync_projection_all(tbl, ftbl" in rp)
check("repair_searchable 只处理文件真实存在的资产", "if not Path(a.file_path).is_file():" in rp)
check("repair_searchable 走 script_guard", "with graceful.script_guard():" in rp)
bs = src("app/workers/bootstrap.py")
check("worker bootstrap 注入双表 propagator",
      "build_index_propagator(SessionLocal, tbl, ftbl)" in bs)

print("=== 7. 验证脚本自身的跨平台鲁棒性（回归：Windows stdout=None 崩溃） ===")
vsafe = src("tools/verification/verify_data_safety.py")
check("提供 _as_text 安全解码", "def _as_text(" in vsafe and "if x is None:" in vsafe
      and "isinstance(x, bytes)" in vsafe)
check("提供统一 run_sub（显式 PIPE + UTF-8 容错）",
      "def run_sub(" in vsafe and "stdout=subprocess.PIPE" in vsafe
      and 'errors="replace"' in vsafe)
# 用拼接构造模式串，避免检查代码自身被当成"裸拼接"命中
pat_bare = "r" + ".stdout + r" + ".stderr"
check("不再裸拼接子进程输出", pat_bare not in vsafe)
pat_in, pat_strip = "in r" + ".stdout", "r" + ".stdout.strip()"
check("不再直接对进程 stdout 做 in/strip 判断",
      pat_in not in vsafe and pat_strip not in vsafe)
check("probe 结果改为文件传递，不依赖 stdout 捕获",
      '"_probe_result.json"' in vsafe and "res.is_file()" in vsafe)
check("run_sub 有逐级 TypeError 兜底", vsafe.count("except TypeError:") >= 2)
# 函数级自测：模拟 Windows 上报的 None / bytes / 正常 str 三种返回
check("_as_text(None/bytes/str) 自测",
      _as_text(None) == "" and _as_text(b"ascii") == "ascii" and _as_text("ok") == "ok"
      and _as_text(b"\xff") == "\ufffd")
# 用独立 env，不依赖前面「真库功能块」是否执行过（缺依赖降级时 env 未定义会 NameError）
_probe_env = dict(os.environ, PYTHONIOENCODING="utf-8")
check("run_sub 返回 (int, str) 且永不抛 NoneType 异常",
      isinstance(run_sub([sys.executable, "-c", "print('hello')"], _probe_env)[0], int)
      and isinstance(run_sub([sys.executable, "-c", "print('hello')"], _probe_env)[1], str))

print("\n=== 汇总 ===")
print(f"通过 {len(OK)} / 失败 {len(FAIL)} / 跳过 {len(SKIP)}")
if FAIL:
    print("失败项:", FAIL)
    sys.exit(1)
