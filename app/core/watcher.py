# app/core/watcher.py
"""链接感知的增量入库引擎。

设计要点：
  1. 多监听根：根目录 + 每个目录链接的真实目标，各自 recursive=True
     （ReadDirectoryChangesW 不穿透 reparse point，必须这样做）
  2. 文件稳定性门禁：大小+mtime 连续不变才处理，避免读到半截文件
  3. 投影回写：复用 MediaIngestor，tags/is_searchable 取 SQLite 真实值
  4. 人脸链路：可选同步入库
  5. 重命名保值：move 只改 file_path，标签/建议/人脸/身份全保留
  6. 删除走管理端 delete_asset：FK 顺序 + 审计有保证
  7. VLM 标注：本进程独立线程 + 自己的 VlmPool（不跨进程塞 asyncio.Queue）
  8. 周期补扫：兜住 Windows 事件缓冲溢出导致的丢事件
     ⚠ 补扫删除有三重护栏：限定监听根 / 空扫描不删 / 数量上限
"""
from __future__ import annotations

import logging
import queue
import threading
import time
import uuid
from pathlib import Path

from sqlalchemy import or_, select
from watchdog.events import FileSystemEventHandler
from watchdog.observers import Observer

from app.core import graceful_exit as graceful
from app.core.fs_walk import MEDIA_EXT, build_watch_roots, canon, scan_tree, wait_stable
from app.core.ingest import MediaIngestor
from app.infra.db import SessionLocal
from app.infra.lancedb_client import (
    ensure_scalar_indexes, maybe_optimize as maybe_optimize_tbl, maybe_reclaim,
)
from app.infra.models import AnnotationSuggestion, Asset

logger = logging.getLogger("watcher")


class DebouncedEventHandler(FileSystemEventHandler):
    """按【真实路径】去重防抖；目录事件单独上报以触发监听根刷新。"""

    def __init__(self, out_q: queue.Queue, debounce_sec: float = 2.0):
        self.q = out_q
        self.debounce = debounce_sec
        self._pending: dict[str, tuple[str, str, str | None, float]] = {}
        self._lock = threading.Lock()

    def _put(self, kind: str, path: str, dest: str | None = None):
        if kind == "delete":
            k = canon(path)                      # 文件已不存在，不做 resolve
        else:
            try:
                k = canon(Path(path).resolve())
            except OSError:
                k = canon(path)
        with self._lock:
            self._pending[k] = (kind, str(path), dest, time.monotonic())

    # ---- 文件 ----
    def on_created(self, e):
        if e.is_directory:
            self.q.put(("dirchange", str(e.src_path), None))
        elif Path(e.src_path).suffix.lower() in MEDIA_EXT:
            self._put("upsert", e.src_path)

    def on_modified(self, e):
        if not e.is_directory and Path(e.src_path).suffix.lower() in MEDIA_EXT:
            self._put("upsert", e.src_path)

    def on_deleted(self, e):
        if e.is_directory:
            self.q.put(("dirchange", str(e.src_path), None))
        elif Path(e.src_path).suffix.lower() in MEDIA_EXT:
            self._put("delete", e.src_path)

    def on_moved(self, e):
        if e.is_directory:
            self.q.put(("dirmove", str(e.src_path), str(e.dest_path)))
            return
        if Path(e.src_path).suffix.lower() not in MEDIA_EXT:
            return
        self._put("move", e.src_path, str(e.dest_path))

    def poll(self):
        now = time.monotonic()
        ready = []
        with self._lock:
            for k, (kind, path, dest, ts) in list(self._pending.items()):
                if now - ts >= self.debounce:
                    ready.append((kind, path, dest))
                    del self._pending[k]
        for item in ready:
            self.q.put(item)


