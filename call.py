"""统一的 LLM 调用门面。

对外保持 LLMConfig / LLMResponse / LLMClient 的调用方式：
1. LLMConfig 保存接口地址、模型、密钥与默认生成参数；
2. LLMResponse 是调用方看到的统一响应，工具调用固定为 OpenAI 格式；
3. LLMClient 把调用翻译到 core.providers 的协议适配层，并转换成兼容响应。

协议差异、流式解析、推理内容、usage 校准、错误分类与有限重试都在
core.providers / core.llm 中实现。适配层抛出的 LLMError 在这里转换为
finish_reason="error" 的 LLMResponse，其余异常继续向上抛出。
"""

import json
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional

from core.llm import LLMClient as _CoreLLMClient
from core.providers.base import ChatResult, LLMError, RetryWait, Usage

__all__ = ["LLMConfig", "LLMResponse", "LLMClient", "LLMError", "Usage"]


@dataclass
class LLMConfig:
    """LLM 配置。

    api_url 可为完整的对话端点，也可为服务根地址或版本根地址，由协议适配器补全。
    style 取 "auto" 时按 api_url 推断协议（openai / responses / anthropic）。
    temperature、max_tokens、extra_body 是单次调用未指定时的默认值。
    """

    api_url: str
    model: str
    api_key: Optional[str] = None
    timeout: float = 60
    style: str = "auto"
    temperature: float = 0.7
    max_tokens: int = 32768
    extra_body: Optional[Dict[str, Any]] = None
    # 仅 Responses 使用：store=true 保留响应，让后续请求用 previous_response_id 续链。
    responses_store: bool = False


@dataclass
class LLMResponse:
    """统一响应格式。"""

    content: Optional[str] = None
    tool_calls: Optional[List[Dict[str, Any]]] = None
    finish_reason: str = "stop"
    raw: Optional[Dict[str, Any]] = field(default=None, repr=False)
    reasoning: Optional[str] = None
    usage: Optional[Usage] = None
    error_kind: Optional[str] = None
    provider_items: Optional[List[Dict[str, Any]]] = field(default=None, repr=False)
    response_id: Optional[str] = None
    state_reset_reason: Optional[str] = None

    @property
    def is_error(self) -> bool:
        """是否为错误响应。"""
        return self.finish_reason == "error"

    @property
    def has_tool_calls(self) -> bool:
        """是否包含工具调用。"""
        return bool(self.tool_calls)


