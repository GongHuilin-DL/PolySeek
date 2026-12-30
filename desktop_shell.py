# -*- coding: utf-8 -*-
"""PolySeek 桌面壳：uvicorn 子进程 + pywebview 窗口。

把现在浏览器里打开的 http://127.0.0.1:8000/ 用桌面窗口跑起来，**架构零侵入**：

  - 壳不内嵌 uvicorn、不碰 asyncio；事件循环由 uvicorn 自己管，
    app/main.py 的 lifespan（LanceDB 建表 / SigLIP2+InsightFace 加载与 unload /
    VLM Worker 的 start_vlm_worker-stop_vlm_worker / LLM Pool）行为完全不变。
  - 壳只做两件事：起 `python -m uvicorn app.main:app` 子进程，等端口 + /healthz
    就绪后把窗口指向本地端口。
  - 真实架构说明：PolySeek 没有 run_server.py，服务入口是 `app.main:app`；
    VLM Worker 是服务进程内的 asyncio Task（app/core/vlm_worker.py），
    start_worker.py 是独立 Celery worker（当前未接入 lifespan、不由本壳启动）。
    因此退出清理只针对 uvicorn 这一棵进程树；taskkill /F /T 作为兜底保留。

环境归属：
  - 壳只依赖 pywebview，可装在任意轻量 env；服务端仍用自己的环境跑，
    用 --server-python 指过去即可，贴合 C/F/H 多环境布局。
  - 服务端 python 必须能 import app.main（工作目录由壳设为仓库根）。

用法:
    pip install pywebview
    python desktop_shell.py                                  # 默认 127.0.0.1:8000，自动起服务
    python desktop_shell.py --port 8765 --debug               # 端口对齐 + DevTools
    python desktop_shell.py --server-python H:\\CondaData\\envs\\animatediff\\python.exe
    python desktop_shell.py --no-server --port 8000          # 服务已在跑，只开桌面窗口（不启动也不停止服务）
    python desktop_shell.py --server-arg=--log-level --server-arg=warning

端口对齐：窗口 URL 与 uvicorn 的 --port 用同一个 --port 值，天然一致；
服务已有其它端口时用 --no-server --port <实际端口>。

退出清理：先 CTRL_BREAK_EVENT（uvicorn 在 Windows 会走 lifespan 优雅退出），
8 秒不退再 taskkill /F /T 整树回收；--no-server 模式不碰服务进程。
"""
from __future__ import annotations

import argparse
import os
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path

try:
    import webview  # 由 pywebview 提供，不是 PyPI 上那个废弃的 webview 包
except ImportError:
    print("✗ 缺少 pywebview，请先执行: pip install pywebview", file=sys.stderr)
    sys.exit(2)


ROOT = Path(__file__).resolve().parent          # 仓库根（与 app/main.py 同级）
ASGI_APP = "app.main:app"

# E10：终端 X / 关机注销的控制台控制回调（Windows signal 模块不映射这些事件）。
# 回调里只 set 标志并等待 finished 至多 4 秒（已确认 grace=4），重活由 finally 收尾。
_finished = threading.Event()
_win_cb = None


def install_console_shutdown(grace: float = 4.0) -> None:
    global _win_cb
    if os.name != "nt":
        return
    try:
        import ctypes
        from ctypes import wintypes

        HANDLER = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.DWORD)
        CLOSE, LOGOFF, SHUTDOWN, CTRL_C, BREAK = 2, 5, 6, 0, 1

        def handler(ctrl_type):
            if ctrl_type in (CLOSE, LOGOFF, SHUTDOWN):
                _finished.wait(grace)   # 主线程 finally 会执行 shutdown_server 后 set
                return True
            if ctrl_type in (CTRL_C, BREAK):
                return False            # 交给 Python / uvicorn 默认处理
            return False

        _win_cb = HANDLER(handler)
        ctypes.windll.kernel32.SetConsoleCtrlHandler(_win_cb, True)
    except Exception:
        _win_cb = None


