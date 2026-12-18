#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
UI系统 - Claude Code 风格重构版
极简、清晰、现代
"""

import asyncio
import json
import math
import os
import sys
import re
import shutil
import time
import unicodedata
from datetime import datetime
from typing import Optional, Dict, List, Any
from colorama import init, Fore, Back, Style

# 实时键盘输入支持
if sys.platform == "win32":
    import msvcrt
else:
    import tty
    import termios

# 初始化colorama
init(autoreset=True)


def _display_width(text: str) -> int:
    """计算文本在终端中的显示宽度。"""
    return sum(
        2 if unicodedata.east_asian_width(char) in ("W", "F") else 1
        for char in text
    )


def _pad_display(text: str, width: int) -> str:
    return text + " " * max(0, width - _display_width(text))


def _format_token_count(value: int) -> str:
    if value >= 1000:
        return f"{value / 1000:.1f}".rstrip("0").rstrip(".") + "k"
    return str(value)


THINKING_FRAMES = ("·", "✢", "✳", "✶", "✻", "✽")


def _format_thinking_duration(seconds: float) -> str:
    total = max(1, int(round(max(0.0, seconds))))
    minutes, secs = divmod(total, 60)
    if minutes == 0:
        return f"{secs}s"
    if minutes < 60:
        return f"{minutes}m {secs}s" if secs else f"{minutes}m"
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h {minutes}m"


def format_tool_display(tool_name: str, result: str, args: Optional[Dict[str, Any]] = None) -> dict:
    """把一次成功的工具执行结果转换为终端展示信息。"""
    args = args or {}

    if tool_name == "run_command":
        cmd = args.get("command", "")[:60]
        return {'line1': cmd, 'line2': '', 'has_line2': False, 'is_command': True}

    elif tool_name == "interrupt_command":
        session_id = args.get("session_id", "?")
        return {'line1': f'session {session_id}', 'line2': '', 'has_line2': False}

    elif tool_name == "write_stdin":
        session_id = args.get("session_id", "?")
        chars = args.get("chars", "")
        action = "输入" if chars else "等待输出"
        return {'line1': f'session {session_id} · {action}', 'line2': '', 'has_line2': False}

    elif tool_name == "read_file":
        path = args.get("file_path", "")
        filename = path.split('/')[-1].split('\\')[-1] if path else ""
        total_lines = result.count('\n') + 1 if result else 0
        offset = args.get("offset")
        limit = args.get("limit")
        if offset and limit:
            end = offset + limit - 1
            range_str = f"({offset}-{end}/{total_lines})"
        elif offset:
            range_str = f"({offset}-end/{total_lines})"
        else:
            range_str = f"(all {total_lines}行)"
        return {'line1': f"{filename} {range_str}", 'line2': '', 'has_line2': False}

    elif tool_name == "create_file":
        path = args.get("file_path", "")
        filename = path.split('/')[-1].split('\\')[-1] if path else ""
        return {'line1': filename, 'line2': '', 'has_line2': False}

    elif tool_name == "edit_file":
        path = args.get("file_path", "")
        filename = path.split('/')[-1].split('\\')[-1] if path else ""
        return {'line1': filename, 'line2': '', 'has_line2': False}

    elif tool_name == "glob":
        pattern = args.get("pattern", "")
        lines = [
            line for line in result.strip().split('\n')
            if line and not line.startswith('[') and not line.startswith('No matches')
        ]
        if not lines:
            return {'line1': f'"{pattern}" 无匹配', 'line2': '', 'has_line2': False}
        names = [line.rstrip('/').split('/')[-1] for line in lines[:3]]
        preview = ', '.join(names)
        if len(lines) > 3:
            preview += f'... (+{len(lines)-3})'
        return {'line1': f'"{pattern}" {len(lines)}匹配', 'line2': preview, 'has_line2': True}

    elif tool_name == "grep":
        pattern = args.get("pattern", "")
        result_text = result.strip()
        if not result_text or result_text.startswith('No matches found'):
            return {'line1': f'"{pattern}" 无匹配', 'line2': '', 'has_line2': False}
        lines = [line for line in result_text.split('\n') if line and not line.startswith('[')]
        first = lines[0] if lines else ''
        summary = first[:60] + '...' if len(first) > 60 else first
        if len(lines) > 1:
            summary += f' (+{len(lines)-1})'
        return {'line1': f'"{pattern}"', 'line2': summary, 'has_line2': True}

    elif tool_name == "update_plan":
        try:
            data = json.loads(result) if isinstance(result, str) else result
            if not data.get("success"):
                return {'line1': data.get("error", "未知错误"), 'line2': '', 'has_line2': False}
            completed = data.get("completed", 0)
            total = data.get("total", 0)
            explanation = data.get("explanation", "")
            plan = data.get("plan", [])
            line1 = f"{completed}/{total} completed"
            if explanation:
                line1 = f"{explanation} ({line1})"
            if plan:
                status_icons = {"pending": "○", "in_progress": "◉", "completed": "●"}
                lines = []
                for item in plan:
                    icon = status_icons.get(item["status"], "○")
                    step = item["step"][:50] + "..." if len(item["step"]) > 50 else item["step"]
                    lines.append(f"{icon} {step}")
                return {'line1': line1, 'line2': '\n'.join(lines), 'has_line2': True}
            return {'line1': line1, 'line2': '', 'has_line2': False}
        except Exception:
            return {'line1': '计划已更新', 'line2': '', 'has_line2': False}

    elif tool_name == "get_plan":
        try:
            data = json.loads(result) if isinstance(result, str) else result
            plan = data.get("plan", [])
            completed = data.get("completed", 0)
            total = data.get("total", 0)
            if not plan:
                return {'line1': '无计划', 'line2': '', 'has_line2': False}
            line1 = f"{completed}/{total} completed"
            status_icons = {"pending": "○", "in_progress": "◉", "completed": "●"}
            lines = []
            for item in plan:
                icon = status_icons.get(item["status"], "○")
                step = item["step"][:50] + "..." if len(item["step"]) > 50 else item["step"]
                lines.append(f"{icon} {step}")
            return {'line1': line1, 'line2': '\n'.join(lines), 'has_line2': True}
        except Exception:
            return {'line1': '查询计划', 'line2': '', 'has_line2': False}

    elif tool_name == "search_web":
        query = args.get("query", "")
        try:
            data = json.loads(result) if isinstance(result, str) else result
            results = data.get("results", [])
            count = len(results)
            if count == 0:
                return {'line1': f'无结果 "{query}"', 'line2': '', 'has_line2': False}
            lines = []
            for r in results:
                url_id = r.get("id", "????")
                title = r.get("title", "")
                if len(title) > 55:
                    title = title[:52] + "..."
                lines.append(f"[{url_id}] {title}")
            return {'line1': f'{count}条 "{query}"', 'line2': '\n'.join(lines), 'has_line2': True}
        except Exception:
            return {'line1': f'"{query}"', 'line2': '', 'has_line2': False}

    elif tool_name == "load_url_content":
        url_arg = args.get("url", "")
        try:
            data = json.loads(result) if isinstance(result, str) else result
            title = data.get("title", "无标题")[:40]
            url_id = data.get("url_id", "")
            pages = data.get("pages", [])
            if url_id:
                line1 = f"[{url_id}] {title}"
            else:
                line1 = title
            if not pages:
                return {'line1': line1, 'line2': '(空内容)', 'has_line2': True}
            lines = []
            for p in pages:
                pid = p.get("page_id", "????")
                summary = p.get("summary", "")
                lines.append(f"[{pid}] {summary}")
            return {'line1': line1, 'line2': '\n'.join(lines), 'has_line2': True}
        except Exception:
            return {'line1': url_arg[:40], 'line2': '', 'has_line2': False}

    elif tool_name == "read_page":
        page_id = args.get("page_id", "")
        try:
            data = json.loads(result) if isinstance(result, str) else result
            page_num = data.get("page_num", "?")
            total = data.get("total_pages", "?")
            size = data.get("size", 0)
            return {'line1': f"[{page_id}] 第{page_num}/{total}页 ({size}字节)", 'line2': '', 'has_line2': False}
        except Exception:
            return {'line1': f"[{page_id}]", 'line2': '', 'has_line2': False}

    else:
        brief = result.replace('\n', ' ')[:40]
        return {'line1': brief, 'line2': '', 'has_line2': False}


class ThinkingIndicator:
    """单行收起的思考状态：流式时旋转星标，结束后显示耗时。"""

    def __init__(self, ui: "UI", interval: float = 0.12):
        self.ui = ui
        self.interval = interval
        self._task = None
        self._started_at = None
        self._frame = 0
        self.elapsed: Optional[float] = None

    def start(self) -> None:
        if self._task is not None:
            return
        self._started_at = time.monotonic()
        self.ui.show_thinking(THINKING_FRAMES[self._frame])
        self._task = asyncio.create_task(self._animate())

    async def _animate(self) -> None:
        while True:
            await asyncio.sleep(self.interval)
            self._frame = (self._frame + 1) % len(THINKING_FRAMES)
            self.ui.show_thinking(THINKING_FRAMES[self._frame])

    def stop(self) -> None:
        if self._started_at is None:
            return
        elapsed = time.monotonic() - self._started_at
        self._started_at = None
        self.elapsed = elapsed
        if self._task is not None:
            self._task.cancel()
        self.ui.finish_thinking(elapsed)

    async def aclose(self) -> None:
        self.stop()
        task = self._task
        self._task = None
        if task is not None:
            try:
                await task
            except asyncio.CancelledError:
                pass


class RetryIndicator:
    """模型请求重试时的单行倒计时与结束状态。"""

    def __init__(self, ui: "UI", tick: float = 0.25):
        self.ui = ui
        self.tick = tick
        self.attempt = 0
        self.max_retries = 0
        self._active = False

    async def wait(self, attempt: int, max_retries: int, delay: float) -> None:
        """在重试前显示倒计时并等待；此方法由模型层在每次重试前调用。"""
        self.attempt = attempt
        self.max_retries = max_retries
        self._active = True
        deadline = time.monotonic() + delay
        remaining = max(1, math.ceil(delay))
        self.ui.show_retry_wait(attempt, max_retries, remaining)
        try:
            while True:
                left = deadline - time.monotonic()
                if left <= 0:
                    break
                await asyncio.sleep(min(self.tick, left))
                left = deadline - time.monotonic()
                if left <= 0:
                    break
                next_remaining = max(1, math.ceil(left))
                if next_remaining != remaining:
                    remaining = next_remaining
                    self.ui.show_retry_wait(attempt, max_retries, remaining)
        except asyncio.CancelledError:
            self.cancel()
            raise
        self.ui.show_retry_running(attempt, max_retries)

    def finish(self) -> None:
        """收起倒计时行；重复调用无副作用。"""
        if not self._active:
            return
        self._active = False
        self.ui.finish_retry(self.attempt, self.max_retries)

    def cancel(self) -> None:
        """标记等待被用户中断。"""
        if not self._active:
            return
        self._active = False
        self.ui.finish_retry(self.attempt, self.max_retries, cancelled=True)


class UI:
    """
    现代极简UI系统
    统一的用户界面层，负责所有终端 I/O 操作
    """

    # 极简配色方案
    COLORS = {
        'reset': Style.RESET_ALL,
        'dim': Style.DIM,
        'bright': Style.BRIGHT,
        
        # 角色标识
        'user_label': Fore.BLACK + Back.CYAN + Style.BRIGHT,      # 用户标签改为青底黑字，更醒目
        'assistant_label': Fore.WHITE + Back.MAGENTA + Style.BRIGHT,
        'system_label': Fore.WHITE + Back.BLACK + Style.BRIGHT,
        'tool_label': Fore.BLACK + Back.WHITE,
        
        # 文本颜色
        'user_text': Fore.CYAN + Style.BRIGHT,     # 用户文字改为亮青色
        'assistant_text': "\033[38;5;210m",        # AI文字改为橘粉色 (210)
        'dim_text': Fore.LIGHTBLACK_EX,
        
        # 状态颜色
        'success': Fore.GREEN,
        'error': Fore.RED,
        'warning': Fore.YELLOW,
        'info': Fore.BLUE,
        
        # 兼容旧版键名
        'user': Fore.WHITE + Style.BRIGHT,
        'assistant': Fore.WHITE,
        'system': Fore.CYAN,
        'tool_name': Fore.CYAN,
        'tool_args': Fore.LIGHTBLACK_EX,
        'tool_success': Fore.GREEN,
        'tool_error': Fore.RED,
        'status_error': Fore.RED,
        'border': Fore.LIGHTBLACK_EX,
        'timestamp': Fore.LIGHTBLACK_EX,
        'debug': Fore.LIGHTBLACK_EX,
        'accent': Fore.MAGENTA,
    }

    # 极简图标
    ICONS = {
        'arrow_right': '›',
        'arrow_left': '‹',
        'bullet': '•',
        'check': '✓',
        'cross': '✗',
        'info': 'i',
        'warning': '!',
        'error': '!',
        'loading': '⟳',
        'tool': 'ƒ',
        'dot': '·',
        'done': '✓',
    }

    # UI 固定宽度（不跟随终端大小变化）
    WIDTH = 80
    
    # 内容区域宽度（左右各留 2 字符边距）
    CONTENT_WIDTH = 76
    
    # 工具结果最大宽度
    TOOL_RESULT_WIDTH = 60

    def __init__(self, minimal_mode: bool = False):
        self.minimal_mode = minimal_mode
        self.start_time = datetime.now()
        self.performance_data = {
            'last_response_time': 0,
            'total_tokens': 0,
            'tool_calls': 0,
            'errors': 0
        }
        # 获取终端实际尺寸（仅用于参考）
        try:
            self._terminal_width = shutil.get_terminal_size().columns
            self._terminal_height = shutil.get_terminal_size().lines
        except:
            self._terminal_width = 80
            self._terminal_height = 24
        
        # 当前行号跟踪（用于 gotoxy 定位）
        self._current_row = 1
        
    def clear_screen(self):
        """清屏并复位光标"""
        sys.stdout.write("\033[2J\033[H")
        sys.stdout.flush()
    
    def enter_alternate_screen(self):
        """进入备用屏幕缓冲区（用于临时界面，如编辑器、模型选择等）
        
        退出后会自动恢复到原来的主屏幕内容，就像 vim/htop 那样
        """
        sys.stdout.write("\033[?1049h")  # 切换到备用屏幕
        sys.stdout.write("\033[2J\033[H")  # 清屏并移动光标到左上角
        sys.stdout.flush()
    
    def leave_alternate_screen(self):
        """离开备用屏幕缓冲区，恢复主屏幕"""
        sys.stdout.write("\033[?1049l")  # 返回主屏幕
        sys.stdout.flush()
    
    def move_cursor(self, row: int, col: int):
        """移动光标到指定位置 (1-based)"""
        sys.stdout.write(f"\033[{row};{col}H")
        sys.stdout.flush()

    def clear_line(self):
        """清除当前行"""
        sys.stdout.write("\033[2K\r")
        sys.stdout.flush()

    def save_cursor(self):
        """保存当前光标位置"""
        sys.stdout.write("\033[s")
        sys.stdout.flush()

    def restore_cursor(self):
        """恢复光标位置"""
        sys.stdout.write("\033[u")
        sys.stdout.flush()
        
    def hide_cursor(self):
        """隐藏光标"""
        sys.stdout.write("\033[?25l")
        sys.stdout.flush()
        
    def show_cursor(self):
        """显示光标"""
        sys.stdout.write("\033[?25h")
        sys.stdout.flush()

    # ==================== 文本处理工具 ====================
    
    def truncate(self, text: str, max_width: int = None, suffix: str = "...") -> str:
        """截断文本到指定宽度"""
        if max_width is None:
            max_width = self.CONTENT_WIDTH
        if len(text) <= max_width:
            return text
        return text[:max_width - len(suffix)] + suffix
    
    def wrap_text(self, text: str, width: int = None, indent: int = 0) -> List[str]:
        """将文本按宽度换行，返回行列表"""
        if width is None:
            width = self.CONTENT_WIDTH
        
        lines = []
        indent_str = " " * indent
        effective_width = width - indent
        
        for paragraph in text.split('\n'):
            if not paragraph:
                lines.append("")
                continue
            
            # 简单按宽度切分
            while len(paragraph) > effective_width:
                # 尝试在空格处断行
                break_point = paragraph.rfind(' ', 0, effective_width)
                if break_point == -1:
                    break_point = effective_width
                lines.append(indent_str + paragraph[:break_point])
                paragraph = paragraph[break_point:].lstrip()
            if paragraph:
                lines.append(indent_str + paragraph)
        
        return lines
    
    def center_text(self, text: str, width: int = None, fill_char: str = " ") -> str:
        """居中文本"""
        if width is None:
            width = self.WIDTH
        padding = (width - len(text)) // 2
        if padding < 0:
            return text[:width]
        return fill_char * padding + text + fill_char * padding
    
    def right_align(self, text: str, width: int = None) -> str:
        """右对齐文本"""
        if width is None:
            width = self.WIDTH
        if len(text) >= width:
            return text[:width]
        return " " * (width - len(text)) + text
    
    def draw_line(self, char: str = "─", width: int = None) -> str:
        """绘制水平线"""
        if width is None:
            width = self.WIDTH
        return char * width
    
    def print_at(self, row: int, col: int, text: str):
        """在指定位置打印文本"""
        self.move_cursor(row, col)
        # 确保不超出 80 列
        available = self.WIDTH - col + 1
        if len(text) > available:
            text = text[:available]
        sys.stdout.write(text)
        sys.stdout.flush()
    
    def print_line_at(self, row: int, text: str, align: str = "left"):
        """在指定行打印一整行文本"""
        self.move_cursor(row, 1)
        self.clear_line()
        
        # 截断到 80 列
        if len(text) > self.WIDTH:
            text = self.truncate(text, self.WIDTH)
        
        if align == "center":
            text = self.center_text(text)
        elif align == "right":
            text = self.right_align(text)
        
        sys.stdout.write(text)
        sys.stdout.flush()

    def print_overwrite(self, text: str):
        """覆盖当前行打印"""
        self.clear_line()
        sys.stdout.write(f"\r{text}")
        sys.stdout.flush()

    def show_tool_start(self, tool_name: str, args_str: str):
        """显示工具开始执行"""
        # 计算可用宽度：80 - 2(缩进) - 2(图标+空格) - len(tool_name) - 1(空格)
        max_args_width = self.WIDTH - 5 - len(tool_name)
        if len(args_str) > max_args_width:
            args_str = args_str[:max_args_width - 3] + "..."
        
        # 显示加载中状态：○ tool_name args
        circle = f"{self.COLORS['dim']}○{Style.RESET_ALL}"
        text = f"{circle} {self.COLORS['tool_name']}{tool_name}{Style.RESET_ALL} {self.COLORS['tool_args']}{args_str}{Style.RESET_ALL}"
        self.print_overwrite(text)

    def show_tool_result(self, tool_name: str, display: dict, success: bool = True):
        """显示工具执行结果 - Claude Code 风格
        
        Args:
            tool_name: 工具名称
            display: 显示信息字典 {'line1': str, 'line2': str, 'has_line2': bool, 'is_command': bool}
            success: 是否成功
        """
        self.clear_line()
        
        line1 = display.get('line1', '')
        line2 = display.get('line2', '')
        has_line2 = display.get('has_line2', False)
        is_command = display.get('is_command', False)
        
        # 第一行可用宽度：80 - 2(图标+空格) - len(tool_name) - 1(空格)
        max_line1_width = self.WIDTH - 3 - len(tool_name)
        if len(line1) > max_line1_width:
            line1 = line1[:max_line1_width - 3] + "..."
        
        # 第二行可用宽度：80 - 6(缩进 "    ⎿ ")
        max_line2_width = self.WIDTH - 6
        
        if success:
            circle = f"{self.COLORS['success']}●{Style.RESET_ALL}"
            # run_command 特殊处理：~$ 用红色
            if is_command:
                prompt_style = f"{self.COLORS['error']}~${Style.RESET_ALL}"
                sys.stdout.write(f"\r{circle} {self.COLORS['tool_name']}{tool_name}{Style.RESET_ALL} {prompt_style} {self.COLORS['dim']}{line1}{Style.RESET_ALL}\n")
            else:
                sys.stdout.write(f"\r{circle} {self.COLORS['tool_name']}{tool_name}{Style.RESET_ALL} {self.COLORS['dim']}{line1}{Style.RESET_ALL}\n")
            if has_line2 and line2:
                # 支持多行显示
                sub_lines = line2.split('\n')
                for i, sub_line in enumerate(sub_lines):
                    # 如果行以 │ 开头，保留原样（用于连接线）
                    if sub_line.startswith('│'):
                        if len(sub_line) > max_line2_width:
                            sub_line = sub_line[:max_line2_width - 3] + "..."
                        sys.stdout.write(f"    {self.COLORS['dim']}{sub_line}{Style.RESET_ALL}\n")
                    else:
                        if len(sub_line) > max_line2_width:
                            sub_line = sub_line[:max_line2_width - 3] + "..."
                        sys.stdout.write(f"    {self.COLORS['dim']}⎿ {sub_line}{Style.RESET_ALL}\n")
        else:
            circle = f"{self.COLORS['error']}●{Style.RESET_ALL}"
            sys.stdout.write(f"\r{circle} {self.COLORS['tool_name']}{tool_name}{Style.RESET_ALL}\n")
            error_text = line1 if line1 else "未知错误"
            if len(error_text) > max_line2_width:
                error_text = error_text[:max_line2_width - 3] + "..."
            sys.stdout.write(f"    {self.COLORS['dim']}⎿ {self.COLORS['error']}{error_text}{Style.RESET_ALL}\n")
        sys.stdout.flush()

    def _pad(self, text: str, width: int = 0) -> str:
        return text

    def get_timestamp(self) -> str:
        return datetime.now().strftime("%H:%M")

    def format_message_header(self, role: str, content: Optional[str] = None) -> str:
        """格式化消息头部 - 徽章风格"""
        timestamp = f"{self.COLORS['dim']}{self.get_timestamp()}{Style.RESET_ALL}"
        
        if role == 'user':
            badge = f"{self.COLORS['user_label']} USER {Style.RESET_ALL}"
            return f"\n{badge} "
        elif role == 'assistant':
            badge = f"{self.COLORS['assistant_label']} PAW  {Style.RESET_ALL}"
            return f"\n{badge} "
        elif role == 'system':
            badge = f"{self.COLORS['system_label']} SYS  {Style.RESET_ALL}"
            return f"\n{badge} "
        elif role == 'tool':
            badge = f"{self.COLORS['tool_label']} TOOL {Style.RESET_ALL}"
            return f"{badge} "
        else:
            return f"\n[{role.upper()}]"

    def format_tool_call(self, tool_name: str, args: Dict[str, Any]) -> str:
        """格式化工具调用 - 代码行风格"""
        # 计算参数可用宽度：80 - 4(缩进+图标) - len(tool_name) - 1(空格)
        max_args_width = self.WIDTH - 5 - len(tool_name)
        
        args_str = ""
        if args:
            items = []
            for k, v in args.items():
                v_str = str(v)
                if len(v_str) > 30:
                    v_str = v_str[:27] + "..."
                items.append(f"{k}={v_str}")
            args_str = " ".join(items)
            # 截断参数字符串
            if len(args_str) > max_args_width:
                args_str = args_str[:max_args_width - 3] + "..."
            
        prefix = f"{self.COLORS['dim']}⟳{Style.RESET_ALL}"
        name = f"{self.COLORS['tool_name']}{tool_name}{Style.RESET_ALL}"
        params = f"{self.COLORS['tool_args']}{args_str}{Style.RESET_ALL}"
        
        return f"  {prefix} {name} {params}"

    def format_tool_result(self, tool_name: str, result: str, success: bool = True) -> str:
        """格式化工具结果 - 简洁状态"""
        # 结果最大宽度：80 - 4(缩进+图标)
        max_width = self.WIDTH - 4
        
        if success:
            icon = f"{self.COLORS['success']}✓{Style.RESET_ALL}"
            clean_result = result.strip().replace('\n', ' ↵ ')
            if len(clean_result) > max_width:
                clean_result = clean_result[:max_width - 3] + "..."
            text = f"{self.COLORS['dim']}{clean_result}{Style.RESET_ALL}"
            return f"  {icon} {text}"
        else:
            error_text = result
            if len(error_text) > max_width:
                error_text = error_text[:max_width - 3] + "..."
            icon = f"{self.COLORS['error']}✗{Style.RESET_ALL}"
            return f"  {icon} {self.COLORS['error']}{error_text}{Style.RESET_ALL}"

    def format_status_bar(self, extra_info: Optional[Dict] = None) -> str:
        """极其简约的状态栏，仅作为分割线上的信息"""
        if self.minimal_mode:
            return ""
            
        parts = []
        # 运行时间
        runtime = str(datetime.now() - self.start_time).split('.')[0]
        parts.append(f"time: {runtime}")
        
        if extra_info:
            if 'model' in extra_info:
                parts.append(f"model: {extra_info['model']}")

        if self.performance_data['tool_calls'] > 0:
            parts.append(f"tools: {self.performance_data['tool_calls']}")

        info_str = " · ".join(parts)
        
        # 灰色分割线，中间嵌信息（固定 80 列）
        text_len = len(info_str) + 2
        padding = (self.WIDTH - text_len) // 2
        if padding < 0: padding = 0
        right_padding = self.WIDTH - padding - text_len
        if right_padding < 0: right_padding = 0
        
        bar = f"{self.COLORS['dim']}{'─' * padding} {info_str} {'─' * right_padding}{Style.RESET_ALL}"
        return f"\n{bar}\n"

    def format_separator(self, char: str = '─', length: int = None) -> str:
        """绘制分隔线（默认 80 列）"""
        if length is None:
            length = self.WIDTH
        return f"{self.COLORS['dim']}{char * length}{Style.RESET_ALL}"

    def format_debug_info(self, info: Dict[str, Any]) -> str:
        if self.minimal_mode:
            return ""
        
        lines = [f"\n{self.COLORS['dim']}--- Debug Info ---{Style.RESET_ALL}"]
        for k, v in info.items():
            lines.append(f"{self.COLORS['dim']}{k}: {v}{Style.RESET_ALL}")
        return "\n".join(lines)

    def format_error(self, error: str, context: Optional[str] = None) -> str:
        return f"\n{self.COLORS['error']}Error: {error}{Style.RESET_ALL}"

    def update_performance(self, response_time: float = None, tokens: int = None, tool_call: bool = False, error: bool = False):
        if response_time: self.performance_data['last_response_time'] = response_time
        if tokens: self.performance_data['total_tokens'] += tokens
        if tool_call: self.performance_data['tool_calls'] += 1
        if error: self.performance_data['errors'] += 1

    # ASCII Art Logo
    LOGO = [
        "██████╗    █████╗   ██╗    ██╗",
        "██╔══██╗  ██╔══██╗  ██║ █╗ ██║",
        "██████╔╝  ███████║  ██║███╗██║",
        "██╔═══╝   ██╔══██║  ╚███╔███╔╝",
        "╚═╝       ╚═╝  ╚═╝   ╚══╝╚══╝ ",
    ]
    
    def print_welcome(self):
        """显示 ASCII Art Logo"""
        # 珊瑚橘粉色 (ANSI 256 色: 216 偏暖的珊瑚色)
        logo_color = "\033[38;5;210m"
        reset = Style.RESET_ALL
        
        print()
        for line in self.LOGO:
            # 居中显示每行
            print(f"{logo_color}{self.center_text(line)}{reset}")
        print(f"{self.COLORS['dim']}{self.center_text('Type exit to quit')}{reset}")
        print()

    def print_goodbye(self):
        """极简告别 - 80 列居中显示"""
        runtime = str(datetime.now() - self.start_time).split('.')[0]
        goodbye = f"Session ended. Runtime: {runtime}. Bye."
        print()
        print(f"{self.COLORS['dim']}{self.center_text(goodbye)}{Style.RESET_ALL}")

    # ==================== 输入方法 ====================
    
    def get_user_input(self) -> str:
        """获取用户输入（带提示符）"""
        header = self.format_message_header('user')
        prompt_style = self.COLORS['user_text']
        reset_style = self.COLORS['reset']
        user_input = input(f"{header}{prompt_style}").strip()
        print(reset_style, end='')  # 重置颜色
        return user_input

    def get_input(self, prompt: str) -> str:
        """获取用户输入（自定义提示符）"""
        styled_prompt = f"{self.COLORS['user_text']}{prompt}{self.COLORS['reset']}"
        return input(styled_prompt).strip()

    # ==================== 输出方法 ====================
    
    def print_text(self, text: str, wrap: bool = False):
        """打印普通文本"""
        if wrap and len(text) > self.WIDTH:
            for line in self.wrap_text(text):
                print(line)
        else:
            print(text)

    def print_dim(self, text: str, wrap: bool = False):
        """打印淡色文本"""
        if wrap and len(text) > self.WIDTH:
            for line in self.wrap_text(text):
                print(f"{self.COLORS['dim']}{line}{Style.RESET_ALL}")
        else:
            print(f"{self.COLORS['dim']}{text}{Style.RESET_ALL}")

    def print_system(self, text: str, wrap: bool = False):
        """打印系统消息"""
        if wrap and len(text) > self.WIDTH:
            for line in self.wrap_text(text):
                print(f"{self.COLORS['system']}{line}{Style.RESET_ALL}")
        else:
            print(f"{self.COLORS['system']}{text}{Style.RESET_ALL}")

    def print_error(self, text: str):
        """打印错误消息"""
        # 错误消息截断而不是换行
        if len(text) > self.CONTENT_WIDTH:
            text = self.truncate(text, self.CONTENT_WIDTH)
        print(f"{self.COLORS['error']}{text}{Style.RESET_ALL}")

    def print_success(self, text: str):
        """打印成功消息"""
        if len(text) > self.CONTENT_WIDTH:
            text = self.truncate(text, self.CONTENT_WIDTH)
        print(f"{self.COLORS['success']}{text}{Style.RESET_ALL}")

    def print_assistant(self, text: str, end: str = '\n', flush: bool = False):
        """打印 AI 助手响应（支持流式输出）"""
        # 流式输出不截断，让终端自然换行
        print(f"{self.COLORS['assistant_text']}{text}{Style.RESET_ALL}", end=end, flush=flush)

    def print_reasoning(self, text: str, end: str = '', flush: bool = False):
        """按完整展开样式打印模型推理过程。"""
        print(f"{self.COLORS['dim']}{text}{Style.RESET_ALL}", end=end, flush=flush)

    def show_thinking(self, glyph: str):
        """在单行内刷新思考中的星标，不显示思考正文。"""
        sys.stdout.write(
            f"\033[2K\r{self.COLORS['dim_text']}{glyph} Thinking…{Style.RESET_ALL}"
        )
        sys.stdout.flush()

    def finish_thinking(self, elapsed: float):
        """把思考动画收起为带耗时的完成行。"""
        duration = _format_thinking_duration(elapsed)
        sys.stdout.write(
            f"\033[2K\r{self.COLORS['dim_text']}✻ Thought for {duration}{Style.RESET_ALL}\n"
        )
        sys.stdout.flush()

    def show_retry_wait(self, attempt: int, max_retries: int, remaining: int):
        """在等待重试时显示次数与剩余秒数。"""
        sys.stdout.write(
            f"\033[2K\r{self.COLORS['warning']}↻ 正在重试模型请求（{attempt}/{max_retries}）"
            f" · {remaining}s{Style.RESET_ALL}"
        )
        sys.stdout.flush()

    def show_retry_running(self, attempt: int, max_retries: int):
        """等待结束后，在重试请求进行期间继续显示状态。"""
        sys.stdout.write(
            f"\033[2K\r{self.COLORS['warning']}↻ 正在重试模型请求（{attempt}/{max_retries}）"
            f"…{Style.RESET_ALL}"
        )
        sys.stdout.flush()

    def finish_retry(self, attempt: int, max_retries: int, cancelled: bool = False):
        """把重试行收起为结果行。"""
        if cancelled:
            text = "↻ 模型请求重试已取消"
        else:
            text = f"↻ 已重试模型请求（{attempt}/{max_retries}）"
        sys.stdout.write(
            f"\033[2K\r{self.COLORS['dim_text']}{text}{Style.RESET_ALL}\n"
        )
        sys.stdout.flush()

    def show_reminder_indicator(self, source: str):
        """显示上下文提醒的来源，不展开提醒正文。"""
        print(f"{self.COLORS['dim']}↳ 上下文注入 · {source}{Style.RESET_ALL}")

    # ==================== 对话历史重渲染 ====================
    
    def refresh_conversation_history(self, chunks: List, model: str = None):
        """从对话起始位置重新渲染整个对话历史
        
        用于编辑对话后同步更新主屏幕显示
        
        Args:
            chunks: ChunkManager 的 chunks 列表
            model: 当前模型名称（用于状态栏）
        """
        from chunk_system import ChunkType
        
        # 清屏并重建标题、状态栏和对话历史
        self.clear_screen()
        self.print_welcome()
        self.show_status_bar(model)
        
        # 重新渲染模型对话；系统提示词不展示，提醒只展示来源。
        tool_call_args = {}
        for chunk in chunks:
            if chunk.chunk_type == ChunkType.USER:
                # 用户消息：带 USER 徽章
                header = self.format_message_header('user')
                print(f"{header}{self.COLORS['user_text']}{chunk.content}{Style.RESET_ALL}")
                
            elif chunk.chunk_type == ChunkType.ASSISTANT:
                reasoning = chunk.metadata.get("reasoning")
                if isinstance(reasoning, str) and reasoning:
                    shown_as = chunk.metadata.get("reasoning_display")
                    if shown_as == "full":
                        self.print_reasoning("\n思考: " + reasoning)
                    elif shown_as == "collapsed":
                        seconds = chunk.metadata.get("reasoning_seconds")
                        if isinstance(seconds, (int, float)) and not isinstance(seconds, bool):
                            self.finish_thinking(float(seconds))
                # AI 回复：直接打印内容，无徽章（与流式输出一致）
                if chunk.content:
                    self.print_assistant(
                        chunk.content,
                        end='' if chunk.content.endswith('\n') else '\n',
                    )
                for tool_call in chunk.metadata.get("tool_calls") or []:
                    call_id = tool_call.get("id")
                    if not call_id:
                        continue
                    raw_args = (tool_call.get("function") or {}).get("arguments")
                    try:
                        args = json.loads(raw_args) if isinstance(raw_args, str) else raw_args
                    except (TypeError, ValueError):
                        args = {}
                    tool_call_args[call_id] = args if isinstance(args, dict) else {}
                
            elif chunk.chunk_type == ChunkType.TOOL_CALL:
                # 工具调用
                content = chunk.content
                if ':' in content:
                    tool_name = content.split(':')[0].strip()
                else:
                    tool_name = content[:30] if len(content) > 30 else content
                circle = f"{self.COLORS['success']}●{Style.RESET_ALL}"
                print(f"{circle} {self.COLORS['tool_name']}{tool_name}{Style.RESET_ALL}")
                
            elif chunk.chunk_type == ChunkType.TOOL_RESULT:
                # 工具结果：使用与运行中相同的展示格式
                tool_name = chunk.metadata.get("name") or "tool"
                success = not chunk.content.startswith("错误: ")
                if success:
                    args = tool_call_args.get(chunk.metadata.get("tool_call_id"), {})
                    display = format_tool_display(tool_name, chunk.content, args)
                else:
                    error = chunk.content[len("错误: "):]
                    display = {'line1': error, 'line2': '', 'has_line2': False}
                self.show_tool_result(tool_name, display, success=success)

            elif chunk.chunk_type == ChunkType.COMPACT:
                print(
                    f"\n{self.COLORS['dim']}──────── 上下文压缩摘要 ────────{Style.RESET_ALL}\n"
                    f"{self.COLORS['assistant_text']}{chunk.content}{Style.RESET_ALL}"
                )

            elif chunk.chunk_type == ChunkType.REMINDER:
                source = chunk.metadata.get("source") or "reminder"
                self.show_reminder_indicator(source)

    # ==================== 模型选择界面 ====================
    def show_model_list(self, models: List[str]):
        """显示可用模型列表"""
        self.print_dim(f"可用模型 ({len(models)}):")
        # 计算模型名最大宽度：80 - 5(缩进+序号+点+空格)
        max_model_width = self.WIDTH - 6
        for i, model in enumerate(models, 1):
            if len(model) > max_model_width:
                model = self.truncate(model, max_model_width)
            self.print_dim(f"  {i}. {model}")

    def get_model_choice(self, prompt: str = "Select model (number or Enter for first): ") -> str:
        """获取用户的模型选择"""
        return self.get_input(prompt)

    def show_model_input_prompt(self):
        """提示用户手动输入模型名称"""
        self.print_system("无法自动检测模型，请手动输入模型名称")

    def show_model_selected(self, model: str):
        """显示已选择的模型"""
        self.print_system(f"已切换到模型: {model}")

    # ==================== 状态栏 ====================
    
    def show_status_bar(self, model: str = None):
        """显示状态栏"""
        extra_info = {}
        if model:
            extra_info['model'] = model
        print(self.format_status_bar(extra_info))

    # ==================== 命令帮助 ====================
    
    def show_command_help(self, help_text: str):
        """显示命令帮助"""
        self.print_dim(help_text)

    def show_context_usage(self, usage):
        """显示当前上下文的分类 token 估算。"""
        dim = self.COLORS['dim']
        reset = Style.RESET_ALL
        label_width = 16
        bar_width = 20
        budget = usage.budget
        used = _format_token_count(usage.total)
        limit = _format_token_count(budget)

        print()
        print(f"  {Style.BRIGHT}上下文用量{reset}")
        print(f"  {dim}{'─' * self.CONTENT_WIDTH}{reset}")
        print(f"  {usage.model} · {used} / {limit} tokens ({usage.percent:.1f}%)")
        print()
        print(f"  {dim}按类别估算：{reset}")
        for category in usage.categories:
            label = _pad_display(category.label, label_width)
            ratio = (
                min(max(category.tokens / budget, 0.0), 1.0)
                if budget > 0
                else 0.0
            )
            filled = round(ratio * bar_width)
            if category.tokens > 0 and filled == 0:
                filled = 1
            filled = min(filled, bar_width)
            bar = (
                f"{Fore.CYAN}{'█' * filled}{reset}"
                f"{dim}{'░' * (bar_width - filled)}{reset}"
            )
            tokens = _format_token_count(category.tokens)
            percent = category.tokens / budget * 100 if budget > 0 else 0.0
            print(
                f"  {label} {bar}  {tokens:>7}  ({percent:.1f}%)"
            )
        print(f"  {dim}{'─' * self.CONTENT_WIDTH}{reset}")
        free_percent = usage.free / budget * 100 if budget > 0 else 0.0
        blank_bar = " " * bar_width
        print(
            f"  {_pad_display('已用总计', label_width)} "
            f"{blank_bar}  {used:>7}  ({usage.percent:.1f}%)"
        )
        print(
            f"  {_pad_display('剩余空间', label_width)} "
            f"{blank_bar}  {_format_token_count(usage.free):>7}  "
            f"({free_percent:.1f}%)"
        )
        if usage.total > budget:
            over = _format_token_count(usage.total - budget)
            print(f"  {Fore.YELLOW}已超出预算 {over}{reset}")
        print()
        if usage.calibration_samples:
            basis = f"已按服务端 usage 校准（{usage.calibration_samples} 次样本）"
        else:
            basis = "尚未收到服务端 usage，使用未校准估算"
        print(f"  {dim}估算口径：本地 token 估算，{basis}{reset}")
        print()

    # ==================== 调试信息 ====================
    
    def show_debug(self, title: str, content: str):
        """显示调试信息"""
        # 标题行居中
        header = f"--- {title} ---"
        self.print_dim(f"\n{self.center_text(header)}")
        # 内容自动换行
        self.print_dim(content, wrap=True)

    def show_chunks_debug(self, chunks_info: str):
        """显示 chunks 调试信息"""
        # 按行处理，每行截断到 80 列
        for line in chunks_info.split('\n'):
            if len(line) > self.WIDTH:
                line = self.truncate(line, self.WIDTH)
            print(line)

    def show_messages_debug(self, messages: List[Dict]):
        """显示消息历史调试信息"""
        self.print_dim(f"\n{self.draw_line()}")
        self.print_dim(f"消息历史 ({len(messages)} 条):")
        
        # 内容截断宽度
        content_max = self.CONTENT_WIDTH - 15  # 留出前缀空间
        
        for i, msg in enumerate(messages):
            role = msg.get("role", "unknown")
            content = msg.get("content", "")
            tool_calls = msg.get("tool_calls")
            
            # 截断内容
            if len(content) > content_max:
                content = content[:content_max - 3] + "..."
            
            if role == "system":
                self.print_dim(f"\n[{i}] SYSTEM: {content}")
            elif role == "user":
                print(f"\n{self.COLORS['user_text']}[{i}] USER: {content}{Style.RESET_ALL}")
            elif role == "assistant":
                print(f"\n{self.COLORS['assistant_text']}[{i}] ASSISTANT: {content or '[no content]'}{Style.RESET_ALL}")
                if tool_calls:
                    print(f"{self.COLORS['tool_name']}    tool_calls: {len(tool_calls)} 个{Style.RESET_ALL}")
            elif role == "tool":
                name = msg.get("name", "unknown")
                self.print_dim(f"\n[{i}] TOOL ({name}): {content}")
        
        self.print_dim(self.draw_line())

    # ==================== 对话编辑界面 ====================
    
    def show_chunk_editor(self, chunks: List[tuple], current_index: int = 0) -> tuple:
        """显示语块编辑器界面（实时按键响应）
        
        Args:
            chunks: [(real_index, chunk), ...] 可编辑的语块列表
            current_index: 当前选中的索引（在 chunks 列表中的位置）
            
        Returns:
            (action, real_index, new_content)
            action: 'edit', 'delete', 'delete_from', 'quit', 'view'
            real_index: 在 chunk_manager.chunks 中的真实索引
            new_content: 编辑后的新内容（仅 action='edit' 时有效）
        """
        from chunk_system import ChunkType
        
        # 类型标签映射
        type_labels = {
            ChunkType.USER: ('USER', self.COLORS['user_text']),
            ChunkType.ASSISTANT: ('PAW ', self.COLORS['assistant_text']),
            ChunkType.TOOL_CALL: ('CALL', self.COLORS['tool_name']),
            ChunkType.TOOL_RESULT: ('TOOL', self.COLORS['dim']),
            ChunkType.COMPACT: ('SUM ', Fore.CYAN),
            ChunkType.REMINDER: ('NOTE', Fore.CYAN),
            ChunkType.SHELL: ('TERM', Fore.MAGENTA),
            ChunkType.THOUGHT: ('MIND', Fore.CYAN),
        }
        
        self.enter_alternate_screen()  # 进入备用屏幕
        self.hide_cursor()  # 隐藏光标，更清爽
        
        try:
            while True:
                # 清屏并显示标题（在备用屏幕内）
                self.clear_screen()
                print()
                title = "═══════════════════ 对话编辑器 ═══════════════════"
                print(f"{self.COLORS['dim']}{self.center_text(title)}{Style.RESET_ALL}")
                print()
                
                # 显示操作提示
                hint = "↑↓ 选择  │  E 编辑  │  D 删除  │  R 回滚  │  V 查看  │  Q/Esc 退出"
                print(f"{self.COLORS['dim']}{self.center_text(hint)}{Style.RESET_ALL}")
                print(f"{self.COLORS['dim']}{self.draw_line('─')}{Style.RESET_ALL}")
                print()
                
                # 显示语块列表
                if not chunks:
                    print(f"{self.COLORS['dim']}  (没有可编辑的语块){Style.RESET_ALL}")
                else:
                    # 计算显示范围（滚动窗口）
                    max_visible = 12
                    start_idx = max(0, current_index - max_visible // 2)
                    end_idx = min(len(chunks), start_idx + max_visible)
                    if end_idx - start_idx < max_visible:
                        start_idx = max(0, end_idx - max_visible)
                    
                    # 显示滚动指示
                    if start_idx > 0:
                        print(f"{self.COLORS['dim']}  ↑ 还有 {start_idx} 条...{Style.RESET_ALL}")
                    
                    for i in range(start_idx, end_idx):
                        real_idx, chunk = chunks[i]
                        is_selected = (i == current_index)
                        
                        # 获取类型标签和颜色
                        label, color = type_labels.get(chunk.chunk_type, ('????', self.COLORS['dim']))
                        
                        # 获取预览内容
                        preview = chunk.content.replace('\n', ' ').strip()
                        # 计算可用宽度
                        max_preview = self.WIDTH - 15
                        if len(preview) > max_preview:
                            preview = preview[:max_preview - 3] + "..."
                        
                        # 选中标记
                        if is_selected:
                            marker = f"{Fore.CYAN}›{Style.RESET_ALL}"
                            line = f" {marker} {self.COLORS['bright']}{i:2d}{Style.RESET_ALL} {color}[{label}]{Style.RESET_ALL} {self.COLORS['bright']}{preview}{Style.RESET_ALL}"
                        else:
                            line = f"   {self.COLORS['dim']}{i:2d}{Style.RESET_ALL} {color}[{label}]{Style.RESET_ALL} {self.COLORS['dim']}{preview}{Style.RESET_ALL}"
                        
                        print(line)
                    
                    # 显示滚动指示
                    if end_idx < len(chunks):
                        print(f"{self.COLORS['dim']}  ↓ 还有 {len(chunks) - end_idx} 条...{Style.RESET_ALL}")
                
                print()
                print(f"{self.COLORS['dim']}{self.draw_line('─')}{Style.RESET_ALL}")
                
                # 显示当前选中项的详细信息
                if chunks and 0 <= current_index < len(chunks):
                    real_idx, chunk = chunks[current_index]
                    label, color = type_labels.get(chunk.chunk_type, ('????', self.COLORS['dim']))
                    print(f"\n{color}[{label}]{Style.RESET_ALL} #{real_idx} | {chunk.tokens} tokens | {chunk.timestamp.strftime('%H:%M:%S')}")
                    
                    # 显示内容预览（最多3行）
                    lines = chunk.content.split('\n')[:3]
                    for line in lines:
                        if len(line) > self.CONTENT_WIDTH:
                            line = line[:self.CONTENT_WIDTH - 3] + "..."
                        print(f"  {self.COLORS['dim']}{line}{Style.RESET_ALL}")
                    if len(chunk.content.split('\n')) > 3:
                        print(f"  {self.COLORS['dim']}... (共 {len(chunk.content.split(chr(10)))} 行){Style.RESET_ALL}")
                
                # 实时获取按键
                try:
                    key = self._get_key()
                    
                    if not chunks:
                        if key in ['q', 'Q', 'ESC', 'ENTER']:
                            return ('quit', -1, None)
                        continue
                    
                    real_idx, chunk = chunks[current_index]
                    label, _ = type_labels.get(chunk.chunk_type, ('????', self.COLORS['dim']))
                    
                    # 方向键导航
                    if key == 'UP' and current_index > 0:
                        current_index -= 1
                    elif key == 'DOWN' and current_index < len(chunks) - 1:
                        current_index += 1
                    elif key == 'PAGEUP':
                        current_index = max(0, current_index - 5)
                    elif key == 'PAGEDOWN':
                        current_index = min(len(chunks) - 1, current_index + 5)
                    elif key == 'HOME':
                        current_index = 0
                    elif key == 'END':
                        current_index = len(chunks) - 1
                    
                    # 编辑
                    elif key in ['e', 'E', 'ENTER']:
                        self.show_cursor()
                        new_content = self._show_chunk_edit_dialog(chunk)
                        self.hide_cursor()
                        if new_content is not None:
                            return ('edit', real_idx, new_content)
                    
                    # 删除
                    elif key in ['d', 'D', 'DELETE']:
                        self.show_cursor()
                        if self._confirm_action(f"确定删除这条 [{label}] 消息吗？"):
                            return ('delete', real_idx, None)
                        self.hide_cursor()
                    
                    # 回滚
                    elif key in ['r', 'R']:
                        self.show_cursor()
                        if self._confirm_action(f"确定回滚到此处吗？将删除此条及之后的所有消息。"):
                            return ('delete_from', real_idx, None)
                        self.hide_cursor()
                    
                    # 查看完整内容
                    elif key in ['v', 'V']:
                        self.show_cursor()
                        self._show_chunk_full_content(chunk)
                        self.hide_cursor()
                    
                    # 退出
                    elif key in ['q', 'Q', 'ESC']:
                        return ('quit', -1, None)
                        
                except KeyboardInterrupt:
                    return ('quit', -1, None)
        
        finally:
            self.show_cursor()  # 确保退出时恢复光标
            self.leave_alternate_screen()  # 返回主屏幕
        
        return ('quit', -1, None)
    
    def _show_chunk_edit_dialog(self, chunk) -> Optional[str]:
        """显示语块编辑对话框
        
        Returns:
            编辑后的新内容，如果取消则返回 None
        """
        # 注意：此时已经在备用屏幕中，只需清屏
        self.clear_screen()
        print()
        print(f"{self.COLORS['dim']}═══════════════════ 编辑内容 ═══════════════════{Style.RESET_ALL}")
        print()
        print(f"{self.COLORS['dim']}当前内容:{Style.RESET_ALL}")
        print(f"{self.COLORS['dim']}{self.draw_line('─')}{Style.RESET_ALL}")
        
        # 显示当前内容
        for line in chunk.content.split('\n'):
            print(f"  {line}")
        
        print(f"{self.COLORS['dim']}{self.draw_line('─')}{Style.RESET_ALL}")
        print()
        print(f"{self.COLORS['dim']}输入新内容（输入空行结束，输入 /cancel 取消）:{Style.RESET_ALL}")
        print()
        
        # 多行输入
        lines = []
        try:
            while True:
                line = input(f"{self.COLORS['user_text']}> {Style.RESET_ALL}")
                if line == '/cancel':
                    return None
                if line == '' and lines:
                    # 空行结束输入
                    break
                lines.append(line)
        except KeyboardInterrupt:
            return None
        
        if not lines:
            return None
        
        return '\n'.join(lines)
    
    def _show_chunk_full_content(self, chunk):
        """显示语块的完整内容"""
        # 注意：此时已经在备用屏幕中，只需清屏
        self.clear_screen()
        print()
        print(f"{self.COLORS['dim']}═══════════════════ 完整内容 ═══════════════════{Style.RESET_ALL}")
        print()
        print(f"{self.COLORS['dim']}类型: {chunk.chunk_type.value} | Tokens: {chunk.tokens} | 时间: {chunk.timestamp.strftime('%H:%M:%S')}{Style.RESET_ALL}")
        print(f"{self.COLORS['dim']}{self.draw_line('─')}{Style.RESET_ALL}")
        print()
        
        # 显示完整内容
        print(chunk.content)
        
        print()
        print(f"{self.COLORS['dim']}{self.draw_line('─')}{Style.RESET_ALL}")
        print(f"{self.COLORS['dim']}按任意键返回...{Style.RESET_ALL}", end='', flush=True)
        self._get_key()  # 任意键返回
    
    def _confirm_action(self, message: str) -> bool:
        """确认操作（实时按键）
        
        Returns:
            用户是否确认
        """
        print()
        print(f"{self.COLORS['warning']}{message} (y/N): {Style.RESET_ALL}", end='', flush=True)
        key = self._get_key()
        print()  # 换行
        return key.lower() in ['y', '是']
    
    def _get_key(self) -> str:
        """获取单个按键（实时响应，无需回车）
        
        Returns:
            按键字符，特殊键返回特定字符串：
            - 'UP', 'DOWN', 'LEFT', 'RIGHT' 方向键
            - 'ENTER' 回车键
            - 'ESC' 退出键
            - 'BACKSPACE' 退格键
        """
        if sys.platform == "win32":
            # Windows 使用 msvcrt
            key = msvcrt.getch()
            
            # 处理特殊键（方向键等以 0xe0 或 0x00 开头）
            if key in (b'\xe0', b'\x00'):
                key2 = msvcrt.getch()
                key_map = {
                    b'H': 'UP',
                    b'P': 'DOWN',
                    b'K': 'LEFT',
                    b'M': 'RIGHT',
                    b'S': 'DELETE',
                    b'G': 'HOME',
                    b'O': 'END',
                    b'I': 'PAGEUP',
                    b'Q': 'PAGEDOWN',
                }
                return key_map.get(key2, '')
            
            # 处理普通键
            if key == b'\r':
                return 'ENTER'
            elif key == b'\x1b':
                return 'ESC'
            elif key == b'\x08':
                return 'BACKSPACE'
            elif key == b'\x03':  # Ctrl+C
                raise KeyboardInterrupt
            else:
                try:
                    return key.decode('utf-8')
                except:
                    return ''
        else:
            # Unix/Linux 使用 termios
            fd = sys.stdin.fileno()
            old_settings = termios.tcgetattr(fd)
            try:
                tty.setraw(fd)
                key = sys.stdin.read(1)
                
                # 处理 ESC 序列（方向键等）
                if key == '\x1b':
                    key2 = sys.stdin.read(1)
                    if key2 == '[':
                        key3 = sys.stdin.read(1)
                        key_map = {
                            'A': 'UP',
                            'B': 'DOWN',
                            'C': 'RIGHT',
                            'D': 'LEFT',
                            '3': 'DELETE',  # 需要再读一个 ~
                            '5': 'PAGEUP',
                            '6': 'PAGEDOWN',
                        }
                        if key3 in ['3', '5', '6']:
                            sys.stdin.read(1)  # 读取 ~
                        return key_map.get(key3, 'ESC')
                    return 'ESC'
                elif key == '\r' or key == '\n':
                    return 'ENTER'
                elif key == '\x7f':
                    return 'BACKSPACE'
                elif key == '\x03':  # Ctrl+C
                    raise KeyboardInterrupt
                else:
                    return key
            finally:
                termios.tcsetattr(fd, termios.TCSADRAIN, old_settings)
    
    def show_edit_result(self, action: str, success: bool, detail: str = ""):
        """显示编辑结果"""
        if success:
            action_names = {
                'edit': '编辑',
                'delete': '删除',
                'delete_from': '回滚'
            }
            action_name = action_names.get(action, action)
            self.print_success(f"✓ {action_name}成功 {detail}")
        else:
            self.print_error(f"✗ 操作失败 {detail}")
