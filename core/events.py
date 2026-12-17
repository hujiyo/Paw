#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""运行事件定义。

事件是内核与应用层、界面之间的契约：名称集中在这里，消费方按需订阅。
"""

from dataclasses import dataclass
from typing import Any, Dict, Protocol


class EventSink(Protocol):
    """事件接收方（例如终端渲染器）。

    emit 必须是同步且非阻塞的，保证调用顺序即发送顺序。
    """

    def emit(self, event: str, data: Dict[str, Any]) -> None: ...


# --- 流式回复 ---
ASSISTANT_STREAM_START = "assistant_stream_start"
ASSISTANT_STREAM_CHUNK = "assistant_stream_chunk"
ASSISTANT_STREAM_END = "assistant_stream_end"

# --- 思维链（推理类模型） ---
REASONING_START = "reasoning_start"
REASONING_CHUNK = "reasoning_chunk"
REASONING_END = "reasoning_end"

# --- 工具 ---
TOOL_START = "tool_start"
TOOL_RESULT = "tool_result"
TODOS_UPDATED = "todos_updated"

# --- 状态 ---
STATUS_UPDATE = "status_update"
SYSTEM_MESSAGE = "system_message"
SHOW_ERROR = "show_error"


@dataclass
class NullSink:
    """不发送任何事件的实现，用于测试或无界面运行。"""

    def emit(self, event: str, data: Dict[str, Any]) -> None:
        return None
