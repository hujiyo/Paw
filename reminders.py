"""请求前的上下文提醒。

子提醒各自检查当前会话历史和运行环境，决定本次模型请求前是否追加一条
reminder。提醒由 ChunkManager 作为独立语块追加在已有上下文末尾，发送时
包装成 user 角色的 <system-reminder> 消息；不修改系统提示词或已有前缀。
"""

from __future__ import annotations

import hashlib
import json
import threading
import uuid
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

from chunk_system import Chunk, ChunkManager, ChunkType


TIME_CONTEXT_REFRESH_SECONDS = 600
AGENTS_FILE_NAME = "AGENTS.md"


class ReminderError(RuntimeError):
    """提醒数据无法读取或校验失败。"""


def _as_local_aware(value: datetime) -> datetime:
    """把时间统一成本地时区的 aware 时间，便于比较与计算时长。"""
    return value.astimezone()


def _format_elapsed(seconds: float) -> str:
    total = max(0, int(seconds))
    if total < 60:
        return f"{total}秒"
    if total < 3600:
        return f"{total // 60}分{total % 60}秒"
    return f"{total // 3600}小时{(total % 3600) // 60}分"


def _reminder_source(chunk: Chunk) -> Optional[str]:
    if chunk.chunk_type != ChunkType.REMINDER:
        return None
    source = chunk.metadata.get("source")
    return source if isinstance(source, str) else None


def _last_reminder(
    chunks: Iterable[Chunk], source: str
) -> Optional[Chunk]:
    for chunk in reversed(tuple(chunks)):
        if _reminder_source(chunk) == source:
            return chunk
    return None


@dataclass(frozen=True)
class Reminder:
    """一次请求中由某个子提醒产生的追加内容。"""

    source: str
    content: str
    metadata: Dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ReminderContext:
    """子提醒判断时能看到的会话与环境快照。"""

    chunks: Tuple[Chunk, ...]
    active_chunks: Tuple[Chunk, ...]
    now: datetime
    workspace_dir: Path
    tool_schemas: Tuple[Dict[str, Any], ...]
    turn_step: int


class ReminderSource:
    """子提醒接口：每次模型请求前调用 collect，按需返回追加内容。"""

    name = "reminder"

    def collect(self, context: ReminderContext) -> Iterable[Reminder]:
        raise NotImplementedError

    def acknowledge(self, delivered: Sequence[Reminder]) -> None:
        """追加成功后确认已投递的提醒；默认无需额外状态。"""


class TimeReminder(ReminderSource):
    """按最小间隔提供当前时间、时区偏移和经过时长。"""

    name = "time-context"

    def __init__(self, refresh_interval_seconds: float = TIME_CONTEXT_REFRESH_SECONDS):
        if (
            isinstance(refresh_interval_seconds, bool)
            or not isinstance(refresh_interval_seconds, (int, float))
            or refresh_interval_seconds < 0
        ):
            raise ValueError("时间提醒的刷新间隔必须是非负数")
        self.refresh_interval_seconds = refresh_interval_seconds

    def collect(self, context: ReminderContext) -> List[Reminder]:
        now = _as_local_aware(context.now)
        last = _last_reminder(context.chunks, self.name)
        if last is not None:
            elapsed = (now - _as_local_aware(last.timestamp)).total_seconds()
            if 0 <= elapsed < self.refresh_interval_seconds:
                return []

        visible_types = (
            ChunkType.USER,
            ChunkType.ASSISTANT,
            ChunkType.TOOL_RESULT,
            ChunkType.COMPACT,
            ChunkType.REMINDER,
        )
        previous: Optional[Chunk] = None
        baseline = "上一条模型可见消息"
        if context.turn_step > 1 and last is not None:
            previous = last
            baseline = "上一条时间上下文"
        else:
            candidates = list(context.active_chunks)
            if context.turn_step == 1:
                # 当前用户消息已经写入历史，但它是正在准备的新请求；
                # 第 1 步的基准应停在它之前的上一条模型可见消息。
                user_index = next(
                    (
                        index
                        for index in range(len(candidates) - 1, -1, -1)
                        if candidates[index].chunk_type == ChunkType.USER
                    ),
                    -1,
                )
                if user_index >= 0:
                    candidates = candidates[:user_index]
            for chunk in reversed(candidates):
                if chunk.chunk_type in visible_types:
                    previous = chunk
                    break

        if previous is None:
            elapsed_text = "unavailable"
        else:
            elapsed_text = _format_elapsed(
                (now - _as_local_aware(previous.timestamp)).total_seconds()
            )

        local_now = now
        offset = local_now.strftime("%z")
        offset_text = (
            f"UTC{offset[:3]}:{offset[3:]}" if len(offset) == 5 else "本地时区"
        )
        content = (
            "time-context\n"
            "系统在发送本请求前采样的当前时间（不是用户输入）:\n"
            f"- 当前时间: {local_now.isoformat(timespec='seconds')}\n"
            f"- 时区偏移: {offset_text}\n"
            f"- 距{baseline}: {elapsed_text}"
        )
        return [Reminder(self.name, content)]


