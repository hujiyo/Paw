"""终端工具运行时：命令会话、增量输出和交互输入。

每条 run_command 启动独立进程。默认使用管道；tty=True 时在真实伪终端中
运行同一命令，程序可以读取键盘输入、使用全屏界面和控制字符。命令仍在
运行时返回 session_id，之后用 write_stdin 等待新增输出或写入原始字符。
输出按调用交付，不作为常驻的屏幕语块进入模型上下文。
"""

import codecs
import os
import re
import shutil
import signal
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple, Union

from core.tokens import TokenCounter

from .pty_terminal import DEFAULT_COLS, DEFAULT_ROWS, PtySession


_ANSI_RE = re.compile(r"\x1B(?:[@-Z\\-_]|\[[0-?]*[ -/]*[@-~])")
_TOKEN_COUNTER = TokenCounter()
_MAX_PENDING_CHARS = 1_000_000
_MAX_OUTPUT_TOKENS = 30_000
_DEFAULT_MAX_OUTPUT_TOKENS = 10_000
_DEFAULT_RUN_YIELD_MS = 10_000
_DEFAULT_POLL_YIELD_MS = 5_000
_DEFAULT_WRITE_YIELD_MS = 250
_MAX_YIELD_MS = 30_000
_MAX_POLL_YIELD_MS = 300_000


def find_powershell() -> str:
    """返回本机可用的 PowerShell 可执行文件，优先 PowerShell 7。"""
    candidates = [
        shutil.which("pwsh"),
        shutil.which("powershell"),
        os.path.join(
            os.environ.get("SystemRoot", "C:/Windows"),
            "System32",
            "WindowsPowerShell",
            "v1.0",
            "powershell.exe",
        ),
    ]
    for candidate in candidates:
        if candidate and Path(candidate).exists():
            return candidate
    return "powershell.exe"


def resolve_workdir(sandbox_dir: Path, workdir: Optional[str]) -> Path:
    """解析命令工作目录：留空用工作区根，相对路径相对工作区。"""
    if workdir is None or workdir == "":
        path = sandbox_dir
    else:
        if not isinstance(workdir, str):
            raise ValueError("workdir must be a string")
        candidate = Path(workdir).expanduser()
        path = candidate if candidate.is_absolute() else sandbox_dir / candidate
    resolved = path.resolve()
    if not resolved.is_dir():
        raise ValueError(f"Working directory does not exist or is not a directory: {workdir}")
    return resolved


class _HeadTailBuffer:
    """有界的未交付输出，超过上限时保留头和尾。"""

    def __init__(self, max_chars: int = _MAX_PENDING_CHARS):
        self.max_chars = max_chars
        self._text = ""

    def append(self, text: str) -> None:
        if not text:
            return
        combined = self._text + text
        if len(combined) > self.max_chars:
            keep = max(256, self.max_chars - 80)
            tail_len = keep // 2
            head = combined[:keep - tail_len]
            tail = combined[-tail_len:]
            omitted = len(combined) - len(head) - len(tail)
            combined = f"{head}\n[... {omitted} characters omitted ...]\n{tail}"
        self._text = combined

    def drain(self) -> str:
        text = self._text
        self._text = ""
        return text