def wait_server(host: str, port: int, proc: subprocess.Popen | None,
                timeout: float = 180.0) -> None:
    """先等 TCP 端口，再等 /healthz 200（确认 lifespan 模型加载完成，避免开窗白屏）。"""
    deadline = time.monotonic() + timeout
    tcp_ready = False
    while time.monotonic() < deadline:
        if proc is not None and proc.poll() is not None:
            raise RuntimeError(f"服务提前退出(code={proc.returncode})，先看 uvicorn 日志")
        if not tcp_ready:
            try:
                with socket.create_connection((host, port), timeout=0.5):
                    tcp_ready = True
            except OSError:
                time.sleep(0.2)
                continue
        try:
            with urllib.request.urlopen(f"http://{host}:{port}/healthz", timeout=1.0) as r:
                if r.status == 200:
                    return
        except Exception:
            pass
        time.sleep(0.3)
    if tcp_ready:
        # 端口通了但 healthz 没就绪（自定义 uvicorn 参数/旧版本）：告警后仍开窗
        print(f"⚠ {timeout}s 内 /healthz 未返回 200，仍尝试打开窗口", file=sys.stderr)
        return
    raise TimeoutError(f"{host}:{port} 在 {timeout}s 内未就绪")


def shutdown_server(proc: subprocess.Popen) -> None:
    """优雅优先、兜底整树回收。必须在 finally 中调用。"""
    if proc.poll() is not None:
        return
    if os.name == "nt":
        try:  # uvicorn 在 Windows 响应 SIGBREAK，先给优雅退出的机会（走 lifespan 清理）
            proc.send_signal(signal.CTRL_BREAK_EVENT)
            proc.wait(timeout=8)
            return
        except (subprocess.TimeoutExpired, OSError, AttributeError):
            pass
        # 兜底：整棵进程树杀掉，防孤儿进程
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    else:
        proc.terminate()
        try:
            proc.wait(timeout=8)
        except subprocess.TimeoutExpired:
            proc.kill()


def main() -> None:
    ap = argparse.ArgumentParser(description="PolySeek desktop shell")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8000,
                    help="uvicorn 监听端口，同时也是窗口 URL 端口")
    ap.add_argument("--server-python", default=sys.executable,
                    help="服务端环境的 python.exe；壳与服务端不同环境时显式指定")
    ap.add_argument("--no-server", action="store_true",
                    help="服务已在运行：只开窗口，不启动也不停止服务进程")
    ap.add_argument("--debug", action="store_true", help="开启 DevTools（右键→检查）")
    ap.add_argument("--timeout", type=float, default=180.0,
                    help="等待端口 + /healthz 就绪的秒数（模型加载慢可调大）")
    ap.add_argument("--server-arg", action="append", default=[],
                    help="透传给 uvicorn 的额外参数，可重复；"
                         "值以 -- 开头时请用等号形式，如 --server-arg=--log-level")
    args = ap.parse_args()
    install_console_shutdown(grace=4.0)

    if not (ROOT / "app" / "main.py").is_file():
        print(f"✗ 未找到 {ROOT / 'app' / 'main.py'}；本文件应放在 PolySeek 仓库根目录",
              file=sys.stderr)
        sys.exit(2)

    env = os.environ.copy()
    env.setdefault("PYTHONUTF8", "1")            # 顺手压掉 GBK 默认编码
    env.setdefault("PYTHONIOENCODING", "utf-8")

    # Windows：新建进程组，CTRL_BREAK_EVENT 才能送达整组
    flags = subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0
    proc = None
    if not args.no_server:
        proc = subprocess.Popen(
            [args.server_python, "-m", "uvicorn", ASGI_APP,
             "--host", args.host, "--port", str(args.port), *args.server_arg],
            cwd=str(ROOT), env=env, creationflags=flags,
        )

    try:
        wait_server(args.host, args.port, proc, timeout=args.timeout)
        webview.create_window(
            "PolySeek",
            f"http://{args.host}:{args.port}/",
            width=1480, height=920, min_size=(1024, 700),
        )
        # start() 必须在主线程调用，阻塞到窗口关闭；
        # private_mode=False 让 localStorage 跨会话保留（前端 UI 偏好不丢）
        webview.start(debug=args.debug, private_mode=False)
    except (KeyboardInterrupt, RuntimeError, TimeoutError) as e:
        print(f"\n[shell] {type(e).__name__}: {e}", file=sys.stderr)
    finally:
        if proc is not None:
            shutdown_server(proc)
        _finished.set()   # 唤醒 CTRL_CLOSE 回调（若在 4 秒宽限内完成则优雅返回）


if __name__ == "__main__":
    main()
