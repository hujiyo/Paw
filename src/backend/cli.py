#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Paw 的终端界面：读取输入、渲染事件、执行斜杠命令。

内核与应用层不依赖这里的任何代码；终端只负责把事件写成文本、
把用户输入交给应用层。
"""

import json
import os
import re
import signal
import sys
from typing import Any, Callable, Dict, List, Optional, TextIO

from core import events as ev
from core.session import Session
from prompts import SystemPrompts

ANSI_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")

RESET = "\033[0m"
BOLD = "\033[1m"
DIM = "\033[2m"
GREEN = "\033[32m"
CYAN = "\033[36m"
RED = "\033[31m"
YELLOW = "\033[33m"

HELP_TEXT = """可用命令：
  /help                     显示帮助
  /model [名称]             查看/切换模型（不带名称会列出可用模型）
  /mode [名称]              查看/切换模式
  /new                      开始新会话（保留旧会话）
  /sessions                 列出已保存的会话
  /load <会话ID>            载入会话
  /delete-session <会话ID>  删除非当前会话
  /clear                    清空当前会话消息
  /retry <轮次>             重试第 N 轮（从 0 开始）
  /continue                 继续上一轮的回复
  /memory [关键词]          查看或检索记忆
  /status                   显示工作目录、模型、模式与上下文估算
  /stop                     请求停止当前生成
  /exit, /quit              退出
