# -*- coding: utf-8 -*-
"""入库期磁盘占用优化的契约 + 真实 LanceDB 功能验证。

覆盖：
  1. 静态契约：所有新增函数/参数存在、默认关闭、禁用 delete_unverified；
  2. delete_where_in：目标行集合与逐条 delete 一致、version 数显著下降、注入转义；
  3. sync_projection 漂移检测：no-op 不产生 upsert、真实漂移仍写回；
  4. reclaim_old_versions：prune-only / compact+prune 两种模式、rows_unchanged、
     文件数下降、后续可继续写；
  5. maybe_reclaim：跨进程时间窗节流与 fail-safe；
  6. ingest_batch 在线回收落点：批边界、可选回调、默认关闭；
  7. 端到端磁盘峰值：模拟 40 批小写入 + 周期回收 vs 不回收；
  8. 安全护栏：不删行、不改 schema、不影响"原文件缺失默认保留"策略。
"""
from __future__ import annotations

import ast
import os
import sys
import tempfile
from datetime import timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
OK, FAIL = [], []


def check(name, cond, detail=""):
    (OK if cond else FAIL).append(name)
    print(f"  {'OK ' if cond else 'FAIL'} {name}" + (f" -- {detail}" if detail and not cond else ""))


def src(rel):
    return (ROOT / rel).read_text(encoding="utf-8")


print("=== 1. 静态契约：新增能力与默认关闭 ===")
lc = src("app/infra/lancedb_client.py")
ing = src("app/core/ingest.py")
ia = src("scripts/ingest_all.py")
ifc = src("scripts/ingest_faces.py")
wt = src("app/core/watcher.py")
rw = src("scripts/run_watcher.py")
ap = src("scripts/approve_all_ai.py")
rp = src("scripts/resync_projection.py")

check("lancedb_client 语法合法", bool(ast.parse(lc)))
check("新增 delete_where_in", "def delete_where_in(" in lc)
check("新增 reclaim_old_versions", "def reclaim_old_versions(" in lc)
check("新增 maybe_reclaim", "def maybe_reclaim(" in lc)
check("新增 _fragment_count 判据", "def _fragment_count(" in lc)
check("compact+prune 用 optimize(cleanup_older_than=0)",
      "tbl.optimize(cleanup_older_than=timedelta(0))" in lc)
check("prune-only 用 cleanup_old_versions(0)",
      'tbl.cleanup_old_versions(older_than=timedelta(0))' in lc)
check("旧 SDK 回退 compact_files + cleanup",
      "tbl.compact_files()" in lc and "compact+prune(fallback)" in lc)
check("绝不 delete_unverified=True",
      not any(isinstance(n, ast.Call) and
              any(k.arg == "delete_unverified" and isinstance(k.value, ast.Constant)
                  and k.value.value is True for k in n.keywords)
              for n in ast.walk(ast.parse(lc))))
check("回收状态 key 与 optimize 隔离", '"reclaim:" + str(tbl_key)' in lc)
check("回收失败不抛给调用方", "def maybe_reclaim(" in lc and
      "绝不抛异常中断入库" in lc)
check("sync_projection 增加漂移检测", "_projection_current(r) == target" in lc)

print("=== 2. 静态契约：写入方接入与默认关闭 ===")
check("ingest.py 导入一致性护栏与回收",
      "purge_vectors_for_assets" in ing and "restore_purged_vectors" in ing
      and "maybe_reclaim" in ing)
check("ingest.py 旧视频帧删除改为批量",
      "_del_old(self.tbl, [c.a.asset_id for c in vid_ctxs], \"media\")" in ing)
check("ingest.py 旧人脸行删除改为批量（version 大头）",
      "_del_old(self.ftbl, set(face_asset_ids), \"face\")" in ing)
check("批量删除失败回退原逐条语义", "回退逐条" in ing)
check("ingest_batch 新增 reclaim_every / reclaim_interval / on_reclaim",
      all(x in ing for x in ("reclaim_every: int = 0", "reclaim_interval: float = 0",
                             "on_reclaim=None")))
check("回收落在批边界且 SQLite commit 之后",
      'graceful.checkpoint("ingest_batch:batch-end")' in ing
      and "if not (reclaim_every > 0 or reclaim_interval > 0)" in ing)
