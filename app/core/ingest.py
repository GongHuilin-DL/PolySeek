# app/core/ingest.py
"""单文件入库 / 删除 / 移动核心 —— 脚本与 watcher 共用，杜绝投影语义漂移。

投影铁律（与 SQLite 触发器一致）：
    ensure_tags → flush → refresh(asset) → 用 asset 的真实字段写 LanceDB
绝不写死 tags=[] / is_searchable=False。
"""
from __future__ import annotations

import hashlib
import io
import json
import logging
import time
import uuid
from bisect import bisect_right
from dataclasses import dataclass
from pathlib import Path

import cv2
import imagehash
from PIL import Image
from sqlalchemy import select
from concurrent.futures import ThreadPoolExecutor

from app.core import graceful_exit as graceful
from app.core.config import settings
from app.core.fs_walk import IMG_EXT, VID_EXT, canon
from app.infra.db import SessionLocal
from app.infra.lancedb_client import (
    maybe_reclaim, purge_vectors_for_assets, restore_purged_vectors, sql_lit,
    sync_projection_all, sync_projections_all, upsert_rows,
)
from app.infra.models import Asset, AssetTag, AuditLog, Tag, normalize_audit_source

logger = logging.getLogger("ingest")


@dataclass
class _BatchItem:
    """批内单个文件的准备结果：一次读取复用的数据 + 解析出的资产。"""
    p: Path
    posix: str
    data: bytes
    h: str
    a: object | None = None


@dataclass
class _BatchCtx:
    item: _BatchItem
    a: object
    is_new: bool
    tags: list[str]


def _dedup_rows_by_vid(rows: list[dict]) -> list[dict]:
    """按 vector_id 去重，保留最后一次出现的行（与逐文件「后写覆盖前写」一致）。

    同一批里若多个路径解析到同一个资产（同哈希换位置 / DB 已有同哈希资产），
    会产出多条相同 vector_id 的 media/face 行；merge_insert 一次收到重复主键
    行为不确定。正常路径 vector_id 全不同，此函数是 no-op（返回原列表）。
    """
    if len(rows) < 2:
        return rows
    last: dict[str, int] = {}
    for i, r in enumerate(rows):
        last[r["vector_id"]] = i
    if len(last) == len(rows):
        return rows
    return [r for i, r in enumerate(rows) if last[r["vector_id"]] == i]


def sha256(p: Path) -> str:
    h = hashlib.sha256()
    with p.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def current_model_tag() -> str:
    """统一版本标签。历史上 ingest.py 用过 model_version，这里做兼容。"""
    return settings.siglip_model_id


def version_ok(v: str | None) -> bool:
    return bool(v) and v in {settings.siglip_model_id, settings.model_version}


def ensure_tags(s, asset_id: str, names) -> None:
    """批量版本：标签查询与关联查询各一次，避免每标签 2 次 SQL 往返。"""
    clean = list(dict.fromkeys(str(n).strip() for n in names if str(n).strip()))
    if not clean:
        return
    found = {t.name: t for t in s.execute(
        select(Tag).where(Tag.name.in_(clean))).scalars().all()}
    linked = set()
    if found:
        linked = set(s.execute(
            select(AssetTag.tag_id).where(
                AssetTag.asset_id == asset_id,
                AssetTag.tag_id.in_([t.tag_id for t in found.values()]))).scalars().all())
    for name in clean:
        tag = found.get(name)
        if tag is None:
            tag = Tag(tag_id=str(uuid.uuid4()), name=name)
            s.add(tag)
            s.flush()
            found[name] = tag
        if tag.tag_id not in linked:
            s.add(AssetTag(asset_id=asset_id, tag_id=tag.tag_id, source="manual"))
            linked.add(tag.tag_id)


def asset_tags(s, asset_id: str) -> list[str]:
    return list(s.execute(
        select(Tag.name).join(AssetTag, AssetTag.tag_id == Tag.tag_id)
        .where(AssetTag.asset_id == asset_id)).scalars().all())


def _audit(operator: str, action: str, asset_id: str, source: str) -> None:
    """独立事务写审计，失败不影响主流程。"""
    try:
        with SessionLocal() as s:
            s.add(AuditLog(operator=operator, action=action,
                           target_ids=json.dumps([asset_id]),
                           source=normalize_audit_source(source)))
            s.commit()
    except Exception as e:
        # watchdog 传的是 source="watcher"，不在 AuditLog 的 CHECK 白名单里，
        # 曾导致每条审计都 IntegrityError 又被吞掉；归一化后不会再静默丢审计。
        logger.debug(f"审计写入跳过: {type(e).__name__}: {e}")


@dataclass
class Outcome:
    status: str                 # new | repair | skip | missing | error | deleted | moved
    asset_id: str | None = None
    media_type: str | None = None
    n_rows: int = 0
    n_faces: int = 0
    message: str = ""


