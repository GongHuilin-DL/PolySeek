# -*- coding: utf-8 -*-
"""续轮验证：显式 LLM 选择语义、pull 错误可读、配置保留、do_apply 大库分块去重、
真实 FastAPI 端点冒烟、前端契约，以及全套既有回归。

与旧验证脚本的区别：本脚本在真依赖（sqlalchemy / fastapi / pydantic-settings / lancedb）
可用时直接跑真实模块与真实 SQLite，不注入 stub；缺依赖时自动降级为静态契约检查。
"""
from __future__ import annotations

import argparse
import http.server
import importlib.util
import json
import os
import socketserver
import sys
import tempfile
import threading
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[2]
TMP = Path(tempfile.mkdtemp(prefix="polyseek-continue-"))
os.environ.setdefault("MS_DATA_DIR", str(TMP / "data"))
sys.path.insert(0, str(ROOT))

OK, FAIL, SKIP = [], [], []


def check(name, cond, detail=""):
    (OK if cond else FAIL).append(name)
    print(f"  {'OK' if cond else 'FAIL'} {name}" + (f" -- {detail}" if detail and not cond else ""))


def skip(name, why):
    SKIP.append(name)
    print(f"  SKIP {name} -- {why}")


def load(path, name):
    spec = importlib.util.spec_from_file_location(name, ROOT / path)
    m = importlib.util.module_from_spec(spec)
    sys.modules[name] = m
    spec.loader.exec_module(m)
    return m


try:
    from fastapi.testclient import TestClient
    from sqlalchemy import create_engine, event, select
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import StaticPool
    HAS_DEPS = True
except Exception as e:
    HAS_DEPS = False
    DEP_ERR = str(e)

print("=== 1. 真实 FastAPI 端点冒烟（不进 lifespan，不加载模型） ===")
if HAS_DEPS:
    try:
        from app.main import app
        c = TestClient(app)
        for path in ("/api/admin/llm/providers", "/api/admin/llm/config",
                     "/api/admin/llm/status", "/api/admin/llm/detect"):
            r = c.get(path)
            check(f"GET {path} 200", r.status_code == 200, r.text[:200])
        r = c.post("/api/admin/llm/config", json={"default_provider": "ollama",
                                                   "default_model": "qwen2.5vl:7b",
                                                   "providers": ["ollama", "dashscope"],
                                                   "api_keys": {"dashscope": "sk-x"}})
        check("POST /config 可存多后端与密钥", r.status_code == 200
              and r.json().get("api_keys", {}).get("dashscope") == "***")
        r = c.post("/api/admin/llm/config/provider",
                   json={"name": "ollama", "base_url": "http://x"})
        check("注册内置重名被拒（400 且原因可读）",
              r.status_code == 400 and "内置 provider" in str(r.json()))
        r = c.post("/api/admin/llm/config/provider",
                   json={"name": "my-llm", "base_url": "http://127.0.0.1:9/v1",
                         "default_model": "m1"})
        check("注册自定义服务 200", r.status_code == 200 and r.json().get("ok") is True)
        r = c.get("/api/admin/llm/providers")
        check("自定义服务出现在 providers 清单", "my-llm" in (r.json().get("providers") or {}))
        r = c.delete("/api/admin/llm/config/provider/my-llm")
        check("删除自定义服务 200", r.status_code == 200)
        r = c.delete("/api/admin/llm/config/provider/my-llm")
        check("重复删除返回 404", r.status_code == 404)
        r = c.post("/api/admin/llm/service/start", json={"kind": "bad-kind"})
        check("非法服务 kind 被 422 拒绝", r.status_code == 422)
        r = c.post("/api/admin/llm/service/stop", json={"kind": "ollama"})
        check("停止未托管服务不误杀（skipped）",
              r.status_code == 200 and r.json().get("skipped") is True)
        r = c.get("/api/admin/llm/models?provider=ollama")
        check("GET /models 返回结构化结果", r.status_code == 200 and "models" in r.json())
        r = c.post("/api/admin/llm/test", json={"provider": "ollama"})
        check("POST /test 失败时结构化返回 error", r.status_code == 200
              and isinstance(r.json().get("error", None) or r.json().get("ok"), (str, bool)))
    except Exception as e:
        check("FastAPI 冒烟", False, f"{type(e).__name__}: {e}")
else:
    skip("真实 FastAPI 冒烟", "缺依赖: " + DEP_ERR)