class AnnotationWorker:
    """进程内标注线程：自己的 VlmPool + 自己的 Session，不阻塞入库主循环。"""

    def __init__(self, media_tbl, providers: list[str], *,
                 auto_approve: bool = False, max_tags: int = 6,
                 max_side: int = 768, face_tbl=None):
        self.tbl = media_tbl
        self.face_tbl = face_tbl
        self.providers = providers
        self.auto_approve = auto_approve
        self.max_tags = max_tags
        self.max_side = max_side
        self.q: queue.Queue = queue.Queue()
        self._stop = threading.Event()
        self._th: threading.Thread | None = None
        self._pool = None

    def start(self):
        if self._th:
            return
        self._th = threading.Thread(target=self._loop, name="vlm-annot", daemon=True)
        self._th.start()
        logger.info(f"🧠 标注线程已启动 providers={self.providers} "
                    f"auto_approve={self.auto_approve}")

    def stop(self):
        self._stop.set()
        self.q.put(None)
        if self._th:
            self._th.join(timeout=5)

    def submit(self, asset_id: str, path: str):
        self.q.put((asset_id, path))

    def _ensure_pool(self):
        if self._pool is None:
            from app.core.vlm_backends import build_pool
            self._pool = build_pool(self.providers, concurrency_hint=1,
                                    max_side=self.max_side)
        return self._pool

    def _loop(self):
        while not self._stop.is_set():
            item = self.q.get()
            if item is None:
                break
            aid, path = item
            try:
                self._annotate(aid, path)
            except Exception as e:
                logger.warning(f"标注失败 {Path(path).name}: {type(e).__name__}: {e}")
            finally:
                self.q.task_done()

    def _annotate(self, aid: str, path: str):
        p = Path(path)
        if not p.is_file():
            return
        pool = self._ensure_pool()
        r = pool.caption(p.read_bytes())
        if not r.tags and not r.description:
            logger.info(f"  [VLM] 无有效输出: {p.name}")
            return

        cols = set(AnnotationSuggestion.__table__.columns.keys())

        def mk(kind, value):
            d = {"suggestion_id": str(uuid.uuid4()), "asset_id": aid,
                 "kind": kind, "value": value, "source": "ai", "status": "proposed"}
            return AnnotationSuggestion(**{k: v for k, v in d.items() if k in cols})

        new_ids = []
        with SessionLocal() as s:
            if not s.get(Asset, aid):
                return
            exist = {(x.kind, x.value) for x in s.execute(
                select(AnnotationSuggestion).where(
                    AnnotationSuggestion.asset_id == aid)).scalars().all()}
            plan = []
            if r.description:
                plan.append(("description", r.description))
            for t in (r.tags or [])[: self.max_tags]:
                plan.append(("tag", t))
            for kind, value in plan:
                if (kind, value) in exist:
                    continue
                obj = mk(kind, value)
                s.add(obj)
                s.flush()
                new_ids.append(obj.suggestion_id)
            s.commit()

        if self.auto_approve and new_ids:
            from app.modules.annotation.service import (
                AnnotationService, build_index_propagator)
            ann = AnnotationService(
                SessionLocal,
                propagator=build_index_propagator(SessionLocal, self.tbl, self.face_tbl))
            for sid in new_ids:
                try:
                    ann.approve(sid, "watcher")
                except Exception as e:
                    logger.warning(f"自动批准失败 {sid[:8]}: {e}")
        logger.info(f"  [VLM] {p.name} 新增建议 {len(new_ids)} 条"
                    f"{'（已批准）' if self.auto_approve else '（待审核）'}")