class MediaIngestor:
    def __init__(self, embedder, media_tbl, *,
                 fps: float = 1.0, face_embedder=None, face_tbl=None,
                 operator: str = "cli", source: str = "cli"):
        self.embedder = embedder
        self.tbl = media_tbl
        self.fps = max(0.05, float(fps))
        self.fe = face_embedder
        self.ftbl = face_tbl
        self.operator = operator
        self.source = source

    # ================= 入库 =================
    def ingest(self, p: Path, *, tags=(), force: bool = False,
               faces: bool = True, faces_video: bool = False) -> Outcome:
        p = Path(p)
        if not p.is_file():
            return Outcome("missing", message="文件不存在")
        real = p.resolve()
        path_posix = real.as_posix()

        with SessionLocal() as s:
            # 幂等快速路径：路径命中且向量版本有效时，下面的 skip 分支必然成立，
            # 不必为了算 SHA-256 把整个文件（视频可能 GB 级）重读一遍。
            # 只有"新资产 / 版本失效 / --force"才需要哈希，届时保持原有 OR 查询与路径纠正语义。
            a = s.execute(select(Asset).where(
                Asset.file_path == path_posix)).scalars().first()
            if a is None or not version_ok(a.embedding_model_version) or force:
                try:
                    h = sha256(p)
                except OSError as e:
                    return Outcome("error", message=f"读取失败: {e}")
                a = s.execute(select(Asset).where(
                    (Asset.file_hash == h) | (Asset.file_path == path_posix))).scalars().first()

            # 已完成且非强制 → 只补标签与投影
            if a is not None and version_ok(a.embedding_model_version) and not force:
                if tags:
                    ensure_tags(s, a.asset_id, tags)
                    s.flush()
                    s.refresh(a)
                    sync_projection_all(self.tbl, self.ftbl, a.asset_id,
                                        tags=asset_tags(s, a.asset_id), duration=a.duration,
                                        has_mosaic=bool(a.has_mosaic),
                                        is_searchable=bool(a.is_searchable))
                    s.commit()
                return Outcome("skip", a.asset_id, a.media_type)

            is_new = a is None
            try:
                if is_new:
                    a = self._create_asset(s, p, path_posix, h)
                elif a.file_path != path_posix:
                    a.file_path = path_posix      # 同哈希换了位置，纠正路径
                ensure_tags(s, a.asset_id, tags)
                s.flush()
                s.refresh(a)                      # ★ 读回触发器结果
                t = asset_tags(s, a.asset_id)

                if a.media_type == "image":
                    n_rows = self._image_rows(p, a, t)
                else:
                    n_rows = self._video_rows(p, a, t)

                n_faces = 0
                if self.fe is not None and self.ftbl is not None and faces:
                    if a.media_type == "image":
                        n_faces = self._faces_image(p, a, t)
                    elif faces_video:
                        n_faces = self._faces_video(p, a, t)

                a.embedding_model_version = current_model_tag()
                s.commit()
            except Exception as e:
                s.rollback()
                return Outcome("error", getattr(a, "asset_id", None),
                               message=f"{type(e).__name__}: {e}")

        _audit(self.operator, "ingest" if is_new else "repair_embed", a.asset_id, self.source)
        return Outcome("new" if is_new else "repair", a.asset_id, a.media_type, n_rows, n_faces)

    def _create_asset(self, s, p: Path, path_posix: str, h: str) -> Asset:
        ext = p.suffix.lower()
        if ext in IMG_EXT:
            with Image.open(p) as img:
                w, hh = img.size
                ph = str(imagehash.phash(img))
            a = Asset(asset_id=str(uuid.uuid4()), node_id=settings.node_id,
                      media_type="image", file_path=path_posix, file_hash=h,
                      perceptual_hash=ph, resolution=f"{w}x{hh}")
        elif ext in VID_EXT:
            cap = cv2.VideoCapture(str(p))
            try:
                fps = cap.get(cv2.CAP_PROP_FPS) or 25.0
                dur = cap.get(cv2.CAP_PROP_FRAME_COUNT) / fps
            finally:
                cap.release()
            a = Asset(asset_id=str(uuid.uuid4()), node_id=settings.node_id,
                      media_type="video", file_path=path_posix, file_hash=h, duration=dur)
        else:
            raise ValueError(f"不支持的扩展名: {ext}")
        s.add(a)
        s.flush()
        return a

    def _row_base(self, a: Asset, tags: list[str]) -> dict:
        return {
            "asset_id": a.asset_id, "node_id": a.node_id,
            "media_type": a.media_type,
            "model_version": current_model_tag(),
            "tags": tags, "duration": a.duration,
            "has_mosaic": bool(a.has_mosaic),
            "is_searchable": bool(a.is_searchable),   # ★ 真实值，不写死
        }

    def _image_rows(self, p: Path, a: Asset, tags: list[str]) -> int:
        vec = self.embedder.embed_image(p)
        row = self._row_base(a, tags)
        row.update(vector_id=a.asset_id, vector=vec.tolist(),
                   timestamp=None, scene_id=None, frame_index=None)
        upsert_rows(self.tbl, [row])
        return 1

    def _video_rows(self, p: Path, a: Asset, tags: list[str]) -> int:
        from app.core.scene_detector import detect_scenes
        try:
            raw = detect_scenes(p)
        except Exception as e:
            logger.warning(f"场景检测失败 {p.name}: {type(e).__name__}: {e}")
            raw = []
        if not raw:
            raw = [(0.0, 1e9, "s0")]
        scenes = [(float(st), float(en), f"{a.asset_id[:8]}s{i}")
                  for i, (st, en, _sid) in enumerate(raw)]
        starts = [st for st, _en, _sid in scenes]

        cap = cv2.VideoCapture(str(p))
        if not cap.isOpened():
            raise RuntimeError(f"无法打开视频（路径含非 ASCII 字符时 OpenCV 可能失败）: {p}")
        rows, idx = [], 0
        try:
            fps = cap.get(cv2.CAP_PROP_FPS) or 25.0
            interval = max(1, int(round(fps / self.fps)))
            base = self._row_base(a, tags)
            while True:
                if not cap.grab():          # 只解复用，不解码
                    break
                if idx % interval == 0:
                    ok, frame = cap.retrieve()
                    if ok and frame is not None:
                        ts = idx / fps
                        si = max(0, bisect_right(starts, ts) - 1)
                        img = Image.fromarray(cv2.cvtColor(frame, cv2.COLOR_BGR2RGB))
                        buf = io.BytesIO()
                        img.save(buf, format="JPEG", quality=90)
                        vec = self.embedder.embed_image_bytes(buf.getvalue())
                        r = dict(base)
                        r.update(vector_id=f"{a.asset_id}_f{idx}", vector=vec.tolist(),
                                 timestamp=ts, scene_id=scenes[si][2], frame_index=idx)
                        rows.append(r)
                idx += 1
        finally:
            cap.release()

        if not rows:
            raise RuntimeError("未抽到任何帧（解码失败或视频为空）")
        # 先算完再删旧行：嵌入失败不会丢已有数据。
        # ★ 删除失败必须抛：旧行仍在时写新行会留下「同一资产两套帧」的重复向量，
        #   且 sqlite 事务随后回滚、无法靠重跑自愈。抛出后由 ingest() 捕获 →
        #   SQLite 回滚 → 旧向量原样保留，下次重跑覆盖（幂等）。
        try:
            self.tbl.delete(f"asset_id = {sql_lit(a.asset_id)}")
        except Exception as e:
            raise RuntimeError(f"清理旧视频帧失败（已保留旧数据）: "
                               f"{type(e).__name__}: {e}") from e
        upsert_rows(self.tbl, rows)
        return len(rows)

    # ================= 人脸 =================
    def _face_row(self, a: Asset, vid: str, emb, bbox, tags: list[str], *,
                  timestamp=None, scene_id=None, frame_index=None) -> dict:
        r = self._row_base(a, tags)
        r.update(vector_id=vid, vector=[float(x) for x in emb],
                 model_version=settings.face_model_version,
                 timestamp=timestamp, scene_id=scene_id, frame_index=frame_index,
                 bbox=json.dumps([float(x) for x in bbox]), person_id=None)
        return r

    def _replace_face_rows(self, asset_id: str, rows: list[dict]) -> None:
        """人脸向量按资产整体替换：先删旧行再写新行（与 _video_rows 同语义）。

        调用前新行已全部算完，检测/嵌入异常不会走到这里，因此不会丢已有数据；
        重新入库后确实没有脸时，rows 为空也要把旧行清掉，避免 F 通道召回幽灵人脸。
        """
        try:
            self.ftbl.delete(f"asset_id = {sql_lit(asset_id)}")
        except Exception as e:
            # 旧行仍在时写新行 → 幽灵人脸（F 通道重复召回）且不可自愈；
            # 必须中断本资产的入库，让 SQLite 回滚，旧数据原样保留。
            raise RuntimeError(f"清理旧人脸行失败 {asset_id[:8]}（已保留旧数据）: "
                               f"{type(e).__name__}: {e}") from e
        if rows:
            upsert_rows(self.ftbl, rows)

    def _faces_image(self, p: Path, a: Asset, tags: list[str]) -> int:
        dets = sorted(self.fe.detect_faces(p.read_bytes()), key=lambda d: -d[2])
        rows = [self._face_row(a, f"{a.asset_id}_face{k}", emb, bbox, tags)
                for k, (emb, bbox, _sc) in enumerate(dets)]
        self._replace_face_rows(a.asset_id, rows)
        return len(rows)

    def _faces_video(self, p: Path, a: Asset, tags: list[str]) -> int:
        """对齐 media_vectors 已抽样帧，避免重复解码。"""
        mrows = self.tbl.to_lance().to_table(
            filter=f"asset_id = {sql_lit(a.asset_id)}").to_pylist()
        frames = sorted((r for r in mrows if r.get("frame_index") is not None),
                        key=lambda r: r["frame_index"])
        if not frames:
            return 0
        cap = cv2.VideoCapture(str(p))
        if not cap.isOpened():
            return 0
        rows = []
        try:
            # frames 已按 frame_index 升序：顺序 grab 到下一个目标帧再 retrieve，
            # 中间帧只解复用不解码，避免 long-GOP 视频上每次 set(POS_FRAMES) 回关键帧重解。
            cur = 0                       # 下一个待 grab 的帧索引
            for fr in frames:
                idx = int(fr["frame_index"])
                if idx < cur:             # 非单调（异常数据）才回退到旧的 seek 路径
                    cap.set(cv2.CAP_PROP_POS_FRAMES, idx)
                    ok, frame = cap.read()
                    cur = idx + 1
                else:
                    while cur <= idx:
                        if not cap.grab():
                            cur = -1
                            break
                        cur += 1
                    if cur == -1:
                        break
                    ok, frame = cap.retrieve()
                if not ok or frame is None:
                    continue
                ok2, buf = cv2.imencode(".jpg", frame,
                                        [int(cv2.IMWRITE_JPEG_QUALITY), 90])
                if not ok2:
                    continue
                dets = sorted(self.fe.detect_faces(buf.tobytes()), key=lambda d: -d[2])
                for k, (emb, bbox, _sc) in enumerate(dets):
                    rows.append(self._face_row(
                        a, f"{a.asset_id}_f{idx}_face{k}", emb, bbox, tags,
                        timestamp=fr.get("timestamp"), scene_id=fr.get("scene_id"),
                        frame_index=idx))
        finally:
            cap.release()
        self._replace_face_rows(a.asset_id, rows)
        return len(rows)

    # ================= 删除 / 移动 =================
    def remove(self, p: Path, *, policy: str = "index_file") -> Outcome:
        """复用管理端已验证的级联删除（FK 顺序 + 审计都由它保证）。"""
        path_posix = Path(p).resolve().as_posix()
        with SessionLocal() as s:
            a = s.execute(select(Asset).where(
                Asset.file_path == path_posix)).scalars().first()
            if a is None:
                return Outcome("missing", message="DB 无此路径")
            aid = a.asset_id

        from app.modules.admin.service import delete_asset
        try:
            delete_asset(SessionLocal, self.tbl, aid, policy,
                         self.operator, self.ftbl)
        except Exception as e:
            logger.warning(f"policy={policy} 删除失败({type(e).__name__}: {e})，回退 index_only")
            try:
                delete_asset(SessionLocal, self.tbl, aid, "index_only",
                             self.operator, self.ftbl)
            except Exception as e2:
                return Outcome("error", aid, message=f"{type(e2).__name__}: {e2}")
        return Outcome("deleted", aid)

    def move(self, src: Path, dst: Path) -> Outcome:
        """重命名/移动保值：只改 file_path，标签/建议/人脸/身份全部保留。"""
        old = canon(Path(src).resolve().as_posix())
        new_posix = Path(dst).resolve().as_posix()
        # S8：SQL 侧前缀粗筛（ilike 的 '_' 通配只会多取候选，Python 侧 canon 精核不变），
        # 避免大库上 O(n) 全表扫；最终被改的行与改造前完全相同。
        prefix = old.rstrip("/")
        with SessionLocal() as s:
            q = select(Asset)
            if prefix:
                q = q.where(Asset.file_path.ilike(prefix + "%"))
            a = next((x for x in s.execute(q).scalars().all()
                      if canon(x.file_path) == old), None)
            if a is None:
                return Outcome("missing", message="DB 无源路径")
            a.file_path = new_posix
            aid = a.asset_id
            s.commit()
        _audit(self.operator, "move", aid, self.source)
        return Outcome("moved", aid, message=new_posix)

    def rewrite_prefix(self, src_dir: Path, dst_dir: Path) -> int:
        """目录整体移动：批量重写前缀。"""
        old = canon(Path(src_dir).resolve().as_posix()).rstrip("/") + "/"
        new = Path(dst_dir).resolve().as_posix().rstrip("/") + "/"
        n = 0
        # S8：与 watcher.rescan() 同款「ilike 粗筛 + Python 精确核准」
        with SessionLocal() as s:
            q = select(Asset).where(Asset.file_path.ilike(old + "%")) if old else select(Asset)
            for a in s.execute(q).scalars().all():
                if canon(a.file_path).startswith(old):
                    a.file_path = new + a.file_path[len(old):]
                    n += 1
            s.commit()
        return n

    # ================= 批量入库（性能优化 + 安全退出检查点，一次成型） =================
    @staticmethod
    def _sha256_bytes(data: bytes) -> str:
        """与 sha256(p) 完全同值，区别只是不读盘（数据已在内存）。"""
        return hashlib.sha256(data).hexdigest()

    @staticmethod
    def _partition_batches(paths, batch_size: int):
        """按「图片凑批 / 视频单独成批」切分。

        已确认策略：视频批降级为 1、不允许视频混批，检查点落在单视频完成处，
        避免长视频占用 Windows CTRL_CLOSE 的 4 秒宽限导致批被撕开。
        输入顺序（scan_tree 的 canon 排序）严格保持。
        """
        batches, cur = [], []
        size = max(1, int(batch_size))
        for p in paths:
            if p.suffix.lower() in VID_EXT:
                if cur:
                    batches.append(cur)
                    cur = []
                batches.append([p])
            else:
                cur.append(p)
                if len(cur) >= size:
                    batches.append(cur)
                    cur = []
        if cur:
            batches.append(cur)
        return batches

    def ingest_batch(self, paths, *, tags=(), force: bool = False, faces: bool = True,
                     faces_video: bool = False, batch_size: int = 16,
                     prefetch: int | None = None, verify: bool = True,
                     epsilon: float = 1e-5, reclaim_every: int = 0,
                     reclaim_interval: float = 0, on_reclaim=None,
                     on_progress=None, embed_recheck_every: int = 0):
        """批量入口：每批「1 次读 → 1 次推理 → 1 次 SQLite commit → 1 次 Lance 写」。

        * checkpoint 只落在批边界（视频批=1，即单视频完成处），保证原子单元不被撕开；
        * `--batch 1` 由脚本层直接走现有 ingest()，本方法不会被调用；
        * 已入库一律 skip；只有 --force 才重算；version_ok 的双标签语义原样保留。

        在线回收（默认全关闭，行为逐字不变）：
          reclaim_every=N 每 N 批、reclaim_interval=T 每 T 秒（两者取先到者），
          在【批边界 + SQLite commit 之后】回收当前版本不再引用的旧 data files，
          使磁盘占用不再随入库线性增长。回收只删旧版本文件、不改任何行值；
          失败只告警不中断入库。启用前提：期间无其它 reader/writer 持有旧版本句柄。
          on_reclaim(dict) 可选回调，供 CLI 打印/计数。
        """
        out: list[Outcome] = []
        n_batch = 0
        last_reclaim = time.monotonic()
        for chunk in self._partition_batches([Path(x) for x in paths], batch_size):
            graceful.checkpoint("ingest_batch:batch-start")
            out.extend(self._ingest_chunk(chunk, tags=tags, force=force, faces=faces,
                                         faces_video=faces_video, prefetch=prefetch,
                                         verify=verify, epsilon=epsilon,
                                         embed_recheck_every=embed_recheck_every))
            n_batch += 1
            # 真实进度：中途 Ctrl+C / 关终端时 script_guard 的断点提示不再
            # 停在 "已处理 0/N"（旧版只在 ingest_batch 整体返回后才赋值）。
            if on_progress:
                try:
                    on_progress(len(out))
                except Exception:
                    pass
            graceful.checkpoint("ingest_batch:batch-end")
            if not (reclaim_every > 0 or reclaim_interval > 0):
                continue
            by_count = reclaim_every > 0 and n_batch % int(reclaim_every) == 0
            by_time = (reclaim_interval > 0
                       and time.monotonic() - last_reclaim >= float(reclaim_interval))
            if not (by_count or by_time):
                continue
            # 批边界：上一批 SQLite 已 commit、Lance 写已完成，无在途写。
            for t in (self.tbl, self.ftbl):
                if t is None:
                    continue
                try:
                    r = maybe_reclaim(t, min_interval=0, print_skip=False)
                except Exception as e:
                    logger.warning(f"在线回收异常（已忽略）: {type(e).__name__}: {e}")
                    continue
                if r is None:
                    continue
                if not r.get("ok"):
                    logger.warning(f"在线回收未生效 {r.get('key')}: {r.get('detail')}")
                if on_reclaim:
                    on_reclaim(r)
            last_reclaim = time.monotonic()
        return out

    def _ingest_chunk(self, chunk, *, tags, force, faces, faces_video, prefetch,
                      verify, epsilon, embed_recheck_every=0):
        """错误隔离：批内任何非停机异常 → 回退为现状逐文件 ingest()，行为完全等价。"""
        try:
            return self._ingest_chunk_fast(chunk, tags=tags, force=force, faces=faces,
                                          faces_video=faces_video, prefetch=prefetch,
                                          verify=verify, epsilon=epsilon,
                                          embed_recheck_every=embed_recheck_every)
        except graceful.ShutdownRequested:
            raise
        except Exception as e:
            logger.warning(f"批量路径异常，整批回退逐文件 ingest(): {type(e).__name__}: {e}")
            return [self.ingest(p, tags=tags, force=force, faces=faces,
                                faces_video=faces_video) for p in chunk]

    def _create_asset_from_blob(self, s, p: Path, path_posix: str, h: str, data: bytes):
        """与 _create_asset 等价；图片直接从已读字节取 size/phash，避免第 2 次读盘。"""
        ext = p.suffix.lower()
        if ext in IMG_EXT:
            with Image.open(io.BytesIO(data)) as img:
                w, hh = img.size
                ph = str(imagehash.phash(img))
            a = Asset(asset_id=str(uuid.uuid4()), node_id=settings.node_id,
                      media_type="image", file_path=path_posix, file_hash=h,
                      perceptual_hash=ph, resolution=f"{w}x{hh}")
        elif ext in VID_EXT:
            cap = cv2.VideoCapture(str(p))
            try:
                fps = cap.get(cv2.CAP_PROP_FPS) or 25.0
                dur = cap.get(cv2.CAP_PROP_FRAME_COUNT) / fps
            finally:
                cap.release()
            a = Asset(asset_id=str(uuid.uuid4()), node_id=settings.node_id,
                      media_type="video", file_path=path_posix, file_hash=h, duration=dur)
        else:
            raise ValueError(f"不支持的扩展名: {ext}")
        s.add(a)
        s.flush()
        return a

    def _ingest_chunk_fast(self, chunk, *, tags, force, faces, faces_video, prefetch,
                           verify, epsilon, embed_recheck_every=0):
        posix = [p.resolve().as_posix() for p in chunk]
        workers = prefetch or min(8, max(1, len(chunk)))
        # 按输入路径归位 Outcome，保证 ingest_batch 返回顺序与 paths 严格一致
        order_map: dict[str, Outcome] = {}

        with SessionLocal() as s:
            # ---- 1. 内存索引预跳过：1 次 IN 查询取代逐文件 select ----
            by_path = {a.file_path: a for a in s.execute(
                select(Asset).where(Asset.file_path.in_(posix))).scalars().all()}
            need, skip_items = [], []
            for p, pp in zip(chunk, posix):
                a = by_path.get(pp)
                # 判定条件与 ingest() 第 130 行逐字一致
                if a is None or not version_ok(a.embedding_model_version) or force:
                    need.append((p, pp, a))
                else:
                    skip_items.append((pp, a))

            # ---- 2. 单次读取复用 + 并行准备：仅对「需要处理」的文件读一次 ----
            if need:
                with ThreadPoolExecutor(max_workers=workers) as ex:
                    datas = list(ex.map(lambda it: it[0].read_bytes(), need))
            else:
                datas = []
            hash_list = [self._sha256_bytes(d) for d in datas]
            hashes = set(hash_list)
            by_hash = {a.file_hash: a for a in s.execute(
                select(Asset).where(Asset.file_hash.in_(hashes))).scalars().all()} if hashes else {}

            # ---- 3. 解析资产：内存索引优先，冲突时精确回退原 OR 查询 ----
            # ★ 批内同哈希去重：assets.file_hash 是 UNIQUE 列。逐文件 ingest() 靠
            #   OR 查询命中「同哈希换位置」从而只建一次资产；批量路径若各自
            #   _create_asset_from_blob，第二条 flush 就违反 UNIQUE 约束 → 整批
            #   回退成 batch=1。外置盘上大量同内容 1x1 占位图时会反复触发。
            #   本批内后续同哈希项直接按「已入库」skip，与逐文件结果逐字一致。
            resolved: list[_BatchItem] = []
            seen_hash: set[str] = set()
            intra_dup: list[tuple[str, str]] = []        # (posix, h)
            for (p, pp, _a), data, h in zip(need, datas, hash_list):
                cand_hash, cand_path = by_hash.get(h), by_path.get(pp)
                if (cand_hash is not None and cand_path is not None
                        and cand_hash.asset_id != cand_path.asset_id):
                    a = s.execute(select(Asset).where(
                        (Asset.file_hash == h) | (Asset.file_path == pp))).scalars().first()
                elif cand_hash is not None:
                    a = cand_hash
                else:
                    a = cand_path
                if h in seen_hash:
                    intra_dup.append((pp, h))
                    continue
                seen_hash.add(h)
                resolved.append(_BatchItem(p=p, posix=pp, data=data, h=h, a=a))

            # ---- 4. skip 分支：只补标签与投影，值全部取自 SQLite 真实字段 ----
            # ★ 全量续跑性能修复：--tags 下对已入库资产逐个 ensure_tags（每资产
            #   2 次查询 + flush）在 23 万文件规模上是约 46 万次 SQL 往返。
            #   改为一次 ensure_tags_batch；s.refresh 与 asset_tags 仍逐资产，
            #   保证触发器读回值与 tags 列顺序与逐文件 ingest() 逐字一致。
            proj_updates: dict = {}
            work: list[_BatchItem] = []
            skip_assets: list[tuple[str, object]] = list(skip_items)
            for r in resolved:
                if r.a is not None and version_ok(r.a.embedding_model_version) and not force:
                    skip_assets.append((r.posix, r.a))
                else:
                    work.append(r)
            if tags and skip_assets:
                ensure_tags_batch(s, [a.asset_id for _pp, a in skip_assets], tags)
                s.flush()
            for pp, a in skip_assets:
                if tags:
                    s.refresh(a)
                    proj_updates[a.asset_id] = {
                        "tags": asset_tags(s, a.asset_id), "duration": a.duration,
                        "has_mosaic": a.has_mosaic, "is_searchable": a.is_searchable,
                    }
                order_map[pp] = Outcome("skip", a.asset_id, a.media_type)

            # ---- 5. 批量事务：一次建资产 / 一次标签关联 / 一次 flush / 一次 tags 查询 ----
            ctxs: list[_BatchCtx] = []
            if work:
                asset_ids, new_ids = [], set()
                # 二级防御：即使 intra_dup 判定被绕过，也不允许本批内出现
                # 两个 file_hash 相同的新建 Asset（UNIQUE 约束硬失败）。
                by_hash_new: dict[str, object] = {}
                for r in work:
                    if r.a is None:
                        r.a = by_hash_new.get(r.h)
                        if r.a is None:
                            r.a = self._create_asset_from_blob(s, r.p, r.posix, r.h, r.data)
                            new_ids.add(r.a.asset_id)  # flush 后 s.new 已清空，须显式记录
                            by_hash_new[r.h] = r.a
                    else:
                        by_hash_new.setdefault(r.h, r.a)
                    if r.a.file_path != r.posix:
                        r.a.file_path = r.posix      # 同哈希换位置，纠正路径（与 ingest 一致）
                    asset_ids.append(r.a.asset_id)
                ensure_tags_batch(s, asset_ids, tags)
                s.flush()
                for r in work:
                    s.refresh(r.a)                   # ★ 读回触发器置位的 is_searchable
                tags_map = asset_tags_batch(s, asset_ids)
                # 严格等价护栏：--tags 非空时，改用与 ingest() 完全相同的逐资产查询，
                # 保证 tags 列的列表顺序逐字一致（轻量 SQL，无文件读/无推理成本）。
                if tags:
                    tags_map = {r.a.asset_id: asset_tags(s, r.a.asset_id) for r in work}
                for r in work:
                    ctxs.append(_BatchCtx(item=r, a=r.a,
                                          is_new=r.a.asset_id in new_ids,
                                          tags=tags_map.get(r.a.asset_id, [])))

            # 本批内同内容重复文件：资产已由同哈希的首个文件创建/复用，此处按
            # 逐文件 ingest() 的「命中 OR 查询 → skip」语义补结果与标签投影。
            owner_by_hash = {r.h: r.a for r in resolved if r.a is not None}
            for pp, h in intra_dup:
                a = owner_by_hash.get(h)
                if a is not None and tags:
                    ensure_tags(s, a.asset_id, tags)
                    s.flush()
                    s.refresh(a)
                    proj_updates[a.asset_id] = {
                        "tags": asset_tags(s, a.asset_id), "duration": a.duration,
                        "has_mosaic": a.has_mosaic, "is_searchable": a.is_searchable,
                    }
                order_map[pp] = Outcome("skip", a.asset_id if a is not None else None,
                                        a.media_type if a is not None else None)

            # ---- 6. GPU/CPU 批量推理 + 单次读取复用 ----
            media_rows: list[dict] = []
            face_rows: list[dict] = []
            n_rows_by_asset: dict[str, int] = {}
            n_faces_by_asset: dict[str, int] = {}
            do_faces = self.fe is not None and self.ftbl is not None and faces
            img_ctxs = [c for c in ctxs if c.a.media_type == "image"]
            vid_ctxs = [c for c in ctxs if c.a.media_type == "video"]

            if img_ctxs:
                # 默认 0 时调用形式与旧版逐字相同（stub / 第三方 embedder 兼容）
                _ekw = {"verify": verify, "epsilon": epsilon}
                if embed_recheck_every > 0:
                    _ekw["recheck_every"] = embed_recheck_every
                vecs = self.embedder.embed_images_bytes(
                    [c.item.data for c in img_ctxs], **_ekw)
                for c, vec in zip(img_ctxs, vecs):
                    row = self._row_base(c.a, c.tags)
                    row.update(vector_id=c.a.asset_id, vector=vec.tolist(),
                               timestamp=None, scene_id=None, frame_index=None)
                    media_rows.append(row)
                    n_rows_by_asset[c.a.asset_id] = 1
                if do_faces:
                    dets_list = self.fe.detect_faces_many([c.item.data for c in img_ctxs],
                                                          max_workers=workers)
                    for c, dets in zip(img_ctxs, dets_list):
                        dets = sorted(dets, key=lambda d: -d[2])
                        frows = [self._face_row(c.a, f"{c.a.asset_id}_face{k}", emb, bbox, c.tags)
                                 for k, (emb, bbox, _sc) in enumerate(dets)]
                        face_rows.extend(frows)
                        n_faces_by_asset[c.a.asset_id] = len(frows)

            face_asset_ids = [c.a.asset_id for c in img_ctxs]
            for c in vid_ctxs:
                mrows, frows = self._video_frames_batch(
                    c, do_faces=do_faces, faces_video=faces_video,
                    verify=verify, epsilon=epsilon, max_workers=workers,
                    embed_recheck_every=embed_recheck_every)
                media_rows.extend(mrows)
                face_rows.extend(frows)
                n_rows_by_asset[c.a.asset_id] = len(mrows)
                n_faces_by_asset[c.a.asset_id] = len(frows)
                if do_faces and faces_video:
                    face_asset_ids.append(c.a.asset_id)

            # ---- 7. 批量 Lance 写：先算完再删旧行，与现状删除语义完全一致 ----
            if proj_updates:
                # 两表共用同一份 SQLite 权威投影；face_tbl 为 None 时等价于原单表行为
                sync_projections_all(self.tbl, self.ftbl, proj_updates)
            def _del_old(tbl, ids, label):
                """目标行集合与改造前逐条 delete 完全一致；失败回退原逐条语义。

                ★ 一致性修复：删除失败绝不能静默继续写新行（会留下重复/幽灵
                向量且 SQLite 回滚后无法自愈）。两条路径都失败时抛异常，由
                _ingest_chunk 回退逐文件；此时 media_rows / face_rows 尚未写入，
                SQLite 事务回滚后旧数据原样保留。
                """
                ids = list(dict.fromkeys(ids))
                if not ids:
                    return
                try:
                    # 护栏自带「备份 + 分块删 + 失败恢复」，杜绝删了一半
                    purge_vectors_for_assets((tbl,), ids)
                    return
                except Exception as e:
                    logger.warning(f"{label} 批量 delete 失败，回退逐条: "
                                   f"{type(e).__name__}: {e}")
                    first_err = e
                backup = []
                for aid in ids:
                    try:
                        rows = tbl.to_lance().to_table(
                            filter=f"asset_id = {sql_lit(aid)}").to_pylist()
                        if rows:
                            backup.append((tbl, rows))
                        tbl.delete(f"asset_id = {sql_lit(aid)}")
                    except Exception as e:
                        restore_purged_vectors(backup)
                        raise RuntimeError(
                            f"{label} 清理旧行失败 {aid[:8]}（已保留旧数据）: "
                            f"{type(e).__name__}: {e}") from first_err

            if vid_ctxs:
                # 对应 _video_rows：嵌入全部算完后才删旧行，异常不会丢已有数据。
                _del_old(self.tbl, [c.a.asset_id for c in vid_ctxs], "media")
            if do_faces:
                # 对应 _replace_face_rows：重新入库后确实没有脸也要清旧行。
                # 这是 --faces 时 version 数的大头（原来每图一次 delete），
                # 合并后从「图片数」降到「批数 / 500」量级。
                _del_old(self.ftbl, set(face_asset_ids), "face")
            if media_rows:
                upsert_rows(self.tbl, _dedup_rows_by_vid(media_rows))
            if face_rows:
                upsert_rows(self.ftbl, _dedup_rows_by_vid(face_rows))

            # ---- 8. 每批 1 次 SQLite commit ----
            for c in ctxs:
                c.a.embedding_model_version = current_model_tag()
            s.commit()

        # ---- 9. 每批 1 次审计 commit（失败自动回退逐条 _audit，保证不丢） ----
        audit_many([(self.operator, "ingest" if c.is_new else "repair_embed",
                     c.a.asset_id, self.source) for c in ctxs])
        for c in ctxs:
            order_map[c.item.posix] = Outcome(
                "new" if c.is_new else "repair", c.a.asset_id, c.a.media_type,
                n_rows_by_asset.get(c.a.asset_id, 0),
                n_faces_by_asset.get(c.a.asset_id, 0))
        # 严格按输入路径返回（保长）：缺项补 error，避免 watcher 的 zip(paths, outs) 错位
        return [order_map[pp] if pp in order_map
                else Outcome("error", message="批内结果缺失") for pp in posix]

    def _video_frames_batch(self, c: _BatchCtx, *, do_faces: bool, faces_video: bool,
                            verify: bool, epsilon: float, max_workers: int,
                            embed_recheck_every: int = 0):
        """视频单次解码：一次 grab 循环同时产出 SigLIP 与人脸两种既有编码字节。

        与 _video_rows + _faces_video 逐字段等价：
          * scenes 仍用 f"{asset_id[:8]}s{i}" 确定性命名，detect_scenes 失败同样 fallback；
          * 采样 interval / ts / scene_id / vector_id / bbox / timestamp 计算式一字不改；
          * SigLIP 输入 = PIL JPEG q90，人脸输入 = cv2.imencode q90（与现状各自逐字节相同）。
        """
        from app.core.scene_detector import detect_scenes
        a, p = c.a, c.item.p
        try:
            raw = detect_scenes(p)
        except Exception as e:
            logger.warning(f"场景检测失败 {p.name}: {type(e).__name__}: {e}")
            raw = []
        if not raw:
            raw = [(0.0, 1e9, "s0")]
        scenes = [(float(st), float(en), f"{a.asset_id[:8]}s{i}")
                  for i, (st, en, _sid) in enumerate(raw)]
        starts = [st for st, _en, _sid in scenes]

        cap = cv2.VideoCapture(str(p))
        if not cap.isOpened():
            raise RuntimeError(f"无法打开视频（路径含非 ASCII 字符时 OpenCV 可能失败）: {p}")
        siglip_bytes, face_bytes, metas = [], [], []
        idx = 0
        try:
            fps = cap.get(cv2.CAP_PROP_FPS) or 25.0
            interval = max(1, int(round(fps / self.fps)))
            while True:
                if not cap.grab():          # 只解复用，不解码
                    break
                if idx % interval == 0:
                    ok, frame = cap.retrieve()
                    if ok and frame is not None:
                        ts = idx / fps
                        si = max(0, bisect_right(starts, ts) - 1)
                        img = Image.fromarray(cv2.cvtColor(frame, cv2.COLOR_BGR2RGB))
                        buf = io.BytesIO()
                        img.save(buf, format="JPEG", quality=90)
                        siglip_bytes.append(buf.getvalue())
                        ok2, fbuf = cv2.imencode(".jpg", frame,
                                                 [int(cv2.IMWRITE_JPEG_QUALITY), 90])
                        face_bytes.append(fbuf.tobytes() if ok2 else b"")
                        metas.append((idx, ts, scenes[si][2]))
                idx += 1
        finally:
            cap.release()

        if not siglip_bytes:
            raise RuntimeError("未抽到任何帧（解码失败或视频为空）")
        _ekw = {"verify": verify, "epsilon": epsilon}
        if embed_recheck_every > 0:
            _ekw["recheck_every"] = embed_recheck_every
        vecs = self.embedder.embed_images_bytes(siglip_bytes, **_ekw)
        base = self._row_base(a, c.tags)
        mrows = []
        for vec, (frame_idx, ts, scene_id) in zip(vecs, metas):
            r = dict(base)
            r.update(vector_id=f"{a.asset_id}_f{frame_idx}", vector=vec.tolist(),
                     timestamp=ts, scene_id=scene_id, frame_index=frame_idx)
            mrows.append(r)

        frows: list[dict] = []
        if do_faces and faces_video:
            valid = [(i, fb) for i, fb in enumerate(face_bytes) if fb]
            dets_list = self.fe.detect_faces_many([fb for _i, fb in valid],
                                                  max_workers=max_workers)
            for (i, _fb), dets in zip(valid, dets_list):
                frame_idx, ts, scene_id = metas[i]
                dets = sorted(dets, key=lambda d: -d[2])
                for k, (emb, bbox, _sc) in enumerate(dets):
                    frows.append(self._face_row(
                        a, f"{a.asset_id}_f{frame_idx}_face{k}", emb, bbox, c.tags,
                        timestamp=ts, scene_id=scene_id, frame_index=frame_idx))
        return mrows, frows


