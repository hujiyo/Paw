#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""OpenAI Responses API 协议适配。

Responses 用带类型的 input/output 条目代替 Chat Completions 的 messages 和
choices。流式事件也是具名的语义事件，工具参数、推理摘要和最终状态各自
有不同的生命周期；这里把这些差异都翻译成项目内部的 ChatResult。
"""

import copy
import json
from typing import Any, Callable, Dict, List, Optional

from core.providers.base import (
    DEFAULT_TIMEOUT,
    ChatRequest,
    ChatResult,
    LLMError,
    Provider,
    RetryWait,
    Usage,
    fetch_models,
    openai_endpoint,
)


class ResponsesProvider(Provider):
    name = "responses"

    def __init__(self, url: str, key: str, extra_body: Optional[Dict[str, Any]] = None):
        super().__init__(self._normalize_url(url), key, extra_body)
        self.supports_reasoning = True

    @staticmethod
    def _normalize_url(url: str) -> str:
        """把服务根地址或版本根地址补全为 Responses 端点。"""
        return openai_endpoint(url, "/responses")

    def _headers(self) -> Dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self.key:
            headers["Authorization"] = f"Bearer {self.key}"
        return headers

    def build_payload(
        self,
        model: str,
        request: ChatRequest,
        *,
        allow_continuation: bool = True,
    ) -> Dict[str, Any]:
        extra_fields = dict(self.extra_body)
        extra_fields.update(request.extra_body or {})
        # extra_body.store 与普通字段一样优先于接口级默认值。
        stored = bool(extra_fields.get("store", request.responses_store))
        use_continuation = bool(
            stored
            and allow_continuation
            and request.previous_response_id
            and request.delta_messages is not None
        )
        input_messages = (
            request.delta_messages if use_continuation else request.messages
        )

        payload: Dict[str, Any] = {
            "model": model,
            "input": self._convert_messages(input_messages),
            "temperature": request.temperature,
            "max_output_tokens": request.max_tokens,
            "stream": request.stream,
            "store": stored,
        }
        if request.tools and self.supports_tools:
            payload["tools"] = [self._convert_tool(tool) for tool in request.tools]
            if request.tool_choice is not None:
                choice = self._convert_tool_choice(request.tool_choice)
                if choice is not None:
                    payload["tool_choice"] = choice

        # 配置里的厂商私有字段先铺底，单次调用的 extra_params 优先
        payload.update(self.extra_body)
        payload.update(request.extra_body or {})
        if not allow_continuation:
            payload.pop("previous_response_id", None)
        elif use_continuation:
            payload["previous_response_id"] = str(request.previous_response_id)
        if request.effort:
            reasoning = payload.get("reasoning")
            reasoning = dict(reasoning) if isinstance(reasoning, dict) else {}
            reasoning["effort"] = request.effort
            reasoning.setdefault("summary", "auto")
            payload["reasoning"] = reasoning

        # 无状态续跑必须拿到不透明的 reasoning 条目，否则无法原样回放工具调用链。
        include = payload.get("include")
        include = list(include) if isinstance(include, (list, tuple)) else []
        if "reasoning.encrypted_content" not in include:
            include.append("reasoning.encrypted_content")
        payload["include"] = include
        return payload

    @staticmethod
    def _convert_tool(tool: Any) -> Dict[str, Any]:
        if not isinstance(tool, dict) or tool.get("type", "function") != "function":
            raise LLMError("Responses 只支持 function 工具定义", kind="bad_request")
        function = tool.get("function")
        if not isinstance(function, dict):
            function = {}
        name = function.get("name")
        if not name:
            raise LLMError("工具定义缺少名称", kind="bad_request")
        return {
            "type": "function",
            "name": str(name),
            "description": str(function.get("description") or ""),
            "parameters": function.get("parameters") or {
                "type": "object",
                "properties": {},
            },
        }

    @staticmethod
    def _convert_tool_choice(choice: Any) -> Any:
        if isinstance(choice, str):
            lowered = choice.strip().lower()
            if lowered in ("auto", "none", "required"):
                return lowered
            raise LLMError(f"Responses 不支持 tool_choice: {choice}", kind="bad_request")
        if isinstance(choice, dict):
            if choice.get("type") == "function":
                function = choice.get("function")
                function = function if isinstance(function, dict) else {}
                name = function.get("name") or choice.get("name")
                if not name:
                    raise LLMError("tool_choice 指定了函数但缺少名称", kind="bad_request")
                return {"type": "function", "name": str(name)}
            raise LLMError(
                f"Responses 不支持 tool_choice: {choice}", kind="bad_request"
            )
        raise LLMError("tool_choice 参数格式无效", kind="bad_request")

    def _convert_messages(self, messages: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        items: List[Dict[str, Any]] = []
        for message in messages:
            if not isinstance(message, dict):
                continue
            role = message.get("role")
            if role == "tool":
                call_id = message.get("tool_call_id")
                if not call_id:
                    raise LLMError("工具结果缺少 tool_call_id", kind="bad_request")
                output = message.get("content")
                if not isinstance(output, str):
                    output = (
                        json.dumps(output, ensure_ascii=False)
                        if output is not None
                        else ""
                    )
                items.append({
                    "type": "function_call_output",
                    "call_id": str(call_id),
                    "output": output,
                })
                continue

            if role == "assistant":
                provider_items = message.get("_provider_items")
                if isinstance(provider_items, list) and provider_items:
                    call_ids = {
                        str(tool_call.get("id"))
                        for tool_call in (message.get("tool_calls") or [])
                        if isinstance(tool_call, dict) and tool_call.get("id")
                    }
                    for item in provider_items:
                        if not isinstance(item, dict):
                            continue
                        item_type = item.get("type")
                        if item_type == "function_call":
                            if str(item.get("call_id") or "") in call_ids:
                                items.append(copy.deepcopy(item))
                        elif item_type in ("reasoning", "message"):
                            items.append(copy.deepcopy(item))
                    continue

                content = message.get("content")
                if isinstance(content, str) and content:
                    items.append({"role": "assistant", "content": content})
                elif isinstance(content, list):
                    items.append({"role": "assistant", "content": copy.deepcopy(content)})
                for tool_call in message.get("tool_calls") or []:
                    if not isinstance(tool_call, dict):
                        continue
                    function = tool_call.get("function")
                    function = function if isinstance(function, dict) else {}
                    arguments = function.get("arguments")
                    if arguments is None:
                        arguments = "{}"
                    if not isinstance(arguments, str):
                        arguments = json.dumps(arguments, ensure_ascii=False)
                    items.append({
                        "type": "function_call",
                        "call_id": str(tool_call.get("id") or ""),
                        "name": str(function.get("name") or ""),
                        "arguments": arguments,
                    })
                continue

            if role in ("system", "developer", "user"):
                content = message.get("content")
                if content is None:
                    continue
                if isinstance(content, str):
                    items.append({"role": role, "content": content})
                elif isinstance(content, list):
                    items.append({"role": role, "content": copy.deepcopy(content)})
                else:
                    raise LLMError("消息内容格式无效", kind="bad_request")
        return items

    async def chat(
        self,
        model: str,
        request: ChatRequest,
        on_delta: Callable[[str], None],
        on_reasoning: Callable[[str], None],
        on_retry_wait: Optional[RetryWait] = None,
    ) -> ChatResult:
        payload = self.build_payload(model, request)
        timeout = request.timeout if request.timeout is not None else DEFAULT_TIMEOUT
        state_reset_reason: Optional[str] = None
        try:
            session, response = await self._post(
                self.url, self._headers(), payload, timeout=timeout,
                on_retry_wait=on_retry_wait,
            )
        except LLMError as exc:
            can_reset = bool(
                request.previous_response_id
                and request.delta_messages is not None
                and payload.get("store")
            )
            if (
                not can_reset
                or exc.kind == "context_overflow"
                or exc.status not in (400, 404)
            ):
                raise
            # 上一响应可能已过期或被网关清理。显式退回完整上下文，
            # 以新的 store=true 响应重新建立链条；若仍然失败则上报恢复请求的错误。
            payload = self.build_payload(
                model, request, allow_continuation=False
            )
            state_reset_reason = (
                "上一段服务端会话已失效，已重新发送完整上下文"
            )
            session, response = await self._post(
                self.url, self._headers(), payload, timeout=timeout,
                on_retry_wait=on_retry_wait,
            )
        try:
            stored = bool(payload.get("store"))
            content_type = response.headers.get("Content-Type", "").lower()
            if request.stream and "text/event-stream" in content_type:
                result = await self._read_stream(
                    response, on_delta, on_reasoning, stored=stored
                )
            else:
                result = self._parse_response(
                    await self._read_json(response), stored=stored
                )
            if state_reset_reason is not None:
                result.state_reset_reason = state_reset_reason
            return result
        finally:
            response.release()
            await session.close()

    async def _read_stream(
        self,
        response,
        on_delta: Callable[[str], None],
        on_reasoning: Callable[[str], None],
        *,
        stored: bool = False,
    ) -> ChatResult:
        final_response: Optional[Dict[str, Any]] = None
        async for event in self._sse_frames(response):
            if not isinstance(event, dict):
                continue
            event_type = event.get("type")
            if event_type == "response.output_text.delta":
                delta = event.get("delta")
                if isinstance(delta, str) and delta:
                    on_delta(delta)
            elif event_type in (
                "response.reasoning_summary_text.delta",
                "response.reasoning_text.delta",
            ):
                delta = event.get("delta")
                if isinstance(delta, str) and delta:
                    on_reasoning(delta)
            elif event_type == "response.completed":
                response_data = event.get("response")
                if not isinstance(response_data, dict):
                    raise LLMError("Responses 完成事件缺少 response 对象", kind="upstream")
                final_response = response_data
            elif event_type == "response.incomplete":
                response_data = event.get("response")
                if not isinstance(response_data, dict):
                    raise LLMError("Responses 未完成事件缺少 response 对象", kind="upstream")
                final_response = response_data
            elif event_type == "response.failed":
                response_data = event.get("response") or {}
                raise LLMError(
                    f"模型响应失败: {_error_message(response_data.get('error'))}",
                    kind="upstream",
                )
            elif event_type == "error":
                error = event.get("error") if "error" in event else event
                raise LLMError(
                    f"模型返回错误: {_error_message(error)}", kind="upstream"
                )

        if final_response is None:
            raise LLMError(
                "模型流式响应中断：未收到 response.completed 或 response.incomplete",
                kind="upstream",
            )
        return self._parse_response(final_response, stored=stored)

    @classmethod
    def _parse_response(
        cls, data: Dict[str, Any], *, stored: bool = False
    ) -> ChatResult:
        if not isinstance(data, dict):
            raise LLMError("模型返回的 Responses 响应不是对象", kind="upstream")
        error = data.get("error")
        if error:
            raise LLMError(f"模型返回错误: {_error_message(error)}", kind="upstream")

        status = data.get("status")
        if status == "failed":
            raise LLMError(
                f"模型响应失败: {_error_message(error)}", kind="upstream"
            )
        if status == "cancelled":
            raise LLMError("模型响应已取消", kind="upstream")
        output = data.get("output")
        if not isinstance(output, list):
            raise LLMError("模型返回缺少 output", kind="upstream")

        completed = status in (None, "completed")
        content_parts: List[str] = []
        reasoning_parts: List[str] = []
        tool_calls: List[Dict[str, Any]] = []
        provider_items: List[Dict[str, Any]] = []

        for item in output:
            if not isinstance(item, dict):
                continue
            if completed:
                provider_items.append(copy.deepcopy(item))
            item_type = item.get("type")
            if item_type == "message":
                for part in item.get("content") or []:
                    if not isinstance(part, dict):
                        continue
                    if (
                        part.get("type") in ("output_text", "text")
                        and isinstance(part.get("text"), str)
                    ):
                        content_parts.append(part["text"])
            elif item_type == "reasoning":
                for part in item.get("summary") or []:
                    if isinstance(part, dict) and isinstance(part.get("text"), str):
                        reasoning_parts.append(part["text"])
            elif item_type == "function_call" and completed:
                call_id = item.get("call_id") or item.get("id")
                function_name = item.get("name")
                if not call_id or not function_name:
                    raise LLMError("Responses function_call 缺少 call_id 或 name", kind="upstream")
                arguments = item.get("arguments")
                if arguments is None:
                    arguments = "{}"
                if not isinstance(arguments, str):
                    arguments = json.dumps(arguments, ensure_ascii=False)
                tool_calls.append({
                    "id": str(call_id),
                    "type": "function",
                    "function": {
                        "name": str(function_name),
                        "arguments": arguments,
                    },
                })

        content = "".join(content_parts) if content_parts else None
        reasoning = "\n".join(reasoning_parts) if reasoning_parts else None
        if tool_calls:
            finish_reason = "tool_calls"
        elif status == "incomplete":
            incomplete = data.get("incomplete_details")
            incomplete = incomplete if isinstance(incomplete, dict) else {}
            reason = incomplete.get("reason")
            finish_reason = "length" if reason == "max_output_tokens" else "incomplete"
        else:
            finish_reason = "stop"

        return ChatResult(
            content=content,
            reasoning=reasoning,
            tool_calls=tool_calls,
            finish_reason=finish_reason,
            usage=_parse_usage(data.get("usage") or {}),
            raw=data,
            provider_items=provider_items,
            response_id=(
                str(data["id"])
                if stored and isinstance(data.get("id"), str) and data["id"]
                else None
            ),
        )

    async def list_models(self, model: str = "") -> List[str]:
        candidates = [f"{self._base_url()}/models"]
        if "/v1" not in self._base_url():
            candidates.append(f"{self._base_url()}/v1/models")
        last: Optional[LLMError] = None
        for url in candidates:
            try:
                return await fetch_models(url, self._headers())
            except LLMError as exc:
                last = exc
                if exc.status != 404:
                    raise
        assert last is not None
        raise LLMError(
            f"获取模型列表失败：{'、'.join(candidates)} 均不可用（{last.message}）",
            kind=last.kind,
            status=last.status,
        )


def _parse_usage(raw: Dict[str, Any]) -> Usage:
    if not isinstance(raw, dict):
        return Usage()
    details = raw.get("output_tokens_details")
    if not isinstance(details, dict):
        details = raw.get("completion_tokens_details")
    if not isinstance(details, dict):
        details = {}
    return Usage(
        prompt_tokens=_to_int(raw.get("input_tokens", raw.get("prompt_tokens"))),
        completion_tokens=_to_int(raw.get("output_tokens", raw.get("completion_tokens"))),
        reasoning_tokens=_to_int(details.get("reasoning_tokens")),
    )


def _to_int(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _error_message(error: Any) -> str:
    if isinstance(error, dict):
        return str(
            error.get("message")
            or error.get("msg")
            or error.get("code")
            or error.get("type")
            or "未知错误"
        )
    if error is None or error == "":
        return "未知错误"
    return str(error)
