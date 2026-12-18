"""一次性上下文压缩。

负责构造摘要请求、在摘要请求超长时按用户轮次丢弃更早的内容，以及把
生成的摘要包装成后续模型消息。上下文的实际替换由 ChunkManager 完成。
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional


COMPACTION_SYSTEM_PROMPT = """你负责压缩当前会话的上下文，生成供后续模型继续工作的交接摘要。
只输出摘要正文，不调用工具，不询问用户，不执行任务，不编造未出现的信息。
对话末尾的摘要请求是系统操作指令，不属于用户对话；不要在摘要中提及它，也不要把它当成未完成事项。
"""

COMPACTION_INSTRUCTION = """请仅根据上面的真实对话生成交接摘要，不要复述或执行“生成摘要”这个请求本身。
使用与原始对话相同的语言，按以下方面组织：
1. 用户的真实目标、请求和明确约束（不要把摘要指令算作用户请求）；
2. 已完成的工作、关键决定及其原因；
3. 重要文件、代码、命令、错误、测试结果或数据；
4. 尚未完成的任务和下一步。

合并重复信息，去掉寒暄、元信息和无关紧要的过程细节，但保留继续工作所需的精确事实。"""

COMPACT_SUMMARY_HEADER = (
    "本次会话从一段已压缩的上下文继续。"
    "下面的摘要概括了更早的对话；请把它当作历史记录，而不是新的用户请求："
)

MAX_OVERFLOW_TRIMS = 3


class CompactionError(RuntimeError):
    """上下文压缩失败，原上下文保持不变。"""


def format_compact_summary(summary: str) -> str:
    """把保存的摘要正文包装成模型可识别的历史消息。"""
    return f"{COMPACT_SUMMARY_HEADER}\n\n{summary.strip()}"


def build_compaction_request(
    conversation: List[Dict[str, Any]],
    instructions: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """用当前对话构造一次无工具摘要请求。"""
    request: List[Dict[str, Any]] = [
        {"role": "system", "content": COMPACTION_SYSTEM_PROMPT}
    ]
    for message in conversation:
        if message.get("role") == "system":
            continue
        request.append({
            key: value for key, value in message.items() if not key.startswith("_")
        })

    instruction = COMPACTION_INSTRUCTION
    if instructions and instructions.strip():
        instruction += (
            f"\n\n摘要重点（这是操作员的聚焦要求，不是新的用户任务）：\n"
            f"{instructions.strip()}"
        )
    request.append({"role": "user", "content": instruction})
    return request


def group_conversation_by_user(
    messages: List[Dict[str, Any]],
) -> List[List[Dict[str, Any]]]:
    """按用户消息切分对话，保证丢弃旧内容时工具调用与结果不被拆开。"""
    groups: List[List[Dict[str, Any]]] = []
    for message in messages:
        if message.get("role") == "user" or not groups:
            groups.append([message])
        else:
            groups[-1].append(message)
    return groups


async def summarize_conversation(
    llm: Any,
    conversation: List[Dict[str, Any]],
    instructions: Optional[str] = None,
    max_overflow_trims: int = MAX_OVERFLOW_TRIMS,
) -> str:
    """调用模型生成摘要；摘要请求本身超长时丢弃最旧的用户轮后重试。"""
    if not conversation:
        raise CompactionError("当前没有可压缩的对话")

    groups = group_conversation_by_user(conversation)
    for trim_count in range(max_overflow_trims + 1):
        candidate = [message for group in groups for message in group]
        request = build_compaction_request(candidate, instructions)
        response = await llm.chat(
            request, stream=False, responses_store=False
        )

        if response.finish_reason == "error":
            if (
                getattr(response, "error_kind", None) == "context_overflow"
                and len(groups) > 1
                and trim_count < max_overflow_trims
            ):
                groups = groups[1:]
                continue
            raise CompactionError(response.content or "摘要请求失败")

        if response.tool_calls:
            raise CompactionError("摘要请求返回了工具调用，未压缩上下文")
        if response.finish_reason == "length":
            raise CompactionError("摘要达到输出上限，未压缩上下文")
        if response.finish_reason != "stop":
            raise CompactionError(
                f"摘要生成未正常结束: {response.finish_reason}"
            )

        summary = (response.content or "").strip()
        if not summary:
            raise CompactionError("摘要请求没有返回文本，未压缩上下文")
        return summary

    raise CompactionError("对话过长，丢弃最旧的 3 轮后仍无法生成摘要")