# ================= 批量版标签 / 审计（新增，既有版本一字未动） =================
def ensure_tags_batch(s, asset_ids, names) -> None:
    """ensure_tags 的多资产版：标签查询与关联查询各 1 次（原本每资产各 2 次）。"""
    clean = list(dict.fromkeys(str(n).strip() for n in names if str(n).strip()))
    ids = list(dict.fromkeys(asset_ids))
    if not clean or not ids:
        return
    found = {t.name: t for t in s.execute(
        select(Tag).where(Tag.name.in_(clean))).scalars().all()}
    linked = set()
    if found:
        linked = set(s.execute(
            select(AssetTag.asset_id, AssetTag.tag_id).where(
                AssetTag.asset_id.in_(ids),
                AssetTag.tag_id.in_([t.tag_id for t in found.values()]))).all())
    for name in clean:
        tag = found.get(name)
        if tag is None:
            tag = Tag(tag_id=str(uuid.uuid4()), name=name)
            s.add(tag)
            s.flush()
            found[name] = tag
        for aid in ids:
            if (aid, tag.tag_id) not in linked:
                s.add(AssetTag(asset_id=aid, tag_id=tag.tag_id, source="manual"))
                linked.add((aid, tag.tag_id))


def asset_tags_batch(s, asset_ids) -> dict:
    """asset_tags 的多资产版：1 次 join 查询按 DB 返回顺序分组（与单资产查询同序）。"""
    ids = list(dict.fromkeys(asset_ids))
    out = {aid: [] for aid in ids}
    if not ids:
        return out
    rows = s.execute(
        select(AssetTag.asset_id, Tag.name).join(Tag, Tag.tag_id == AssetTag.tag_id)
        .where(AssetTag.asset_id.in_(ids))).all()
    for aid, name in rows:
        if aid in out:
            out[aid].append(name)
    return out


def audit_many(items) -> None:
    """一次事务写整批审计；整批失败时回退逐条 _audit（保持「失败不影响主流程」语义）。"""
    if not items:
        return
    try:
        with SessionLocal() as s:
            for operator, action, asset_id, source in items:
                s.add(AuditLog(operator=operator, action=action,
                               target_ids=json.dumps([asset_id]),
                               source=normalize_audit_source(source)))
            s.commit()
    except Exception:
        for operator, action, asset_id, source in items:
            _audit(operator, action, asset_id, source)