def _terminate_process_tree(process: subprocess.Popen) -> None:
    """终止管道会话的进程及其子进程树。"""
    if process.poll() is not None:
        return
    if os.name == "nt":
        try:
            subprocess.run(
                ["taskkill", "/PID", str(process.pid), "/T", "/F"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=10,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except (OSError, subprocess.SubprocessError):
            pass
        if process.poll() is None:
            try:
                process.terminate()
            except OSError:
                pass
    else:
        try:
            os.killpg(os.getpgid(process.pid), signal.SIGINT)
        except (ProcessLookupError, PermissionError, OSError):
            try:
                process.terminate()
            except OSError:
                pass


class _TerminalSession:
    """管道命令会话：持续收集标准输出，标准输入可写入后续字符。"""

    def __init__(self, session_id: int, process: subprocess.Popen, encoding: str):
        self.session_id = session_id
        self.process = process
        self.encoding = encoding
        self.condition = threading.Condition()
        self.pending = _HeadTailBuffer()
        self.closed = False
        self.exit_code: Optional[int] = None
        self.reader = threading.Thread(
            target=self._read_loop,
            name=f"paw-terminal-{session_id}",
            daemon=True,
        )
        self.reader.start()

    def _append(self, text: str) -> None:
        cleaned = _ANSI_RE.sub("", text)
        cleaned = cleaned.replace("\r\n", "\n").replace("\r", "\n")
        if not cleaned:
            return
        with self.condition:
            self.pending.append(cleaned)
            self.condition.notify_all()

    def _read_loop(self) -> None:
        decoder = codecs.getincrementaldecoder(self.encoding)(errors="replace")
        try:
            while True:
                chunk = self.process.stdout.read(4096)
                if not chunk:
                    break
                text = decoder.decode(chunk)
                if text:
                    self._append(text)
            tail = decoder.decode(b"", final=True)
            if tail:
                self._append(tail)
        except (OSError, ValueError):
            pass
        finally:
            try:
                exit_code = self.process.wait()
            except OSError:
                exit_code = -1
            with self.condition:
                self.exit_code = exit_code
                self.closed = True
                self.condition.notify_all()

    def write(self, chars: str) -> None:
        if not chars:
            return
        data = chars.encode(self.encoding)
        with self.condition:
            if self.closed or self.process.stdin is None:
                raise BrokenPipeError(
                    f"session {self.session_id} has already exited; "
                    "use write_stdin with empty chars to collect its final output"
                )
            try:
                self.process.stdin.write(data)
                self.process.stdin.flush()
            except (OSError, ValueError) as exc:
                raise BrokenPipeError(f"cannot write to session {self.session_id}: {exc}") from exc

    def collect(self, yield_time_ms: int) -> Tuple[str, bool, Optional[int], float]:
        """等待至多 yield_time_ms，返回本次新产生的输出、是否退出、退出码和耗时。"""
        started = time.monotonic()
        deadline = started + yield_time_ms / 1000
        chunks: List[str] = []
        with self.condition:
            while True:
                chunks.append(self.pending.drain())
                if self.closed:
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                self.condition.wait(remaining)
        return (
            "".join(chunks),
            self.closed,
            self.exit_code,
            (time.monotonic() - started) * 1000,
        )

    def close(self) -> None:
        """终止仍在运行的进程，释放读取线程和管道。可重复调用。"""
        _terminate_process_tree(self.process)
        self.reader.join(timeout=2)
        for pipe in (self.process.stdin, self.process.stdout):
            if pipe is not None and not pipe.closed:
                try:
                    pipe.close()
                except (OSError, ValueError):
                    pass


class TerminalManager:
    """管理多条独立终端会话；输出只按调用进入模型上下文。"""

    def __init__(
        self,
        get_sandbox_dir: Union[Path, Callable[[], Path]],
        shell_config: Optional[dict] = None,
    ):
        if callable(get_sandbox_dir):
            self._get_sandbox_dir = get_sandbox_dir
        else:
            fixed_dir = Path(get_sandbox_dir)
            self._get_sandbox_dir = lambda: fixed_dir
        self.shell_config = shell_config or {}
        self.encoding = self.shell_config.get("encoding", "utf-8") or "utf-8"
        try:
            codecs.lookup(self.encoding)
        except LookupError as exc:
            raise ValueError(f"terminal.encoding 不被支持: {self.encoding}") from exc
        self._lock = threading.RLock()
        self._sessions: Dict[int, Any] = {}
        self._next_id = 1

    @property
    def sandbox_dir(self) -> Path:
        return Path(self._get_sandbox_dir())

    @property
    def active_session_ids(self) -> List[int]:
        with self._lock:
            return sorted(self._sessions)

    def has_active_sessions(self) -> bool:
        with self._lock:
            return bool(self._sessions)

    def _find_powershell(self) -> str:
        return find_powershell()

    def _build_shell_command(self, command: str, tty: bool = False) -> List[str]:
        if os.name != "nt":
            shell = self.shell_config.get("shell") or os.environ.get("SHELL") or "/bin/sh"
            if os.path.basename(str(shell)).lower() in ("powershell", "pwsh", "powershell.exe", "pwsh.exe"):
                args = [str(shell), "-NoLogo", "-NoProfile"]
                if not tty:
                    args.append("-NonInteractive")
                args.extend(["-Command", command])
                return args
            return [str(shell), "-c", command]

        shell_type = str(self.shell_config.get("shell", "powershell")).lower()
        if shell_type in ("cmd", "cmd.exe"):
            comspec = os.environ.get("COMSPEC") or os.path.join(
                os.environ.get("SystemRoot", "C:/Windows"), "System32", "cmd.exe"
            )
            return [comspec, "/d", "/s", "/c", command]
        args = [self._find_powershell(), "-NoLogo", "-NoProfile"]
        if not tty:
            args.append("-NonInteractive")
        args.extend(["-Command", command])
        return args

    def _resolve_workdir(self, workdir: Optional[str]) -> Path:
        return resolve_workdir(self.sandbox_dir, workdir)

    @staticmethod
    def _coerce_yield(
        yield_time_ms: Any, default_ms: int, max_ms: int = _MAX_YIELD_MS
    ) -> int:
        if yield_time_ms is None:
            return default_ms
        if isinstance(yield_time_ms, bool) or not isinstance(yield_time_ms, (int, float)):
            raise ValueError("yield_time_ms must be a number")
        return max(0, min(int(yield_time_ms), max_ms))

    @staticmethod
    def _coerce_budget(max_output_tokens: Any) -> int:
        if max_output_tokens is None:
            return _DEFAULT_MAX_OUTPUT_TOKENS
        if isinstance(max_output_tokens, bool) or not isinstance(max_output_tokens, int) or max_output_tokens <= 0:
            raise ValueError("max_output_tokens must be a positive integer")
        return min(max_output_tokens, _MAX_OUTPUT_TOKENS)

    @staticmethod
    def _truncate_output(text: str, max_tokens: int) -> Tuple[str, int, bool]:
        original_tokens = _TOKEN_COUNTER.count(text)
        if original_tokens <= max_tokens:
            return text, original_tokens, False
        marker = "\n[... output omitted ...]\n"
        available = max(1, max_tokens - _TOKEN_COUNTER.count(marker))

        def build(keep: int) -> str:
            if keep <= 0:
                return marker.strip()
            tail_len = keep // 2
            head_len = keep - tail_len
            head = text[:head_len]
            tail = text[-tail_len:] if tail_len else ""
            return f"{head}{marker}{tail}"

        low, high = 0, len(text)
        while low < high:
            middle = (low + high + 1) // 2
            if _TOKEN_COUNTER.count(build(middle)) <= max_tokens:
                low = middle
            else:
                high = middle - 1
        keep = low
        result = build(keep)
        while keep > 0 and _TOKEN_COUNTER.count(result) > max_tokens:
            keep = int(keep * 0.8)
            result = build(keep)
        return result, original_tokens, True

    def _format_result(
        self,
        session_id: int,
        output: str,
        closed: bool,
        exit_code: Optional[int],
        wall_ms: float,
        max_output_tokens: Optional[int],
    ) -> str:
        budget = self._coerce_budget(max_output_tokens)
        shown, original_tokens, truncated = self._truncate_output(output, budget)
        header = [f"Wall time: {wall_ms / 1000:.4f} seconds"]
        if closed and exit_code is not None:
            header.append(f"Process exited with code {exit_code}")
        else:
            header.append(f"Process running with session ID {session_id}")
        if truncated:
            header.append(
                f"Warning: output truncated (original token count: {original_tokens})"
            )
        header.append("Output:")
        if shown:
            header.append(shown)
        return "\n".join(header)

    def _reserve_session_id(self) -> int:
        with self._lock:
            session_id = self._next_id
            self._next_id += 1
            return session_id

    def run_command(
        self,
        command: str,
        workdir: Optional[str] = None,
        yield_time_ms: Optional[int] = None,
        max_output_tokens: Optional[int] = None,
        tty: bool = False,
    ) -> str:
        if not isinstance(command, str) or not command.strip():
            return "Error: command must be a non-empty string"
        if not isinstance(tty, bool):
            return "Error: tty must be a boolean"
        try:
            cwd = self._resolve_workdir(workdir)
            yield_ms = self._coerce_yield(yield_time_ms, _DEFAULT_RUN_YIELD_MS)
            self._coerce_budget(max_output_tokens)
        except ValueError as exc:
            return f"Error: {exc}"

        session_id = self._reserve_session_id()
        try:
            args = self._build_shell_command(command, tty=tty)
            if tty:
                env = dict(os.environ)
                if os.name != "nt":
                    env.setdefault("TERM", "xterm-256color")
                session = PtySession(
                    session_id=session_id,
                    argv=args,
                    cwd=cwd,
                    env=env,
                    encoding=self.encoding,
                    rows=DEFAULT_ROWS,
                    cols=DEFAULT_COLS,
                )
            else:
                kwargs: Dict[str, Any] = {
                    "cwd": str(cwd),
                    "stdin": subprocess.PIPE,
                    "stdout": subprocess.PIPE,
                    "stderr": subprocess.STDOUT,
                    "bufsize": 0,
                }
                if os.name == "nt":
                    kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
                else:
                    kwargs["start_new_session"] = True
                process = subprocess.Popen(args, **kwargs)
                session = _TerminalSession(session_id, process, self.encoding)
        except (OSError, ValueError) as exc:
            return f"Error: Failed to start command: {exc}"

        with self._lock:
            self._sessions[session_id] = session

        output, closed, exit_code, wall_ms = session.collect(yield_ms)
        if closed:
            with self._lock:
                self._sessions.pop(session_id, None)
            session.close()
        return self._format_result(
            session_id, output, closed, exit_code, wall_ms, max_output_tokens
        )

    def write_stdin(
        self,
        session_id: int,
        chars: str = "",
        yield_time_ms: Optional[int] = None,
        max_output_tokens: Optional[int] = None,
    ) -> str:
        if isinstance(session_id, bool) or not isinstance(session_id, int):
            return "Error: session_id must be an integer returned by run_command"
        if chars is None:
            chars = ""
        if not isinstance(chars, str):
            return "Error: chars must be a string"
        if chars == "":
            default_yield = _DEFAULT_POLL_YIELD_MS
            max_yield = _MAX_POLL_YIELD_MS
        else:
            default_yield = _DEFAULT_WRITE_YIELD_MS
            max_yield = _MAX_YIELD_MS
        try:
            yield_ms = self._coerce_yield(yield_time_ms, default_yield, max_yield)
            self._coerce_budget(max_output_tokens)
        except ValueError as exc:
            return f"Error: {exc}"
        with self._lock:
            session = self._sessions.get(session_id)
        if session is None:
            return (
                f"Error: Unknown session ID {session_id}. "
                "Use run_command to start a new command."
            )
        if chars:
            try:
                session.write(chars)
            except (BrokenPipeError, UnicodeEncodeError) as exc:
                return f"Error: {exc}"
        output, closed, exit_code, wall_ms = session.collect(yield_ms)
        if closed:
            with self._lock:
                self._sessions.pop(session_id, None)
            session.close()
        return self._format_result(
            session_id, output, closed, exit_code, wall_ms, max_output_tokens
        )

    def interrupt_command(self, session_id: int) -> str:
        if isinstance(session_id, bool) or not isinstance(session_id, int):
            return "Error: session_id must be an integer returned by run_command"
        with self._lock:
            session = self._sessions.get(session_id)
        if session is None:
            return f"Error: Unknown session ID {session_id}."
        if session.closed:
            return (
                f"Session {session_id} has already exited with code {session.exit_code}. "
                "Call write_stdin with empty chars to collect its remaining output."
            )
        if isinstance(session, PtySession):
            session.terminate()
        else:
            _terminate_process_tree(session.process)
        return (
            f"Interrupt requested for session {session_id}. "
            f"Call write_stdin with session_id={session_id} and empty chars to collect remaining output."
        )

    def close(self) -> None:
        with self._lock:
            sessions = list(self._sessions.values())
            self._sessions.clear()
        for session in sessions:
            session.close()
