"""真实伪终端传输：分配 PTY、还原可见屏幕和维护进程生命周期。

这里的会话只是 TerminalManager 使用的一种传输后端。模型始终只通过
run_command / write_stdin 操作它；终端输入和输出都是原始字符流。
"""

from collections import defaultdict, deque
import os
import signal
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, List, Optional, Tuple

import pyte
from pyte.screens import Char, Cursor, History, HistoryScreen, Screen, StaticDefaultDict

if os.name == "nt":
    from winpty import PtyProcess
else:  # pragma: no cover - 非 Windows 本地不会执行到
    from ptyprocess import PtyProcess


DEFAULT_ROWS = 40
DEFAULT_COLS = 120
_HISTORY_LINES = 4_000
_SETTLE_IDLE_MS = 400


class _SessionScreen(HistoryScreen):
    """带历史记录的终端屏幕，支持 47/1047/1049 备用屏幕切换。"""

    def __init__(self, columns: int, lines: int, history_lines: int = _HISTORY_LINES):
        self._main_buffer = None
        self._main_cursor = None
        self._main_margins = None
        self._main_history = None
        self._alternate = False
        self._input_callback = None
        super().__init__(columns, lines, history=history_lines, ratio=0.5)

    def set_input_callback(self, callback) -> None:
        self._input_callback = callback

    def write_process_input(self, data: str) -> None:
        if self._input_callback is not None:
            self._input_callback(data)

    @property
    def in_alternate_screen(self) -> bool:
        return self._alternate

    def _enter_alternate(self) -> None:
        if self._alternate:
            return
        self._alternate = True
        self._main_buffer = self.buffer
        self._main_cursor = self.cursor
        self._main_margins = self.margins
        self._main_history = self.history
        self.buffer = defaultdict(lambda: StaticDefaultDict[int, Char](self.default_char))
        self.margins = None
        self.cursor = Cursor(0, 0)
        self.history = History(
            deque(maxlen=_HISTORY_LINES),
            deque(maxlen=_HISTORY_LINES),
            0.5,
            _HISTORY_LINES,
            _HISTORY_LINES,
        )

    def _leave_alternate(self) -> None:
        if not self._alternate:
            return
        self._alternate = False
        if self._main_buffer is not None:
            self.buffer = self._main_buffer
        if self._main_cursor is not None:
            self.cursor = self._main_cursor
        self.margins = self._main_margins
        if self._main_history is not None:
            self.history = self._main_history
        self._main_buffer = None
        self._main_cursor = None
        self._main_margins = None
        self._main_history = None

    def reset(self) -> None:
        self._alternate = False
        self._main_buffer = None
        self._main_cursor = None
        self._main_margins = None
        self._main_history = None
        super().reset()

    def set_mode(self, *modes: int, **kwargs: Any) -> None:
        if kwargs.get("private") and any(m in (47, 1047, 1049) for m in modes):
            self._enter_alternate()
            rest = tuple(m for m in modes if m not in (47, 1047, 1049))
            if rest:
                Screen.set_mode(self, *rest, **kwargs)
            return
        Screen.set_mode(self, *modes, **kwargs)

    def reset_mode(self, *modes: int, **kwargs: Any) -> None:
        if kwargs.get("private") and any(m in (47, 1047, 1049) for m in modes):
            self._leave_alternate()
            rest = tuple(m for m in modes if m not in (47, 1047, 1049))
            if rest:
                Screen.reset_mode(self, *rest, **kwargs)
            return
        Screen.reset_mode(self, *modes, **kwargs)