class WatchService:
    def __init__(self, root: Path, *, embedder, media_tbl, face_tbl=None,
                 face_embedder=None, debounce=2.0, stable_for=1.5,
                 stable_timeout=180.0, fps=1.0, tags=(), faces=True,
                 faces_video=False, follow_links=True, max_depth=40,
                 rescan_interval=300.0, optimize_interval=1800.0,
                 delete_policy="index_file",
                 # 整理/补扫对「本地原文件缺失（删除/移动/重命名/掉线）」默认保留，
                 # 只补入库；需自动清理必须显式开启 --rescan-delete。
                 rescan_delete=False, rescan_delete_limit=200,
                 annotator: AnnotationWorker | None = None,
                 batch_size: int = 1, optimize_min_interval: float = 0,
                 reclaim_min_interval: float = 0):
        self.root = Path(root).resolve()
        self.tbl = media_tbl
        self.ftbl = face_tbl
        self.debounce = debounce
        self.stable_for = stable_for
        self.stable_timeout = stable_timeout
        self.tags = tuple(tags)
        self.faces = faces
        self.faces_video = faces_video
        self.follow_links = follow_links
        self.max_depth = max_depth
        self.rescan_interval = rescan_interval
        self.optimize_interval = optimize_interval
        self.delete_policy = delete_policy
        self.rescan_delete = rescan_delete
        self.rescan_delete_limit = max(0, int(rescan_delete_limit))
        self.annotator = annotator
        # rescan() 补扫积压的批处理上限（默认 1 = 实时事件逐条，语义不变）
        self.batch_size = max(1, int(batch_size))
        self.optimize_min_interval = float(optimize_min_interval)
        # 0 = 关闭在线回收（默认行为不变）；>0 时按跨进程时间窗在周期检查点回收旧 data files
        self.reclaim_min_interval = float(reclaim_min_interval)
        self._deferred: list[tuple[str, str, str | None]] = []

        self.ing = MediaIngestor(embedder, media_tbl, fps=fps,
                                 face_embedder=face_embedder, face_tbl=face_tbl,
                                 operator="watcher", source="watcher")
        self.q: queue.Queue = queue.Queue()
        self.handler = DebouncedEventHandler(self.q, debounce)
        self.observer = Observer()
        self._watches: dict[str, object] = {}
        self._stop = threading.Event()
        self.stats = {"upsert": 0, "delete": 0, "move": 0, "skip": 0, "error": 0}
        self._last_rescan = 0.0
        self._last_optimize = time.monotonic()

    # ---------- 监听根 ----------
    def refresh_roots(self) -> None:
        roots, res = build_watch_roots(self.root, follow_links=self.follow_links,
                                       max_depth=self.max_depth)
        want = {canon(r): r for r in roots}
        for k in list(self._watches):
            if k not in want:
                try:
                    self.observer.unschedule(self._watches[k])
                except Exception:
                    pass
                del self._watches[k]
                logger.info(f"➖ 取消监听 {k}")
        for k, r in want.items():
            if k in self._watches:
                continue
            try:
                self._watches[k] = self.observer.schedule(
                    self.handler, str(r), recursive=True)
                logger.info(f"➕ 监听 {r}")
            except Exception as e:
                logger.warning(f"监听失败 {r}: {type(e).__name__}: {e}")
        if res.dir_links:
            logger.info(f"目录链接 {len(res.dir_links)} 个，环路 {len(res.cycles)} 处")

    # ---------- 补扫的作用域 ----------
    def _scope_prefixes(self, res) -> list[str]:
        """补扫删除只允许发生在【监听根 + 已发现的链接目标】之内。"""
        out = [canon(self.root)]
        for _link, target in res.dir_links:
            out.append(canon(target))
        return [p.rstrip("/") for p in out if p]

    @staticmethod
    def _in_scope(key: str, prefixes: list[str]) -> bool:
        return any(key == p or key.startswith(p + "/") for p in prefixes)

    # ---------- 周期补扫 ----------
    def rescan(self) -> None:
        res = scan_tree(self.root, exts=MEDIA_EXT, follow_links=self.follow_links,
                        max_depth=self.max_depth)

        by_key: dict[str, Path] = {}
        for p in res.files:
            try:
                by_key.setdefault(canon(p.resolve()), p)
            except OSError:
                continue
        found = set(by_key)

        prefixes = self._scope_prefixes(res)
        with SessionLocal() as s:
            q = select(Asset.file_path)
            if prefixes:
                # SQL 侧先粗筛（ilike 大小写不敏感；'_' 通配只会多取，Python 侧再核准）
                q = q.where(or_(*[Asset.file_path.ilike(p + "/%") for p in prefixes]))
            # ★ 修复点：select 单列 → scalars() 产出 str，不能再取 .file_path
            known_map = {canon(fp): fp for fp in s.execute(q).scalars().all()}
        known_map = {k: v for k, v in known_map.items()
                     if self._in_scope(k, prefixes)}
        known = set(known_map)

        missing = found - known
        for k in sorted(missing):
            self.q.put(("upsert", str(by_key[k]), None))

        gone = known - found
        # ★ 双重护栏：即使显式开启 --rescan-delete，也只对「扫描差集 + 逐条 stat
        #   确认文件确实不在」的资产提交删除。移动/重命名过程中、junction 掉线、
        #   扫描 max_depth/扩展名限制都会让「扫不到但文件仍在」，一律保留。
        stat_confirmed = set()
        for k in gone:
            try:
                if not Path(known_map[k]).is_file():
                    stat_confirmed.add(k)
            except OSError:
                pass                      # stat 本身失败也按「保留」处理
        protected = gone - stat_confirmed
        if protected:
            logger.info(f"🔁 补扫 {len(protected)} 个「扫不到但原文件仍在」的资产已保留"
                        f"（移动/重命名/链接范围差异）")
        if not self.rescan_delete:
            if gone:
                logger.info(f"🔁 补扫发现 {len(gone)} 个疑似已删资产，默认保留"
                            f"（需自动清理请显式 --rescan-delete）")
        elif not found and known:
            logger.error(f"⛔ 补扫扫到 0 个文件但库内有 {len(known)} 个资产 —— "
                         f"疑似磁盘/junction 掉线，已跳过全部删除以保护数据")
        elif len(stat_confirmed) > self.rescan_delete_limit:
            logger.error(f"⛔ 补扫待删 {len(stat_confirmed)} 个，超过上限 "
                         f"{self.rescan_delete_limit}，已跳过。"
                         f"请人工确认后用 scripts/reconcile.py + cleanup_orphan_assets.py --apply 处理")
        else:
            for k in sorted(stat_confirmed):
                self.q.put(("delete", known_map[k], None))

        if missing or gone:
            logger.info(f"🔁 补扫: 待入库 {len(missing)}，疑似已删 {len(gone)}"
                        f"（其中 stat 复核确认 {len(stat_confirmed)}，默认保留 "
                        f"{len(gone) - len(stat_confirmed) if self.rescan_delete else len(gone)}，"
                        f"作用域内资产 {len(known)}）")
        self.refresh_roots()
        self._last_rescan = time.monotonic()

    def maybe_optimize(self) -> None:
        if time.monotonic() - self._last_optimize < self.optimize_interval:
            return
        try:
            ensure_scalar_indexes(self.tbl)
            # Q5-B：与 sweep 共用跨进程时间窗判据；min_interval=0 时精确等价于现状
            n = maybe_optimize_tbl(self.tbl, min_interval=self.optimize_min_interval,
                                   print_skip=False)
            if self.ftbl is not None:
                n2 = maybe_optimize_tbl(self.ftbl, min_interval=self.optimize_min_interval,
                                        print_skip=False)
                n = n or n2
            logger.info("🧹 索引检查 + 碎片合并完成" if n else "🧹 索引检查完成（optimize 节流跳过）")
        except Exception as e:
            logger.warning(f"optimize 失败: {e}")
        self._last_optimize = time.monotonic()

        # 在线回收（可选）：tbl.optimize() 默认只清 7 天前旧版本，本次入库产生的
        # 旧 data files 不会释放。按跨进程时间窗显式回收，压住长跑 watcher 的磁盘峰值。
        # 只在周期检查点、无在途事件处理时执行；失败只告警，绝不影响监听。
        # AnnotationWorker 是独立线程，可能正用 self.tbl 做投影同步而持有旧版本
        # 句柄；cleanup_older_than=0 会让这类 reader 失败。队列非空时本轮跳过回收，
        # 下个周期检查点再试（回收失败也只是不生效，绝不损坏数据）。
        if self.reclaim_min_interval > 0:
            if self.annotator is not None and not self.annotator.q.empty():
                logger.info("🧹 在线回收本轮跳过（标注队列非空，避免旧版本句柄冲突）")
            else:
                self._reclaim_once()

    def _reclaim_once(self):
        """周期检查点的在线回收；每条路径都吞异常，绝不影响监听与入库。"""
        for t in (self.tbl, self.ftbl):
            if t is None:
                continue
            try:
                r = maybe_reclaim(t, min_interval=self.reclaim_min_interval,
                                  print_skip=False)
                if r and not r.get("ok"):
                    logger.warning(f"在线回收未生效 {r.get('key')}: {r.get('detail')}")
                elif r:
                    logger.info(f"🧹 在线回收完成 {r.get('key')}: {r.get('detail', '')[:160]}")
            except Exception as e:
                logger.warning(f"在线回收异常（已忽略）: {type(e).__name__}: {e}")

    # ---------- rescan 补扫聚合（仅 upsert；delete/move/dirchange 永远单条） ----------
    def _drain_upserts(self, first):
        """从队列一次性取出连续 upsert 事件，最多 batch_size 条；其它类型暂存延后。"""
        items = [first]
        while len(items) < self.batch_size:
            try:
                nxt = self.q.get_nowait()
            except queue.Empty:
                break
            if nxt[0] == "upsert":
                items.append(nxt)
            else:
                # 只聚合【连续】upsert；非 upsert 暂存并停止 drain，保持事件顺序语义
                self._deferred.append(nxt)
                break
        return items

    def _handle_batch_upserts(self, items) -> None:
        """批量路径：逐文件稳定性门禁不变 → ingest_batch → 按 Outcome 记统计/提交标注。"""
        paths = []
        for kind, path, _dest in items:
            p = Path(path)
            if not p.is_file():
                continue
            if not wait_stable(p, stable_for=self.stable_for, timeout=self.stable_timeout):
                logger.warning(f"  [WAIT] 文件未稳定，跳过: {p.name}")
                self.stats["skip"] += 1
                continue
            paths.append(p)
        if not paths:
            return
        try:
            outs = self.ing.ingest_batch(
                paths, tags=self.tags, faces=self.faces, faces_video=self.faces_video,
                batch_size=self.batch_size)
        except graceful.ShutdownRequested:
            raise
        except Exception as e:
            # 与 _ingest_chunk 同款错误隔离：降级逐文件 _handle，行为等价
            logger.warning(f"批量补扫异常，回退逐文件: {type(e).__name__}: {e}")
            for p in paths:
                self._handle("upsert", str(p), None)
            return
        for p, out in zip(paths, outs):
            if out.status in ("new", "repair"):
                self.stats["upsert"] += 1
                logger.info(f"  [{out.status.upper()}] {p.name} "
                            f"asset={out.asset_id[:8]} 行={out.n_rows} 人脸={out.n_faces}")
                if self.annotator and out.media_type == "image":
                    self.annotator.submit(out.asset_id, str(p.resolve()))
            elif out.status == "skip":
                self.stats["skip"] += 1
            else:
                self.stats["error"] += 1
                logger.warning(f"  [{out.status.upper()}] {p.name}: {out.message}")

    # ---------- 事件处理 ----------
    def _handle(self, kind: str, path: str, dest: str | None):
        p = Path(path)
        if kind == "upsert":
            if not p.is_file():
                return
            if not wait_stable(p, stable_for=self.stable_for,
                               timeout=self.stable_timeout):
                logger.warning(f"  [WAIT] 文件未稳定，跳过: {p.name}")
                self.stats["skip"] += 1
                return
            out = self.ing.ingest(p, tags=self.tags,
                                  faces=self.faces, faces_video=self.faces_video)
            if out.status in ("new", "repair"):
                self.stats["upsert"] += 1
                logger.info(f"  [{out.status.upper()}] {p.name} "
                            f"asset={out.asset_id[:8]} 行={out.n_rows} 人脸={out.n_faces}")
                if self.annotator and out.media_type == "image":
                    self.annotator.submit(out.asset_id, str(p.resolve()))
            elif out.status == "skip":
                self.stats["skip"] += 1
            else:
                self.stats["error"] += 1
                logger.warning(f"  [{out.status.upper()}] {p.name}: {out.message}")

        elif kind == "delete":
            out = self.ing.remove(p, policy=self.delete_policy)
            if out.status == "missing":
                # 大小写/分隔符/junction 差异兜底：按 canon 反查 DB 存的路径再删
                try:
                    key = canon(p.resolve())
                except OSError:
                    key = canon(p)
                with SessionLocal() as s:
                    hit = next((fp for fp in
                                s.execute(select(Asset.file_path)).scalars().all()
                                if canon(fp) == key), None)
                if hit:
                    out = self.ing.remove(Path(hit), policy=self.delete_policy)
            if out.status == "deleted":
                self.stats["delete"] += 1
                logger.info(f"  [DELETED] {p.name} asset={out.asset_id[:8]}")

        elif kind == "move":
            out = self.ing.move(p, Path(dest))
            if out.status == "moved":
                self.stats["move"] += 1
                logger.info(f"  [MOVED] {p.name} → {Path(dest).name}（标签/人脸保留）")
            else:
                self.q.put(("upsert", dest, None))

        elif kind == "dirmove":
            n = self.ing.rewrite_prefix(p, Path(dest))
            logger.info(f"  [DIRMOVE] {p} → {dest}，重写 {n} 条路径")
            self.refresh_roots()

        elif kind == "dirchange":
            self.refresh_roots()

    # ---------- 主循环 ----------
    def run(self) -> None:
        self.refresh_roots()
        self.observer.start()
        if self.annotator:
            self.annotator.start()
        logger.info(f"✅ Watcher 已启动，监听根 {len(self._watches)} 个。Ctrl+C 停止。")
        self._last_rescan = time.monotonic()
        try:
            while not self._stop.is_set():
                graceful.checkpoint("watcher:loop")
                self.handler.poll()
                try:
                    item = self._deferred.pop(0) if self._deferred else self.q.get(timeout=0.5)
                except queue.Empty:
                    item = None
                if item is not None:
                    kind, path, dest = item
                    try:
                        if (kind == "upsert" and self.batch_size > 1
                                and not self._deferred):
                            self._handle_batch_upserts(self._drain_upserts(item))
                        else:
                            self._handle(kind, path, dest)
                    except graceful.ShutdownRequested:
                        raise
                    except Exception as e:
                        self.stats["error"] += 1
                        logger.error(f"处理异常 [{kind}] {path}: {type(e).__name__}: {e}")
                now = time.monotonic()
                if self.rescan_interval > 0 and now - self._last_rescan >= self.rescan_interval:
                    try:
                        self.rescan()
                    except Exception as e:
                        logger.error(f"补扫失败（不影响监听）: {type(e).__name__}: {e}")
                        self._last_rescan = time.monotonic()
                self.maybe_optimize()
        except (KeyboardInterrupt, graceful.ShutdownRequested):
            logger.info("🛑 收到中断，正在安全停止")
            raise        # 交给 script_guard 统一执行收尾与退出码（L1）
        finally:
            self.stop()

    def stop(self):
        self._stop.set()
        try:
            self.observer.stop()
            self.observer.join(timeout=5)
        except Exception:
            pass
        if self.annotator:
            self.annotator.stop()
        logger.info(f"统计: {self.stats}")