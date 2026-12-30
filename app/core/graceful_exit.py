# app/core/graceful_exit.py
"""统一协作式停机：CTRL+C / 终端 X / 关机注销 → 完成当前原子单元后安全退出。

设计要点（与 PolySeek 安全退出方案一致）：
  * ShutdownRequested 继承 BaseException，避免被各脚本既有的 `except Exception` 吞掉
    （ingest.py / ingest_faces.py 都有宽泛的 except Exception 做单文件错误隔离）。
  * 信号处理与 Windows 控制台回调**只 set 标志**，绝不在回调里 commit / upsert / unload：
    Windows 的 CTRL_CLOSE/LOGOFF/SHUTDOWN 回调运行在系统创建的独立线程，且只有约
    5 秒宽限；重活由主线程的 script_guard / checkpoint 处理，回调等待 finished_event
    至多 grace 秒（已确认 4 秒）。
  * checkpoint() 放在批边界 / 文件边界 / 分块边界，保证「一个原子单元写完再停」。
  * 正常路径（无中断）不执行任何收尾钩子，行为与改造前完全一致。
  * 硬杀（taskkill /F、kill -9、断电）无法捕获：由 L2 崩溃安全兜底
    （SQLite WAL + LanceDB 多版本 + embedding_model_version 幂等标记 + 对账脚本）。

新增文件，不改任何既有模块 API / 参数 / 默认值，不新增数据表或列。
"""
from __future__ import annotations

import atexit
import logging
import os
import signal
import sys
import threading
from contextlib import contextmanager

logger = logging.getLogger("graceful_exit")


# ---------------- Windows GBK 控制台兜底 ----------------
def configure_console() -> bool:
    """让 CLI 在 Windows CMD(cp936/gbk) 下不会因为打印 ✓/→/emoji 而崩掉。

    典型故障：业务已经跑完，最后 `print(f"\\n✓ 缓存 → {args.cache}")` 抛
    `UnicodeEncodeError: 'gbk' codec can't encode character '\\u2713'`，
    子进程退出非 0，上游误判整条流水线失败。

    策略：只在「当前 stdout/stderr 编码确实无法编码项目常用符号」时，把该流的
    errors 改成 `backslashreplace`（不可编码字符输出为 \\u2713 形式）。
    **不改 encoding、不改换行、不改缓冲**：UTF-8 终端逐字不变；GBK 终端不再中断，
    最多把符号显示成转义，语义与退出码都正确。
    所有 CLI 脚本都 import 本模块（统一停机入口），故集中在此做一次性兜底。
    """
    changed = False
    probe = "✓→⚠"
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:              # 非 TextIOWrapper（被重定向/替换）
            continue
        enc = getattr(stream, "encoding", None) or "utf-8"
        try:
            probe.encode(enc)
        except (LookupError, UnicodeEncodeError):
            try:
                reconfigure(errors="backslashreplace")
                changed = True
            except (ValueError, OSError, AttributeError):
                pass
    return changed


configure_console()

# 退出码：130=Ctrl+C(约定)，143=SIGTERM，145=CTRL_CLOSE/LOGOFF/SHUTDOWN
EXIT_CTRL_C = 130
EXIT_SIGTERM = 143
EXIT_CTRL_CLOSE = 145


class ShutdownRequested(BaseException):
    """协作式停机请求。故意继承 BaseException 而非 Exception。"""

    def __init__(self, reason: str = "shutdown", exit_code: int = EXIT_CTRL_C):
        super().__init__(reason)
        self.reason = reason
        self.exit_code = exit_code


