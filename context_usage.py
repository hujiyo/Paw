#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""当前上下文的 token 占用估算与分类。

只统计真正会发送给模型的内容：系统提示词、工具定义和对话消息。
THOUGHT / TOOL_CALL 语块不会进入请求，因此不计入。
"""

from dataclasses import dataclass
from typing import Tuple

from chunk_system import ChunkManager, ChunkType, format_reminder
from compaction import format_compact_summary
from core.tokens import DEFAULT_COUNTER, count_json, count_text


CATEGORY_LABELS = {
    "system": "系统提示词",
    "tools": "工具定义",
    "skills": "技能清单",
    "conversation": "对话消息",
    "tool_results": "工具结果",
}


@dataclass(frozen=True)
class ContextCategory:
    key: str
    label: str
    tokens: int


@dataclass(frozen=True)
class ContextUsage:
    model: str
    budget: int
    categories: Tuple[ContextCategory, ...]
    total: int
    free: int
    percent: float
    calibration_scale: float
    calibration_samples: int


def build_context_usage(
    chunk_manager: ChunkManager,
    model: str,
    skills_prompt: str = "",
) -> ContextUsage:
    """按模型实际收到的内容估算当前上下文占用。"""
    system_text = "\n".join(
        chunk.content
        for chunk in chunk_manager.chunks
        if chunk.chunk_type == ChunkType.SYSTEM
    )
    system_total = count_text(system_text)

    skills_tokens = 0
    if skills_prompt and skills_prompt in system_text:
        skills_tokens = min(count_text(skills_prompt), system_total)
    system_tokens = system_total - skills_tokens

    conversation_tokens = 0
    tool_result_tokens = 0
    for _, chunk in chunk_manager.get_active_chunks():
        if chunk.chunk_type == ChunkType.USER:
            conversation_tokens += count_text(chunk.content)
        elif chunk.chunk_type == ChunkType.ASSISTANT:
            provider_items = chunk.metadata.get("provider_items")
            if provider_items:
                conversation_tokens += count_json(provider_items)
            else:
                conversation_tokens += count_text(chunk.content)
                tool_calls = chunk.metadata.get("tool_calls")
                if tool_calls:
                    conversation_tokens += count_json(tool_calls)
        elif chunk.chunk_type == ChunkType.TOOL_RESULT:
            tool_result_tokens += count_text(chunk.content)
        elif chunk.chunk_type == ChunkType.COMPACT:
            conversation_tokens += count_text(format_compact_summary(chunk.content))
        elif chunk.chunk_type == ChunkType.REMINDER:
            conversation_tokens += count_text(format_reminder(chunk.content))

    tokens_by_key = {
        "system": system_tokens,
        "tools": count_json(chunk_manager.tools_schema),
        "skills": skills_tokens,
        "conversation": conversation_tokens,
        "tool_results": tool_result_tokens,
    }
    categories = tuple(
        ContextCategory(key=key, label=CATEGORY_LABELS[key], tokens=tokens)
        for key, tokens in tokens_by_key.items()
    )

    total = sum(category.tokens for category in categories)
    budget = max(0, int(chunk_manager.max_tokens))
    free = max(0, budget - total)
    percent = total / budget * 100 if budget > 0 else 0.0
    return ContextUsage(
        model=model or "未记录模型",
        budget=budget,
        categories=categories,
        total=total,
        free=free,
        percent=percent,
        calibration_scale=DEFAULT_COUNTER.scale,
        calibration_samples=DEFAULT_COUNTER.samples,
    )
