# scripts/p1_label_server.py
"""P1.3 标注工具：独立 8010 端口，只读消费 pool.jsonl / queries.jsonl / assets.json，
写 qrels.jsonl。不依赖生产 DB 与检索服务，与 8000 完全隔离。
用法: python scripts/p1_label_server.py   → http://127.0.0.1:8010
"""
import sys
import os
import json
import datetime
import threading
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import argparse
import uvicorn
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, HTMLResponse
from pydantic import BaseModel

P1 = Path("data/eval/p1")
POOL = P1 / "pool.jsonl"
QUERIES = P1 / "queries.jsonl"
QRELS = P1 / "qrels.jsonl"
ASSETS = P1 / "assets.json"
HTML = Path("static/p1_label.html")

app = FastAPI(title="P1 Labeler")
_lock = threading.Lock()


def load_jsonl(p: Path):
    if not p.exists():
        return []
    return [json.loads(l) for l in p.read_text(encoding="utf-8").splitlines() if l.strip()]


def load_qrels() -> dict:
    d = {}
    for r in load_jsonl(QRELS):
        d[(r["query_id"], r["group_id"])] = r
    return d


def save_qrels(d: dict):
    QRELS.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in d.values()) + "\n",
                     encoding="utf-8")


@app.get("/", response_class=HTMLResponse)
def index():
    return HTML.read_text(encoding="utf-8")


@app.get("/api/pool")
def pool():
    return load_jsonl(POOL)


@app.get("/api/queries")
def queries():
    return load_jsonl(QUERIES)


@app.get("/api/assets")
def assets():
    if not ASSETS.exists():
        return {}
    return json.loads(ASSETS.read_text(encoding="utf-8"))


@app.get("/api/qrels")
def qrels():
    return list(load_qrels().values())


class Grade(BaseModel):
    query_id: str
    group_id: str
    grade: int


@app.post("/api/grade")
def grade(g: Grade):
    if g.grade not in (0, 1, 2, 3):
        raise HTTPException(400, "grade 必须是 0..3")
    with _lock:
        d = load_qrels()
        d[(g.query_id, g.group_id)] = {
            "query_id": g.query_id, "group_id": g.group_id, "grade": g.grade,
            "ts": datetime.datetime.now().isoformat(timespec="seconds")}
        save_qrels(d)
    return {"ok": True, "total": len(d)}


@app.get("/api/preview")
def preview(path: str):
    if ".." in path.replace("\\", "/").split("/"):
        raise HTTPException(403, "路径穿越")
    abs_path = os.path.abspath(path)
    if not os.path.exists(abs_path) or not os.path.isfile(abs_path):
        raise HTTPException(404, "文件不存在")
    return FileResponse(abs_path)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8010)
    args = ap.parse_args()
    if not POOL.exists():
        print(f"✗ {POOL} 不存在，请先运行 python scripts/p1_build_pool.py")
        sys.exit(1)
    if not HTML.exists():
        print(f"✗ {HTML} 不存在")
        sys.exit(1)
    print(f"✓ 标注工具 → http://127.0.0.1:{args.port}")
    uvicorn.run(app, host="127.0.0.1", port=args.port, log_level="warning")


if __name__ == "__main__":
    main()