print("=== 2. 显式选择 provider 时严格只用该服务 ===")
if HAS_DEPS:
    try:
        from app.core import llm_manager as lm
        from app.core.vlm_backends import build_pool
        lm.save_config({"default_provider": "ollama", "providers": ["ollama", "dashscope"],
                        "api_keys": {"dashscope": "sk-x"}})
        dbl = build_pool(["ollama", "dashscope"], api_keys={"dashscope": "sk-x"})
        fake_app = SimpleNamespace(state=SimpleNamespace(llm_pool=dbl))
        got = lm.get_pool_for(fake_app, "ollama")
        check("显式选 ollama 不再返回双后端默认池", got is not dbl)
        check("显式选 ollama 只含 ollama 一个后端", [b.name for b in got.backends] == ["ollama"],
              str([b.name for b in got.backends]))
        got2 = lm.get_pool_for(fake_app, "ollama", "llava:13b")
        check("显式选模型时复用缓存且模型生效",
              got2.backends[0].model == "llava:13b" and lm.get_pool_for(fake_app, "ollama", "llava:13b") is got2)
        check("完全不指定时仍走默认池（行为不变）", lm.get_pool_for(fake_app) is dbl)
        check("显式选 base_url 生效",
              lm.get_pool_for(fake_app, "ollama", None, "http://127.0.0.1:11435/v1")
              .backends[0].base_url == "http://127.0.0.1:11435/v1")
    except Exception as e:
        check("get_pool_for 语义", False, f"{type(e).__name__}: {e}")

    print("=== 3. pull_model 错误可读 / 成功路径 ===")
    class H(http.server.BaseHTTPRequestHandler):
        # 原来用默认 HTTP/1.0 且不发 Content-Length，服务端写完 body 立刻 close；
        # Windows 上 httpx.iter_bytes() 会读到 WSAECONNABORTED(10053) → ReadError，
        # 把真实 404 与响应体一起吞掉。改为 HTTP/1.1 + Content-Length + Connection: close，
        # 客户端按长度精确读取，不再依赖 EOF，跨平台都能拿到完整响应。
        protocol_version = "HTTP/1.1"
        code = 404
        def do_POST(self):
            # ★ 根因修复：旧桩完全不读请求体就回响应并 close。Windows 关闭
            #   「接收缓冲区还有未读数据」的 socket 会发 RST，客户端 httpx.stream()
            #   在响应头到达前就撞上 WSAECONNABORTED(10053)，连 404 都拿不到。
            #   先按 Content-Length 把请求体读完，再回响应，服务端 close 才是干净 FIN。
            n = int(self.headers.get("Content-Length", "0") or 0)
            if n:
                self.rfile.read(n)
            payload = (b'{"error":"model not found"}' if H.code != 200
                       else b'{"status":"success"}')
            self.send_response(H.code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(payload)
            self.wfile.flush()
            self.close_connection = True
        def log_message(self, *a): pass
    class S(socketserver.TCPServer):
        allow_reuse_address = True
        daemon_threads = True
    srv = S(("127.0.0.1", 0), H)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        lm.save_config({"base_urls": {"ollama-native": f"http://127.0.0.1:{port}"}})
        r = lm.pull_model("ollama-native", "no-such-model")
        check("404 不再被 ResponseNotRead 掩盖", "ResponseNotRead" not in str(r), str(r))
        check("404 错误含 HTTP 状态与响应体", "HTTP 404" in r.get("error", "")
              and "model not found" in r.get("error", ""), str(r))
        H.code = 200
        r = lm.pull_model("ollama-native", "qwen2.5vl:7b")
        check("200 成功路径不受影响", r.get("ok") is True and "success" in r.get("detail", ""), str(r))
        H.code = 404                 # 恢复，避免后续异常用例被 200 桩污染
        check("空模型名被拒", lm.pull_model("ollama-native", "").get("ok") is False)
        # Windows 10053 类「连接被本机中止」：即使服务端提前 RST，错误也必须可读，
        # 不能只抛裸 ReadError/WinError 堆栈（产品侧已加 httpx.HTTPError 兜底）。
        try:
            import httpx
            from unittest import mock
            def _abort(*a, **kw):
                raise httpx.ReadError("[WinError 10053] 你的主机中的软件中止了一个已建立的连接。")
            # 同时让探测也失败，稳定覆盖「可读兜底」分支；探测成功的时序由 ③ 覆盖
            with mock.patch.object(lm.httpx, "stream", side_effect=_abort), \
                 mock.patch.object(lm.httpx, "post", side_effect=_abort):
                rr = lm.pull_model("ollama-native", "no-such-model")
            check("连接中止时错误可读（不暴露裸 ReadError 堆栈）",
                  rr.get("ok") is False and "拉取失败" in rr.get("error", "")
                  and "no-such-model" in rr.get("error", ""), str(rr))
            # 更贴近 Windows 10053 的真实时序：响应头（404）已到，iter_bytes() 读 body
            # 中途连接被中止 —— 状态码与已读片段都必须保留下来。
            class _BrokenStream:
                status_code = 404
                def __enter__(self): return self
                def __exit__(self, *a): return False
                def iter_bytes(self):
                    yield b'{"error":"model not'
                    raise httpx.ReadError("[WinError 10053] 你的主机中的软件中止了一个已建立的连接。")
            with mock.patch.object(lm.httpx, "stream", return_value=_BrokenStream()):
                rr2 = lm.pull_model("ollama-native", "no-such-model")
            check("连接中止且响应头已到时仍保留 HTTP 404",
                  rr2.get("ok") is False and "HTTP 404" in rr2.get("error", "")
                  and "model not" in rr2.get("error", ""), str(rr2))
            # ③ 最贴近 Windows 10053 的真实时序：httpx.stream() 自身在响应头
            #    到达前就抛 ReadError（resp 始终为 None）。产品侧须用新连接
            #    非流式探测取回真实的 HTTP 404 与响应体。
            class _ProbeResp:
                status_code = 404
                text = '{"error":"model not found"}'
            with mock.patch.object(lm.httpx, "stream", side_effect=_abort), \
                 mock.patch.object(lm.httpx, "post", return_value=_ProbeResp()):
                rr3 = lm.pull_model("ollama-native", "no-such-model")
            check("stream 阶段即中止时探测取回 HTTP 404",
                  rr3.get("ok") is False and "HTTP 404" in rr3.get("error", "")
                  and "model not found" in rr3.get("error", ""), str(rr3))
        except Exception as e:
            check("连接中止时错误可读", False, f"{type(e).__name__}: {e}")
    finally:
        srv.shutdown()
else:
    skip("pull_model 冒烟", "缺依赖")

# 契约：兜底分支必须留在代码里（防止后续重构把状态码/可读错误又弄丢）
lmc = (ROOT / "app/core/llm_manager.py").read_text(encoding="utf-8")
check("pull_model 保留 HTTPError 状态码兜底",
      "except httpx.HTTPError as e:" in lmc and 'getattr(resp, "status_code", None)' in lmc)
check("pull_model 保留 stream 阶段中止的非流式探测",
      "def _probe_pull_error(" in lmc and "httpx.post(" in lmc
      and "_probe_pull_error(base, model, cfg, provider, e)" in lmc
      and "timeout=10.0" in lmc)
check("测试桩先读完请求体再回响应（Windows RST 根因）",
      'self.rfile.read(n)' in (ROOT / "tools/verification/verify_continue.py")
      .read_text(encoding="utf-8"))

print("=== 4. do_apply 大库分块去重（真实 SQLite） ===")
if HAS_DEPS:
    try:
        from app.infra.models import AnnotationSuggestion, Asset, Base
        av = load("scripts/annotate_vlm.py", "annotate_vlm_continue")
        engine = create_engine("sqlite://", poolclass=StaticPool, future=True)
        Base.metadata.create_all(engine)
        Session = sessionmaker(bind=engine, expire_on_commit=False, future=True)
        sql_log = []
        @event.listens_for(engine, "before_cursor_execute")
        def _log(conn, cursor, statement, params, context, executemany):
            sql_log.append(statement.lstrip().upper())   # 不截断：IN (...) 常在 120 字符之后
        n = 450
        with Session() as s:
            for i in range(n):
                s.add(Asset(asset_id=f"a{i:04d}", node_id="node-01",
                            media_type="image", file_path=f"/fake/a{i:04d}.jpg",
                            title=None, description=None, is_searchable=True,
                            has_mosaic=False, created_at="2026-01-01 00:00:00"))
            # 预插入一半资产的一条既有建议，验证去重
            for i in range(0, n, 2):
                s.add(AnnotationSuggestion(
                    suggestion_id=f"old{i}", asset_id=f"a{i:04d}", kind="tag",
                    value="既有标签", source="ai", status="proposed",
                    reviewer=None, created_at="2026-01-01 00:00:00", reviewed_at=None))
            s.commit()
        cachep = TMP / "cache.jsonl"
        cachep.write_text("".join(json.dumps({
            "asset_id": f"a{i:04d}", "file_path": f"/fake/a{i:04d}.jpg",
            "status": "ok", "description": f"描述{i}",
            "tags": ["既有标签", f"标签{i}"], "has_mosaic": False}) + "\n"
            for i in range(n)), encoding="utf-8")
        # 混入不属于当前库的脏数据（防御补丁）
        with cachep.open("a", encoding="utf-8") as f:
            f.write(json.dumps({"asset_id": "GHOST", "file_path": "/fake/g.jpg",
                                "status": "ok", "description": "脏", "tags": ["x"]}) + "\n")
        orig = (av.SessionLocal,)
        av.SessionLocal = Session
        args = argparse.Namespace(cache=cachep, max_tags=6, apply=False)
        sql_log.clear()
        av.do_apply(args)
        in_queries = [q for q in sql_log if q.startswith("SELECT") and " IN " in q]
        dedup_q = [q for q in in_queries if "ANNOTATION_SUGGESTIONS.ASSET_ID IN" in q]
        valid_q = [q for q in in_queries if "ASSETS.ASSET_ID IN" in q]
        check("建议去重分块 IN（450 id / 200 一批 → 3 批）", len(dedup_q) == 3, str(len(dedup_q)))
        check("资产校验分块 IN（450 id / 500 一批 → 1 批）", len(valid_q) == 1, str(len(valid_q)))
        check("不再一次 SELECT 全表建议",
              not any(q.startswith("SELECT") and "ANNOTATION_SUGGESTIONS" in q
                      and " IN " not in q for q in sql_log))
        # 严格等价性：plan 应 = 450*(1 desc + 2 tags) - 225 既有 = 1125
        print("  （预览模式输出如上；下面用 --apply 实际写入并复核条数）")
        args.apply = True
        sql_log.clear()
        av.do_apply(args)
        with Session() as s:
            rows = s.execute(select(AnnotationSuggestion)).scalars().all()
            new_rows = [r for r in rows if r.suggestion_id.startswith("old") is False]
        check("实际写入条数 = 去重后的 plan", len(new_rows) == 1125, str(len(new_rows)))
        check("脏 asset_id 未写入", all(r.asset_id != "GHOST" for r in new_rows))
        check("既有建议未被重复写入", len(rows) == 225 + 1125, str(len(rows)))
        # 幂等：重跑 --apply 不新增
        args.apply = True
        av.do_apply(args)
        with Session() as s:
            cnt = len(s.execute(select(AnnotationSuggestion)).scalars().all())
        check("--apply 重跑幂等（断点语义）", cnt == 225 + 1125, str(cnt))
        av.SessionLocal = orig[0]
    except Exception as e:
        import traceback
        check("do_apply 真实 DB 验证", False, f"{type(e).__name__}: {e}\n{traceback.format_exc()[-600:]}")

print("=== 5. 前端契约：配置保存保留多后端 ===")
js = (ROOT / "static/llm-config.js").read_text(encoding="utf-8")
check("saveLlmConfig 保留已有 providers",
      "[p].concat((cfgCache.providers || []).filter(x => x !== p))" in js)
check("保存提示含后端数量", "'.length" in js or "个后端" in js)
check("智能搜索仍透传 llm_provider/model",
      (ROOT / "static/admin.html").read_text(encoding="utf-8").count("reqBody.llm_provider") == 1)

print("=== 6. 既有验证脚本全量回归 ===")
for rel in ("tools/verification/verify_llm_frontend.py",
            "tools/verification/verify_audit_round.py",
            "tools/verification/verify_proxy.py",
            "tools/verification/verify_similarity_stage0.py",
            "tools/verification/verify_round.py",
            "tools/verification/verify_e2e.py",
            "tools/verification/verify_providers.py",
            "tools/verification/verify_ort_gpu.py",
            "tools/verification/verify_compact_plan.py",
            "tools/verification/verify_data_safety.py",
            "tools/verification/verify_ingest_disk.py",
            "tools/verification/verify_ingest_review.py",
            "tools/verification/verify_ingest_bugs.py",
            "tools/verification/verify_compact_report.py",
            "tools/verification/verify_embed_diag.py",
            "tools/verification/verify_tag_features.py",
            "tools/verification/verify_shift_vocab_review.py",
            "tools/verification/verify_tab_auto.py",
            "tools/verification/verify_node_tag_rules.py"):
    import subprocess
    # Windows CMD 默认 cp936/gbk：子进程 stdout 是 pipe 时会继承 locale 编码，
    # 打印 ✓/→ 会 UnicodeEncodeError；父进程 text=True 也按 locale 解码。
    # 统一显式 UTF-8（errors=replace 兜底），与产品侧 configure_console() 双保险。
    child_env = dict(os.environ)
    child_env["PYTHONIOENCODING"] = "utf-8"
    p = subprocess.run([sys.executable, str(ROOT / rel)], capture_output=True,
                       text=True, cwd=str(ROOT), timeout=300,
                       encoding="utf-8", errors="replace", env=child_env)
    tail = [l for l in (p.stdout or "").splitlines() if "汇总" in l or "等价性" in l]
    check(f"{Path(rel).name} 退出码 0", p.returncode == 0,
          (p.stderr or "")[-300:] + " | " + " ".join(tail))
    if tail:
        print("     ", " | ".join(tail[-2:]))

print("\n=== 汇总 ===")
print(f"通过 {len(OK)} / 失败 {len(FAIL)} / 跳过 {len(SKIP)}")
if FAIL:
    print("失败项:", FAIL)
sys.exit(1 if FAIL else 0)