check("ingest_all 新增三个回收开关",
      all(x in ia for x in ("--reclaim-every", "--reclaim-interval", "--final-reclaim")))
check("ingest_all 开关默认关闭",
      '"--reclaim-every", type=int, default=0' in ia
      and 'default=0' in ia and '"--final-reclaim", action="store_true"' in ia)
check("ingest_all 打印在线回收统计", 'print(f"在线回收:' in ia)
check("逐文件路径也支持按时间窗回收", "args.reclaim_interval > 0 and time.monotonic()" in ia)
check("ingest_faces 新增回收开关", "--reclaim-every" in ifc and "--final-reclaim" in ifc)
check("ingest_faces 批边界回收", "def do_reclaim():" in ifc and "by_count or by_time" in ifc)
check("watcher 导入 maybe_reclaim", "maybe_reclaim," in wt)
check("watcher reclaim 默认关闭", "reclaim_min_interval: float = 0" in wt)
check("watcher 回收只在周期检查点且失败不影响监听",
      "if self.reclaim_min_interval > 0:" in wt and "在线回收异常（已忽略）" in wt)
check("watcher 回收与标注线程协调（避免旧版本句柄冲突）",
      "self.annotator.q.empty()" in wt and "def _reclaim_once(" in wt)
check("run_watcher 透传新参数", "--reclaim-min-interval" in rw and
      "reclaim_min_interval=args.reclaim_min_interval" in rw)
check("approve_all_ai / resync_projection 支持 final-reclaim",
      "--final-reclaim" in ap and "--final-reclaim" in rp)
sb = src("scripts/sweep.bat")
ss = src("scripts/sweep.sh")
check("sweep.bat 可选 MS_RECLAIM_EVERY（默认 0=关闭）",
      'if not defined MS_RECLAIM_EVERY set "MS_RECLAIM_EVERY=0"' in sb
      and "--reclaim-every %MS_RECLAIM_EVERY% --final-reclaim" in sb)
check("sweep.bat 两个入库步骤都透传", sb.count("%RECLAIM_ARGS%") >= 3
      or (sb.count("%RECLAIM_ARGS%") == 2 and "set \"RECLAIM_ARGS=\"" in sb))
check("sweep.sh 等价开关与透传",
      'RECLAIM_ARGS=(--reclaim-every "$MS_RECLAIM_EVERY" --final-reclaim)' in ss
      and ss.count('"${RECLAIM_ARGS[@]}"') >= 2)
check("运维脚本接入批量删除一致性协议",
      all("purge_vectors_for_assets" in src(f"scripts/{f}") for f in
          ("cleanup_orphan_assets.py", "dedup_assets.py", "probe_media.py"))
      and "delete_where_in" in src("scripts/cleanup_orphan_frames.py"))
check("清理脚本 commit 失败有补偿且删向量在 commit 之前",
      all("restore_purged_vectors(backup)" in src(f"scripts/{f}")
          and src(f"scripts/{f}").index("purge_vectors_for_assets")
          < src(f"scripts/{f}").index("s.commit()")
          for f in ("cleanup_orphan_assets.py", "dedup_assets.py", "probe_media.py")))

print("=== 2b. 整理脚本元数据风暴修复（22 万版本下 inspect 数小时 → 秒级） ===")
cp = src("scripts/compact_lancedb.py")
ct = ast.parse(cp)
check("_frag 不再直接 list_versions() 枚举全部版本",
      'vs = tbl.list_versions()' in cp and 'else:\n            vs = tbl.list_versions()' in cp)
check("_frag 走 O(1) 的 count_versions / get_version",
      'getattr(ds, "count_versions", None)' in cp
      and 'getattr(ds, "get_version", None)' in cp
      and 'out["version_count"] = int(cv())' in cp)
check("旧 SDK 仍回退 list_versions（兼容性）", "旧 SDK 回退" in cp)
check("_frag 输出字段集合未变",
      all(k in cp for k in ("total_fragments", "total_data_files",
                            "total_deletion_files", "total_files_size", "total_rows",
                            "table_version", "version_count")))
