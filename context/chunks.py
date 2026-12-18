#!/usr/bin/env python
"""
语块系统 - 上下文管理架构
通过语块来管理上下文
"""

from dataclasses import dataclass, field
from datetime import datetime
from typing import List, Dict, Any, Optional, Literal, Tuple
from enum import Enum
import copy
import re
from colorama import Fore, Style

from .compaction import format_compact_summary


class ChunkType(Enum):
    """语块类型枚举"""
    SYSTEM = "system"          # 系统提示词
    USER = "user"              # 用户输入
    ASSISTANT = "assistant"    # AI生成
    THOUGHT = "thought"        # AI内部思考
    TOOL_CALL = "tool_call"    # 工具调用
    TOOL_RESULT = "tool_result"  # 工具结果
    COMPACT = "compact_summary"  # 上下文压缩摘要，同时标记新的上下文起点
    REMINDER = "reminder"      # 请求前生成的上下文提醒，作为 user 角色附加在末尾
    SHELL = "shell"            # 旧会话中遗留的终端快照；不再生成，也不进入模型上下文


PROTECTED_CHUNK_TYPES = frozenset(
    {ChunkType.SYSTEM, ChunkType.COMPACT, ChunkType.REMINDER}
)


def format_reminder(content: str) -> str:
    """把提醒正文包装成模型可见的 system-reminder 用户消息。"""
    safe = re.sub(
        r"</(system-reminder)(\s*)>",
        lambda match: "<\\/" + match.group(1) + match.group(2) + ">",
        content,
        flags=re.IGNORECASE,
    )
    return f"<system-reminder>\n{safe}\n</system-reminder>"


@dataclass
class Chunk:
    """
    语块 - 上下文的基本单元
    
    每个语块在创建时就知道自己的类型，
    不需要通过检测关键词来判断
    """
    content: str                    # 内容
    chunk_type: ChunkType           # 类型
    timestamp: datetime = field(default_factory=datetime.now)
    tokens: int = 0                 # token数量
    metadata: Dict[str, Any] = field(default_factory=dict)
    
    def __str__(self) -> str:
        """字符串表示（不带颜色）"""
        return self.content
    
    def colored_str(self) -> str:
        """带颜色的字符串表示"""
        color_map = {
            ChunkType.SYSTEM: Fore.RED,       # 系统注入 - 红色
            ChunkType.USER: Fore.WHITE,       # 用户输入 - 白色
            ChunkType.ASSISTANT: Fore.GREEN,  # AI生成 - 绿色
            ChunkType.THOUGHT: Fore.CYAN,     # 内部思考 - 青色
            ChunkType.TOOL_CALL: Fore.CYAN,       # 工具调用 - 青色
            ChunkType.TOOL_RESULT: Fore.YELLOW,   # 工具结果 - 黄色
            ChunkType.COMPACT: Fore.CYAN,         # 上下文压缩摘要 - 青色
            ChunkType.REMINDER: Fore.CYAN,        # 上下文提醒 - 青色
            ChunkType.SHELL: Fore.MAGENTA,        # Shell输出 - 紫色
        }
        
        color = color_map.get(self.chunk_type, Fore.WHITE)
        return f"{color}{self.content}{Style.RESET_ALL}"
    
    def estimate_tokens(self) -> int:
        """估算token数量"""
        if self.tokens > 0:
            return self.tokens
        # 粗略估算：4个字符约1个token
        self.tokens = len(self.content) // 4
        return self.tokens