class ShutdownCoordinator:
    def __init__(self, grace: float = 4.0):
        self.grace = max(0.1, float(grace))
        self._stop = threading.Event()
        self._finished = threading.Event()
        self._cleanups: list = []
        self._cleanups_done = False
        self._installed = False
        self._lock = threading.Lock()
        self._reason: str | None = None
        self._exit_code = EXIT_CTRL_C
        self._win_cb = None          # 保持 ctypes 回调引用，防止被 GC

    # ---------- 状态 ----------
    @property
    def stopping(self) -> bool:
        return self._stop.is_set()

    def is_stopping(self) -> bool:
        return self._stop.is_set()

    def reason(self) -> str:
        return self._reason or ""

    def exit_code(self) -> int:
        return self._exit_code

    def request(self, reason: str = "signal", exit_code: int = EXIT_CTRL_C) -> None:
        """信号回调里唯一允许做的事：设置标志 + 记录来源（幂等、极快）。"""
        with self._lock:
            if self._reason is None:
                self._reason = reason
                self._exit_code = exit_code
        self._stop.set()

    def checkpoint(self, label: str = "") -> None:
        """原子单元边界检查：已请求停机 → 抛 ShutdownRequested。"""
        if self._stop.is_set():
            raise ShutdownRequested(self._reason or "shutdown", self._exit_code)

    # ---------- 收尾钩子 ----------
    def register_cleanup(self, fn) -> None:
        """登记 LIFO 幂等收尾（释放句柄 / unload / 打印断点统计等）。"""
        with self._lock:
            self._cleanups.append(fn)

    def run_cleanups(self) -> None:
        with self._lock:
            if self._cleanups_done:
                return
            self._cleanups_done = True
            fns = list(reversed(self._cleanups))
        for fn in fns:
            try:
                fn()
            except Exception as e:
                logger.warning(f"[SHUTDOWN] 收尾钩子失败 {getattr(fn, '__name__', fn)}: "
                               f"{type(e).__name__}: {e}")

    # ---------- 安装 ----------
    def install(self) -> "ShutdownCoordinator":
        """幂等安装。可在 import 后任意时刻调用，重复调用无副作用。"""
        if self._installed:
            return self
        self._installed = True

        def on_signal(signum, _frame):
            code = EXIT_SIGTERM if signum in (getattr(signal, "SIGTERM", -1),
                                              getattr(signal, "SIGHUP", -2)) else EXIT_CTRL_C
            self.request(f"signal:{signum}", code)

        if os.name == "nt":
            # Windows：SIGINT 保留 Python 默认（KeyboardInterrupt），由 script_guard 捕获；
            # CTRL_CLOSE / LOGOFF / SHUTDOWN 在 signal 模块里没有映射，必须走控制台回调。
            self._install_win_console_handler()
        else:
            for name, code in (("SIGINT", EXIT_CTRL_C), ("SIGTERM", EXIT_SIGTERM),
                               ("SIGHUP", EXIT_SIGTERM)):
                sig = getattr(signal, name, None)
                if sig is None:
                    continue
                try:
                    signal.signal(sig, on_signal)
                except (ValueError, OSError):
                    pass  # 非主线程等场景：退回默认 KeyboardInterrupt，仍可工作
        atexit.register(self._atexit)
        return self

    def _install_win_console_handler(self) -> None:
        try:
            import ctypes
            from ctypes import wintypes

            CTRL_C_EVENT = 0
            CTRL_BREAK_EVENT = 1
            CTRL_CLOSE_EVENT = 2
            CTRL_LOGOFF_EVENT = 5
            CTRL_SHUTDOWN_EVENT = 6
            HANDLER = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.DWORD)

            def handler(ctrl_type):
                if ctrl_type in (CTRL_CLOSE_EVENT, CTRL_LOGOFF_EVENT, CTRL_SHUTDOWN_EVENT):
                    self.request(f"console:{ctrl_type}", EXIT_CTRL_CLOSE)
                    # 只等待主线程完成收尾，绝不在回调里做重活；超时后系统强杀由 L2 兜底
                    self._finished.wait(self.grace)
                    return True
                if ctrl_type in (CTRL_C_EVENT, CTRL_BREAK_EVENT):
                    self.request(f"console:{ctrl_type}", EXIT_CTRL_C)
                    return False   # 交给 Python 默认 → KeyboardInterrupt / uvicorn SIGBREAK
                return False

            self._win_cb = HANDLER(handler)
            ctypes.windll.kernel32.SetConsoleCtrlHandler(self._win_cb, True)
        except Exception as e:
            logger.debug(f"控制台控制回调安装失败（退回信号默认行为）: {type(e).__name__}: {e}")
            self._win_cb = None

    def _atexit(self) -> None:
        if not self._finished.is_set():
            self.run_cleanups()

    # ---------- 脚本入口保护 ----------
    def finish(self, exit_code: int | None = None, note: str = "") -> None:
        """执行收尾并打印断点后退出；由 script_guard 的中断分支调用。"""
        code = self._exit_code if exit_code is None else exit_code
        self.run_cleanups()
        msg = f"[SHUTDOWN] 收到 {self._reason or '中断'}，已安全停止（exit={code}）"
        if note:
            msg += f"；{note}"
        print(msg, flush=True)
        self._finished.set()
        sys.exit(code)

    @contextmanager
    def script_guard(self, note_fn=None):
        """包住 main()：中断走 L1 优雅退出；正常完成路径零额外行为。"""
        self.install()
        try:
            yield self
        except (KeyboardInterrupt, ShutdownRequested) as e:
            code = getattr(e, "exit_code", None) or self._exit_code
            note = ""
            if note_fn is not None:
                try:
                    note = str(note_fn())
                except Exception:
                    note = ""
            self.finish(code, note)
        except BaseException:
            self.run_cleanups()
            self._finished.set()
            raise
        finally:
            self._finished.set()


# 进程级单例（脚本与 watcher 共用）
_default = ShutdownCoordinator(grace=4.0)


def coordinator() -> ShutdownCoordinator:
    return _default


def install() -> ShutdownCoordinator:
    return _default.install()


def checkpoint(label: str = "") -> None:
    _default.checkpoint(label)


def is_stopping() -> bool:
    return _default.is_stopping()


def register_cleanup(fn) -> None:
    _default.register_cleanup(fn)


def script_guard(note_fn=None):
    return _default.script_guard(note_fn)


def new_coordinator(grace: float = 4.0) -> ShutdownCoordinator:
    """需要独立协调器（如测试、嵌套服务）时使用，默认共用单例。"""
    return ShutdownCoordinator(grace=grace)