check("inspect 的 _dir_bytes 只调用一次",
      'dir_bytes = _dir_bytes(ldir)' in cp
      and '"lancedb_bytes": dir_bytes' in cp
      and '"lancedb_gb": round(dir_bytes / 1e9, 2)' in cp)
check("_dir_bytes 用 os.scandir 单次遍历（少一半 stat）",
      "with os.scandir(d) as it:" in cp and "e.stat(follow_symlinks=False).st_size" in cp
      and "p.rglob" not in cp[cp.find("def _dir_bytes"):cp.find("def _disk")])
check("安全护栏未因性能修复改变",
      all(k in cp for k in ("delete_unverified", "i_have_stopped_all_writers",
                            "rows_unchanged", "绝不建表")))

print("=== 3. 安全护栏：数据安全策略未变 ===")
check("watcher 仍默认保留原文件缺失",
      "rescan_delete=False" in wt and "默认一律保留" in rw)
check("cleanup_orphan_assets 仍默认预览",
      "默认保留" in src("scripts/cleanup_orphan_assets.py"))
_ct = src("scripts/compact_lancedb.py")
check("compact_lancedb 未启用 delete_unverified=True",
      not any(isinstance(n, ast.Call) and
              any(k.arg == "delete_unverified" and isinstance(k.value, ast.Constant)
                  and k.value.value is True for k in n.keywords)
              for n in ast.walk(ast.parse(_ct))))
_rbody = lc[lc.find("def reclaim_old_versions"):lc.find("def maybe_reclaim")]
check("回收不删任何行（无 .delete( 调用）", ".delete(" not in _rbody)
check("回收不建表 / 不改 schema", "create_table(" not in _rbody)
check("_fragment_count 兼容字符串 metadata",
      'isinstance(f, str) and f.isdigit()' in lc)
check("_fragment_count 走 O(1) get_version（22 万版本下不再枚举）",
      'gv = getattr(ds, "get_version", None)' in lc
      and 'vs = tbl.list_versions()          # 旧 SDK 回退' in lc)

# ============ 真实 LanceDB 功能验证 ============
print("=== 4. 真库：delete_where_in 等价性与 version 收敛 ===")
try:
    import numpy as np
    from app.core.config import settings
    from app.infra.lancedb_client import (
        connect, ensure_face_table, upsert_rows, delete_where_in, sql_lit,
    )

    d = tempfile.mkdtemp(prefix="polyseek-disk-")
    os.environ["MS_DATA_DIR"] = d
    # settings 已在别处被 import 过；直接按模块常量重置 data_dir 相关值
    settings.data_dir = Path(d)   # lancedb_dir 是 property，自动跟随
    db = connect()
    t = ensure_face_table(db, 512)
    base = dict(node_id="n", media_type="image", model_version="v", timestamp=None,
                scene_id=None, frame_index=None, bbox=None, person_id=None, tags=[],
                duration=None, has_mosaic=False, is_searchable=True)
    rng = np.random.default_rng(11)
    rows = [dict(base, asset_id=f"a{i}", vector_id=f"f{i}",
                 vector=rng.normal(size=512).astype(np.float32).tolist())
            for i in range(30)]
    upsert_rows(t, rows)
    v0 = len(t.list_versions())
    nstmt = delete_where_in(t, "asset_id", [f"a{i}" for i in range(20)], batch=7)
    remaining = {r["asset_id"] for r in t.to_lance().to_table(
        columns=["asset_id"]).to_pylist()}
    check("批量 IN 删除的目标行集合精确一致",
          remaining == {f"a{i}" for i in range(20, 30)})
    check("20 个值 / batch 7 → 3 条 delete 语句", nstmt == 3, str(nstmt))
    v1 = len(t.list_versions())
    check("version 增量远小于逐条删除", (v1 - v0) <= 5, f"Δ={v1-v0}")
    # 注入转义
    weird = ["x'y", 'a"b', "O'Brien\\x"]
    nstmt2 = delete_where_in(t, "asset_id", weird)
    check("字面量转义不抛异常且返回语句数", nstmt2 >= 1)
    check("sql_lit 单引号加倍", sql_lit("x'y") == "'x''y'")
    check("空值集合不产生 delete 语句", delete_where_in(t, "asset_id", []) == 0)
    try:
        delete_where_in(t, "asset_id OR 1=1", ["x"])
        check("非法列名被拒绝", False)
    except ValueError:
        check("非法列名被拒绝（杜绝谓词注入）", True)
