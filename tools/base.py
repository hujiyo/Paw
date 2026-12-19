"""
基础工具模块 - 提供最小化的原子级工具集
遵循 MCP (Model Context Protocol) 标准
"""
import os
import subprocess
import shutil
import yaml
import glob as globlib
import re
import hashlib
import json
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, Union
import time
import sys
from .terminal import TerminalManager


_SKILL_SCRIPT_SUFFIXES = (".py", ".sh", ".bat", ".ps1", ".js")
_SKILL_SCRIPT_INTERPRETERS = {
    ".ps1": ("pwsh", "powershell"),
    ".sh": ("bash",),
    ".bat": ("cmd.exe", "cmd"),
    ".js": ("node",),
}

_READ_MAX_LINES = 2000
_READ_MAX_CHARS = 80_000
_GLOB_MAX_RESULTS = 100
_GREP_MAX_MATCHES = 250
_GREP_MAX_LINE_BYTES = 2000
_GREP_RAW_OUTPUT_MAX_BYTES = 20_000_000


def _ripgrep_executable() -> Optional[str]:
    """优先使用随 Python 环境安装的 rg，其次使用 PATH 中的 rg。"""
    if sys.executable:
        sibling = Path(sys.executable).parent / ("rg.exe" if os.name == "nt" else "rg")
        if sibling.is_file() and (os.name == "nt" or os.access(sibling, os.X_OK)):
            return str(sibling)
    return shutil.which("rg")


def _preview_grep_line(line: str) -> str:
    raw = line.encode("utf-8")
    if len(raw) <= _GREP_MAX_LINE_BYTES:
        return line
    kept = raw[:_GREP_MAX_LINE_BYTES].decode("utf-8", errors="ignore")
    return kept + " (line truncated)"