class AgentsFileReminder(ReminderSource):
    """首次出现时注入工作区 AGENTS.md 全文，文件变动或压缩丢失后重新注入。"""

    name = "agents-md"

    def __init__(self, filename: str = AGENTS_FILE_NAME):
        self.filename = filename

    @staticmethod
    def _normalize(text: str) -> str:
        return text.replace("\r\n", "\n").replace("\r", "\n")

    def _read(self, path: Path) -> Optional[str]:
        try:
            raw = path.read_bytes()
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise ReminderError(f"无法读取 {path}: {exc}") from exc
        try:
            return self._normalize(raw.decode("utf-8-sig"))
        except UnicodeDecodeError as exc:
            raise ReminderError(f"{path} 不是有效的 UTF-8 文本: {exc}") from exc

    def collect(self, context: ReminderContext) -> List[Reminder]:
        path = context.workspace_dir / self.filename
        text = self._read(path)
        current = _last_reminder(context.active_chunks, self.name)

        if text is None:
            if current is None or current.metadata.get("state") == "absent":
                return []
            content = (
                "agents-md\n"
                f"工作区指令 {path} 已不存在；"
                "之前注入的 AGENTS.md 指令不再生效。"
            )
            return [
                Reminder(
                    self.name,
                    content,
                    {"state": "absent", "path": str(path)},
                )
            ]

        digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
        if current is not None and current.metadata.get("sha256") == digest:
            return []
        if current is None:
            heading = f"工作区指令 {path}（完整内容）:"
        else:
            heading = (
                f"工作区指令 {path} 已更新；"
                "以下完整内容取代之前注入的同名指令:"
            )
        content = f"agents-md\n{heading}\n{text}"
        return [
            Reminder(
                self.name,
                content,
                {"state": "present", "sha256": digest, "path": str(path)},
            )
        ]


class ToolListReminder(ReminderSource):
    """保留工具列表基准，在启用工具、定义或描述变化后告知模型。"""

    name = "tool-list"

    @staticmethod
    def _tool_hashes(tool_schemas: Sequence[Dict[str, Any]]) -> Dict[str, str]:
        hashes: Dict[str, str] = {}
        for index, schema in enumerate(tool_schemas):
            if not isinstance(schema, dict) or not isinstance(
                schema.get("function"), dict
            ):
                raise ReminderError(f"工具 schema[{index}] 缺少 function 定义")
            function = schema["function"]
            name = function.get("name")
            if not isinstance(name, str) or not name.strip():
                raise ReminderError(f"工具 schema[{index}] 缺少工具名称")
            if name in hashes:
                raise ReminderError(f"工具 schema 中存在重名工具: {name}")
            canonical = json.dumps(
                function,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            )
            hashes[name] = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
        return hashes

    @staticmethod
    def _signature(hashes: Dict[str, str]) -> str:
        canonical = json.dumps(
            hashes, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        )
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    @staticmethod
    def _render_names(names: Sequence[str]) -> str:
        return ", ".join(names) if names else "（无）"

    def collect(self, context: ReminderContext) -> List[Reminder]:
        hashes = self._tool_hashes(context.tool_schemas)
        signature = self._signature(hashes)
        names = sorted(hashes)
        previous = _last_reminder(context.chunks, self.name)

        if previous is not None and previous.metadata.get("signature") == signature:
            return []

        lines = ["tool-list"]
        if previous is None:
            lines.append("当前启用的工具:")
        else:
            lines.append("可用工具列表已更新。")
            old_tools = previous.metadata.get("tools")
            if isinstance(old_tools, dict):
                old_names = sorted(old_tools)
                added = [name for name in names if name not in old_tools]
                removed = [name for name in old_names if name not in hashes]
                changed = [
                    name
                    for name in names
                    if name in old_tools and old_tools[name] != hashes[name]
                ]
                if added:
                    lines.append(f"新增: {self._render_names(added)}")
                if removed:
                    lines.append(f"移除: {self._render_names(removed)}")
                if changed:
                    lines.append(f"定义变更: {self._render_names(changed)}")
            lines.append("当前启用的工具:")
        lines.append(self._render_names(names))
        content = "\n".join(lines)
        return [
            Reminder(
                self.name,
                content,
                {
                    "signature": signature,
                    "names": names,
                    "tools": hashes,
                },
            )
        ]


