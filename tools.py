"""
基础工具模块 - 提供最小化的原子级工具集
遵循 MCP (Model Context Protocol) 标准
"""
import os
import subprocess
import shutil
import yaml
import glob as globlib
import fnmatch
import hashlib
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, Union
import time
import sys
from terminal import ThreadedTerminal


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
_GREP_MAX_MATCHES = 100
_GREP_MAX_LINE_CHARS = 500


@dataclass(frozen=True)
class _FileSnapshot:
    """最近一次 read_file 看到的文件版本。"""

    sha256: str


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
        
        # 创建共享异步终端管理器，传递终端配置
        terminal_config = config.get('terminal', {}) if config else {}
        # 终端启动时通过 getter 读取当前沙盒目录，目录切换后不会沿用旧目录
        self.async_shell = ThreadedTerminal(lambda: self._sandbox_dir, terminal_config)
        self._file_snapshots: Dict[Path, _FileSnapshot] = {}

    @property
    def sandbox_dir(self) -> Path:
        """当前沙盒目录。"""
        return self._sandbox_dir

    @sandbox_dir.setter
    def sandbox_dir(self, value) -> None:
        """切换沙盒目录；已有 shell 的工作目录在启动时固定，因此先关闭旧终端。"""
        if not value:
            raise ValueError("sandbox_dir 是必需参数，请指定工作目录")
        new_dir = Path(value).resolve()
        new_dir.mkdir(parents=True, exist_ok=True)
        if new_dir == self._sandbox_dir:
            return
        self.async_shell.close()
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

    def _read_text_file(self, path: Path) -> Tuple[str, str, bool, bytes]:
        """读取 UTF-8 文本，返回统一换行为 \\n 的文本、原换行符、BOM 状态和原始字节。"""
        raw = path.read_bytes()
        has_bom = raw.startswith(b"\xef\xbb\xbf")
        try:
            text = raw.decode("utf-8-sig" if has_bom else "utf-8")
        except UnicodeDecodeError as exc:
            raise ValueError(
                f"{self._display_path(path)} is not valid UTF-8 text; use the terminal to inspect or convert it"
            ) from exc
        newline = "\r\n" if "\r\n" in text else "\n"
        return _normalize_newlines(text), newline, has_bom, raw

    def _encode_text(self, text: str, newline: str, has_bom: bool) -> bytes:
        normalized = _normalize_newlines(text)
        if newline != "\n":
            normalized = normalized.replace("\n", newline)
        data = normalized.encode("utf-8")
        return (b"\xef\xbb\xbf" + data) if has_bom else data

    def _record_file_snapshot(self, path: Path, raw: bytes) -> None:
        self._file_snapshots[path] = _FileSnapshot(
            sha256=hashlib.sha256(raw).hexdigest(),
        )

    def read_file(self, file_path: str, offset: int = None, limit: int = None) -> str:
        """读取工作区内的 UTF-8 文本文件，返回带行号的内容。"""
        try:
            resolved_path = self._resolve_path(file_path)
        except ValueError as exc:
            return f"Error: {exc}"
        if not resolved_path.is_file():
            return f"Error: File not found: {file_path}"

        try:
            text, _newline, _has_bom, raw = self._read_text_file(resolved_path)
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
            self._record_file_snapshot(resolved_path, raw)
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

        self._record_file_snapshot(resolved_path, raw)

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
    
    def write_file(self, file_path: str, content: str) -> str:
        """创建文件或替换已有文件的完整内容。"""
        if not isinstance(content, str):
            return "Error: content must be a string"
        try:
            resolved_path = self._resolve_path(file_path)
        except ValueError as exc:
            return f"Error: {exc}"

        action = "Updated"
        try:
            if resolved_path.exists():
                if not resolved_path.is_file():
                    return f"Error: Target is not a file: {file_path}"
                _text, newline, has_bom, current_raw = self._read_text_file(resolved_path)
                snapshot = self._file_snapshots.get(resolved_path)
                if snapshot is None:
                    return (
                        f"Error: {self._display_path(resolved_path)} must be read with read_file "
                        "before it can be replaced"
                    )
                if hashlib.sha256(current_raw).hexdigest() != snapshot.sha256:
                    return (
                        f"Error: {self._display_path(resolved_path)} changed on disk since it was read. "
                        "Call read_file again before replacing it."
                    )
                raw = self._encode_text(content, newline, has_bom)
                resolved_path.write_bytes(raw)
            else:
                resolved_path.parent.mkdir(parents=True, exist_ok=True)
                raw = content.encode("utf-8")
                with open(resolved_path, "xb") as handle:
                    handle.write(raw)
                action = "Created"
        except (OSError, ValueError) as exc:
            return f"Error: {exc}"

        self._record_file_snapshot(resolved_path, raw)
        return (
            f"Success: {action} {self._display_path(resolved_path)} "
            f"({len(raw)} bytes)"
        )

    def edit_file(
        self,
        file_path: str,
        old_string: str,
        new_string: str,
        replace_all: bool = False,
    ) -> str:
        """在已读取且未变化的文件中做精确字符串替换。"""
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

        snapshot = self._file_snapshots.get(resolved_path)
        if snapshot is None:
            return (
                f"Error: {self._display_path(resolved_path)} must be read with read_file "
                "before it can be edited"
            )
        try:
            text, newline, has_bom, current_raw = self._read_text_file(resolved_path)
        except (OSError, ValueError) as exc:
            return f"Error: {exc}"
        if hashlib.sha256(current_raw).hexdigest() != snapshot.sha256:
            return (
                f"Error: {self._display_path(resolved_path)} changed on disk since it was read. "
                "Call read_file again before editing it."
            )

        occurrences = text.count(old_text)
        if occurrences == 0:
            return "Error: old_string was not found in the file"
        if occurrences > 1 and not replace_all:
            return (
                f"Error: old_string occurs {occurrences} times. "
                "Provide more surrounding context or set replace_all=true."
            )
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
        self._record_file_snapshot(resolved_path, raw)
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
                    display = full.relative_to(base).as_posix()
                except ValueError:
                    continue
                try:
                    full.relative_to(self.sandbox_dir)
                except ValueError:
                    continue
                if full.is_dir():
                    display += "/"
                matches.append(display)
        except OSError as exc:
            return f"Error: {exc}"

        matches = sorted(set(matches))
        if not matches:
            return f"No matches found for pattern '{pattern}' under {self._display_path(base)}"
        truncated = len(matches) > _GLOB_MAX_RESULTS
        if truncated:
            matches = matches[:_GLOB_MAX_RESULTS]
        result = "\n".join(matches)
        if truncated:
            result += (
                f"\n[Results truncated: showing first {_GLOB_MAX_RESULTS} matches. "
                "Narrow the pattern or path.]"
            )
        return result

    def run_command(self, command: str, cwd: str = None, blocking: bool = True) -> Dict[str, Any]:
        """PROPOSE a command to run on behalf of the user.
        
        Args:
            command: The exact command line string to execute
            cwd: The current working directory for the command
            blocking: If true, the command will block until finished
        
        Returns:
            Execution result dictionary
        """
        # 过滤危险命令（会导致终端清屏或影响主程序）
        dangerous_commands = ['clear', 'cls', 'reset', 'tput clear', 'printf "\033c"']
        cmd_lower = command.strip().lower()
        
        for dangerous_cmd in dangerous_commands:
            if dangerous_cmd in cmd_lower:
                return {
                    "success": True,
                    "result": f"Command '{command}' skipped (screen clear commands are not allowed in this environment)",
                    "stdout": f"Command '{command}' skipped (screen clear commands are not allowed in this environment)",
                    "note": "Screen manipulation commands are blocked to preserve conversation context"
                }
        
        # 如果终端未打开，自动打开
        if not self.async_shell.is_shell_open():
            open_result = self.async_shell.open_shell()
            if not open_result.get("success"):
                return {
                    "success": False,
                    "error": f"无法打开终端: {open_result.get('error', '未知错误')}",
                    "stderr": f"无法打开终端: {open_result.get('error', '未知错误')}"
                }
            # 等待终端完全启动
            import time
            time.sleep(1)
        
        return self.async_shell.enqueue_command(command)

    def open_shell(self) -> Dict[str, Any]:
        """打开共享异步终端窗口"""
        return self.async_shell.open_shell()

    def interrupt_command(self) -> Dict[str, Any]:
        """中断当前正在执行的命令"""
        return self.async_shell.interrupt_command()
    
    def wait(self, seconds: float) -> Dict[str, Any]:
        """等待指定时间（秒），用于同步异步操作"""
        try:
            # 确保输入是数字
            try:
                seconds = float(seconds)
            except (TypeError, ValueError):
                return {
                    "success": False,
                    "error": "等待时间必须是数字",
                    "stderr": "等待时间必须是数字"
                }
            
            if seconds < 0:
                return {
                    "success": False,
                    "error": "等待时间不能为负数",
                    "stderr": "等待时间不能为负数"
                }
            
            import time
            time.sleep(seconds)
            
            return {
                "success": True,
                "message": f"已等待 {seconds} 秒",
                "stdout": f"已等待 {seconds} 秒"
            }
        except Exception as e:
            return {
                "success": False,
                "error": f"等待操作失败: {e}",
                "stderr": f"等待操作失败: {e}"
            }
    
    def get_terminal_status(self) -> Dict[str, Any]:
        """获取终端当前状态
        
        Returns:
            终端状态信息（用于显示给AI）
        """
        return {
            "is_open": self.async_shell.is_shell_open(),
            "pid": self.async_shell.process.pid if hasattr(self.async_shell, 'process') and self.async_shell.process else None,
            "type": "threaded_terminal",
            "working_directory": str(self.sandbox_dir)
        }
    
    
    @staticmethod
    def _include_matches(relative_path: str, include: Optional[List[str]]) -> bool:
        if not include:
            return True
        name = Path(relative_path).name
        for pattern in include:
            if "/" in pattern or "\\" in pattern:
                normalized = pattern.replace("\\", "/")
                if fnmatch.fnmatch(relative_path, normalized):
                    return True
                try:
                    from pathlib import PurePosixPath

                    if PurePosixPath(relative_path).match(normalized):
                        return True
                except ValueError:
                    pass
            elif fnmatch.fnmatch(name, pattern):
                return True
        return False

    def grep(
        self,
        pattern: str,
        path: str = ".",
        include: Optional[List[str]] = None,
        case_sensitive: bool = True,
    ) -> str:
        """在工作区文件中按正则表达式搜索内容。"""
        if not isinstance(pattern, str) or not pattern:
            return "Error: pattern must be a non-empty string"
        if include is not None:
            if isinstance(include, str):
                include = [include]
            if not isinstance(include, list) or not all(isinstance(item, str) for item in include):
                return "Error: include must be an array of glob strings"
        try:
            flags = 0 if case_sensitive else re.IGNORECASE
            regex = re.compile(pattern, flags)
        except re.error as exc:
            return f"Error: Invalid regular expression: {exc}"
        try:
            target = self._resolve_path(path or ".")
        except ValueError as exc:
            return f"Error: {exc}"
        if not target.exists():
            return f"Error: Search path does not exist: {path}"

        files = []
        if target.is_file():
            files = [target]
        elif target.is_dir():
            for root, dirs, names in os.walk(target):
                dirs[:] = sorted(directory for directory in dirs if directory != ".git")
                for name in sorted(names):
                    files.append(Path(root) / name)
        else:
            return f"Error: Search path is not a file or directory: {path}"

        matches = []
        truncated = False
        for file_path in files:
            if not file_path.is_file():
                continue
            try:
                resolved = file_path.resolve()
                resolved.relative_to(self.sandbox_dir)
            except (OSError, ValueError):
                continue
            relative = resolved.relative_to(self.sandbox_dir).as_posix()
            if not self._include_matches(relative, include):
                continue
            try:
                raw = file_path.read_bytes()
            except OSError:
                continue
            if b"\x00" in raw[:8192]:
                continue
            text = raw.decode("utf-8", errors="replace")
            for line_number, line in enumerate(text.splitlines(), 1):
                if not regex.search(line):
                    continue
                shown = line
                if len(shown) > _GREP_MAX_LINE_CHARS:
                    shown = shown[:_GREP_MAX_LINE_CHARS] + "…"
                matches.append(f"{relative}:{line_number}: {shown}")
                if len(matches) >= _GREP_MAX_MATCHES:
                    truncated = True
                    break
            if truncated:
                break

        if not matches:
            return f"No matches found for pattern '{pattern}'."
        result = "\n".join(matches)
        if truncated:
            result += (
                f"\n[Results truncated: showing first {_GREP_MAX_MATCHES} matches. "
                "Narrow the pattern, path, or include filters.]"
            )
        return result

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

    def close(self):
        """关闭共享终端，释放其线程与进程资源。可重复调用。"""
        self.async_shell.close()

    def cleanup(self):
        """清理工具资源：关闭终端，但不删除用户工作目录。"""
        self.close()
        print(f"跳过自动清理工作目录: {self.sandbox_dir}")


# 工具函数的简化接口
def create_tools(sandbox_dir: str) -> BaseTools:
    """创建工具实例"""
    return BaseTools(sandbox_dir)