class LLMClient:
    """统一的 LLM 客户端，兼容原有 LLMConfig 构造与 chat 关键字参数。

    使用示例：
        client = LLMClient(LLMConfig(api_url, model, api_key))

        # 非流式请求
        response = await client.chat(messages)

        # 流式请求（带回调）
        response = await client.chat(
            messages,
            stream=True,
            on_content=lambda c: print(c, end=""),
            on_reasoning=lambda r: print(r, end="")
        )

        # 带工具调用
        response = await client.chat(
            messages,
            tools=TOOLS_SCHEMA,
            tool_choice="auto"
        )

    配置在每次 chat 时读取，修改 client.config 后无需重建客户端。
    """

    def __init__(self, config: LLMConfig):
        self.config = config

    def _build_core(self) -> _CoreLLMClient:
        config = self.config
        return _CoreLLMClient(
            api_url=config.api_url,
            api_key=config.api_key or "",
            model=config.model,
            style=config.style,
            temperature=config.temperature,
            max_tokens=config.max_tokens,
            extra_body=dict(config.extra_body or {}),
            timeout=config.timeout if config.timeout is not None else 60,
            responses_store=config.responses_store,
        )

    async def chat(
        self,
        messages: List[Dict[str, Any]],
        *,
        model: Optional[str] = None,
        tools: Optional[List[Dict[str, Any]]] = None,
        tool_choice: Any = "auto",
        temperature: Optional[float] = None,
        max_tokens: Optional[int] = None,
        stream: bool = False,
        timeout: Optional[float] = None,
        extra_params: Optional[Dict[str, Any]] = None,
        on_content: Optional[Callable[[str], None]] = None,
        on_reasoning: Optional[Callable[[str], None]] = None,
        on_retry_wait: Optional[RetryWait] = None,
        extra_body: Optional[Dict[str, Any]] = None,
        effort: Optional[str] = None,
        previous_response_id: Optional[str] = None,
        delta_messages: Optional[List[Dict[str, Any]]] = None,
        responses_store: Optional[bool] = None,
    ) -> LLMResponse:
        """发送一次聊天请求。

        Args:
            messages: OpenAI 格式的消息列表。
            model: 模型名，省略时使用配置中的模型。
            tools: 工具定义（OpenAI 格式）。
            tool_choice: 工具选择策略，如 "auto" / "none" / "required"。
            temperature: 采样温度，省略时使用配置值。
            max_tokens: 最大输出 token，省略时使用配置值。
            stream: 是否流式请求，默认 False（与既有调用方一致）。
            timeout: 总超时秒数，省略时使用配置值。
            extra_params: 兼容参数，合并进请求 extra_body，优先级最高。
            on_content: 流式文本片段回调。
            on_reasoning: 流式推理内容片段回调。
            on_retry_wait: 等待重试期间的回调，接收 (第几次重试, 最多重试次数, 等待秒数)。
            extra_body: 单次请求的额外顶层字段，覆盖配置里的同名字段。
            effort: 思考强度原始取值；由协议适配器放入对应字段，省略时不发送。

        Returns:
            LLMResponse: 统一响应；适配层的 LLMError 会转为错误响应。
        """
        request_extra: Dict[str, Any] = {}
        if extra_body:
            request_extra.update(extra_body)
        if extra_params:
            request_extra.update(extra_params)

        effective_timeout = self.config.timeout if timeout is None else timeout
        try:
            result = await self._build_core().chat(
                messages,
                model=model,
                tools=tools,
                tool_choice=tool_choice,
                temperature=temperature,
                max_tokens=max_tokens,
                stream=stream,
                timeout=effective_timeout,
                extra_body=request_extra,
                effort=effort,
                previous_response_id=previous_response_id,
                delta_messages=delta_messages,
                responses_store=responses_store,
                on_delta=on_content,
                on_reasoning=on_reasoning,
                on_retry_wait=on_retry_wait,
            )
        except LLMError as exc:
            if exc.status:
                message = f"API错误 [{exc.status}]: {exc.message}"
            elif exc.kind == "network":
                message = f"网络请求失败: {exc.message}"
            else:
                message = f"API错误: {exc.message}"
            return LLMResponse(
                content=message,
                finish_reason="error",
                error_kind=exc.kind,
            )

        return self._to_response(result)

    async def list_models(self, model: Optional[str] = None) -> List[str]:
        """通过当前协议的适配器获取模型列表；失败时保留原始异常语义。"""
        return await self._build_core().list_models(model or self.config.model or "")

    @classmethod
    def _to_response(cls, result: ChatResult) -> LLMResponse:
        tool_calls: Optional[List[Dict[str, Any]]] = None
        if result.tool_calls:
            tool_calls = [
                cls._normalize_tool_call(index, tool_call)
                for index, tool_call in enumerate(result.tool_calls)
            ]
        return LLMResponse(
            content=result.content,
            tool_calls=tool_calls,
            finish_reason=result.finish_reason or "stop",
            raw=result.raw,
            provider_items=list(result.provider_items) if result.provider_items else None,
            reasoning=result.reasoning,
            usage=result.usage,
            response_id=result.response_id,
            state_reset_reason=result.state_reset_reason,
        )

    @staticmethod
    def _normalize_tool_call(index: int, tool_call: Any) -> Dict[str, Any]:
        """把适配层的工具调用归一成 OpenAI 的 id/function.name/arguments。"""
        raw = tool_call if isinstance(tool_call, dict) else {}
        function = raw.get("function")
        if not isinstance(function, dict):
            function = {}

        name = function.get("name")
        if not name:
            name = raw.get("name") or ""

        arguments = function.get("arguments")
        if arguments is None:
            arguments = raw.get("arguments")
        if arguments is None:
            arguments = raw.get("input")
        if arguments is None:
            arguments = "{}"
        if not isinstance(arguments, str):
            arguments = json.dumps(arguments, ensure_ascii=False)

        call_id = raw.get("id") or f"call_{index}"
        return {
            "id": str(call_id),
            "type": "function",
            "function": {"name": str(name), "arguments": arguments},
        }