def _chunk_from_json(item: Any, index: int) -> Chunk:
    """把一个 to_json() 导出的语块字典还原为 Chunk。

    字段不合法时直接抛出 TypeError / ValueError，不做静默修补。
    """
    if not isinstance(item, dict):
        raise TypeError(f"chunk[{index}] 必须是字典")
    for field_name in ("type", "content", "timestamp"):
        if field_name not in item:
            raise ValueError(f"chunk[{index}] 缺少 {field_name}")

    type_value = item["type"]
    if not isinstance(type_value, str):
        raise TypeError(f"chunk[{index}].type 必须是字符串")
    legacy_time_context = type_value == "time_context"
    if legacy_time_context:
        chunk_type = ChunkType.REMINDER
    else:
        try:
            chunk_type = ChunkType(type_value)
        except ValueError as exc:
            raise ValueError(
                f"chunk[{index}].type 不是已知语块类型: {type_value!r}"
            ) from exc

    content = item["content"]
    if not isinstance(content, str):
        raise TypeError(f"chunk[{index}].content 必须是字符串")

    timestamp_value = item["timestamp"]
    if not isinstance(timestamp_value, str):
        raise TypeError(f"chunk[{index}].timestamp 必须是 ISO 8601 字符串")
    try:
        timestamp = datetime.fromisoformat(timestamp_value)
    except ValueError as exc:
        raise ValueError(
            f"chunk[{index}].timestamp 不是有效的 ISO 8601 时间: {timestamp_value!r}"
        ) from exc

    metadata_value = item.get("metadata", {})
    if not isinstance(metadata_value, dict):
        raise TypeError(f"chunk[{index}].metadata 必须是字典")
    metadata = copy.deepcopy(metadata_value)
    if legacy_time_context:
        metadata.setdefault("source", "time-context")

    tokens_value = item.get("tokens")
    if tokens_value is None:
        chunk = Chunk(
            content=content,
            chunk_type=chunk_type,
            timestamp=timestamp,
            metadata=metadata,
        )
        chunk.estimate_tokens()
        return chunk
    if isinstance(tokens_value, bool) or not isinstance(tokens_value, int):
        raise TypeError(f"chunk[{index}].tokens 必须是整数")
    if tokens_value < 0:
        raise ValueError(f"chunk[{index}].tokens 不能为负数")
    return Chunk(
        content=content,
        chunk_type=chunk_type,
        timestamp=timestamp,
        tokens=tokens_value,
        metadata=metadata,
    )