直接输入文字即可对话。生成过程中按 Ctrl+C 中断当前回复。
"""


def _enable_windows_ansi() -> bool:
    if os.name != "nt":
        return True
    try:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.windll.kernel32
        kernel32.GetStdHandle.argtypes = [wintypes.DWORD]
        kernel32.GetStdHandle.restype = wintypes.HANDLE
        kernel32.GetConsoleMode.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        kernel32.GetConsoleMode.restype = wintypes.BOOL
        kernel32.SetConsoleMode.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        kernel32.SetConsoleMode.restype = wintypes.BOOL
        handle = kernel32.GetStdHandle(-11)
        mode = wintypes.DWORD()
        if not kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            return False
        if mode.value & 0x0004:
            return True
        return bool(kernel32.SetConsoleMode(handle, mode.value | 0x0004))
    except Exception:
        return False


def _colors_enabled(stream: TextIO) -> bool:
    if os.environ.get("NO_COLOR"):
        return False
    isatty = getattr(stream, "isatty", None)
    if not callable(isatty) or not isatty():
        return False
    return _enable_windows_ansi()


def _one_line(value: Any, limit: int = 160) -> str:
    text = ANSI_RE.sub("", str(value)).replace("\r\n", "\n").replace("\r", "\n")
    line = " ".join(text.split())
    if len(line) > limit:
        return line[: limit - 1] + "…"
    return line


def _summarize_args(raw: Any, limit: int = 200) -> str:
    """把工具参数压成一行，大段文本只显示长度。"""
    args = raw
    if isinstance(raw, str):
        try:
            args = json.loads(raw) if raw.strip() else {}
        except json.JSONDecodeError:
            return _one_line(raw, limit)
    if not isinstance(args, dict):
        return _one_line(str(args), limit)

    parts: List[str] = []
    for key, value in args.items():
        if isinstance(value, str):
            if key in ("content", "new_string", "old_string"):
                parts.append(f"{key}=<{len(value)} 字符>")
            else:
                parts.append(f"{key}={json.dumps(value, ensure_ascii=False)}")
        else:
            parts.append(f"{key}={json.dumps(value, ensure_ascii=False)}")
    return _one_line(" ".join(parts), limit)


def _result_preview(text: str, limit: int = 150) -> str:
    cleaned = ANSI_RE.sub("", text or "").replace("\r", "")
    lines = [line.strip() for line in cleaned.splitlines() if line.strip()]
    if not lines:
        return ""
    first = lines[0]
    if len(first) > limit:
        first = first[: limit - 1] + "…"
    if len(lines) > 1:
        first += f"  (+{len(lines) - 1} 行)"
    return first


class TerminalRenderer:
    """把内核事件写到终端，并保存少量展示状态。"""

    def __init__(self, stream: Optional[TextIO] = None, color: Optional[bool] = None):
        self.out: TextIO = stream or sys.stdout
        self.use_color = _colors_enabled(self.out) if color is None else color
        self._at_line_start = True
        self._assistant_open = False
        self._reasoning_open = False
        self._pending_tools: Dict[str, Dict[str, Any]] = {}
        self.status: Dict[str, Any] = {}
        self._handlers = {
            ev.ASSISTANT_STREAM_START: self._on_assistant_stream_start,
            ev.ASSISTANT_STREAM_CHUNK: self._on_assistant_stream_chunk,
            ev.ASSISTANT_STREAM_END: self._on_assistant_stream_end,
            ev.REASONING_START: self._on_reasoning_start,
            ev.REASONING_CHUNK: self._on_reasoning_chunk,
            ev.REASONING_END: self._on_reasoning_end,
            ev.TOOL_START: self._on_tool_start,
            ev.TOOL_RESULT: self._on_tool_result,
            ev.SYSTEM_MESSAGE: self._on_system_message,
            ev.SHOW_ERROR: self._on_show_error,
            ev.STATUS_UPDATE: self._on_status_update,
            ev.TODOS_UPDATED: self._on_todos_updated,
        }

    # ---------- 基础输出 ----------

    def write(self, text: str) -> None:
        if not text:
            return
        self.out.write(text)
        self._at_line_start = text.endswith("\n")

    def flush(self) -> None:
        self.out.flush()

    def _paint(self, text: str, *codes: str) -> str:
        if not self.use_color or not text:
            return text
        return "".join(codes) + text + RESET

    def _ensure_newline(self) -> None:
        if not self._at_line_start:
            self.write("\n")

    def ensure_line_end(self) -> None:
        self._ensure_newline()
        self.flush()

    def message(self, text: str, code: str = "") -> None:
        self._ensure_newline()
        self.write(self._paint(text, code) + "\n")
        self.flush()

    # ---------- 事件 ----------

    def emit(self, event: str, data: Dict[str, Any]) -> None:
        handler = self._handlers.get(event)
        if handler is not None:
            handler(data or {})

    def _on_assistant_stream_start(self, data: Dict[str, Any]) -> None:
        if self._assistant_open:
            return
        self._close_reasoning()
        self._ensure_newline()
        self.write(self._paint("Paw> ", GREEN, BOLD))
        self._assistant_open = True

    def _on_assistant_stream_chunk(self, data: Dict[str, Any]) -> None:
        if not self._assistant_open:
            self._on_assistant_stream_start({})
        self.write(str(data.get("text", "")))
        self.flush()

    def _on_assistant_stream_end(self, data: Dict[str, Any]) -> None:
        if not self._assistant_open:
            return
        self._ensure_newline()
        self._assistant_open = False
        self.flush()

    def _start_reasoning(self) -> None:
        if self._reasoning_open:
            return
        self._ensure_newline()
        self.write(self._paint("思考> ", DIM))
        self._reasoning_open = True

    def _close_reasoning(self) -> None:
        if not self._reasoning_open:
            return
        self._ensure_newline()
        self._reasoning_open = False

    def _on_reasoning_start(self, data: Dict[str, Any]) -> None:
        self._start_reasoning()

    def _on_reasoning_chunk(self, data: Dict[str, Any]) -> None:
        if not self._reasoning_open:
            self._start_reasoning()
        text = str(data.get("text", ""))
        self.write(self._paint(text, DIM))
        self.flush()

    def _on_reasoning_end(self, data: Dict[str, Any]) -> None:
        self._close_reasoning()
        self.flush()

    def _write_tool_call(self, name: str, args: Any) -> None:
        summary = _summarize_args(args)
        suffix = f"({summary})" if summary else "()"
        self._close_reasoning()
        self._ensure_newline()
        self.write(self._paint("  → ", DIM) + self._paint(name, CYAN) + self._paint(suffix, DIM) + "\n")
        self.flush()

    def _write_tool_result(self, name: str, success: bool, output: str) -> None:
        preview = _result_preview(output)
        mark = self._paint("  ✓ ", GREEN) if success else self._paint("  ✗ ", RED)
        line = mark + self._paint(name, CYAN)
        if preview:
            line += self._paint("  " + preview, DIM if success else RED)
        self.write(line + "\n")
        self.flush()

    def _on_tool_start(self, data: Dict[str, Any]) -> None:
        call_id = str(data.get("id", ""))
        name = str(data.get("name", ""))
        args = data.get("args", "{}")
        self._pending_tools[call_id] = {"name": name, "args": args}
        self._write_tool_call(name, args)

    def _on_tool_result(self, data: Dict[str, Any]) -> None:
        call_id = str(data.get("id", ""))
        pending = self._pending_tools.pop(call_id, {})
        name = str(data.get("name") or pending.get("name") or "tool")
        self._write_tool_result(name, bool(data.get("success")), str(data.get("output", "")))

    def _on_system_message(self, data: Dict[str, Any]) -> None:
        kind = data.get("type", "dim")
        code = RED if kind == "error" else DIM
        self.message(str(data.get("text", "")), code)

    def _on_show_error(self, data: Dict[str, Any]) -> None:
        self.message(f"[错误] {data.get('text', '')}", RED)

    def _on_status_update(self, data: Dict[str, Any]) -> None:
        self.status.update(data)

    def _on_todos_updated(self, data: Dict[str, Any]) -> None:
        todos = data.get("todos") or []
        if not todos:
            return
        self._ensure_newline()
        self.write(self._paint("  ── 待办 ──", DIM) + "\n")
        for item in todos:
            mark = "[x]" if item.get("status") == "completed" else "[ ]"
            title = _one_line(item.get("title", ""), 120)
            self.write(f"  {mark} {item.get('id', '')}. {title}\n")
        self.flush()

    # ---------- 载入会话时的历史渲染 ----------

    def render_session(self, session: Session, show_reasoning: bool = True) -> None:
        results = {m.tool_call_id: m for m in session.messages if m.role == "tool"}
        printed_results = set()
        self._ensure_newline()
        for msg in session.messages:
            if msg.role == "user":
                self.write(self._paint("你> ", YELLOW) + msg.content + "\n")
            elif msg.role == "assistant":
                if show_reasoning and msg.reasoning:
                    self.write(self._paint("思考> " + msg.reasoning, DIM) + "\n")
                if msg.content:
                    self.write(self._paint("Paw> ", GREEN, BOLD) + msg.content + "\n")
                for call in msg.tool_calls or []:
                    fn = call.get("function") or {}
                    call_id = str(call.get("id") or "")
                    name = str(fn.get("name") or "")
                    self._write_tool_call(name, fn.get("arguments") or "{}")
                    result = results.get(call_id)
                    if result is not None:
                        printed_results.add(call_id)
                        self._write_tool_result(name, result.success, result.content)
            elif msg.role == "tool" and msg.tool_call_id not in printed_results:
                self._write_tool_result(msg.name or "tool", msg.success, msg.content)
        self._ensure_newline()
        self.flush()

    # ---------- 列表类输出 ----------

    def render_sessions(self, rows: List[Dict[str, Any]], current_id: str = "") -> None:
        if not rows:
            self.message("（没有已保存的会话）")
            return
        self._ensure_newline()
        for row in rows:
            marker = "*" if row.get("session_id") == current_id else " "
            title = _one_line(row.get("title", ""), 40)
            self.write(
                f"{marker} {row.get('session_id', '')}  {row.get('timestamp', '')}  "
                f"[{row.get('mode', '')}]  {row.get('turn_count', 0)} 轮  {title}\n"
            )
        self.flush()

    def render_memory(self, items: List[Dict[str, Any]]) -> None:
        if not items:
            self.message("（暂无记忆）")
            return
        self._ensure_newline()
        for index, item in enumerate(items, 1):
            meta = item.get("metadata") or {}
            self.write(
                f"[{index}] {item.get('id', '')}  {_one_line(meta.get('timestamp', ''), 40)}\n"
            )
            user_message = meta.get("user_message")
            assistant_message = meta.get("assistant_message")
            if user_message:
                self.write("    你: " + _one_line(user_message, 200) + "\n")
            if assistant_message:
                self.write("    AI: " + _one_line(assistant_message, 200) + "\n")
        self.flush()

    def render_status(self, status: Dict[str, Any]) -> None:
        self._ensure_newline()
        session_id = status.get("session_id") or "未创建"
        self.write(f"  会话: {session_id}（{status.get('turns', 0)} 轮）\n")
        self.write(f"  工作目录: {status.get('workspace', '')}\n")
        self.write(f"  模型: {status.get('model') or '未配置'}\n")
        self.write(f"  模式: {status.get('mode', '')}\n")
        self.write(
            f"  上下文估算: 约 {status.get('tokens', 0)} / {status.get('limit', 0)} tokens\n"
        )
        self.flush()


class PawCLI:
    """终端交互循环。应用与渲染器均由外部注入。"""

    def __init__(self, app, renderer: TerminalRenderer, input_fn: Optional[Callable[[str], str]] = None):
        self.app = app
        self.renderer = renderer
        self._input = input_fn or input
        self._busy = False
        self._install_sigint()

    def _install_sigint(self) -> None:
        def handle_sigint(signum, frame) -> None:
            if self._busy:
                self.app.set_stop()
            else:
                raise KeyboardInterrupt

        try:
            signal.signal(signal.SIGINT, handle_sigint)
        except (ValueError, OSError):
            # 非主线程等无法安装信号处理器的环境：仍可通过 /stop 或关闭输入结束
            pass

    # ---------- 启动与循环 ----------

    def print_banner(self) -> None:
        st = self.app.get_status()
        model = st.get("model") or "未配置（使用 /model 选择，或编辑配置文件）"
        self.renderer.message("Paw 终端 Agent", BOLD)
        self.renderer.message(f"工作目录: {st.get('workspace', '')}")
        self.renderer.message(f"模型: {model}    模式: {st.get('mode', '')}")
        self.renderer.message("输入 /help 查看命令，/exit 退出；生成中按 Ctrl+C 中断。")

    async def run(self) -> None:
        self.print_banner()
        while True:
            try:
                raw = self._input("你> ")
                text = raw.strip()
                if not text:
                    continue
                if text.lower() in ("exit", "quit"):
                    break
                if text.startswith("/"):
                    if await self._handle_command(text):
                        break
                else:
                    await self._run_turn(lambda: self.app.send_message(text))
            except EOFError:
                self.renderer.write("\n")
                break
            except KeyboardInterrupt:
                self.renderer.write("\n（已取消输入，输入 /exit 退出）\n")
                self.renderer.flush()
                continue
        self.renderer.ensure_line_end()

    async def _run_turn(self, call: Callable[[], Any]) -> None:
        self._busy = True
        try:
            await call()
        finally:
            self._busy = False
            self.renderer.ensure_line_end()

    # ---------- 斜杠命令 ----------

    async def _handle_command(self, text: str) -> bool:
        parts = text.split(None, 1)
        cmd = parts[0].lower()
        arg = parts[1].strip() if len(parts) > 1 else ""
        r = self.renderer

        if cmd in ("/exit", "/quit"):
            return True
        if cmd == "/help":
            r.message(HELP_TEXT)
            return False
        if cmd == "/stop":
            self.app.set_stop()
            r.message("[停止] 已发送停止请求")
            return False
        if cmd == "/new":
            session = self.app.new_session()
            r.message(f"[会话] 已开始新会话 {session.session_id}")
            return False
        if cmd == "/sessions":
            current = self.app.current_session()
            r.render_sessions(self.app.list_sessions(), current.session_id if current else "")
            return False
        if cmd == "/load":
            if not arg:
                r.message("用法: /load <会话ID>（输入 /sessions 查看）")
                return False
            session = self.app.load_session(arg)
            if session is None:
                r.message(f"[会话] 不存在: {arg}", RED)
                return False
            st = self.app.get_status()
            r.message(
                f"[会话] 已载入 {session.session_id} · {session.title} · "
                f"模型 {st.get('model') or '未配置'} · 模式 {st.get('mode')} · "
                f"工作目录 {st.get('workspace')}"
            )
            r.render_session(session, show_reasoning=self.app.config.context.show_reasoning)
            return False
        if cmd == "/delete-session":
            if not arg:
                r.message("用法: /delete-session <会话ID>")
                return False
            error = self.app.delete_session(arg)
            if error:
                r.message(f"[会话] {error}", RED)
            else:
                r.message(f"[会话] 已删除 {arg}")
            return False
        if cmd == "/clear":
            if self.app.clear_session():
                r.message("[会话] 已清空当前会话消息")
            else:
                r.message("[会话] 当前没有活动会话")
            return False
        if cmd == "/retry":
            try:
                turn_index = int(arg)
            except ValueError:
                r.message("用法: /retry <轮次序号，从 0 开始>")
                return False
            await self._run_turn(lambda: self.app.retry_turn(turn_index))
            return False
        if cmd == "/continue":
            await self._run_turn(self.app.continue_turn)
            return False
        if cmd == "/mode":
            if arg:
                error = self.app.set_mode(arg)
                if error:
                    r.message(f"[模式] {error}", RED)
                else:
                    r.message(f"[模式] 已切换为 {arg.lower()}")
            else:
                st = self.app.get_status()
                r.message(f"[模式] 当前: {st.get('mode')}")
                for mode in SystemPrompts.list_modes_with_meta():
                    r.message(f"  {mode['name']:<10} {mode['desc']}")
            return False
        if cmd == "/model":
            if arg:
                self.app.set_model(arg)
                r.message(f"[模型] 已切换为 {arg}")
                return False
            await self._choose_model()
            return False
        if cmd == "/memory":
            items = await self.app.list_memory(arg)
            if items is not None:
                r.render_memory(items)
            return False
        if cmd == "/status":
            r.render_status(self.app.get_status())
            return False

        r.message(f"未知命令: {cmd}。输入 /help 查看可用命令。")
        return False

    async def _choose_model(self) -> None:
        r = self.renderer
        r.message(f"[模型] 当前: {self.app.model or '未配置'}")
        try:
            models = await self.app.fetch_models()
        except Exception as e:
            r.message(f"[模型] 获取模型列表失败: {e}", RED)
            return
        if not models:
            r.message("[模型] 服务未返回模型列表，请直接用 /model <模型名> 指定。")
            return
        r._ensure_newline()
        for index, model in enumerate(models, 1):
            r.write(f"  {index:>2}. {model}\n")
        r.flush()
        try:
            choice = self._input("输入序号或模型名（回车取消）: ").strip()
        except (EOFError, KeyboardInterrupt):
            r.write("\n")
            return
        if not choice:
            return
        if choice.isdigit():
            picked = int(choice)
            if picked < 1 or picked > len(models):
                r.message("[模型] 序号超出范围。", RED)
                return
            choice = models[picked - 1]
        self.app.set_model(choice)
        r.message(f"[模型] 已切换为 {choice}")
