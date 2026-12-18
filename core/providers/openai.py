#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""OpenAI 兼容协议适配（含 Azure OpenAI）。

这是当前的事实标准：智谱、DeepSeek、通义、Kimi、MiniMax、豆包、SiliconFlow、
OpenRouter、Ollama /v1、LM Studio、vLLM 都使用这份报文格式。
"""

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
)


class OpenAIProvider(Provider):
    name = "openai"

    def __init__(self, url: str, key: str, extra_body: Optional[Dict[str, Any]] = None):
        super().__init__(url, key, extra_body)
        self.supports_reasoning = True

    def _headers(self) -> Dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self.key:
            headers["Authorization"] = f"Bearer {self.key}"
        return headers

    def _endpoint(self) -> str:
        return self.url

    def build_payload(self, model: str, request: ChatRequest) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "model": model,
            "messages": request.messages,
            "temperature": request.temperature,
            self.max_tokens_field: request.max_tokens,
            "stream": request.stream,
        }
        if request.stream:
            # 让服务端在最后一个 chunk 带上真实用量；不支持的厂商会忽略
            payload["stream_options"] = {"include_usage": True}
        if request.tools and self.supports_tools:
            payload["tools"] = request.tools
            if request.tool_choice is not None:
                payload["tool_choice"] = request.tool_choice
        # 配置里的厂商私有字段先铺底，单次调用的 extra_params 优先
        payload.update(self.extra_body)
        payload.update(request.extra_body or {})
        if request.effort:
            payload["reasoning_effort"] = request.effort
        return payload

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
        session, response = await self._post(
            self._endpoint(), self._headers(), payload, timeout=timeout,
            on_retry_wait=on_retry_wait,
        )
        try:
            content_type = response.headers.get("Content-Type", "")
            if request.stream and "text/event-stream" in content_type.lower():
                return await self._read_stream(response, on_delta, on_reasoning)
            # 服务端忽略 stream=true 直接返回整体 JSON 时按非流式处理，
            # 否则用户会看到一条空回复
            return self._read_full(await self._read_json(response))
        finally:
            response.release()
            await session.close()

    # ---------- 解析 ----------

    async def _read_stream(
        self,
        response,
        on_delta: Callable[[str], None],
        on_reasoning: Callable[[str], None],
    ) -> ChatResult:
        content_parts: List[str] = []
        reasoning_parts: List[str] = []
        tool_calls: Dict[int, Dict[str, Any]] = {}
        finish_reason = "stop"
        usage = Usage()
        first_text = True

        async for chunk in self._sse_frames(response):
            if chunk.get("error") is not None:
                raise LLMError(
                    f"模型返回错误: {_error_message(chunk['error'])}", kind="upstream"
                )
            raw_usage = chunk.get("usage")
            if isinstance(raw_usage, dict) and raw_usage:
                usage = _parse_usage(raw_usage)
            choices = chunk.get("choices") or []
            if not isinstance(choices, list) or not choices:
                continue
            choice = choices[0] if isinstance(choices[0], dict) else {}
            if choice.get("finish_reason"):
                finish_reason = choice["finish_reason"]
            delta = choice.get("delta") or {}
            if not isinstance(delta, dict):
                delta = {}

            reasoning = delta.get("reasoning_content") or delta.get("reasoning")
            if isinstance(reasoning, str) and reasoning:
                reasoning_parts.append(reasoning)
                if on_reasoning:
                    on_reasoning(reasoning)

            raw_content = delta.get("content")
            pieces: List[str] = []
            if isinstance(raw_content, str):
                if raw_content:
                    pieces.append(raw_content)
            elif isinstance(raw_content, list):
                # 少数实现返回分段数组
                for piece in raw_content:
                    if isinstance(piece, dict) and piece.get("type") == "text":
                        value = piece.get("text")
                        if isinstance(value, str) and value:
                            pieces.append(value)

            for piece in pieces:
                if first_text:
                    # 部分模型首个片段自带前导换行
                    piece = piece.lstrip("\n")
                    if not piece:
                        continue
                    first_text = False
                content_parts.append(piece)
                if on_delta:
                    on_delta(piece)

            for tc_delta in delta.get("tool_calls") or []:
                if not isinstance(tc_delta, dict):
                    continue
                index = tc_delta.get("index")
                if not isinstance(index, int):
                    index = 0
                slot = tool_calls.setdefault(
                    index,
                    {"id": "", "type": "function",
                     "function": {"name": "", "arguments": ""}},
                )
                if tc_delta.get("id"):
                    slot["id"] = tc_delta["id"]
                fn = tc_delta.get("function") or {}
                if not isinstance(fn, dict):
                    continue
                if fn.get("name"):
                    slot["function"]["name"] += fn["name"]
                raw_args = fn.get("arguments")
                if isinstance(raw_args, str):
                    slot["function"]["arguments"] += raw_args
                elif isinstance(raw_args, dict):
                    # 个别网关把 arguments 直接给出对象，统一成字符串，
                    # 避免下游解析时类型不一致
                    slot["function"]["arguments"] = json.dumps(
                        raw_args, ensure_ascii=False
                    )

        ordered = []
        for index in sorted(tool_calls):
            slot = tool_calls[index]
            if not slot["id"]:
                slot["id"] = f"call_{index}"
            ordered.append(slot)

        content = "".join(content_parts) if content_parts else None
        reasoning = "".join(reasoning_parts) if reasoning_parts else None
        return ChatResult(
            content=content,
            reasoning=reasoning,
            tool_calls=ordered,
            finish_reason=finish_reason,
            usage=usage,
        )

    @staticmethod
    def _read_full(data: Dict[str, Any]) -> ChatResult:
        choices = data.get("choices")
        if not isinstance(choices, list) or not choices:
            if data.get("error") is not None:
                raise LLMError(
                    f"模型返回错误: {_error_message(data['error'])}", kind="upstream"
                )
            raise LLMError("模型返回缺少 choices", kind="upstream")
        first = choices[0] if isinstance(choices[0], dict) else {}
        message = first.get("message") or {}
        if not isinstance(message, dict):
            message = {}
        return ChatResult(
            content=message.get("content"),
            reasoning=message.get("reasoning_content") or message.get("reasoning"),
            tool_calls=message.get("tool_calls") or [],
            finish_reason=first.get("finish_reason") or "stop",
            usage=_parse_usage(data.get("usage") or {}),
            raw=data,
        )

    # ---------- 模型列表 ----------

    async def list_models(self, model: str = "") -> List[str]:
        candidates = [f"{self._base_url()}/models"]
        # 用户只填了域名或地址不带版本段时，模型列表通常在 /v1/models
        if "/v1" not in self._base_url():
            candidates.append(f"{self._base_url()}/v1/models")
        last: Optional[LLMError] = None
        for url in candidates:
            try:
                return await fetch_models(url, self._headers())
            except LLMError as e:
                last = e
                # 只有"地址不存在"才换下一个候选；鉴权失败换地址也没用
                if e.status != 404:
                    raise
        assert last is not None
        raise LLMError(
            f"获取模型列表失败：{'、'.join(candidates)} 均不可用（{last.message}）",
            kind=last.kind,
            status=last.status,
        )


class AzureProvider(OpenAIProvider):
    """Azure OpenAI：/openai/deployments/{deployment}/chat/completions。

    鉴权用 api-key 头，并且必须带 api-version 查询参数。deployment 名就是
    "模型名"，因此请求体里的 model 字段不参与路由。
    """

    name = "azure"

    def __init__(self, url: str, key: str, extra_body: Optional[Dict[str, Any]] = None):
        super().__init__(url, key, extra_body)
        self.api_version = "2024-10-21"

    def _headers(self) -> Dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self.key:
            headers["api-key"] = self.key
        return headers

    def build_payload(self, model: str, request: ChatRequest) -> Dict[str, Any]:
        payload = super().build_payload(model, request)
        # Azure 不支持 stream_options，会直接 400
        payload.pop("stream_options", None)
        return payload

    def _request_url(self) -> str:
        if "api-version=" in self.url:
            return self.url
        joiner = "&" if "?" in self.url else "?"
        return f"{self.url}{joiner}api-version={self.api_version}"

    def _endpoint(self) -> str:
        return self._request_url()

    async def list_models(self, model: str = "") -> List[str]:
        # Azure 的模型列表是"部署列表"，需要管理面权限，普通 key 取不到。
        # 返回空列表让上层提示用户手动填写 deployment 名。
        return []


def _parse_usage(raw: Dict[str, Any]) -> Usage:
    if not isinstance(raw, dict):
        return Usage()
    details = raw.get("completion_tokens_details")
    if not isinstance(details, dict):
        details = {}
    return Usage(
        prompt_tokens=_to_int(raw.get("prompt_tokens")),
        completion_tokens=_to_int(raw.get("completion_tokens")),
        reasoning_tokens=_to_int(details.get("reasoning_tokens")),
    )


def _to_int(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _error_message(error: Any) -> str:
    if isinstance(error, dict):
        return str(error.get("message") or error.get("type") or "未知错误")
    return str(error)