class ChunkManager:
    """
    语块管理器 - 管理整个对话的上下文
    """
    
    def __init__(self, max_tokens: int = 64000, tools_schema: Optional[List[Dict]] = None):
        """初始化
        
        Args:
            max_tokens: 最大token数
            tools_schema: 工具定义schema（OpenAI格式）
        """
        self.chunks: List[Chunk] = []
        self.max_tokens = max_tokens
        self.current_tokens = 0
        self.tools_schema = tools_schema or []
        self.tools_tokens = self._estimate_tools_tokens()
    
    def _estimate_tools_tokens(self) -> int:
        """估算工具schema的token数"""
        if not self.tools_schema:
            return 0
        import json
        tools_json = json.dumps(self.tools_schema, ensure_ascii=False)
        # 粗略估算：4个字符约1个token
        return len(tools_json) // 4

    def _last_compaction_index(self) -> int:
        """返回最近一次压缩摘要的位置；没有压缩时为 -1。"""
        for index in range(len(self.chunks) - 1, -1, -1):
            if self.chunks[index].chunk_type == ChunkType.COMPACT:
                return index
        return -1

    def get_active_chunks(self) -> List[Tuple[int, "Chunk"]]:
        """返回模型可见的活动语块及其真实索引。

        系统提示词始终参与请求；普通消息只保留最近一次压缩摘要之后的部分。
        更早的语块仍留在 chunks 中，作为会话历史，不再进入模型上下文。
        """
        boundary = self._last_compaction_index()
        return [
            (index, chunk)
            for index, chunk in enumerate(self.chunks)
            if chunk.chunk_type == ChunkType.SYSTEM or index >= boundary
        ]

    def _recalculate_tokens(self) -> None:
        """按活动语块重新计算消息 token 数。"""
        self.current_tokens = sum(
            chunk.tokens for _, chunk in self.get_active_chunks()
        )
    
    def add_chunk(self, content: str, chunk_type: ChunkType, 
                  metadata: Optional[Dict[str, Any]] = None) -> Chunk:
        """
        添加语块
        
        在添加时就明确标记类型，不需要后续猜测
        """
        chunk = Chunk(
            content=content,
            chunk_type=chunk_type,
            metadata=metadata or {}
        )
        chunk.estimate_tokens()
        self.chunks.append(chunk)
        self.current_tokens += chunk.tokens
        return chunk
    
    def add_system_prompt(self, prompt: str) -> Chunk:
        """添加系统提示词（注入）"""
        return self.add_chunk(prompt, ChunkType.SYSTEM)

    def update_latest_system_prompt(self, prompt: str) -> Chunk:
        """更新最近的系统提示词内容"""
        for chunk in reversed(self.chunks):
            if chunk.chunk_type == ChunkType.SYSTEM:
                if chunk.content != prompt:
                    # 旧链路里保存的是旧系统提示词，不能继续用 previous_response_id。
                    self._invalidate_responses_state_from(0)
                chunk.content = prompt
                chunk.tokens = 0
                chunk.estimate_tokens()
                self._recalculate_tokens()
                return chunk
        return self.add_system_prompt(prompt)
    
    def add_user_input(self, input_text: str) -> Chunk:
        """添加用户输入"""
        return self.add_chunk(input_text, ChunkType.USER)
    
    def add_assistant_response(
        self,
        response: str,
        tool_calls: Optional[List[Dict]] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> Chunk:
        """添加AI回复（生成）
        
        Args:
            response: 回复内容
            tool_calls: 工具调用列表（OpenAI格式）
            metadata: 随消息保存的附加信息（例如展示过的思考）
        """
        data = copy.deepcopy(metadata) if metadata else {}
        if tool_calls:
            data['tool_calls'] = tool_calls
        return self.add_chunk(response or "", ChunkType.ASSISTANT, metadata=data)
    
    def add_thought(self, thought: str) -> Chunk:
        """添加AI思考（内部）"""
        return self.add_chunk(thought, ChunkType.THOUGHT)
    
    def add_tool_call(self, tool_info: str) -> Chunk:
        """添加工具调用"""
        return self.add_chunk(tool_info, ChunkType.TOOL_CALL)
    
    def add_tool_result(self, result: str, tool_call_id: str = None, tool_name: str = None,
                        max_call_pairs: int = 0) -> Chunk:
        """添加工具结果
        
        Args:
            result: 工具执行结果
            tool_call_id: 工具调用ID（OpenAI标准）
            tool_name: 工具名称
            max_call_pairs: 最大配对数量，超出时删除最旧的 (tool_call + tool_result)
        """
        metadata = {}
        if tool_call_id:
            metadata['tool_call_id'] = tool_call_id
        if tool_name:
            metadata['name'] = tool_name
        
        # 添加新的 tool_result
        chunk = self.add_chunk(result, ChunkType.TOOL_RESULT, metadata=metadata)
        
        # 如果设置了 max_call_pairs，执行配对清理
        if max_call_pairs > 0 and tool_name:
            self._enforce_max_call_pairs(tool_name, max_call_pairs)
        
        return chunk

    def add_compact_summary(
        self,
        summary: str,
        *,
        instructions: Optional[str] = None,
        context_tokens_before: int = 0,
    ) -> Chunk:
        """追加一个压缩摘要；此前的普通语块从模型上下文中退出。"""
        cleaned = summary.strip()
        if not cleaned:
            raise ValueError("压缩摘要不能为空")

        metadata: Dict[str, Any] = {
            "context_tokens_before": int(context_tokens_before),
        }
        if instructions and instructions.strip():
            metadata["instructions"] = instructions.strip()
        chunk = self.add_chunk(cleaned, ChunkType.COMPACT, metadata=metadata)
        self._recalculate_tokens()
        return chunk

    def add_reminder(
        self,
        content: str,
        source: str,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> Chunk:
        """追加一条模型可见的上下文提醒（发送时包装为 user 角色的 system-reminder）。"""
        if not isinstance(source, str) or not source.strip():
            raise ValueError("提醒来源必须是非空字符串")
        if not isinstance(content, str) or not content.strip():
            raise ValueError("提醒内容必须是非空字符串")
        data = copy.deepcopy(metadata) if metadata else {}
        data["source"] = source
        return self.add_chunk(content, ChunkType.REMINDER, metadata=data)
    
    def _enforce_max_call_pairs(self, tool_name: str, max_pairs: int):
        """
        强制执行配对数量限制
        
        删除最旧的 (tool_call + tool_result) 配对，直到数量 <= max_pairs
        """
        # 1. 找出该工具的所有 tool_result 及其 tool_call_id
        boundary = self._last_compaction_index()
        tool_results = []
        for i, chunk in enumerate(self.chunks):
            if i < boundary:
                continue
            if (chunk.chunk_type == ChunkType.TOOL_RESULT and 
                chunk.metadata.get('name') == tool_name):
                tool_results.append({
                    'index': i,
                    'chunk': chunk,
                    'tool_call_id': chunk.metadata.get('tool_call_id')
                })
        
        # 2. 如果数量超过限制，删除最旧的配对
        while len(tool_results) > max_pairs:
            oldest = tool_results.pop(0)  # 最旧的
            tool_call_id = oldest['tool_call_id']
            
            # 删除对应的 tool_call（在 assistant 消息的 tool_calls 中）
            self._remove_tool_call_by_id(tool_call_id)
            
            # 删除 tool_result chunk
            self._remove_chunk_by_tool_call_id(tool_call_id)
        self._recalculate_tokens()
    
    @staticmethod
    def _prune_provider_items(chunk: 'Chunk', removed_call_ids):
        """移除与已删工具调用对应的 Responses 输出条目。"""
        if not removed_call_ids:
            return
        # 助手输出已改变，基于它的服务端链路也不再成立。
        chunk.metadata.pop("responses_state", None)
        items = chunk.metadata.get("provider_items")
        if not isinstance(items, list):
            return
        filtered = [
            item for item in items
            if not (
                isinstance(item, dict)
                and item.get("type") == "function_call"
                and str(item.get("call_id") or "") in removed_call_ids
            )
        ]
        if filtered:
            chunk.metadata["provider_items"] = filtered
        else:
            chunk.metadata.pop("provider_items", None)

    def _invalidate_provider_items_from(self, index: int) -> None:
        """历史内容被编辑后，不再回放由旧历史生成的 Responses 条目。"""
        self._invalidate_responses_state_from(index)
        for chunk in self.chunks[max(index, 0):]:
            if chunk.chunk_type == ChunkType.ASSISTANT:
                chunk.metadata.pop("provider_items", None)

    def _invalidate_responses_state_from(self, index: int) -> None:
        """该位置及其后的助手不再引用旧的 Responses 服务端链路。"""
        for chunk in self.chunks[max(index, 0):]:
            if chunk.chunk_type == ChunkType.ASSISTANT:
                chunk.metadata.pop("responses_state", None)

    def _remove_tool_call_by_id(self, tool_call_id: str):
        """
        从 assistant 消息中移除指定的 tool_call
        
        如果 assistant 消息的 tool_calls 变空，则删除整个 assistant 消息
        """
        boundary = self._last_compaction_index()
        for i in range(max(boundary, 0), len(self.chunks)):
            chunk = self.chunks[i]
            if chunk.chunk_type == ChunkType.ASSISTANT and 'tool_calls' in chunk.metadata:
                tool_calls = chunk.metadata['tool_calls']
                # 找到并移除匹配的 tool_call
                new_tool_calls = [tc for tc in tool_calls if tc.get('id') != tool_call_id]
                
                if len(new_tool_calls) < len(tool_calls):
                    self._invalidate_responses_state_from(i)
                    self._prune_provider_items(chunk, {str(tool_call_id)})
                    # 找到了，更新或删除
                    if len(new_tool_calls) == 0 and not chunk.content:
                        # tool_calls 为空且无文本内容，删除整个 assistant chunk
                        self.chunks.pop(i)
                    else:
                        # 还有其他 tool_calls 或有文本内容，只更新
                        chunk.metadata['tool_calls'] = new_tool_calls
                    return
    
    def _remove_chunk_by_tool_call_id(self, tool_call_id: str):
        """删除指定 tool_call_id 的 tool_result chunk"""
        boundary = self._last_compaction_index()
        for i in range(max(boundary, 0), len(self.chunks)):
            chunk = self.chunks[i]
            if (chunk.chunk_type == ChunkType.TOOL_RESULT and 
                chunk.metadata.get('tool_call_id') == tool_call_id):
                self._invalidate_responses_state_from(i)
                self.chunks.pop(i)
                return
    
    def get_context_for_llm(
        self, *, after_index: Optional[int] = None
    ) -> List[Dict[str, Any]]:
        """
        获取用于LLM的上下文（完整支持OpenAI Function Calling）
        
        将语块转换为OpenAI标准消息格式，支持tool_calls和tool角色。
        终端输出作为普通工具结果进入上下文，不再有独立的屏幕快照语块。

        after_index 指定后只返回该语块之后的新消息；更早的系统提示词
        已经属于服务端续链的历史，不再重复返回。
        """
        messages = []
        
        # 不再合并，而是逐个处理以保持tool_calls结构
        current_system_content = []
        boundary = self._last_compaction_index()

        for index, chunk in enumerate(self.chunks):
            # 压缩边界之前的普通语块只留作历史，不再发送给模型；
            # 系统提示词始终属于请求的一部分。
            if index < boundary and chunk.chunk_type != ChunkType.SYSTEM:
                continue

            # 跳过思考语块和工具调用语块
            if chunk.chunk_type in [ChunkType.THOUGHT, ChunkType.TOOL_CALL, ChunkType.SHELL]:
                continue
            
            # 系统提示词 - 合并为一个system消息
            if chunk.chunk_type == ChunkType.SYSTEM:
                if after_index is not None and index <= after_index:
                    continue
                current_system_content.append(chunk.content)
                continue
            
            # 如果有累积的系统内容，先添加
            if current_system_content:
                messages.append({
                    "role": "system",
                    "content": "\n".join(current_system_content)
                })
                current_system_content = []

            if after_index is not None and index <= after_index:
                continue
            
            # 用户输入
            if chunk.chunk_type == ChunkType.USER:
                messages.append({
                    "role": "user",
                    "content": chunk.content
                })
            
            # AI回复（可能包含tool_calls）
            elif chunk.chunk_type == ChunkType.ASSISTANT:
                if not chunk.content and not chunk.metadata.get("tool_calls"):
                    # 空回复只用于标记本轮正常结束，不发送空 assistant 消息。
                    continue
                msg = {
                    "role": "assistant",
                    "content": chunk.content if chunk.content else None
                }
                # 添加tool_calls（如果有）
                if 'tool_calls' in chunk.metadata:
                    msg['tool_calls'] = chunk.metadata['tool_calls']
                if chunk.metadata.get("provider_items"):
                    msg["_provider_items"] = copy.deepcopy(
                        chunk.metadata["provider_items"]
                    )
                messages.append(msg)
            
            # 工具结果
            elif chunk.chunk_type == ChunkType.TOOL_RESULT:
                msg = {
                    "role": "tool",
                    "content": chunk.content
                }
                # 添加tool_call_id和name（OpenAI标准要求）
                if 'tool_call_id' in chunk.metadata:
                    msg['tool_call_id'] = chunk.metadata['tool_call_id']
                if 'name' in chunk.metadata:
                    msg['name'] = chunk.metadata['name']
                messages.append(msg)

            # 压缩摘要：以明确标记的用户消息发送，避免伪装成助手或工具结果
            elif chunk.chunk_type == ChunkType.COMPACT:
                messages.append({
                    "role": "user",
                    "content": format_compact_summary(chunk.content),
                })

            # 上下文提醒：以 user 角色发送的 system-reminder，不伪装成真实用户输入
            elif chunk.chunk_type == ChunkType.REMINDER:
                messages.append({
                    "role": "user",
                    "content": format_reminder(chunk.content),
                })
            
        # 添加剩余的系统内容
        if current_system_content:
            messages.append({
                "role": "system",
                "content": "\n".join(current_system_content)
            })
        
        return messages

    def get_responses_continuation(
        self, model: str
    ) -> Optional[Tuple[str, List[Dict[str, Any]]]]:
        """返回 Responses 续链所需的上一响应 ID 与新增消息。

        只有活动上下文中最后一条对模型可见的助手消息仍持有服务端状态，
        且模型未改变时才续链。任何历史编辑、删除或工具调用裁剪都会清除
        受影响助手的状态，使这里返回 None 并让下一次请求重新发送完整上下文。
        """
        anchor_index: Optional[int] = None
        anchor: Optional[Chunk] = None
        for index, chunk in self.get_active_chunks():
            if (
                chunk.chunk_type == ChunkType.ASSISTANT
                and (chunk.content or chunk.metadata.get("tool_calls"))
            ):
                anchor_index = index
                anchor = chunk
        if anchor is None or anchor_index is None:
            return None

        state = anchor.metadata.get("responses_state")
        if not isinstance(state, dict):
            return None
        response_id = state.get("response_id")
        if not isinstance(response_id, str) or not response_id.strip():
            return None
        if state.get("model") != model:
            return None
        return response_id.strip(), self.get_context_for_llm(
            after_index=anchor_index
        )
    
    def print_context(self, show_types: bool = True, use_colors: bool = True, show_llm_view: bool = True):
        """
        打印完整上下文 - 显示LLM实际看到的内容
        
        Args:
            show_types: 是否显示语块类型
            use_colors: 是否使用颜色
            show_llm_view: 是否显示LLM实际看到的消息（推荐，内容一致）
        """
        print("\n" + "="*60)
        print("📚 完整上下文（LLM实际视角）")
        print("="*60)
        
        # 显示完整工具定义（橙色）- LLM通过tools参数看到的
        if self.tools_schema:
            tool_label = "[TOOLS] (通过API的tools参数传递，不在messages中)"
            if use_colors:
                tool_label = f"{Fore.LIGHTRED_EX}{tool_label}{Style.RESET_ALL}"  # 橙色
            print(f"\n{tool_label}")
            
            # 显示每个工具的完整定义
            for tool in self.tools_schema:
                func = tool['function']
                func_name = func['name']
                func_desc = func.get('description', '无描述')
                params = func.get('parameters', {}).get('properties', {})
                required = func.get('parameters', {}).get('required', [])
                
                # 工具名称和描述
                tool_header = f"\n  🔧 {func_name}"
                if use_colors:
                    tool_header = f"{Fore.LIGHTRED_EX}{tool_header}{Style.RESET_ALL}"
                print(tool_header)
                
                desc_text = f"     {func_desc}"
                if use_colors:
                    desc_text = f"{Fore.LIGHTRED_EX}{desc_text}{Style.RESET_ALL}"
                print(desc_text)
                
                # 参数列表
                if params:
                    params_text = "     参数:"
                    if use_colors:
                        params_text = f"{Fore.LIGHTRED_EX}{params_text}{Style.RESET_ALL}"
                    print(params_text)
                    
                    for param_name, param_info in params.items():
                        param_type = param_info.get('type', 'unknown')
                        param_desc = param_info.get('description', '无描述')
                        is_required = " (必需)" if param_name in required else " (可选)"
                        
                        param_line = f"       - {param_name} ({param_type}){is_required}: {param_desc}"
                        if use_colors:
                            param_line = f"{Fore.LIGHTRED_EX}{param_line}{Style.RESET_ALL}"
                        print(param_line)
        
        # 获取LLM实际看到的消息（OpenAI标准格式）
        messages = self.get_context_for_llm()
        
        # 直接按照真实的OpenAI消息格式打印
        for i, msg in enumerate(messages):
            role = msg.get('role', 'unknown')
            content = msg.get('content')
            
            # 显示OpenAI标准的role（直接从消息中获取，不硬编码）
            role_label = f"[{role}]"  # 保持原始role名称
            if use_colors:
                if role == 'system':
                    role_label = f"{Fore.RED}{role_label}{Style.RESET_ALL}"  # 系统提示词：红色
                elif role == 'user':
                    role_label = f"{Fore.WHITE}{role_label}{Style.RESET_ALL}"  # 用户输入：白色
                elif role == 'assistant':
                    role_label = f"{Fore.GREEN}{role_label}{Style.RESET_ALL}"  # LLM生成：绿色
                elif role == 'tool':
                    role_label = f"{Fore.YELLOW}{role_label}{Style.RESET_ALL}"  # 工具结果：黄色
                else:
                    # 其他未知role也能正常显示
                    role_label = f"{Fore.WHITE}{role_label}{Style.RESET_ALL}"
            
            print(f"\n{role_label}")
            
            # 内容
            if content:
                # 根据role设置内容颜色
                if use_colors:
                    if role == 'system':
                        print(f"{Fore.RED}{content}{Style.RESET_ALL}")  # 系统提示词：红色
                    elif role == 'user':
                        print(f"{Fore.WHITE}{content}{Style.RESET_ALL}")  # 用户输入：白色
                    elif role == 'assistant':
                        print(f"{Fore.GREEN}{content}{Style.RESET_ALL}")  # LLM生成：绿色
                    elif role == 'tool':
                        print(f"{Fore.YELLOW}{content}{Style.RESET_ALL}")  # 工具结果：黄色
                    else:
                        print(content)
                else:
                    print(content)
            else:
                # 内容为空时显示占位符
                placeholder = "[无文本内容]"
                if use_colors:
                    placeholder = f"{Fore.LIGHTBLACK_EX}{placeholder}{Style.RESET_ALL}"
                print(placeholder)
            
            # 显示tool_calls（如果有）- 工具调用：青色
            if 'tool_calls' in msg:
                tool_calls = msg['tool_calls']
                tc_label = f"  🔧 tool_calls ({len(tool_calls)}个):"
                if use_colors:
                    tc_label = f"{Fore.CYAN}{tc_label}{Style.RESET_ALL}"  # 青色
                print(tc_label)
                
                for tc in tool_calls:
                    tc_id = tc.get('id', 'unknown')
                    func_name = tc.get('function', {}).get('name', 'unknown')
                    func_args = tc.get('function', {}).get('arguments', '{}')
                    
                    tc_info = f"    • {func_name}({func_args})"
                    if use_colors:
                        tc_info = f"{Fore.CYAN}{tc_info}{Style.RESET_ALL}"  # 青色
                    print(tc_info)
                    
                    tc_id_info = f"      id: {tc_id}"
                    if use_colors:
                        tc_id_info = f"{Fore.CYAN}{tc_id_info}{Style.RESET_ALL}"  # 青色（ID也是工具调用的一部分）
                    print(tc_id_info)
            
            # 显示tool相关字段（如果有）- 工具结果元数据：黄色
            if 'tool_call_id' in msg or 'name' in msg:
                tool_info = []
                if 'name' in msg:
                    tool_info.append(f"tool_name: {msg['name']}")
                if 'tool_call_id' in msg:
                    tool_info.append(f"tool_call_id: {msg['tool_call_id']}")
                
                info_str = f"  📎 {' | '.join(tool_info)}"
                if use_colors:
                    info_str = f"{Fore.YELLOW}{info_str}{Style.RESET_ALL}"  # 黄色（和tool结果一致）
                print(info_str)
        
        print("\n" + "="*60)
        print(f"消息数量: {len(messages)} 条")
        total_tokens = self.current_tokens + self.tools_tokens
        print(f"消息Token数: {self.current_tokens}")
        if self.tools_tokens > 0:
            print(f"工具Token数: {self.tools_tokens}")
        print(f"总Token数: {total_tokens}/{self.max_tokens} "
              f"({total_tokens/self.max_tokens*100:.1f}%)")
        print("="*60)
    
    def print_mixed_response(self, response_chunks: List[Chunk]):
        """
        打印混合响应（一段话中包含不同类型的语块）
        
        这是更高级的显示方式，将多个语块合并成一段自然的输出
        """
        # 将连续的语块合并成一个输出流
        output = ""
        for chunk in response_chunks:
            if chunk.chunk_type == ChunkType.SYSTEM:
                # 注入的内容 - 红色
                output += f"{Fore.RED}{chunk.content}{Style.RESET_ALL}"
            elif chunk.chunk_type == ChunkType.ASSISTANT:
                # AI生成的内容 - 绿色
                output += f"{Fore.GREEN}{chunk.content}{Style.RESET_ALL}"
            else:
                # 其他 - 默认颜色
                output += chunk.content
        
        print(output)
    
    def clear(self):
        """清空上下文（保留系统提示词）"""
        system_chunks = [c for c in self.chunks if c.chunk_type == ChunkType.SYSTEM]
        self.chunks = system_chunks
        self._recalculate_tokens()
    
    # ==================== 对话编辑功能 ====================
    
    def get_editable_chunks(self) -> List[Tuple[int, 'Chunk']]:
        """获取当前活动上下文中可由用户手动编辑的语块。

        系统提示词、压缩摘要和上下文提醒不可编辑。压缩摘要同时是活动
        上下文的边界，删除它会让更早的历史重新生效，因此不把它暴露为
        可删除语块。
        
        Returns:
            [(index, chunk), ...] 列表，index 是在 self.chunks 中的真实索引
        """
        editable = []
        for i, chunk in self.get_active_chunks():
            if chunk.chunk_type not in PROTECTED_CHUNK_TYPES:
                editable.append((i, chunk))
        return editable
    
    def get_chunk_by_index(self, index: int) -> Optional['Chunk']:
        """根据索引获取语块"""
        if 0 <= index < len(self.chunks):
            return self.chunks[index]
        return None
    
    def delete_chunk(self, index: int) -> bool:
        """删除指定索引的语块
        
        Args:
            index: 在 self.chunks 中的真实索引
            
        Returns:
            是否删除成功
        """
        if 0 <= index < len(self.chunks):
            chunk = self.chunks[index]
            boundary = self._last_compaction_index()
            if chunk.chunk_type in PROTECTED_CHUNK_TYPES:
                return False
            if boundary != -1 and index < boundary:
                return False
            
            # 如果是 assistant 消息且有 tool_calls，需要同时删除对应的 tool_result
            tool_call_ids = []
            if chunk.chunk_type == ChunkType.ASSISTANT and 'tool_calls' in chunk.metadata:
                tool_call_ids = [tc.get('id') for tc in chunk.metadata['tool_calls']]
            
            # 如果是 tool_result，需要从对应的 assistant 消息中移除 tool_call
            tool_call_id = None
            if chunk.chunk_type == ChunkType.TOOL_RESULT:
                tool_call_id = chunk.metadata.get('tool_call_id')
            
            # 删除语块
            self.chunks.pop(index)
            self._invalidate_provider_items_from(index)
            if tool_call_ids:
                self.chunks = [
                    c for i, c in enumerate(self.chunks)
                    if not (
                        i >= boundary
                        and c.chunk_type == ChunkType.TOOL_RESULT
                        and c.metadata.get('tool_call_id') in tool_call_ids
                    )
                ]
            if tool_call_id:
                self._remove_tool_call_by_id(tool_call_id)
            self._recalculate_tokens()
            return True
        return False
    
    def delete_chunks_from(self, index: int) -> int:
        """删除从指定索引开始的所有语块（用于回滚到某个点）
        
        Args:
            index: 在 self.chunks 中的真实索引
            
        Returns:
            删除的语块数量
        """
        if index < 0 or index >= len(self.chunks):
            return 0
        
        # 不允许删除系统提示词，也不允许跨过压缩边界删除摘要和旧历史
        if self.chunks[index].chunk_type == ChunkType.SYSTEM:
            return 0
        boundary = self._last_compaction_index()
        if boundary != -1 and index <= boundary:
            return 0
        
        deleted_count = len(self.chunks) - index
        
        # 截断
        self.chunks = self.chunks[:index]
        self._recalculate_tokens()
        
        return deleted_count
    
    def edit_chunk_content(self, index: int, new_content: str) -> bool:
        """编辑指定语块的内容
        
        Args:
            index: 在 self.chunks 中的真实索引
            new_content: 新内容
            
        Returns:
            是否编辑成功
        """
        if 0 <= index < len(self.chunks):
            chunk = self.chunks[index]
            boundary = self._last_compaction_index()
            if chunk.chunk_type in PROTECTED_CHUNK_TYPES:
                return False
            if boundary != -1 and index < boundary:
                return False
            
            # 历史前缀已经改变，旧的 Responses 推理/消息条目不能再回放。
            self._invalidate_provider_items_from(index)
            # 更新内容和 token 数
            chunk.content = new_content
            chunk.tokens = 0
            chunk.estimate_tokens()
            self._recalculate_tokens()
            
            return True
        return False
    
    def get_chunk_preview(self, chunk: 'Chunk', max_length: int = 50) -> str:
        """获取语块的预览文本
        
        Args:
            chunk: 语块
            max_length: 最大长度
            
        Returns:
            预览文本
        """
        content = chunk.content.replace('\n', ' ').strip()
        if len(content) > max_length:
            content = content[:max_length - 3] + "..."
        return content
    
    def to_json(self) -> List[Dict[str, Any]]:
        """导出为JSON格式（列表顺序即语块顺序，包含所有语块类型）

        metadata 返回深拷贝，调用方修改导出结果不会影响管理器内部状态。
        """
        return [
            {
                "content": chunk.content,
                "type": chunk.chunk_type.value,
                "timestamp": chunk.timestamp.isoformat(),
                "tokens": chunk.tokens,
                "metadata": copy.deepcopy(chunk.metadata)
            }
            for chunk in self.chunks
        ]

    @classmethod
    def from_json(cls, data: List[Dict[str, Any]], max_tokens: int = 64000,
                  tools_schema: Optional[List[Dict]] = None) -> 'ChunkManager':
        """从 to_json() 的导出结果恢复 ChunkManager。

        恢复每个 Chunk 的类型、内容、时间戳、tokens、metadata 及顺序，
        并根据恢复出的语块重新计算 current_tokens / tools_tokens。
        max_tokens 与 tools_schema 属于运行时配置，由调用方传入。
        数据不合法时抛出 TypeError / ValueError，不做静默修补。
        """
        if not isinstance(data, (list, tuple)):
            raise TypeError("data 必须是 Chunk 字典列表")
        manager = cls(max_tokens=max_tokens, tools_schema=tools_schema)
        manager.chunks = [
            _chunk_from_json(item, index) for index, item in enumerate(data)
        ]
        manager._recalculate_tokens()
        manager.tools_tokens = manager._estimate_tools_tokens()
        return manager