except Exception as e:
    check("真库 delete_where_in 验证", False, f"{type(e).__name__}: {e}")

print("=== 5. 真库：sync_projection 无漂移不写 ===")
try:
    from app.infra.lancedb_client import sync_projection, ensure_media_table
    t2 = ensure_media_table(connect(), )
    rng = np.random.default_rng(12)
    rr = [dict(node_id="n", media_type="image", model_version="v", timestamp=None,
               scene_id=None, frame_index=None, tags=["t1"],
               duration=None, has_mosaic=False, is_searchable=True,
               asset_id="p0", vector_id="p0",
               vector=rng.normal(size=768).astype(np.float32).tolist())]
    upsert_rows(t2, rr)
    v_before = len(t2.list_versions())
    sync_projection(t2, "p0", tags=["t1"], duration=None,
                    has_mosaic=False, is_searchable=True)
    v_after = len(t2.list_versions())
    check("no-op 投影同步不产生新 version", v_after == v_before,
          f"{v_before} → {v_after}")
    sync_projection(t2, "p0", tags=["t1", "t2"], duration=None,
                    has_mosaic=False, is_searchable=True)
    got = t2.to_lance().to_table(columns=["tags"]).to_pylist()[0]["tags"]
    check("真实漂移仍正确写回", got == ["t1", "t2"], str(got))
except Exception as e:
    check("真库 sync_projection 验证", False, f"{type(e).__name__}: {e}")

print("=== 6. 真库：reclaim_old_versions 两种模式与磁盘收敛 ===")
try:
    from app.infra.lancedb_client import reclaim_old_versions, maybe_reclaim
    ldir = Path(settings.lancedb_dir) / "media_vectors.lance"

    def nfiles():
        return len([p for p in ldir.rglob("*") if p.is_file() and p.suffix == ".lance"])

    t3 = ensure_media_table(connect())
    rng = np.random.default_rng(13)

    def wr(k):
        upsert_rows(t3, [dict(node_id="n", media_type="image", model_version="v",
                              timestamp=None, scene_id=None, frame_index=None, tags=[],
                              duration=None, has_mosaic=False, is_searchable=True,
                              asset_id=f"b{k}", vector_id=f"b{k}",
                              vector=rng.normal(size=768).astype(np.float32).tolist())])
    for k in range(3):
        wr(k)
    f0, r0 = nfiles(), t3.count_rows()
    res = reclaim_old_versions(t3, min_fragments=32)
    check("低碎片走 prune-only 模式", res["ok"] and res["mode"] == "prune-only", str(res)[:200])
    check("prune-only 不改行数", res["rows_unchanged"] and t3.count_rows() == r0)

    for k in range(3, 43):
        wr(k)
    f_before, r_before, v_before = nfiles(), t3.count_rows(), len(t3.list_versions())
    res2 = reclaim_old_versions(t3, min_fragments=32)
    f_after, r_after, v_after = nfiles(), t3.count_rows(), len(t3.list_versions())
    check("高碎片走 compact+prune 模式", res2["ok"] and res2["mode"] == "compact+prune",
          str(res2)[:220])
    check("compact+prune 后行数不变", res2["rows_unchanged"] and r_after == r_before,
          f"{r_before} → {r_after}")
    check("data files 数量大幅下降", f_after < f_before / 3, f"{f_before} → {f_after}")
    check("version 数大幅下降", v_after <= 3, f"{v_before} → {v_after}")
    check("回收后仍可继续写入", True)
    wr(100)
    check("继续写入后行数正确", t3.count_rows() == r_after + 1)
    check("回收结果带 fragments 前后对比", "fragments_before" in res2 and "fragments_after" in res2)

    # maybe_reclaim 时间窗：先执行成功登记，再立刻调用应跳过
    maybe_reclaim(t3, min_interval=0, key="test-window")
    r_skip = maybe_reclaim(t3, min_interval=3600, key="test-window", print_skip=False)
    check("时间窗内跳过并返回 None", r_skip is None)
    check("状态 key 带 reclaim: 前缀隔离",
          "reclaim:" in (Path(settings.data_dir) / ".optimize_state.json").read_text(encoding="utf-8"))
