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
import os
import uuid
from bisect import bisect_right
from dataclasses import dataclass
from pathlib import Path

import cv2
import imagehash
from PIL import Image
from sqlalchemy import select

from app.core.config import settings
from app.core.fs_walk import IMG_EXT, VID_EXT, canon
from app.infra.db import SessionLocal
from app.infra.lancedb_client import sync_projection, upsert_rows
from app.infra.models import Asset, AssetTag, AuditLog, Tag

logger = logging.getLogger("ingest")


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
    for name in names:
        name = str(name).strip()
        if not name:
            continue
        tag = s.execute(select(Tag).where(Tag.name == name)).scalars().first()
        if tag is None:
            tag = Tag(tag_id=str(uuid.uuid4()), name=name)
            s.add(tag)
            s.flush()
        exists = s.execute(select(AssetTag).where(
            AssetTag.asset_id == asset_id,
            AssetTag.tag_id == tag.tag_id)).scalars().first()
        if exists is None:
            s.add(AssetTag(asset_id=asset_id, tag_id=tag.tag_id, source="manual"))


def asset_tags(s, asset_id: str) -> list[str]:
    return list(s.execute(
        select(Tag.name).join(AssetTag, AssetTag.tag_id == Tag.tag_id)
        .where(AssetTag.asset_id == asset_id)).scalars().all())


def _audit(operator: str, action: str, asset_id: str, source: str) -> None:
    """独立事务写审计，失败不影响主流程。"""
    try:
        with SessionLocal() as s:
            s.add(AuditLog(operator=operator, action=action,
                           target_ids=json.dumps([asset_id]), source=source))
            s.commit()
    except Exception as e:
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
        try:
            h = sha256(p)
        except OSError as e:
            return Outcome("error", message=f"读取失败: {e}")

        with SessionLocal() as s:
            a = s.execute(select(Asset).where(
                (Asset.file_hash == h) | (Asset.file_path == path_posix))).scalars().first()

            # 已完成且非强制 → 只补标签与投影
            if a is not None and version_ok(a.embedding_model_version) and not force:
                if tags:
                    ensure_tags(s, a.asset_id, tags)
                    s.flush()
                    s.refresh(a)
                    sync_projection(self.tbl, a.asset_id,
                                    tags=asset_tags(s, a.asset_id), duration=a.duration,
                                    has_mosaic=a.has_mosaic, is_searchable=a.is_searchable)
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
        # 先算完再删旧行：嵌入失败不会丢已有数据
        try:
            self.tbl.delete(f"asset_id = '{a.asset_id}'")
        except Exception:
            pass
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

    def _faces_image(self, p: Path, a: Asset, tags: list[str]) -> int:
        dets = sorted(self.fe.detect_faces(p.read_bytes()), key=lambda d: -d[2])
        if not dets:
            return 0
        rows = [self._face_row(a, f"{a.asset_id}_face{k}", emb, bbox, tags)
                for k, (emb, bbox, _sc) in enumerate(dets)]
        try:
            self.ftbl.delete(f"asset_id = '{a.asset_id}'")
        except Exception:
            pass
        upsert_rows(self.ftbl, rows)
        return len(rows)

    def _faces_video(self, p: Path, a: Asset, tags: list[str]) -> int:
        """对齐 media_vectors 已抽样帧，避免重复解码。"""
        mrows = self.tbl.to_lance().to_table(
            filter=f"asset_id = '{a.asset_id}'").to_pylist()
        frames = sorted((r for r in mrows if r.get("frame_index") is not None),
                        key=lambda r: r["frame_index"])
        if not frames:
            return 0
        cap = cv2.VideoCapture(str(p))
        if not cap.isOpened():
            return 0
        rows = []
        try:
            for fr in frames:
                idx = int(fr["frame_index"])
                cap.set(cv2.CAP_PROP_POS_FRAMES, idx)
                ok, frame = cap.read()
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
        if not rows:
            return 0
        try:
            self.ftbl.delete(f"asset_id = '{a.asset_id}'")
        except Exception:
            pass
        upsert_rows(self.ftbl, rows)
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
        with SessionLocal() as s:
            a = next((x for x in s.execute(select(Asset)).scalars().all()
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
        with SessionLocal() as s:
            for a in s.execute(select(Asset)).scalars().all():
                if canon(a.file_path).startswith(old):
                    a.file_path = new + a.file_path[len(old):]
                    n += 1
            s.commit()
        return n