class PtySession:
    """一个 PTY 命令会话，后台线程持续读取并把输出还原成文本屏幕。"""

    def __init__(
        self,
        session_id: int,
        argv: List[str],
        cwd: Path,
        env: dict,
        encoding: str,
        rows: int = DEFAULT_ROWS,
        cols: int = DEFAULT_COLS,
    ):
        self.session_id = session_id
        self.encoding = encoding
        self.rows = rows
        self.cols = cols
        self._condition = threading.Condition(threading.RLock())
        self._screen = _SessionScreen(cols, rows)
        self._screen.set_input_callback(self._reply)
        self._stream = pyte.Stream(self._screen)
        self._screen_seq = 0
        self._screen_changed_at = 0.0
        self._write_started_seq: Optional[int] = None
        self._delivered_seq = 0
        self._last_snapshot: Optional[List[str]] = None
        self._last_alternate = False
        self._closed = False
        self._exit_code: Optional[int] = None
        self.process = PtyProcess.spawn(
            argv, cwd=str(cwd), env=env, dimensions=(rows, cols)
        )
        self.pid = getattr(self.process, "pid", None)
        self._reader = threading.Thread(
            target=self._read_loop,
            name=f"paw-pty-{session_id}",
            daemon=True,
        )
        self._reader.start()

    @property
    def closed(self) -> bool:
        with self._condition:
            return self._closed

    @property
    def exit_code(self) -> Optional[int]:
        with self._condition:
            return self._exit_code

    def _read_loop(self) -> None:
        try:
            while True:
                try:
                    chunk = self.process.read(4096)
                except (EOFError, OSError, ValueError):
                    break
                if not chunk:
                    if not self.process.isalive():
                        break
                    time.sleep(0.01)
                    continue
                if isinstance(chunk, bytes):
                    chunk = chunk.decode(self.encoding, errors="replace")
                with self._condition:
                    self._stream.feed(chunk)
                    self._screen_changed_at = time.monotonic()
                    self._screen_seq += 1
                    self._condition.notify_all()
        finally:
            self._mark_exited()

    def _mark_exited(self) -> None:
        code = None
        try:
            deadline = time.monotonic() + 1.0
            while self.process.isalive() and time.monotonic() < deadline:
                time.sleep(0.05)
            code = self.process.exitstatus
        except Exception:
            pass
        with self._condition:
            if self._closed:
                return
            self._closed = True
            self._exit_code = code
            self._condition.notify_all()

    def _reply(self, data: str) -> None:
        """终端模拟器对 DSR/DA 查询的应答。"""
        try:
            self.process.write(data)
        except Exception:
            pass

    def write(self, chars: str) -> None:
        """把原始字符写入终端，不追加回车或换行。"""
        with self._condition:
            if self._closed or self.process is None:
                raise BrokenPipeError(
                    f"session {self.session_id} has already exited; "
                    "use write_stdin with empty chars to collect its final output"
                )
            try:
                # 以写入前的屏幕位置为基线，等待本次输入引起的输出。
                self._write_started_seq = self._screen_seq
                self.process.write(chars)
            except (EOFError, OSError, ValueError) as exc:
                self._write_started_seq = None
                raise BrokenPipeError(
                    f"cannot write to session {self.session_id}: {exc}"
                ) from exc

    def terminate(self) -> None:
        _terminate_tree(self.process)

    def close(self) -> None:
        if not self.closed:
            _terminate_tree(self.process)
        try:
            self.process.close(force=True)
        except Exception:
            pass
        _release_process_sockets(self.process)
        with self._condition:
            self._closed = True
            self._condition.notify_all()
        self._reader.join(timeout=3)

    def collect(self, yield_time_ms: int) -> Tuple[str, bool, Optional[int], float]:
        """等待新增输出或退出；超时只返回当前新增输出，不终止进程。"""
        started = time.monotonic()
        deadline = started + yield_time_ms / 1000
        with self._condition:
            since = self._write_started_seq
            if since is None:
                since = self._delivered_seq
            self._write_started_seq = None
            while True:
                now = time.monotonic()
                if self._closed:
                    break
                if self._screen_seq > since:
                    if now - self._screen_changed_at >= _SETTLE_IDLE_MS / 1000:
                        break
                remaining = deadline - now
                if remaining <= 0:
                    break
                self._condition.wait(min(0.05, remaining))
            output = self._render_delta()
            self._delivered_seq = self._screen_seq
            closed, exit_code = self._closed, self._exit_code
        return output, closed, exit_code, (time.monotonic() - started) * 1000

    @staticmethod
    def _trim(lines: List[str]) -> List[str]:
        while lines and not lines[-1]:
            lines.pop()
        while lines and not lines[0]:
            lines.pop(0)
        return lines

    def _render_line(self, line: Any) -> str:
        parts = []
        for x in range(self._screen.columns):
            data = line[x].data
            if data:
                parts.append(data)
        return "".join(parts).rstrip()

    def _snapshot_lines(self) -> List[str]:
        """完整历史加当前屏幕；备用屏幕只暴露自己的可见画面。"""
        screen = self._screen
        if screen.in_alternate_screen:
            lines = [line.rstrip() for line in screen.display]
        else:
            lines = [self._render_line(line) for line in screen.history.top]
            lines.extend(self._render_line(screen.buffer[y]) for y in range(screen.lines))
        return self._trim(lines)

    def _viewport_lines(self) -> List[str]:
        return self._trim([line.rstrip() for line in self._screen.display])

    def _render_delta(self) -> str:
        """输出上次交付后的新增文本；原地修改时返回变化的行。"""
        current = self._snapshot_lines()
        previous = self._last_snapshot
        alternate = self._screen.in_alternate_screen
        was_alternate = self._last_alternate
        self._last_snapshot = current
        self._last_alternate = alternate
        if previous is None:
            return "\n".join(current)
        if current == previous:
            return ""
        if alternate or was_alternate:
            return "\n".join(self._viewport_lines())
        if len(current) >= len(previous) and current[: len(previous)] == previous:
            return "\n".join(current[len(previous):])
        # 长输出会把旧行挤出历史窗口。吸收这段滚动，只交付真正新增的行。
        overlap = min(len(previous), len(current))
        while overlap > 0 and previous[-overlap:] != current[:overlap]:
            overlap -= 1
        if overlap > 0:
            return "\n".join(current[overlap:])
        # 行被原地修改（如进度条、提示符重绘）时从第一条变化处交付。
        first = 0
        while first < min(len(previous), len(current)) and previous[first] == current[first]:
            first += 1
        return "\n".join(current[first:])


def _release_process_sockets(process: Any) -> None:
    """pywinpty 在进程被外部终止后会把自己的 closed 标为 True，跳过 socket 清理。"""
    for attr in ("fileobj", "_server"):
        sock = getattr(process, attr, None)
        try:
            if sock is not None and sock.fileno() != -1:
                sock.close()
        except Exception:
            pass


def _terminate_tree(process: Any) -> None:
    """终止终端进程及其子进程树。"""
    pid = getattr(process, "pid", None)
    if os.name == "nt":
        if pid is not None:
            try:
                subprocess.run(
                    ["taskkill", "/PID", str(pid), "/T", "/F"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=10,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
            except (OSError, subprocess.SubprocessError):
                pass
        try:
            if getattr(process, "isalive", lambda: False)():
                process.terminate(force=True)
        except Exception:
            pass
        return
    if pid is not None:  # pragma: no cover - 非 Windows 本地不会执行到
        try:
            os.killpg(os.getpgid(pid), signal.SIGTERM)
        except (OSError, ProcessLookupError):
            pass
        time.sleep(0.2)
        try:
            os.killpg(os.getpgid(pid), signal.SIGKILL)
        except (OSError, ProcessLookupError):
            pass
    try:
        process.terminate(force=True)
    except Exception:
        pass


__all__ = ["PtySession", "DEFAULT_ROWS", "DEFAULT_COLS"]