class SystemTriggerReminder(ReminderSource):
    """把系统侧排队的触发事件在下一请求前追加为提醒。"""

    name = "system-trigger"

    def __init__(self):
        self._pending: deque[Tuple[str, str]] = deque()
        self._lock = threading.Lock()

    def enqueue(self, content: str) -> str:
        if not isinstance(content, str) or not content.strip():
            raise ValueError("系统触发提示必须是非空字符串")
        trigger_id = uuid.uuid4().hex
        with self._lock:
            self._pending.append((trigger_id, content.strip()))
        return trigger_id

    def collect(self, context: ReminderContext) -> List[Reminder]:
        with self._lock:
            pending = list(self._pending)
        return [
            Reminder(
                self.name,
                "system-trigger\n"
                "系统级触发提示（不是用户输入）:\n"
                f"{content}",
                {"trigger_id": trigger_id},
            )
            for trigger_id, content in pending
        ]

    def acknowledge(self, delivered: Sequence[Reminder]) -> None:
        delivered_ids = {
            reminder.metadata.get("trigger_id")
            for reminder in delivered
            if reminder.source == self.name
        }
        if not delivered_ids:
            return
        with self._lock:
            self._pending = deque(
                item for item in self._pending if item[0] not in delivered_ids
            )


class ReminderManager:
    """在一次模型请求前收集所有子提醒并追加到当前会话。"""

    def __init__(self, clock: Optional[Callable[[], datetime]] = None):
        self._clock = clock or (lambda: datetime.now().astimezone())
        self.sources: List[ReminderSource] = []

    @classmethod
    def create_default(
        cls, clock: Optional[Callable[[], datetime]] = None
    ) -> "ReminderManager":
        manager = cls(clock=clock)
        manager.register(TimeReminder())
        manager.register(AgentsFileReminder())
        manager.register(ToolListReminder())
        manager.register(SystemTriggerReminder())
        return manager

    def register(self, source: ReminderSource) -> ReminderSource:
        if any(item.name == source.name for item in self.sources):
            raise ValueError(f"提醒来源重名: {source.name}")
        self.sources.append(source)
        return source

    def trigger(self, content: str) -> str:
        """让一条系统级提示在下一次模型请求前追加，返回事件标识。"""
        for source in self.sources:
            if isinstance(source, SystemTriggerReminder):
                return source.enqueue(content)
        raise ReminderError("ReminderManager 未注册系统触发提醒")

    def _make_context(
        self,
        chunk_manager: ChunkManager,
        *,
        workspace_dir: Path,
        tool_schemas: Sequence[Dict[str, Any]],
        turn_step: int,
    ) -> ReminderContext:
        return ReminderContext(
            chunks=tuple(chunk_manager.chunks),
            active_chunks=tuple(
                chunk for _, chunk in chunk_manager.get_active_chunks()
            ),
            now=self._clock(),
            workspace_dir=Path(workspace_dir),
            tool_schemas=tuple(tool_schemas),
            turn_step=turn_step,
        )

    def _collect(self, context: ReminderContext) -> List[Reminder]:
        reminders: List[Reminder] = []
        for source in self.sources:
            reminders.extend(source.collect(context))
        return reminders

    def collect(
        self,
        chunk_manager: ChunkManager,
        *,
        workspace_dir: Path,
        tool_schemas: Sequence[Dict[str, Any]],
        turn_step: int,
    ) -> List[Reminder]:
        """返回本请求会追加的提醒，不修改会话或系统触发队列。"""
        context = self._make_context(
            chunk_manager,
            workspace_dir=workspace_dir,
            tool_schemas=tool_schemas,
            turn_step=turn_step,
        )
        return self._collect(context)

    def apply(
        self,
        chunk_manager: ChunkManager,
        *,
        workspace_dir: Path,
        tool_schemas: Sequence[Dict[str, Any]],
        turn_step: int,
    ) -> List[Chunk]:
        context = self._make_context(
            chunk_manager,
            workspace_dir=workspace_dir,
            tool_schemas=tool_schemas,
            turn_step=turn_step,
        )
        reminders = self._collect(context)

        appended: List[Chunk] = []
        for reminder in reminders:
            chunk = chunk_manager.add_reminder(
                reminder.content,
                reminder.source,
                metadata=reminder.metadata,
            )
            chunk.timestamp = context.now
            appended.append(chunk)
        for source in self.sources:
            source.acknowledge(
                [reminder for reminder in reminders if reminder.source == source.name]
            )
        return appended