def _normalize_newlines(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _skills_root() -> Path:
    """当前用户的技能目录：~/.paw/skills。每次调用按当前 HOME/USERPROFILE 解析。"""
    return (Path.home() / ".paw" / "skills").resolve()


def _parse_skill_frontmatter(content: str) -> Tuple[Dict[str, Any], str]:
    """解析 SKILL.md 开头的 YAML frontmatter，返回 (metadata, body)。"""
    lines = content.splitlines()
    start = next((i for i, line in enumerate(lines) if line.strip()), None)
    if start is None:
        return {}, ""
    if lines[start].strip() != "---":
        return {}, content.strip()
    end = next(
        (i for i in range(start + 1, len(lines)) if lines[i].strip() == "---"),
        None,
    )
    if end is None:
        raise ValueError("YAML frontmatter 缺少结束标记 '---'")
    raw = "\n".join(lines[start + 1:end])
    if raw.strip():
        try:
            metadata = yaml.safe_load(raw)
        except yaml.YAMLError as exc:
            raise ValueError(f"YAML frontmatter 解析失败: {exc}") from exc
    else:
        metadata = {}
    if metadata is None:
        metadata = {}
    if not isinstance(metadata, dict):
        raise ValueError("YAML frontmatter 必须是键值映射")
    body = "\n".join(lines[end + 1:]).strip()
    return metadata, body


def _find_executable(candidates: Tuple[str, ...]) -> Optional[str]:
    for candidate in candidates:
        path = shutil.which(candidate)
        if path:
            return path
    return None


class BaseTools:
    """基础工具类 - 仅包含 3-5 个核心原子操作"""
    
    def __init__(self, sandbox_dir: str, config: Optional[dict] = None):
        """初始化工具集
        
        Args:
            sandbox_dir: 沙盒目录路径（必需）
            config: 终端配置
        """
        if not sandbox_dir:
            raise ValueError("sandbox_dir 是必需参数，请指定工作目录")
        
        self._sandbox_dir = Path(sandbox_dir).resolve()
        
        # 确保沙盒目录存在
        self._sandbox_dir.mkdir(parents=True, exist_ok=True)
        
        self.script_timeout = 30  # 默认脚本执行超时时间（秒）
        self.tool_timeout = float(
            ((config or {}).get("tool_execution") or {}).get("timeout", 30.0)
        )
        
        # 创建终端会话管理器，传递终端配置
        terminal_config = config.get('terminal', {}) if config else {}
        # 命令的工作目录由 getter 在调用时读取，目录切换不影响已运行会话
        self.terminal = TerminalManager(lambda: self._sandbox_dir, terminal_config)

    @property
    def sandbox_dir(self) -> Path:
        """当前沙盒目录。"""
        return self._sandbox_dir

    @sandbox_dir.setter
    def sandbox_dir(self, value) -> None:
        """切换沙盒目录，并关闭仍使用旧工作目录的终端会话。"""
        if not value:
            raise ValueError("sandbox_dir 是必需参数，请指定工作目录")
        new_dir = Path(value).resolve()
        new_dir.mkdir(parents=True, exist_ok=True)
        if new_dir == self._sandbox_dir:
            return
        self.terminal.close()
        self._sandbox_dir = new_dir
    
    def _get_desktop_path(self) -> Path:
        """获取真实的桌面路径（使用环境变量）"""
        # Windows: 使用 USERPROFILE 环境变量
        if os.name == 'nt':
            # 优先使用注册表中的桌面路径
            try:
                import winreg
                key = winreg.OpenKey(
                    winreg.HKEY_CURRENT_USER,
                    r"Software\Microsoft\Windows\CurrentVersion\Explorer\Shell Folders"
                )
                desktop_path, _ = winreg.QueryValueEx(key, "Desktop")
                winreg.CloseKey(key)
                return Path(desktop_path)
            except:
                pass
            
            # 备用方案：使用 USERPROFILE
            userprofile = os.getenv('USERPROFILE')
            if userprofile:
                return Path(userprofile) / "Desktop"
        
        # Linux/Mac: 使用 HOME
        home = os.getenv('HOME')
        if home:
            # 尝试 XDG 标准
            xdg_desktop = os.getenv('XDG_DESKTOP_DIR')
            if xdg_desktop:
                return Path(xdg_desktop)
            return Path(home) / "Desktop"
        
        # 最后的备用方案
        return Path.home() / "Desktop"
    
    def _display_path(self, path: Path) -> str:
        """展示相对于工作目录的路径。"""
        try:
            return path.relative_to(self.sandbox_dir).as_posix() or "."
        except ValueError:
            return str(path)

    def _read_text_file(self, path: Path) -> Tuple[str, str, bool]:
        """读取 UTF-8 文本，返回统一换行为 \\n 的文本、原换行符和 BOM 状态。"""
        raw = path.read_bytes()
        has_bom = raw.startswith(b"\xef\xbb\xbf")
        try:
            text = raw.decode("utf-8-sig" if has_bom else "utf-8")
        except UnicodeDecodeError as exc:
            raise ValueError(
                f"{self._display_path(path)} is not valid UTF-8 text; use the terminal to inspect or convert it"
            ) from exc
        newline = "\r\n" if "\r\n" in text else "\n"
        return _normalize_newlines(text), newline, has_bom

    def _encode_text(self, text: str, newline: str, has_bom: bool) -> bytes:
        normalized = _normalize_newlines(text)
        if newline != "\n":
            normalized = normalized.replace("\n", newline)
        data = normalized.encode("utf-8")
        return (b"\xef\xbb\xbf" + data) if has_bom else data

    def read_file(self, file_path: str, offset: int = None, limit: int = None) -> str:
        """读取工作区内的 UTF-8 文本文件，返回带行号的内容。"""
        try:
            resolved_path = self._resolve_path(file_path)
        except ValueError as exc:
            return f"Error: {exc}"
        if not resolved_path.is_file():
            return f"Error: File not found: {file_path}"

        try:
            text, _newline, _has_bom = self._read_text_file(resolved_path)
        except (OSError, ValueError) as exc:
            return f"Error: {exc}"

        if offset is not None and (isinstance(offset, bool) or not isinstance(offset, int)):
            return "Error: offset must be a positive integer"
        if limit is not None and (isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0):
            return "Error: limit must be a positive integer"

        lines = text.splitlines()
        total_lines = len(lines)
        start_line = offset if offset is not None else 1
        if total_lines == 0:
            if start_line != 1:
                return f"Error: offset {start_line} is beyond the end of the file (0 lines)"
            return f"(empty file: {self._display_path(resolved_path)})"
        if start_line < 1:
            return "Error: offset must be a positive integer"
        if start_line > total_lines:
            return f"Error: offset {start_line} is beyond the end of the file ({total_lines} lines)"

        start_index = start_line - 1
        requested_end = total_lines if limit is None else min(total_lines, start_index + limit)
        shown_end = min(requested_end, start_index + _READ_MAX_LINES)
        numbered = "\n".join(
            f"{number:>4}→{lines[number - 1]}"
            for number in range(start_index + 1, shown_end + 1)
        )
        truncated = shown_end < requested_end
        if len(numbered) > _READ_MAX_CHARS:
            cut = numbered.rfind("\n", 0, _READ_MAX_CHARS)
            if cut <= 0:
                cut = _READ_MAX_CHARS
            numbered = numbered[:cut] + "…"
            truncated = True

        if truncated:
            numbered += (
                f"\n\n[PARTIAL view: output truncated; file has {total_lines} lines. "
                "Use offset and limit with read_file to read more.]"
            )
        elif shown_end < total_lines:
            numbered += (
                f"\n\n[Read lines {start_line}-{shown_end} of {total_lines}. "
                f"Use offset={shown_end + 1} to continue.]"
            )
        return numbered
    
    def create_file(self, file_path: str, content: str) -> str:
        """新建文件；目标路径已存在时失败。"""
        if not isinstance(content, str):
            return "Error: content must be a string"
        try:
            resolved_path = self._resolve_path(file_path)
        except ValueError as exc:
            return f"Error: {exc}"

        if resolved_path.exists() or resolved_path.is_symlink():
            return f"Error: File already exists: {file_path}"

        try:
            resolved_path.parent.mkdir(parents=True, exist_ok=True)
            raw = content.encode("utf-8")
            with open(resolved_path, "xb") as handle:
                handle.write(raw)
        except FileExistsError:
            return f"Error: File already exists: {file_path}"
        except (OSError, ValueError) as exc:
            return f"Error: {exc}"

        return (
            f"Success: Created {self._display_path(resolved_path)} "
            f"({len(raw)} bytes)"
        )

    def edit_file(
        self,
        file_path: str,
        old_string: str,
        new_string: str,
        replace_all: bool = False,
    ) -> str:
        """在文件中做精确字符串替换。"""
        if not isinstance(old_string, str) or not old_string:
            return "Error: old_string must be a non-empty string"
        if not isinstance(new_string, str):
            return "Error: new_string must be a string"
        old_text = _normalize_newlines(old_string)
        new_text = _normalize_newlines(new_string)
        if old_text == new_text:
            return "Error: old_string and new_string must be different"
        try:
            resolved_path = self._resolve_path(file_path)
        except ValueError as exc:
            return f"Error: {exc}"
        if not resolved_path.is_file():
            return f"Error: File not found: {file_path}"

        try:
            text, newline, has_bom = self._read_text_file(resolved_path)
        except (OSError, ValueError) as exc:
            return f"Error: {exc}"

        occurrences = text.count(old_text)
        if occurrences == 0:
            return "Error: old_string not found"
        if occurrences > 1 and not replace_all:
            return f"Error: old_string matched {occurrences} times"
        if replace_all:
            updated = text.replace(old_text, new_text)
            replaced_count = occurrences
        else:
            updated = text.replace(old_text, new_text, 1)
            replaced_count = 1

        raw = self._encode_text(updated, newline, has_bom)
        try:
            resolved_path.write_bytes(raw)
        except OSError as exc:
            return f"Error: {exc}"
        return (
            f"Success: Replaced {replaced_count} occurrence(s) in "
            f"{self._display_path(resolved_path)}"
        )

    def glob(self, pattern: str, path: str = ".") -> str:
        """在工作区内按 glob 模式查找文件和目录。"""
        if not isinstance(pattern, str) or not pattern.strip():
            return "Error: pattern must be a non-empty string"
        try:
            base = self._resolve_path(path or ".")
        except ValueError as exc:
            return f"Error: {exc}"
        if not base.is_dir():
            return f"Error: Search path is not a directory: {path}"

        try:
            candidates = globlib.iglob(
                pattern, root_dir=str(base), recursive=True, include_hidden=False
            )
            matches = []
            for relative in candidates:
                full = (base / relative).resolve()
                try:
                    full.relative_to(self.sandbox_dir)
                except ValueError:
                    continue
                display = full.relative_to(self.sandbox_dir).as_posix()
                if full.is_dir():
                    display += "/"
                matches.append((display, full.stat().st_mtime_ns))
        except OSError as exc:
            return f"Error: {exc}"

        # Newest first; equal mtimes fall back to path order so output is stable.
        unique = {display: mtime for display, mtime in matches}
        ordered = sorted(unique.items(), key=lambda item: (-item[1], item[0]))
        if not ordered:
            return f"No matches found for pattern '{pattern}' under {self._display_path(base)}"
        truncated = len(ordered) > _GLOB_MAX_RESULTS
        if truncated:
            ordered = ordered[:_GLOB_MAX_RESULTS]
        result = "\n".join(display for display, _ in ordered)
        if truncated:
            result += (
                f"\n[Results truncated: showing the {_GLOB_MAX_RESULTS} most recently "
                "modified matches. Narrow the pattern or path.]"
            )
        return result

    def run_command(
        self,
        command: str,
        workdir: str = None,
        yield_time_ms: int = None,
        max_output_tokens: int = None,
        tty: bool = False,
    ) -> str:
        """执行 shell 命令；tty=True 时在伪终端中运行并支持后续交互。"""
        return self.terminal.run_command(
            command,
            workdir=workdir,
            yield_time_ms=yield_time_ms,
            max_output_tokens=max_output_tokens,
            tty=tty,
        )

    def write_stdin(
        self,
        session_id: int,
        chars: str = "",
        yield_time_ms: int = None,
        max_output_tokens: int = None,
    ) -> str:
        """继续已有终端会话：空 chars 等待新输出，非空 chars 写入标准输入。"""
        return self.terminal.write_stdin(
            session_id,
            chars=chars,
            yield_time_ms=yield_time_ms,
            max_output_tokens=max_output_tokens,
        )

    def interrupt_command(self, session_id: int) -> str:
        """停止指定终端会话的命令。"""
        return self.terminal.interrupt_command(session_id)

    def get_terminal_status(self) -> Dict[str, Any]:
        """返回当前终端会话和默认工作目录。"""
        return {
            "active_session_ids": self.terminal.active_session_ids,
            "working_directory": str(self.sandbox_dir),
        }

    def _grep_display_path(self, raw_path: str) -> str:
        try:
            resolved = Path(raw_path)
            if not resolved.is_absolute():
                resolved = self.sandbox_dir / resolved
            return resolved.resolve().relative_to(self.sandbox_dir).as_posix()
        except (OSError, ValueError):
            return Path(raw_path).as_posix()

    @staticmethod
    def _format_grep_matches(matches: List[Tuple[str, int, str]]) -> str:
        groups = {}
        for display_path, line_number, line in matches:
            groups.setdefault(display_path, []).append((line_number, line))
        sections = []
        for display_path, entries in groups.items():
            lines = "\n".join(
                f"Line {line_number}: {line}" for line_number, line in entries
            )
            sections.append(f"{display_path}\n{lines}")
        return "\n\n".join(sections)

    def _save_grep_spill(self, content: str) -> Optional[str]:
        digest = hashlib.sha256(content.encode("utf-8")).hexdigest()[:16]
        target = self.sandbox_dir / ".paw" / "spill" / f"grep-{digest}.txt"
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
        except OSError:
            return None
        return target.relative_to(self.sandbox_dir).as_posix()

    def grep(
        self,
        pattern: str,
        path: Optional[str] = None,
        include: Optional[str] = None,
    ) -> str:
        """用 ripgrep 搜索内容，按文件分组返回匹配行。"""
        if not isinstance(pattern, str) or pattern == "":
            return "Error: pattern must be a non-empty string"
        if path is not None:
            if not isinstance(path, str) or not path.strip():
                return "Error: path must be a non-empty string when given"
            try:
                target = self._resolve_path(path)
            except ValueError as exc:
                return f"Error: {exc}"
            if not target.exists():
                return f"Error: Search path does not exist: {path}"
            relative_target = target.relative_to(self.sandbox_dir).as_posix()
        else:
            relative_target = None

        if include == "":
            include = None
        if include is not None:
            if not isinstance(include, str):
                return "Error: include must be a single glob string"
            if not include.strip():
                return "Error: include must be a non-empty glob when given"
            if include.startswith("!"):
                return (
                    "Error: include must be a positive glob filter; "
                    "negated patterns are not supported"
                )
            brace_depth = 0
            for char in include:
                if char == "{":
                    brace_depth += 1
                elif char == "}":
                    brace_depth = max(0, brace_depth - 1)
                elif char == "," and brace_depth == 0:
                    return (
                        "Error: include must be one glob, not a comma-separated list; "
                        "use {a,b} alternation instead"
                    )

        executable = _ripgrep_executable()
        if executable is None:
            return (
                "Error: ripgrep executable not found; "
                "install the project requirements (ripgrep-bin)"
            )
        command = [
            executable,
            "--no-config",
            "--json",
            f"--regexp={pattern}",
        ]
        if include is not None:
            command.append(f"--glob={include}")
        if relative_target is not None:
            command.extend(["--", relative_target])

        timeout = max(0.05, self.tool_timeout - 0.25)
        try:
            completed = subprocess.run(
                command,
                cwd=str(self.sandbox_dir),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=timeout,
                check=False,
            )
        except FileNotFoundError:
            return "Error: grep could not start its search command (ripgrep launch failed)"
        except subprocess.TimeoutExpired:
            return (
                "Error: grep was aborted before completion (tool timeout); "
                "narrow pattern, path, or include and retry"
            )
        except OSError as exc:
            return f"Error: grep could not start its search command: {exc}"

        raw = completed.stdout
        if len(raw) > _GREP_RAW_OUTPUT_MAX_BYTES:
            return (
                "Error: grep produced too much raw output; "
                "narrow pattern, path, or include and retry"
            )
        stderr = completed.stderr[-65536:].decode("utf-8", errors="replace").strip()
        stdout = raw.decode("utf-8", errors="replace")
        matches: List[Tuple[str, int, str]] = []
        for record_line in stdout.splitlines():
            if not record_line:
                continue
            try:
                record = json.loads(record_line)
            except json.JSONDecodeError:
                return "Error: grep received malformed ripgrep --json output (a line is not JSON)"
            if not isinstance(record, dict):
                return "Error: grep received malformed ripgrep --json output (a record is not an object)"
            if record.get("type") != "match":
                continue
            data = record.get("data")
            if not isinstance(data, dict):
                return "Error: grep received malformed ripgrep --json output (a match record has no data)"
            path_value = data.get("path")
            if not isinstance(path_value, dict) or not isinstance(path_value.get("text"), str):
                return "Error: grep received malformed ripgrep --json output (a match record has no path text)"
            line_number = data.get("line_number")
            if not isinstance(line_number, int) or isinstance(line_number, bool):
                return "Error: grep received malformed ripgrep --json output (a match record has no line number)"
            lines_value = data.get("lines")
            if not isinstance(lines_value, dict):
                return "Error: grep received malformed ripgrep --json output (a match record has no line content)"
            if isinstance(lines_value.get("text"), str):
                line = re.sub(r"\r?\n$", "", lines_value["text"])
            elif isinstance(lines_value.get("bytes"), str):
                line = "(line is not valid UTF-8)"
            else:
                return "Error: grep received malformed ripgrep --json output (a match record has no line text or bytes)"
            matches.append(
                (
                    self._grep_display_path(path_value["text"]),
                    line_number,
                    line,
                )
            )

        code = completed.returncode
        incomplete = None
        if code not in (0, 1):
            diagnostic = stderr
            rejected = (
                "regex parse error" in diagnostic.lower()
                or "error parsing glob" in diagnostic.lower()
            )
            if code != 2 or not matches or rejected:
                if rejected:
                    return f"Error: grep pattern rejected by ripgrep: {diagnostic}"
                detail = diagnostic or f"ripgrep exited with code {code}"
                return f"Error: grep failed: {detail}"
            incomplete = diagnostic

        if not matches:
            text = "No matches found"
        else:
            previewed = [
                (display_path, line_number, _preview_grep_line(line))
                for display_path, line_number, line in matches
            ]
            total = len(previewed)
            retained = previewed[:_GREP_MAX_MATCHES]
            noun = "match" if total == 1 else "matches"
            full = f"Found {total} {noun}\n\n{self._format_grep_matches(previewed)}"
            if total <= _GREP_MAX_MATCHES:
                text = full
            else:
                body = self._format_grep_matches(retained)
                text = f"Found {len(retained)} of {total} matches\n\n{body}"
                spill = self._save_grep_spill(full)
                if spill is not None:
                    text += (
                        f"\n\n(Full grep result stored at: {spill}. "
                        "Use read_file on this path to see all matches.)"
                    )
                else:
                    text += (
                        "\n\n(The complete result could not be saved; "
                        "narrow pattern, path, or include to see more.)"
                    )
        if incomplete is not None:
            diagnostic = f"{incomplete}\n\n" if incomplete else ""
            text += (
                f"\n\n{diagnostic}"
                "(Incomplete result: ripgrep reported an error for part of this search, "
                "so some results are missing.)"
            )
        return text

    def update_plan(self, plan: list, explanation: str = None) -> dict:
        """Updates the task plan with a list of steps and their statuses.
        
        Args:
            plan: List of plan items, each with 'step' (description) and 'status' (pending/in_progress/completed)
            explanation: Optional explanation for the plan update
            
        Returns:
            Dict with success status and plan data
        """
        # 初始化 plan 存储（如果不存在）
        if not hasattr(self, '_todo_plan'):
            self._todo_plan = []
        
        # 验证 plan 格式
        if not isinstance(plan, list):
            return {"success": False, "error": "plan must be a list of items"}
        
        # 验证每个 item
        valid_statuses = {"pending", "in_progress", "completed"}
        in_progress_count = 0
        validated_plan = []
        
        for i, item in enumerate(plan):
            if not isinstance(item, dict):
                return {"success": False, "error": f"plan item {i} must be an object with 'step' and 'status'"}
            
            step = item.get("step", "").strip()
            status = item.get("status", "pending")
            
            if not step:
                return {"success": False, "error": f"plan item {i} has empty step description"}
            
            if status not in valid_statuses:
                return {"success": False, "error": f"plan item {i} has invalid status '{status}'"}
            
            if status == "in_progress":
                in_progress_count += 1
            
            validated_plan.append({
                "step": step,
                "status": status
            })
        
        # 检查是否有多个 in_progress
        if in_progress_count > 1:
            return {"success": False, "error": f"At most one step can be in_progress (found {in_progress_count})"}
        
        # 更新计划
        self._todo_plan = validated_plan
        
        # 统计
        completed = sum(1 for item in validated_plan if item["status"] == "completed")
        total = len(validated_plan)
        
        return {
            "success": True,
            "explanation": explanation,
            "plan": validated_plan,
            "completed": completed,
            "total": total
        }
    
    def get_plan(self) -> dict:
        """Get the current task plan.
        
        Returns:
            Dict with plan data or error if no plan exists
        """
        if not hasattr(self, '_todo_plan') or not self._todo_plan:
            return {"success": True, "plan": [], "completed": 0, "total": 0}
        
        completed = sum(1 for item in self._todo_plan if item["status"] == "completed")
        total = len(self._todo_plan)
        
        return {
            "success": True,
            "plan": self._todo_plan,
            "completed": completed,
            "total": total
        }
    
    def _resolve_path(self, path: str) -> Path:
        """解析工作区内的路径；相对路径基于工作目录，越界时抛出 ValueError。"""
        if not isinstance(path, str) or not path:
            raise ValueError("path must be a non-empty string")
        if "\x00" in path:
            raise ValueError("path must not contain a null byte")
        path_obj = Path(path)
        resolved = path_obj.resolve() if path_obj.is_absolute() else (self.sandbox_dir / path_obj).resolve()
        try:
            resolved.relative_to(self.sandbox_dir)
        except ValueError as exc:
            raise ValueError(f"Path is outside the workspace: {path}") from exc
        return resolved

    # ============================================================
    # Skill 工具
    # ============================================================

    def _resolve_skill_dir(self, skill_name: str) -> Tuple[Optional[Path], Optional[str]]:
        """解析技能目录，并确保它位于 ~/.paw/skills 内。"""
        if not isinstance(skill_name, str) or not skill_name.strip():
            return None, "Error: skill_name 必须是非空字符串"
        if (
            skill_name != skill_name.strip()
            or skill_name in (".", "..")
            or any(ch in skill_name for ch in ("/", "\\", "\x00", ":"))
        ):
            return None, f"Error: 非法的 Skill 名称 '{skill_name}'"
        skills_dir = _skills_root()
        try:
            skill_dir = (skills_dir / skill_name).resolve()
            skill_dir.relative_to(skills_dir)
        except (ValueError, OSError):
            return None, f"Error: Skill '{skill_name}' is outside the skills directory."
        if skill_dir == skills_dir or not skill_dir.is_dir():
            return None, f"Error: Skill '{skill_name}' not found at {skill_dir}"
        return skill_dir, None

    def _resolve_script_path(
        self, skill_dir: Path, script_name: str
    ) -> Tuple[Optional[Path], Optional[str]]:
        """解析技能脚本路径，只允许 scripts/ 内且类型受支持的常规文件。"""
        if not isinstance(script_name, str) or not script_name.strip():
            return None, "Error: script_name 必须是非空字符串"
        if "\x00" in script_name:
            return None, f"Error: 非法的脚本路径 '{script_name}'"
        scripts_dir = (skill_dir / "scripts").resolve()
        if not scripts_dir.is_dir():
            return None, f"Error: scripts directory not found for skill '{skill_dir.name}'"
        raw_path = Path(script_name)
        if raw_path.is_absolute() or raw_path.drive or ".." in raw_path.parts:
            return (
                None,
                "Error: Script path must be relative to the skill's scripts directory "
                "and must not contain '..'.",
            )
        try:
            script_path = (scripts_dir / raw_path).resolve()
            script_path.relative_to(scripts_dir)
        except (ValueError, OSError):
            return None, "Error: Script path escapes the scripts directory."
        if script_path == scripts_dir or not script_path.is_file():
            return None, f"Error: Script '{script_name}' not found at {script_path}"
        extension = script_path.suffix.lower()
        if extension not in _SKILL_SCRIPT_SUFFIXES:
            supported = ", ".join(_SKILL_SCRIPT_SUFFIXES)
            return (
                None,
                f"Error: Unsupported script type '{extension or '(none)'}' for "
                f"'{script_name}'. Supported types: {supported}",
            )
        return script_path, None

    def load_skill(
        self,
        skill_name: str,
        include_reference: bool = True,
        include_examples: bool = True,
    ) -> str:
        """加载 Skill：返回去掉 frontmatter 的 SKILL.md 正文、相关文档与脚本清单。

        reference.md 与 examples.md 仅在文件存在且对应开关为真时附加；
        scripts/ 下列出可直接交给 run_skill_script 的脚本文件名。
        """
        skill_dir, error = self._resolve_skill_dir(skill_name)
        if error:
            return error
        skill_md = skill_dir / "SKILL.md"
        if not skill_md.is_file():
            return (
                f"Error: Skill '{skill_name}' not found. "
                f"SKILL.md does not exist at {skill_md}"
            )
        try:
            content = skill_md.read_text(encoding="utf-8-sig")
            _metadata, body = _parse_skill_frontmatter(content)
        except (OSError, ValueError) as exc:
            return f"Error: Failed to read skill '{skill_name}': {exc}"

        parts = [
            f"Base Path: {skill_dir}",
            "",
            "## SKILL.md",
            "",
            body,
        ]
        if include_reference:
            reference_md = skill_dir / "reference.md"
            if reference_md.is_file():
                try:
                    reference_content = reference_md.read_text(
                        encoding="utf-8-sig"
                    ).strip()
                except OSError as exc:
                    return (
                        f"Error: Failed to read reference.md for skill "
                        f"'{skill_name}': {exc}"
                    )
                parts.extend([
                    "",
                    "",
                    "## reference.md (Detailed Documentation)",
                    "",
                    reference_content,
                ])
        if include_examples:
            examples_md = skill_dir / "examples.md"
            if examples_md.is_file():
                try:
                    examples_content = examples_md.read_text(
                        encoding="utf-8-sig"
                    ).strip()
                except OSError as exc:
                    return (
                        f"Error: Failed to read examples.md for skill "
                        f"'{skill_name}': {exc}"
                    )
                parts.extend([
                    "",
                    "",
                    "## examples.md (Usage Examples)",
                    "",
                    examples_content,
                ])

        scripts_dir = skill_dir / "scripts"
        if scripts_dir.is_dir():
            try:
                scripts = sorted(
                    entry.name
                    for entry in scripts_dir.iterdir()
                    if entry.is_file() and not entry.name.startswith(".")
                )
            except OSError as exc:
                return f"Error: Failed to list scripts for skill '{skill_name}': {exc}"
            if scripts:
                parts.extend([
                    "",
                    "",
                    "## Available Scripts",
                    "",
                    f"Scripts directory: {scripts_dir}",
                    "",
                ])
                parts.extend(f"  - {script}" for script in scripts)
                parts.extend([
                    "",
                    "Use run_skill_script(skill_name, script_name, args) to execute.",
                ])
        return "\n".join(parts)

    def list_skills(self) -> List[Dict[str, str]]:
        """列出 ~/.paw/skills 下可加载的技能摘要。

        每项包含 name（frontmatter 名称）、description、skill_name（目录名，
        即 load_skill/run_skill_script 接受的标识）与 path。
        """
        skills_dir = _skills_root()
        if not skills_dir.is_dir():
            return []
        try:
            entries = sorted(skills_dir.iterdir(), key=lambda entry: entry.name)
        except OSError as exc:
            print(f"[skills] 无法读取技能目录 '{skills_dir}': {exc}", file=sys.stderr)
            return []
        summaries: List[Dict[str, str]] = []
        for entry in entries:
            if not entry.is_dir():
                continue
            skill_dir, error = self._resolve_skill_dir(entry.name)
            if error:
                print(
                    f"[skills] 跳过无法加载的 Skill '{entry.name}': {error}",
                    file=sys.stderr,
                )
                continue
            skill_md = skill_dir / "SKILL.md"
            if not skill_md.is_file():
                continue
            try:
                content = skill_md.read_text(encoding="utf-8-sig")
                metadata, _ = _parse_skill_frontmatter(content)
            except (OSError, ValueError) as exc:
                print(
                    f"[skills] 跳过无法读取的 Skill '{entry.name}': {exc}",
                    file=sys.stderr,
                )
                continue
            name = metadata.get("name") or entry.name
            description = metadata.get("description") or "No description"
            summaries.append({
                "name": str(name),
                "description": str(description),
                "skill_name": entry.name,
                "path": str(skill_dir),
            })
        return summaries

    def get_skills_prompt(self) -> str:
        """生成可直接追加到系统提示词的技能摘要；没有技能时返回空字符串。"""
        skills = self.list_skills()
        if not skills:
            return ""
        lines = [
            "# Available Skills",
            "",
            'Use load_skill(skill_name="...") to read a skill\'s full instructions '
            "before working on a task that matches its purpose.",
            "",
        ]
        for skill in skills:
            label = skill["skill_name"]
            if skill["name"] != label:
                label = f"{label}（{skill['name']}）"
            lines.append(f"- {label}: {skill['description']}")
        return "\n".join(lines)

    def run_skill_script(
        self, skill_name: str, script_name: str, args: str = ""
    ) -> str:
        """执行 Skill scripts/ 目录下的脚本，工作目录为 Skill 根目录。

        支持 .py、.sh、.bat、.ps1、.js；args 按空白分割为参数列表。
        """
        if not isinstance(args, str):
            return "Error: args must be a string"
        skill_dir, error = self._resolve_skill_dir(skill_name)
        if error:
            return error
        script_path, error = self._resolve_script_path(skill_dir, script_name)
        if error:
            return error

        extension = script_path.suffix.lower()
        if extension == ".py":
            interpreter = sys.executable
            command = [interpreter, str(script_path)]
        else:
            candidates = _SKILL_SCRIPT_INTERPRETERS[extension]
            interpreter = _find_executable(candidates)
            if not interpreter:
                return (
                    f"Error: Interpreter not found for '{extension}' scripts "
                    f"(tried: {', '.join(candidates)})."
                )
            if extension == ".ps1":
                command = [
                    interpreter,
                    "-NoLogo",
                    "-NoProfile",
                    "-File",
                    str(script_path),
                ]
            elif extension == ".bat":
                command = [interpreter, "/c", str(script_path)]
            else:
                command = [interpreter, str(script_path)]
        if args.strip():
            command.extend(args.strip().split())

        try:
            result = subprocess.run(
                command,
                cwd=str(skill_dir),
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=self.script_timeout,
                encoding="utf-8",
                errors="replace",
            )
        except subprocess.TimeoutExpired:
            return f"Error: Script execution timed out (limit: {self.script_timeout}s)"
        except FileNotFoundError as exc:
            return f"Error: Interpreter not found. {exc}"
        except Exception as exc:
            return f"Error: Failed to execute script: {exc}"

        stdout = result.stdout or ""
        stderr = result.stderr or ""
        if result.returncode != 0:
            sections = [
                f"Error: Script '{script_name}' exited with code {result.returncode}"
            ]
            if stdout:
                sections.append(f"STDOUT:\n{stdout}")
            if stderr:
                sections.append(f"STDERR:\n{stderr}")
            return "\n".join(sections)

        sections = []
        if stdout:
            sections.append(f"STDOUT:\n{stdout}")
        if stderr:
            sections.append(f"STDERR:\n{stderr}")
        if not sections:
            return "Script executed successfully (no output)"
        return "\n".join(sections)

    def reset_session_state(self):
        """新会话或载入历史时关闭运行中终端。"""
        self.close()

    def close(self):
        """关闭所有终端会话，释放进程和读取线程。可重复调用。"""
        self.terminal.close()

    def cleanup(self):
        """清理工具资源：关闭终端，但不删除用户工作目录。"""
        self.close()
        print(f"跳过自动清理工作目录: {self.sandbox_dir}")


# 工具函数的简化接口
def create_tools(sandbox_dir: str) -> BaseTools:
    """创建工具实例"""
    return BaseTools(sandbox_dir)