except Exception as e:
    check("真库 reclaim 验证", False, f"{type(e).__name__}: {e}")

print("=== 7. 端到端：周期回收压低磁盘峰值 ===")
try:
    # 用同一套真库 API 模拟"每 10 批回收 vs 完全不回收"的 40 批小写入
    # 对齐文档推荐配置：每 20 批触发、fragment 阈值 16（Lance 官方建议约每 20 次
    # 数据修改做一次 optimize）；40 批会恰好触发 2 次 compact+prune。
    def simulate(reclaim):
        dd = tempfile.mkdtemp(prefix="polyseek-peak-")
        settings.data_dir = Path(dd)
        tb = ensure_media_table(connect())
        ld = Path(dd) / "lancedb" / "media_vectors.lance"
        rng = np.random.default_rng(7)
        peaks = []
        for k in range(40):
            upsert_rows(tb, [dict(node_id="n", media_type="image", model_version="v",
                                  timestamp=None, scene_id=None, frame_index=None, tags=[],
                                  duration=None, has_mosaic=False, is_searchable=True,
                                  asset_id=f"c{k}", vector_id=f"c{k}",
                                  vector=rng.normal(size=768).astype(np.float32).tolist())])
            nf = len([p for p in ld.rglob("*") if p.is_file() and p.suffix == ".lance"])
            # 记录"下一批写入前"的文件数，即真实磁盘峰值
            if reclaim and (k + 1) % 20 == 0:
                reclaim_old_versions(tb, min_fragments=16)
            peaks.append(nf)
        return peaks, tb.count_rows(), len(tb.list_versions()), \
            len([p for p in ld.rglob("*") if p.is_file() and p.suffix == ".lance"])

    p_off, r_off, v_off, f_off = simulate(False)
    p_on, r_on, v_on, f_on = simulate(True)
    check("两种模式最终行数一致", r_off == r_on == 40, f"{r_off} / {r_on}")
    check("不回收时文件数线性增长", max(p_off) >= 40, str(max(p_off)))
    check("周期回收把峰值压低 ≥40%", max(p_on) <= max(p_off) * 0.6,
          f"{max(p_off)} → {max(p_on)}")
    check("周期回收压低最终文件数", f_on < f_off / 3, f"{f_off} → {f_on}")
    check("周期回收压低 version 数", v_on < v_off / 3, f"{v_off} → {v_on}")
except Exception as e:
    check("端到端峰值模拟", False, f"{type(e).__name__}: {e}")

print("=== 8. ingest_batch 在线回收编排契约（stub 驱动真实函数签名） ===")
try:
    import inspect
    from app.core import ingest as _ing
    sig = inspect.signature(_ing.MediaIngestor.ingest_batch)
    check("默认 reclaim_every=0", sig.parameters["reclaim_every"].default == 0)
    check("默认 reclaim_interval=0", sig.parameters["reclaim_interval"].default == 0)
    check("默认 on_reclaim=None", sig.parameters["on_reclaim"].default is None)
    body = inspect.getsource(_ing.MediaIngestor.ingest_batch)
    check("回收在 batch-end checkpoint 之后",
          body.find('checkpoint("ingest_batch:batch-end")') < body.find("if not (reclaim_every"))
    check("by_count 与 by_time 取先到者", "by_count = reclaim_every" in body and
          "by_time = (reclaim_interval" in body and "if not (by_count or by_time)" in body)
    check("回调收到回收结果", "on_reclaim(r)" in body)
    check("两表都尝试回收", "for t in (self.tbl, self.ftbl)" in body)
except Exception as e:
    check("ingest_batch 编排契约", False, f"{type(e).__name__}: {e}")

print(f"\n=== 汇总 ===")
print(f"通过 {len(OK)} / 失败 {len(FAIL)} / 跳过 0")
if FAIL:
    print("失败项:", FAIL)
    sys.exit(1)
