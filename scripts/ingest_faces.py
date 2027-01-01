# scripts/ingest_faces.py
"""人脸入库：Asset → InsightFace 检测 → face_vectors（LanceDB）。

只写 LanceDB face_vectors；SQLite faces 表由 cluster_faces.py 的 save_clusters 建立。
person_id 留空，聚类后回填。

用法:
    set MS_NODE_ID=node-A
    set MS_DATA_DIR=data-a
    python scripts/ingest_faces.py data-a\\samples
    python scripts/ingest_faces.py data-a\\samples --force
    python scripts/ingest_faces.py data-a\\samples --video      # 视频帧也做人脸
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import select

from app.core import graceful_exit as graceful
from app.core.config import settings
from app.core.face_embedder import FaceEmbedder
from app.core.ingest import asset_tags_batch
from app.infra.db import SessionLocal
from app.infra.lancedb_client import (
    sql_lit,
    connect, ensure_face_table, ensure_media_table,
    maybe_optimize as maybe_optimize_tbl, maybe_reclaim,
    upsert_rows,
)
from app.infra.models import Asset

IMG_EXT = {".jpg", ".jpeg", ".png", ".webp", ".bmp"}
VID_EXT = {".mp4", ".mov", ".avi", ".mkv", ".webm"}


def _asset_tags(s, asset_id: str) -> list[str]:
    from app.infra.models import AssetTag, Tag
    return list(s.execute(
        select(Tag.name).join(AssetTag, AssetTag.tag_id == Tag.tag_id)
        .where(AssetTag.asset_id == asset_id)).scalars().all())


def _row(a: Asset, vid: str, emb, bbox, score, *, tags,
         timestamp=None, scene_id=None, frame_index=None) -> dict:
    return {
        "vector_id": vid,
        "asset_id": a.asset_id,
        "node_id": a.node_id,
        "media_type": a.media_type,
        "vector": [float(x) for x in emb],
        "model_version": settings.face_model_version,
        "timestamp": timestamp,
        "scene_id": scene_id,
        "frame_index": frame_index,
        "bbox": json.dumps([float(x) for x in bbox]),   # 与既有数据格式一致
        "person_id": None,                              # 聚类后回填
        "tags": tags,
        "duration": a.duration,
        "has_mosaic": bool(a.has_mosaic),
        "is_searchable": bool(a.is_searchable),
    }


def faces_of_image_bytes(data: bytes, a: Asset, detections, tags) -> list[dict]:
    """与 faces_of_image 逐字段等价，区别是字节由批量准备阶段一次读入。"""
    # 按检测分降序，保证 _face0 是最可信的那张
    detections = sorted(detections, key=lambda d: -d[2])
    return [_row(a, f"{a.asset_id}_face{k}", emb, bbox, score, tags=tags)
            for k, (emb, bbox, score) in enumerate(detections)]


def faces_of_image(p: Path, a: Asset, fe: FaceEmbedder, s, tags) -> list[dict]:
    data = p.read_bytes()          # 单次读取复用
    return faces_of_image_bytes(data, a, fe.detect_faces(data), tags)


def faces_of_video(p: Path, a: Asset, fe: FaceEmbedder, s, tags,
                   media_tbl) -> list[dict]:
    """对齐 media_vectors 已抽样的帧，避免重复解码、保证时间戳/场景一致。"""
    import cv2

    mrows = (media_tbl.to_lance().to_table(filter=f"asset_id = {sql_lit(a.asset_id)}")
             .to_pylist())
    frames = sorted(
        (r for r in mrows if r.get("frame_index") is not None),
        key=lambda r: r["frame_index"])
    if not frames:
        print(f"  [SKIP] 视频无 media 帧，先跑 ingest_all: {p.name}")
        return []

    cap = cv2.VideoCapture(str(p))
    if not cap.isOpened():
        raise RuntimeError(f"无法打开视频: {p.name}")
    out: list[dict] = []
    try:
        # 与 MediaIngestor._faces_video 一致：顺序 grab 到目标帧再 retrieve，
        # 避免每个采样帧一次随机 seek（长 GOP 视频下解码量成倍放大）。
        cur = 0
        for fr in frames:
            idx = int(fr["frame_index"])
            if idx < cur:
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
            ok2, buf = cv2.imencode(".jpg", frame, [int(cv2.IMWRITE_JPEG_QUALITY), 90])
            if not ok2:
                continue
            dets = sorted(fe.detect_faces(buf.tobytes()), key=lambda d: -d[2])
            for k, (emb, bbox, score) in enumerate(dets):
                out.append(_row(
                    a, f"{a.asset_id}_f{idx}_face{k}", emb, bbox, score, tags=tags,
                    timestamp=fr.get("timestamp"), scene_id=fr.get("scene_id"),
                    frame_index=idx))
    finally:
        cap.release()
    return out


def main():
    with graceful.script_guard():
        _run()


def _run():
    ap = argparse.ArgumentParser()
    ap.add_argument("data_dir", type=Path, help="媒体目录")
    ap.add_argument("--tags", nargs="+", default=[], help="全局附加标签（空格分隔）")
    ap.add_argument("--force", action="store_true", help="已有人脸也重算")
    ap.add_argument("--limit", type=int, default=0, help="只处理前 N 个文件")
    ap.add_argument("--video", action="store_true", help="同时处理视频帧（默认只图片）")
    # ---- 新增可选参数（默认 1 = 精确走现状逐文件路径） ----
    ap.add_argument("--batch", "-b", type=int, default=1, help="每批文件数（视频批固定为 1）")
    ap.add_argument("--prefetch", type=int, default=0, help="并行准备线程上限，0=自动")
    ap.add_argument("--optimize-min-interval", type=float, default=0,
                    help="Q5-B 跨进程 optimize 时间窗秒数，0=现状")
    ap.add_argument("--no-optimize", action="store_true",
                    help="跳过末尾 optimize，由巡检收尾点统一整理（默认 False=现状）")
    # ---- 入库期磁盘回收（默认全关闭，行为逐字不变） ----
    ap.add_argument("--reclaim-every", type=int, default=0,
                    help="每 N 批回收旧版本 data files（0=关闭）；推荐 64")
    ap.add_argument("--reclaim-interval", type=float, default=0,
                    help="每 T 秒回收一次（0=关闭），与 --reclaim-every 取先到者")
    ap.add_argument("--final-reclaim", action="store_true",
                    help="末尾额外做一次回收（替代只 optimize 不释放空间的现状）")
    args = ap.parse_args()
    if args.no_optimize and args.optimize_min_interval:
        print(f"⚠ --no-optimize 已跳过末尾 optimize，"
              f"--optimize-min-interval {args.optimize_min_interval} 本次不生效（可省略该参数）")

    src: Path = args.data_dir
    print("=" * 64)
    print(f"  node_id   = {settings.node_id}")
    print(f"  meta.db   = {settings.sqlite_path}")
    print(f"  lancedb   = {settings.lancedb_dir}")
    print(f"  src       = {src}")
    print(f"  face      = {settings.face_model_name}  dim={settings.face_dim}"
          f"  min_score={settings.face_min_det_score}")
    print(f"  video     = {args.video}   force={args.force}")
    print("=" * 64)

    if not src.exists():
        print(f"✗ 目录不存在: {src}")
        sys.exit(1)

    allow = IMG_EXT | (VID_EXT if args.video else set())
    files = sorted(p for p in src.rglob("*")
                   if p.is_file() and p.suffix.lower() in allow)
    if args.limit:
        files = files[: args.limit]
    print(f"待处理 {len(files)} 个文件")
    if not files:
        return

    db = connect()
    face_tbl = ensure_face_table(db, settings.face_dim)
    media_tbl = ensure_media_table(db)
    fe = FaceEmbedder(settings.face_model_name, settings.face_ctx_id,
                      settings.face_det_size, settings.face_min_det_score)

    # 已有人脸的 asset 集合（一次读出，避免逐条查）
    done: set[str] = set()
    if not args.force:
        try:
            done = {r["asset_id"] for r in
                    face_tbl.to_lance().to_table(columns=["asset_id"]).to_pylist()}
        except Exception:
            done = set()

    n_asset = n_face = n_skip = n_noface = n_err = 0
    counters = [n_asset, n_face, n_skip, n_noface, n_err]

    def process_one(p, a, s, tags):
        """现状单文件逻辑（错误隔离：异常只影响该文件）。"""
        try:
            if a.media_type == "image":
                rows = faces_of_image(p, a, fe, s, tags)
            else:
                rows = faces_of_video(p, a, fe, s, tags, media_tbl)
            return rows, None
        except Exception as e:
            print(f"  [ERR] {p.name}: {type(e).__name__}: {e}")
            return [], e

    def commit_rows(rows):
        if rows:
            upsert_rows(face_tbl, rows)

    def process_chunk(chunk, s):
        """批量：1 次 IN 查询 + 1 次读 + 1 次检测 + 1 次 Lance 写。"""
        posix = [p.resolve().as_posix() for p in chunk]
        by_path = {a.file_path: a for a in s.execute(
            select(Asset).where(Asset.file_path.in_(posix))).scalars().all()}
        todo, local_skip = [], 0
        for p, pp in zip(chunk, posix):
            a = by_path.get(pp)
            if a is None or a.asset_id in done:
                local_skip += 1
                continue
            todo.append((p, a))
        if not todo:
            return 0, 0, local_skip, 0, 0
        workers = args.prefetch or min(8, max(1, len(todo)))
        with ThreadPoolExecutor(max_workers=workers) as ex:
            datas = list(ex.map(lambda it: it[0].read_bytes(), todo))
        tags_map = asset_tags_batch(s, [a.asset_id for _p, a in todo])
        rows_all, n_asset, n_noface, n_err = [], 0, 0, 0
        img = [(p, a, d) for (p, a), d in zip(todo, datas) if a.media_type == "image"]
        if img:
            dets_list = fe.detect_faces_many([d for _p, _a, d in img], max_workers=workers)
            for (p, a, d), dets in zip(img, dets_list):
                tags = tags_map.get(a.asset_id, [])
                if args.tags:
                    tags = list(dict.fromkeys(tags + args.tags))
                rows = faces_of_image_bytes(d, a, dets, tags)
                if not rows:
                    n_noface += 1
                    continue
                rows_all.extend(rows)
                n_asset += 1
                print(f"  [OK] {p.name} → {len(rows)} 张人脸")
        for (p, a), d in zip(todo, datas):
            if a.media_type == "video":
                tags = tags_map.get(a.asset_id, [])
                if args.tags:
                    tags = list(dict.fromkeys(tags + args.tags))
                rows, err = process_one(p, a, s, tags)
                if err is not None:
                    n_err += 1
                elif not rows:
                    n_noface += 1
                else:
                    rows_all.extend(rows)
                    n_asset += 1
                    print(f"  [OK] {p.name} → {len(rows)} 张人脸")
        commit_rows(rows_all)
        return n_asset, len(rows_all), local_skip, n_noface, n_err

    def partition(paths, size):
        """图片凑批、视频单独成批（与安全退出方案的视频策略一致）。"""
        out, cur = [], []
        for x in paths:
            if x.suffix.lower() in VID_EXT:
                if cur:
                    out.append(cur); cur = []
                out.append([x])
            else:
                cur.append(x)
                if len(cur) >= max(1, size):
                    out.append(cur); cur = []
        if cur:
            out.append(cur)
        return out

    reclaim_stat = {"calls": 0, "ok": 0, "failed": 0}

    def do_reclaim():
        r = maybe_reclaim(face_tbl, min_interval=0, print_skip=False)
        if r is None:
            return
        reclaim_stat["calls"] += 1
        if r.get("ok"):
            reclaim_stat["ok"] += 1
        else:
            reclaim_stat["failed"] += 1
            print(f"  [WARN] 在线回收未生效: {r.get('detail', '')[:200]}")

    if args.reclaim_every or args.reclaim_interval:
        print(f"在线回收: every={args.reclaim_every} 批 / interval={args.reclaim_interval}s"
              f"（批边界执行，不改任何行值；需先停服与其它入库进程）")
    n_batch = 0
    last_reclaim = time.monotonic()

    with SessionLocal() as s:
        for chunk in partition(files, args.batch):
            graceful.checkpoint("ingest_faces:batch")
            try:
                a1, f1, s1, n1, e1 = process_chunk(chunk, s)
            except graceful.ShutdownRequested:
                raise
            except Exception as e:
                # 整批回退逐文件，行为与现状完全一致
                print(f"  [WARN] 批量路径异常，回退逐文件: {type(e).__name__}: {e}")
                a1 = f1 = s1 = n1 = e1 = 0
                for p in chunk:
                    pp = p.resolve().as_posix()
                    a = s.execute(select(Asset).where(Asset.file_path == pp)).scalars().first()
                    if a is None or a.asset_id in done:
                        s1 += 1
                        continue
                    tags = _asset_tags(s, a.asset_id)
                    if args.tags:
                        tags = list(dict.fromkeys(tags + args.tags))
                    rows, err = process_one(p, a, s, tags)
                    if err is not None:
                        e1 += 1
                    elif not rows:
                        n1 += 1
                    else:
                        commit_rows(rows)
                        a1 += 1
                        f1 += len(rows)
            counters[0] += a1; counters[1] += f1; counters[2] += s1
            counters[3] += n1; counters[4] += e1
            n_batch += 1
            graceful.checkpoint("ingest_faces:batch-end")
            if not (args.reclaim_every > 0 or args.reclaim_interval > 0):
                continue
            by_count = args.reclaim_every > 0 and n_batch % args.reclaim_every == 0
            by_time = (args.reclaim_interval > 0
                       and time.monotonic() - last_reclaim >= args.reclaim_interval)
            if by_count or by_time:
                do_reclaim()
                last_reclaim = time.monotonic()
    n_asset, n_face, n_skip, n_noface, n_err = counters

    if args.final_reclaim:
        print("\n[FINAL-RECLAIM] 回收当前版本之外的旧 data files ...")
        do_reclaim()
    if reclaim_stat["calls"]:
        print(f"在线回收: 调用 {reclaim_stat['calls']} 次，成功 {reclaim_stat['ok']}，"
              f"跳过/失败 {reclaim_stat['failed']}（失败不影响入库结果）")

    if not args.no_optimize:
        try:
            maybe_optimize_tbl(face_tbl, min_interval=args.optimize_min_interval)
        except Exception as e:
            print(f"[WARN] optimize: {e}")

    # print(f"\n完成: 资产 {n_asset}, 人脸 {n_face}, 跳过 {n_skip}, "
    #       f"无脸 {n_noface}, 失败 {n_err}")
    # print(f"face_vectors 总计 {face_tbl.count_rows()} 行")
    # if n_face == 0:
    #     print("提示: 未检测到人脸 → F 通道不可用，可跳过 cluster_faces，不阻塞其他通道。")
    # else:
    #     print("下一步: python scripts/cluster_faces.py --eps 0.6 --min-samples 2")

    total = face_tbl.count_rows()
    print(f"\n本次: 新增资产 {n_asset}, 新增人脸 {n_face}, "
          f"跳过(已有) {n_skip}, 无脸 {n_noface}, 失败 {n_err}")
    print(f"face_vectors 累计 {total} 行")

    if total == 0:
        print("提示: 库中无任何人脸 → F 通道不可用，可跳过 cluster_faces，不阻塞其他通道。")
    else:
        try:
            n_cov = len({r["asset_id"] for r in
                         face_tbl.to_lance().to_table(columns=["asset_id"]).to_pylist()})
            print(f"覆盖资产 {n_cov} 个（{total / max(1, n_cov):.1f} 张脸/资产）")
        except Exception:
            pass
        print("下一步: python scripts/cluster_faces.py --eps 0.6 --min-samples 2 --metric cosine")

if __name__ == "__main__":
    main()