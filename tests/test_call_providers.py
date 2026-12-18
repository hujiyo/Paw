"""call.py 门面与协议适配层的单元测试。

全部通过假的 HTTP 响应或直接调用解析函数验证，不访问真实网络，
使用的密钥均为占位字符串。
"""

import json
import unittest
from unittest import mock

from call import LLMClient, LLMConfig, LLMError, LLMResponse
from core.llm import LLMClient as CoreLLMClient
from core.providers import (
    AnthropicProvider,
    OpenAIProvider,
    ResponsesProvider,
    build_provider,
    detect_style,
)
from core.providers import base as provider_base
from core.providers.base import (
    ChatRequest,
    ChatResult,
    LLMError as ProviderLLMError,
    Usage,
    classify_status,
    retry_delay_seconds,
)
from core.tokens import DEFAULT_COUNTER, TokenCounter, count_messages_raw


MESSAGES = [
    {"role": "system", "content": "你是助手"},
    {"role": "user", "content": "你好"},
]

TOOLS = [{
    "type": "function",
    "function": {
        "name": "get_weather",
        "description": "查询天气",
        "parameters": {
            "type": "object",
            "properties": {"city": {"type": "string"}},
            "required": ["city"],
        },
    },
}]

OPENAI_URL = "https://llm.example.test/v1/chat/completions"
ANTHROPIC_URL = "https://api.anthropic.com/v1/messages"
RESPONSES_URL = "https://gateway.example.test/v1/responses"
TEST_KEY = "unit-test-key"


def _bytes_lines(lines):
    return [line.encode("utf-8") if isinstance(line, str) else line for line in lines]


class _LineStream:
    """把预置的行当作 aiohttp 响应的异步内容流。"""

    def __init__(self, lines):
        self._iterator = iter(_bytes_lines(lines))

    def __aiter__(self):
        return self

    async def __anext__(self):
        try:
            return next(self._iterator)
        except StopIteration:
            raise StopAsyncIteration


class FakeSession:
    def __init__(self):
        self.closed = False

    async def close(self):
        self.closed = True


class FakeResponse:
    def __init__(self, *, status=200, body=None, lines=None, headers=None):
        self.status = status
        self.json_calls = 0
        if lines is not None:
            self._body = "".join(
                line if isinstance(line, str) else line.decode("utf-8")
                for line in lines
            )
            self.content = _LineStream(lines)
            self.headers = headers or {"Content-Type": "text/event-stream"}
        else:
            if body is None:
                body = {}
            self._body = body if isinstance(body, str) else json.dumps(body)
            self.content = _LineStream([])
            self.headers = headers or {"Content-Type": "application/json"}
        self.released = False

    async def text(self):
        return self._body

    async def json(self):
        self.json_calls += 1
        return json.loads(self._body)

    def release(self):
        self.released = True


def _capture_post(provider_cls, response_factory):
    """替换 provider._post，记录发出的 URL、请求头和请求体。"""
    calls = []

    async def fake_post(provider, url, headers, payload, timeout, retries=5, on_retry_wait=None):
        calls.append({
            "url": url,
            "headers": dict(headers),
            "payload": json.loads(json.dumps(payload, ensure_ascii=False)),
            "timeout": timeout,
            "retries": retries,
            "on_retry_wait": on_retry_wait,
        })
        response = response_factory() if callable(response_factory) else response_factory
        return FakeSession(), response

    return mock.patch.object(provider_cls, "_post", new=fake_post), calls


def _openai_sse(chunks):
    lines = []
    for chunk in chunks:
        lines.append("data: " + json.dumps(chunk, ensure_ascii=False) + "\n")
        lines.append("\n")
    lines.append("data: [DONE]\n")
    lines.append("\n")
    return lines


def _anthropic_sse(events):
    lines = []
    for event_name, data in events:
        lines.append(f"event: {event_name}\n")
        lines.append("data: " + json.dumps(data, ensure_ascii=False) + "\n")
        lines.append("\n")
    return lines


def _responses_sse(events):
    lines = []
    for event in events:
        lines.append(f"event: {event['type']}\n")
        lines.append("data: " + json.dumps(event, ensure_ascii=False) + "\n")
        lines.append("\n")
    return lines


class ProviderFacadeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._counter_state = (DEFAULT_COUNTER.scale, DEFAULT_COUNTER.samples)
        DEFAULT_COUNTER.scale = 1.0
        DEFAULT_COUNTER.samples = 0

    def tearDown(self):
        DEFAULT_COUNTER.scale, DEFAULT_COUNTER.samples = self._counter_state

    def test_detect_style_and_build_provider(self):
        self.assertEqual(detect_style("https://api.openai.com/v1/chat/completions"), "openai")
        self.assertEqual(detect_style("http://127.0.0.1:1234/v1/chat/completions"), "openai")
        self.assertEqual(detect_style("https://api.anthropic.com/v1/messages"), "anthropic")
        self.assertEqual(detect_style("https://gateway.example.test/v1/messages?beta=true"), "anthropic")
        self.assertEqual(detect_style(RESPONSES_URL), "responses")
        self.assertIsInstance(build_provider(OPENAI_URL, TEST_KEY), OpenAIProvider)
        self.assertIsInstance(build_provider(OPENAI_URL, TEST_KEY, " OPENAI "), OpenAIProvider)
        self.assertIsInstance(build_provider(ANTHROPIC_URL, TEST_KEY), AnthropicProvider)
        self.assertIsInstance(build_provider(RESPONSES_URL, TEST_KEY), ResponsesProvider)
        self.assertIsInstance(build_provider(RESPONSES_URL, TEST_KEY, " responses "), ResponsesProvider)
        with self.assertRaises(ValueError):
            build_provider(OPENAI_URL, TEST_KEY, "unknown-protocol")

    def test_endpoint_urls_accept_base_and_full_forms(self):
        openai_cases = [
            ("https://gateway.example.test/v1", "https://gateway.example.test/v1/chat/completions"),
            ("https://gateway.example.test/v1/", "https://gateway.example.test/v1/chat/completions"),
            ("https://gateway.example.test", "https://gateway.example.test/v1/chat/completions"),
            (
                "https://gateway.example.test/api/coding/paas/v4",
                "https://gateway.example.test/api/coding/paas/v4/chat/completions",
            ),
            (
                "https://gateway.example.test/custom/chat/completions?foo=1",
                "https://gateway.example.test/custom/chat/completions?foo=1",
            ),
        ]
        for raw, expected in openai_cases:
            with self.subTest(raw=raw):
                self.assertEqual(OpenAIProvider(raw, TEST_KEY).url, expected)

        anthropic_cases = [
            ("https://gateway.example.test/", "https://gateway.example.test/v1/messages"),
            ("https://gateway.example.test", "https://gateway.example.test/v1/messages"),
            ("https://gateway.example.test/v1", "https://gateway.example.test/v1/messages"),
            ("https://gateway.example.test/v1/", "https://gateway.example.test/v1/messages"),
            ("https://gateway.example.test/anthropic", "https://gateway.example.test/anthropic/v1/messages"),
            (
                "https://gateway.example.test/v1/messages?beta=true",
                "https://gateway.example.test/v1/messages?beta=true",
            ),
        ]
        for raw, expected in anthropic_cases:
            with self.subTest(raw=raw):
                self.assertEqual(AnthropicProvider(raw, TEST_KEY).url, expected)

        responses_cases = [
            ("https://gateway.example.test/v1", "https://gateway.example.test/v1/responses"),
            ("https://gateway.example.test/v1/", "https://gateway.example.test/v1/responses"),
            ("https://gateway.example.test", "https://gateway.example.test/v1/responses"),
            (
                "https://gateway.example.test/custom",
                "https://gateway.example.test/custom/responses",
            ),
            (RESPONSES_URL + "?foo=1", RESPONSES_URL + "?foo=1"),
        ]
        for raw, expected in responses_cases:
            with self.subTest(raw=raw):
                self.assertEqual(ResponsesProvider(raw, TEST_KEY).url, expected)

    def test_chat_completions_does_not_send_provider_only_fields(self):
        provider = OpenAIProvider(OPENAI_URL, TEST_KEY)
        payload = provider.build_payload("m", ChatRequest(messages=[{
            "role": "assistant",
            "content": "ok",
            "_provider_items": [{"type": "reasoning", "encrypted_content": "opaque"}],
        }]))
        self.assertEqual(payload["messages"], [{
            "role": "assistant",
            "content": "ok",
        }])

    async def test_base_url_is_used_for_chat_requests(self):
        openai_body = {
            "choices": [{
                "message": {"content": "ok"},
                "finish_reason": "stop",
            }],
        }
        patcher, calls = _capture_post(OpenAIProvider, lambda: FakeResponse(body=openai_body))
        with patcher:
            client = LLMClient(LLMConfig(
                "https://gateway.example.test/v1", "m", TEST_KEY,
            ))
            response = await client.chat(MESSAGES, stream=False)
        self.assertEqual(response.content, "ok")
        self.assertEqual(calls[0]["url"], "https://gateway.example.test/v1/chat/completions")

        anthropic_body = {
            "content": [{"type": "text", "text": "ok"}],
            "stop_reason": "end_turn",
        }
        patcher, calls = _capture_post(
            AnthropicProvider, lambda: FakeResponse(body=anthropic_body)
        )
        with patcher:
            client = LLMClient(LLMConfig(
                "https://gateway.example.test/", "m", TEST_KEY,
                style="anthropic",
            ))
            response = await client.chat(MESSAGES, stream=False)
        self.assertEqual(response.content, "ok")
        self.assertEqual(calls[0]["url"], "https://gateway.example.test/v1/messages")

    async def test_base_url_is_used_for_model_listing(self):
        with mock.patch(
            "core.providers.openai.fetch_models", new=mock.AsyncMock(return_value=["m"])
        ) as fetch:
            await OpenAIProvider("https://gateway.example.test/v1", TEST_KEY).list_models()
        self.assertEqual(fetch.await_args.args[0], "https://gateway.example.test/v1/models")

        with mock.patch(
            "core.providers.anthropic.fetch_models", new=mock.AsyncMock(return_value=["m"])
        ) as fetch:
            await AnthropicProvider("https://gateway.example.test/", TEST_KEY).list_models()
        self.assertEqual(fetch.await_args.args[0], "https://gateway.example.test/v1/models")

        with mock.patch(
            "core.providers.responses.fetch_models", new=mock.AsyncMock(return_value=["m"])
        ) as fetch:
            await ResponsesProvider(
                "https://gateway.example.test/v1", TEST_KEY
            ).list_models()
        self.assertEqual(fetch.await_args.args[0], "https://gateway.example.test/v1/models")

    async def test_responses_request_items_tools_and_response(self):
        history = [
            {"role": "system", "content": "你是助手"},
            {"role": "user", "content": "查天气"},
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [{
                    "id": "call_1",
                    "type": "function",
                    "function": {"name": "get_weather", "arguments": "{\"city\": \"北京\"}"},
                }],
                "_provider_items": [
                    {
                        "id": "rs_1",
                        "type": "reasoning",
                        "summary": [{"type": "summary_text", "text": "先分析"}],
                        "encrypted_content": "opaque",
                    },
                    {
                        "id": "fc_1",
                        "type": "function_call",
                        "call_id": "call_1",
                        "name": "get_weather",
                        "arguments": "{\"city\": \"北京\"}",
                        "status": "completed",
                    },
                ],
            },
            {"role": "tool", "tool_call_id": "call_1", "content": "晴 25 度"},
        ]
        body = {
            "id": "resp_1",
            "object": "response",
            "status": "completed",
            "output": [
                {
                    "id": "rs_2",
                    "type": "reasoning",
                    "summary": [{"type": "summary_text", "text": "看结果"}],
                },
                {
                    "id": "msg_2",
                    "type": "message",
                    "role": "assistant",
                    "status": "completed",
                    "phase": "final_answer",
                    "content": [{
                        "type": "output_text",
                        "text": "北京今天晴。",
                        "annotations": [],
                    }],
                },
            ],
            "usage": {
                "input_tokens": 12,
                "output_tokens": 7,
                "output_tokens_details": {"reasoning_tokens": 3},
            },
        }
        client = LLMClient(LLMConfig(
            RESPONSES_URL, "m", TEST_KEY, style="responses",
        ))
        patcher, calls = _capture_post(
            ResponsesProvider, lambda: FakeResponse(body=body)
        )
        with patcher:
            response = await client.chat(
                history, tools=TOOLS, effort="high", max_tokens=1234
            )

        self.assertEqual(len(calls), 1)
        call = calls[0]
        self.assertEqual(call["url"], RESPONSES_URL)
        self.assertEqual(call["headers"], {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {TEST_KEY}",
        })
        payload = call["payload"]
        self.assertEqual(payload["model"], "m")
        self.assertEqual(payload["max_output_tokens"], 1234)
        self.assertFalse(payload["stream"])
        self.assertFalse(payload["store"])
        self.assertEqual(payload["reasoning"], {"effort": "high", "summary": "auto"})
        self.assertIn("reasoning.encrypted_content", payload["include"])
        self.assertEqual(payload["tool_choice"], "auto")
        self.assertEqual(payload["tools"], [{
            "type": "function",
            "name": "get_weather",
            "description": "查询天气",
            "parameters": TOOLS[0]["function"]["parameters"],
        }])
        items = payload["input"]
        self.assertEqual(items[0], {"role": "system", "content": "你是助手"})
        self.assertEqual(items[1], {"role": "user", "content": "查天气"})
        self.assertEqual(items[2]["type"], "reasoning")
        self.assertEqual(items[2]["encrypted_content"], "opaque")
        self.assertEqual(items[3]["type"], "function_call")
        self.assertEqual(items[3]["call_id"], "call_1")
        self.assertEqual(items[4], {
            "type": "function_call_output",
            "call_id": "call_1",
            "output": "晴 25 度",
        })
        self.assertEqual(response.content, "北京今天晴。")
        self.assertEqual(response.reasoning, "看结果")
        self.assertEqual(response.finish_reason, "stop")
        self.assertFalse(response.has_tool_calls)
        self.assertEqual(response.usage, Usage(
            prompt_tokens=12, completion_tokens=7, reasoning_tokens=3
        ))
        self.assertEqual(len(response.provider_items), 2)
        self.assertEqual(response.provider_items[0]["type"], "reasoning")
        self.assertEqual(response.raw, body)

    async def test_responses_stream_text_reasoning_and_tool_calls(self):
        final_response = {
            "id": "resp_stream",
            "object": "response",
            "status": "completed",
            "output": [
                {
                    "id": "rs_1",
                    "type": "reasoning",
                    "summary": [{"type": "summary_text", "text": "先思考"}],
                    "encrypted_content": "opaque",
                },
                {
                    "id": "msg_1",
                    "type": "message",
                    "role": "assistant",
                    "status": "completed",
                    "content": [{"type": "output_text", "text": "好的\n\n我先查一下"}],
                },
                {
                    "id": "fc_1",
                    "type": "function_call",
                    "call_id": "call_abc",
                    "name": "get_weather",
                    "arguments": "{\"city\": \"北京\"}",
                    "status": "completed",
                },
            ],
            "usage": {
                "input_tokens": 10,
                "output_tokens": 5,
                "output_tokens_details": {"reasoning_tokens": 2},
            },
        }
        events = [
            {"type": "response.created", "response": {"id": "resp_stream", "status": "in_progress"}},
            {"type": "response.reasoning_summary_text.delta", "item_id": "rs_1", "output_index": 0, "delta": "先思考"},
            {"type": "response.output_text.delta", "item_id": "msg_1", "output_index": 1, "delta": "好的\n\n"},
            {"type": "response.output_text.delta", "item_id": "msg_1", "output_index": 1, "delta": "我先查一下"},
            {"type": "response.function_call_arguments.delta", "item_id": "fc_1", "output_index": 2, "delta": "{\"city\": \"北京\"}"},
            {"type": "response.completed", "response": final_response},
        ]
        client = LLMClient(LLMConfig(RESPONSES_URL, "m", TEST_KEY))
        patcher, calls = _capture_post(
            ResponsesProvider, lambda: FakeResponse(lines=_responses_sse(events))
        )
        content_chunks = []
        reasoning_chunks = []
        with patcher:
            response = await client.chat(
                MESSAGES,
                tools=TOOLS,
                stream=True,
                on_content=content_chunks.append,
                on_reasoning=reasoning_chunks.append,
            )

        self.assertEqual(calls[0]["url"], RESPONSES_URL)
        self.assertTrue(calls[0]["payload"]["stream"])
        self.assertEqual(content_chunks, ["好的\n\n", "我先查一下"])
        self.assertEqual(reasoning_chunks, ["先思考"])
        self.assertFalse(response.is_error)
        self.assertEqual(response.content, "好的\n\n我先查一下")
        self.assertEqual(response.reasoning, "先思考")
        self.assertEqual(response.finish_reason, "tool_calls")
        self.assertEqual(len(response.tool_calls), 1)
        self.assertEqual(response.tool_calls[0]["id"], "call_abc")
        self.assertEqual(response.tool_calls[0]["function"]["name"], "get_weather")
        self.assertEqual(
            json.loads(response.tool_calls[0]["function"]["arguments"]),
            {"city": "北京"},
        )
        self.assertEqual(response.usage, Usage(
            prompt_tokens=10, completion_tokens=5, reasoning_tokens=2
        ))
        self.assertEqual(len(response.provider_items), 3)
        self.assertEqual(response.provider_items[0]["encrypted_content"], "opaque")

    async def test_responses_stream_without_completion_is_error(self):
        events = [{
            "type": "response.created",
            "response": {"id": "resp_partial", "status": "in_progress"},
        }]
        client = LLMClient(LLMConfig(RESPONSES_URL, "m", TEST_KEY))
        patcher, _ = _capture_post(
            ResponsesProvider, lambda: FakeResponse(lines=_responses_sse(events))
        )
        with patcher:
            response = await client.chat(MESSAGES, stream=True)
        self.assertTrue(response.is_error)
        self.assertEqual(response.finish_reason, "error")
        self.assertIn("中断", response.content or "")

    async def test_responses_store_uses_previous_id_and_only_new_input(self):
        first_body = {
            "id": "resp_1",
            "status": "completed",
            "output": [{
                "id": "msg_1",
                "type": "message",
                "role": "assistant",
                "content": [{"type": "output_text", "text": "第一轮回答"}],
            }],
        }
        second_body = {
            "id": "resp_2",
            "status": "completed",
            "output": [{
                "id": "msg_2",
                "type": "message",
                "role": "assistant",
                "content": [{"type": "output_text", "text": "第二轮回答"}],
            }],
        }
        bodies = [first_body, second_body]
        client = LLMClient(LLMConfig(
            RESPONSES_URL, "m", TEST_KEY,
            style="responses", responses_store=True,
        ))
        patcher, calls = _capture_post(
            ResponsesProvider, lambda: FakeResponse(body=bodies.pop(0))
        )
        history = MESSAGES + [
            {"role": "assistant", "content": "第一轮回答"},
            {"role": "user", "content": "继续"},
        ]
        delta = [{"role": "user", "content": "继续"}]
        with patcher:
            first = await client.chat(MESSAGES, stream=False)
            second = await client.chat(
                history,
                previous_response_id="resp_1",
                delta_messages=delta,
                stream=False,
            )

        self.assertEqual(len(calls), 2)
        first_payload = calls[0]["payload"]
        self.assertTrue(first_payload["store"])
        self.assertNotIn("instructions", first_payload)
        self.assertEqual(first_payload["input"], [
            {"role": "system", "content": "你是助手"},
            {"role": "user", "content": "你好"},
        ])
        self.assertNotIn("previous_response_id", first_payload)
        self.assertEqual(first.response_id, "resp_1")

        second_payload = calls[1]["payload"]
        self.assertTrue(second_payload["store"])
        self.assertEqual(second_payload["previous_response_id"], "resp_1")
        self.assertNotIn("instructions", second_payload)
        self.assertEqual(second_payload["input"], [{"role": "user", "content": "继续"}])
        self.assertEqual(second.response_id, "resp_2")
        self.assertEqual(second.content, "第二轮回答")

    async def test_responses_store_false_ignores_continuation(self):
        body = {
            "id": "resp_unused",
            "status": "completed",
            "output": [{
                "id": "msg_1",
                "type": "message",
                "role": "assistant",
                "content": [{"type": "output_text", "text": "回答"}],
            }],
        }
        client = LLMClient(LLMConfig(RESPONSES_URL, "m", TEST_KEY))
        patcher, calls = _capture_post(
            ResponsesProvider, lambda: FakeResponse(body=body)
        )
        with patcher:
            response = await client.chat(
                MESSAGES,
                previous_response_id="resp_old",
                delta_messages=[{"role": "user", "content": "只发送这一条"}],
                stream=False,
            )

        payload = calls[0]["payload"]
        self.assertFalse(payload["store"])
        self.assertNotIn("previous_response_id", payload)
        self.assertEqual(payload["input"], [
            {"role": "system", "content": "你是助手"},
            {"role": "user", "content": "你好"},
        ])
        self.assertIsNone(response.response_id)

    async def test_responses_expired_previous_id_resets_with_full_context(self):
        body = {
            "id": "resp_new",
            "status": "completed",
            "output": [{
                "id": "msg_1",
                "type": "message",
                "role": "assistant",
                "content": [{"type": "output_text", "text": "重新回答"}],
            }],
        }
        history = MESSAGES + [
            {"role": "assistant", "content": "第一轮回答"},
            {"role": "user", "content": "继续"},
        ]
        delta = [{"role": "user", "content": "继续"}]
        calls = []

        async def fake_post(provider, url, headers, payload, timeout,
                            retries=5, on_retry_wait=None):
            calls.append(json.loads(json.dumps(payload, ensure_ascii=False)))
            if len(calls) == 1:
                raise ProviderLLMError(
                    "previous response not found", kind="upstream", status=404
                )
            return FakeSession(), FakeResponse(body=body)

        client = LLMClient(LLMConfig(
            RESPONSES_URL, "m", TEST_KEY,
            style="responses", responses_store=True,
        ))
        with mock.patch.object(ResponsesProvider, "_post", new=fake_post):
            response = await client.chat(
                history,
                previous_response_id="resp_old",
                delta_messages=delta,
                stream=False,
            )

        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0]["previous_response_id"], "resp_old")
        self.assertEqual(calls[0]["input"], [{"role": "user", "content": "继续"}])
        self.assertNotIn("previous_response_id", calls[1])
        self.assertTrue(calls[1]["store"])
        self.assertNotIn("instructions", calls[1])
        self.assertEqual(calls[1]["input"], [
            {"role": "system", "content": "你是助手"},
            {"role": "user", "content": "你好"},
            {"role": "assistant", "content": "第一轮回答"},
            {"role": "user", "content": "继续"},
        ])
        self.assertEqual(response.response_id, "resp_new")
        self.assertIn("服务端会话已失效", response.state_reset_reason or "")
        self.assertFalse(response.is_error)

    async def test_openai_stream_text_reasoning_tool_calls_and_request(self):
        sse = _openai_sse([
            {"choices": [{"delta": {"role": "assistant", "reasoning_content": "先"},
                          "finish_reason": None}]},
            {"choices": [{"delta": {"reasoning": "想想看"},
                          "finish_reason": None}]},
            {"choices": [{"delta": {"content": "\n\n你好"},
                          "finish_reason": None}]},
            {"choices": [{"delta": {"content": "，世界"},
                          "finish_reason": None}]},
            {"choices": [{"delta": {"tool_calls": [{
                "index": 0, "id": "call_a", "type": "function",
                "function": {"name": "get_weather", "arguments": "{\"city\":"},
            }]}, "finish_reason": None}]},
            {"choices": [{"delta": {"tool_calls": [{
                "index": 0, "function": {"arguments": "\"北京\"}"},
            }]}, "finish_reason": None}]},
            {"choices": [{"delta": {"tool_calls": [{
                "index": 1, "id": "call_b", "type": "function",
                "function": {"name": "get_time", "arguments": {}},
            }]}, "finish_reason": None}]},
            {"choices": [{"delta": {}, "finish_reason": "tool_calls"}]},
            {"choices": [], "usage": {
                "prompt_tokens": 12,
                "completion_tokens": 7,
                "completion_tokens_details": {"reasoning_tokens": 3},
            }},
        ])
        content_chunks = []
        reasoning_chunks = []
        client = LLMClient(LLMConfig(
            api_url=OPENAI_URL,
            model="cfg-model",
            api_key=TEST_KEY,
            timeout=9,
            temperature=0.25,
            max_tokens=321,
            extra_body={"top_p": 0.8, "thinking": "enabled"},
        ))
        patcher, calls = _capture_post(
            OpenAIProvider, lambda: FakeResponse(lines=sse)
        )
        with patcher:
            response = await client.chat(
                MESSAGES,
                model="runtime-model",
                tools=TOOLS,
                tool_choice="required",
                temperature=0.5,
                max_tokens=4000,
                stream=True,
                timeout=4,
                extra_params={"thinking": "disabled"},
                extra_body={"top_k": 7},
                on_content=content_chunks.append,
                on_reasoning=reasoning_chunks.append,
            )

        self.assertFalse(response.is_error)
        self.assertTrue(response.has_tool_calls)
        self.assertEqual(response.content, "你好，世界")
        self.assertEqual(response.reasoning, "先想想看")
        self.assertEqual(response.finish_reason, "tool_calls")
        self.assertEqual(content_chunks, ["你好", "，世界"])
        self.assertEqual(reasoning_chunks, ["先", "想想看"])
        self.assertEqual(response.usage, Usage(
            prompt_tokens=12, completion_tokens=7, reasoning_tokens=3
        ))
        self.assertEqual(response.tool_calls, [
            {"id": "call_a", "type": "function",
             "function": {"name": "get_weather", "arguments": "{\"city\":\"北京\"}"}},
            {"id": "call_b", "type": "function",
             "function": {"name": "get_time", "arguments": "{}"}},
        ])
        self.assertIsNone(response.raw)

        self.assertEqual(len(calls), 1)
        call = calls[0]
        self.assertEqual(call["url"], OPENAI_URL)
        self.assertEqual(call["headers"]["Authorization"], f"Bearer {TEST_KEY}")
        self.assertEqual(call["timeout"], 4)
        payload = call["payload"]
        self.assertEqual(payload["model"], "runtime-model")
        self.assertEqual(payload["messages"], MESSAGES)
        self.assertEqual(payload["temperature"], 0.5)
        self.assertEqual(payload["max_tokens"], 4000)
        self.assertTrue(payload["stream"])
        self.assertEqual(payload["stream_options"], {"include_usage": True})
        self.assertEqual(payload["tools"], TOOLS)
        self.assertEqual(payload["tool_choice"], "required")
        self.assertEqual(payload["top_p"], 0.8)
        self.assertEqual(payload["thinking"], "disabled")
        self.assertEqual(payload["top_k"], 7)

    async def test_openai_stream_multiline_sse_and_leading_newline_tool_call(self):
        lines = [
            "data: {\"choices\":[{\"delta\":\r\n",
            "data: {\"content\":\"\\n\",\"tool_calls\":[{\"index\":2,\"id\":\"call_z\","
            "\"function\":{\"name\":\"ping\",\"arguments\":\"{\\\"x\\\":1}\"}}]},"
            "\"finish_reason\":null}]}\r\n",
            "\r\n",
            "data: {\"choices\":[{\"delta\":{\"content\":\"后续\"},"
            "\"finish_reason\":\"stop\"}]}\r\n",
            "\r\n",
        ]
        client = LLMClient(LLMConfig(api_url=OPENAI_URL, model="m", api_key=TEST_KEY))
        patcher, _ = _capture_post(OpenAIProvider, lambda: FakeResponse(lines=lines))
        with patcher:
            response = await client.chat(MESSAGES, stream=True)

        self.assertFalse(response.is_error)
        self.assertEqual(response.content, "后续")
        self.assertIsNone(response.reasoning)
        self.assertEqual(response.finish_reason, "stop")
        self.assertEqual(len(response.tool_calls), 1)
        tool_call = response.tool_calls[0]
        self.assertEqual(tool_call["id"], "call_z")
        self.assertEqual(tool_call["type"], "function")
        self.assertEqual(tool_call["function"]["name"], "ping")
        self.assertEqual(json.loads(tool_call["function"]["arguments"]), {"x": 1})

    async def test_anthropic_non_stream_request_and_response(self):
        messages = [
            {"role": "system", "content": "规则一"},
            {"role": "system", "content": "规则二"},
            {"role": "user", "content": "第一句"},
            {"role": "user", "content": "第二句"},
            {
                "role": "assistant",
                "content": "我去查一下",
                "tool_calls": [
                    {"id": "call_1", "type": "function",
                     "function": {"name": "read_file", "arguments": "{\"path\":\"a.txt\"}"}},
                    {"id": "call_2", "type": "function",
                     "function": {"name": "list_dir", "arguments": "{\"path\":\".\"}"}},
                ],
            },
            {"role": "tool", "tool_call_id": "call_1", "content": "文件内容"},
            {"role": "tool", "tool_call_id": "call_2", "content": "第二个结果"},
        ]
        body = {
            "content": [
                {"type": "thinking", "thinking": "先想", "signature": "sig"},
                {"type": "thinking", "thinking": "再想"},
                {"type": "text", "text": "回答"},
                {"type": "tool_use", "id": "toolu_1", "name": "read_file",
                 "input": {"path": "b.txt"}},
            ],
            "stop_reason": "tool_use",
            "usage": {"input_tokens": 20, "output_tokens": 10},
        }
        client = LLMClient(LLMConfig(
            api_url=ANTHROPIC_URL,
            model="claude-test-model",
            api_key=TEST_KEY,
            timeout=11,
            extra_body={"metadata": {"user_id": "u1"}},
        ))
        patcher, calls = _capture_post(
            AnthropicProvider, lambda: FakeResponse(body=body)
        )
        with patcher:
            response = await client.chat(
                messages,
                tools=TOOLS,
                tool_choice="required",
                temperature=1.5,
                max_tokens=2048,
                extra_body={"top_k": 5},
            )

        self.assertEqual(len(calls), 1)
        call = calls[0]
        self.assertEqual(call["url"], ANTHROPIC_URL)
        self.assertEqual(call["headers"], {
            "Content-Type": "application/json",
            "anthropic-version": "2023-06-01",
            "x-api-key": TEST_KEY,
        })
        self.assertNotIn("Authorization", call["headers"])
        self.assertEqual(call["timeout"], 11)
        payload = call["payload"]
        self.assertEqual(payload["model"], "claude-test-model")
        self.assertEqual(payload["system"], "规则一\n\n规则二")
        self.assertEqual(payload["max_tokens"], 2048)
        self.assertEqual(payload["temperature"], 1.0)
        self.assertFalse(payload["stream"])
        self.assertEqual(payload["tool_choice"], {"type": "any"})
        self.assertEqual(payload["metadata"], {"user_id": "u1"})
        self.assertEqual(payload["top_k"], 5)
        self.assertEqual(payload["tools"], [{
            "name": "get_weather",
            "description": "查询天气",
            "input_schema": TOOLS[0]["function"]["parameters"],
        }])
        self.assertEqual(payload["messages"], [
            {"role": "user", "content": [
                {"type": "text", "text": "第一句"},
                {"type": "text", "text": "第二句"},
            ]},
            {"role": "assistant", "content": [
                {"type": "text", "text": "我去查一下"},
                {"type": "tool_use", "id": "call_1", "name": "read_file",
                 "input": {"path": "a.txt"}},
                {"type": "tool_use", "id": "call_2", "name": "list_dir",
                 "input": {"path": "."}},
            ]},
            {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "call_1", "content": "文件内容"},
                {"type": "tool_result", "tool_use_id": "call_2", "content": "第二个结果"},
            ]},
        ])

        self.assertEqual(response.content, "回答")
        self.assertEqual(response.reasoning, "先想再想")
        self.assertEqual(response.finish_reason, "tool_calls")
        self.assertEqual(response.raw, body)
        self.assertEqual(response.usage, Usage(prompt_tokens=20, completion_tokens=10))
        self.assertEqual(response.tool_calls, [{
            "id": "toolu_1",
            "type": "function",
            "function": {
                "name": "read_file",
                "arguments": json.dumps({"path": "b.txt"}, ensure_ascii=False),
            },
        }])

    async def test_anthropic_stream_tool_input_assembly(self):
        events = [
            ("message_start", {
                "type": "message_start",
                "message": {"id": "msg_1", "usage": {"input_tokens": 15, "output_tokens": 1}},
            }),
            ("content_block_start", {
                "type": "content_block_start", "index": 0,
                "content_block": {"type": "thinking", "thinking": ""},
            }),
            ("content_block_delta", {
                "type": "content_block_delta", "index": 0,
                "delta": {"type": "thinking_delta", "thinking": "推理中"},
            }),
            ("content_block_stop", {"type": "content_block_stop", "index": 0}),
            ("content_block_start", {
                "type": "content_block_start", "index": 1,
                "content_block": {"type": "text", "text": ""},
            }),
            ("content_block_delta", {
                "type": "content_block_delta", "index": 1,
                "delta": {"type": "text_delta", "text": "开始"},
            }),
            ("content_block_stop", {"type": "content_block_stop", "index": 1}),
            ("content_block_start", {
                "type": "content_block_start", "index": 2,
                "content_block": {"type": "tool_use", "id": "toolu_9",
                                  "name": "read_file", "input": {}},
            }),
            ("content_block_delta", {
                "type": "content_block_delta", "index": 2,
                "delta": {"type": "input_json_delta", "partial_json": "{\"path\":"},
            }),
            ("content_block_delta", {
                "type": "content_block_delta", "index": 2,
                "delta": {"type": "input_json_delta", "partial_json": "\"b.txt\"}"},
            }),
            ("content_block_stop", {"type": "content_block_stop", "index": 2}),
            ("content_block_start", {
                "type": "content_block_start", "index": 3,
                "content_block": {"type": "tool_use", "id": "toolu_10",
                                  "name": "ping", "input": {"mode": "start-input"}},
            }),
            ("content_block_stop", {"type": "content_block_stop", "index": 3}),
            ("message_delta", {
                "type": "message_delta",
                "delta": {"stop_reason": "tool_use"},
                "usage": {"output_tokens": 9},
            }),
            ("message_stop", {"type": "message_stop"}),
        ]
        client = LLMClient(LLMConfig(api_url=ANTHROPIC_URL, model="m", api_key=TEST_KEY))
        patcher, _ = _capture_post(
            AnthropicProvider, lambda: FakeResponse(lines=_anthropic_sse(events))
        )
        content_chunks = []
        reasoning_chunks = []
        with patcher:
            response = await client.chat(
                MESSAGES,
                stream=True,
                temperature=0.2,
                on_content=content_chunks.append,
                on_reasoning=reasoning_chunks.append,
            )

        self.assertFalse(response.is_error)
        self.assertEqual(response.content, "开始")
        self.assertEqual(response.reasoning, "推理中")
        self.assertEqual(content_chunks, ["开始"])
        self.assertEqual(reasoning_chunks, ["推理中"])
        self.assertEqual(response.finish_reason, "tool_calls")
        self.assertEqual(response.usage, Usage(prompt_tokens=15, completion_tokens=9))
        self.assertEqual(len(response.tool_calls), 2)
        first, second = response.tool_calls
        self.assertEqual(first["id"], "toolu_9")
        self.assertEqual(first["function"]["name"], "read_file")
        self.assertEqual(json.loads(first["function"]["arguments"]), {"path": "b.txt"})
        self.assertEqual(second["id"], "toolu_10")
        self.assertEqual(second["function"]["name"], "ping")
        self.assertEqual(json.loads(second["function"]["arguments"]), {"mode": "start-input"})

    async def test_effort_is_placed_in_protocol_specific_fields(self):
        openai_body = {
            "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 3, "completion_tokens": 2},
        }
        openai_client = LLMClient(LLMConfig(
            api_url=OPENAI_URL, model="m", api_key=TEST_KEY
        ))
        patcher, calls = _capture_post(
            OpenAIProvider, lambda: FakeResponse(body=openai_body)
        )
        with patcher:
            await openai_client.chat(MESSAGES)
            await openai_client.chat(
                MESSAGES, effort="high", extra_body={"reasoning_effort": "low"}
            )

        self.assertNotIn("reasoning_effort", calls[0]["payload"])
        self.assertEqual(calls[1]["payload"]["reasoning_effort"], "high")

        anthropic_body = {
            "content": [{"type": "text", "text": "ok"}],
            "stop_reason": "end_turn",
            "usage": {"input_tokens": 3, "output_tokens": 2},
        }
        anthropic_client = LLMClient(LLMConfig(
            api_url=ANTHROPIC_URL,
            model="m",
            api_key=TEST_KEY,
            extra_body={"output_config": {"format": {"type": "json_schema"}}},
        ))
        patcher, anthropic_calls = _capture_post(
            AnthropicProvider, lambda: FakeResponse(body=anthropic_body)
        )
        with patcher:
            await anthropic_client.chat(MESSAGES, effort="max")
        self.assertEqual(
            anthropic_calls[0]["payload"]["output_config"],
            {"format": {"type": "json_schema"}, "effort": "max"},
        )

    async def test_config_defaults_and_chat_overrides(self):
        body = {"choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}]}
        client = LLMClient(LLMConfig(
            api_url=OPENAI_URL,
            model="cfg-model",
            api_key=TEST_KEY,
            timeout=7,
            temperature=0.25,
            max_tokens=123,
            extra_body={"top_p": 0.8, "thinking": "enabled"},
        ))
        patcher, calls = _capture_post(
            OpenAIProvider, lambda: FakeResponse(body=body)
        )
        with patcher:
            first = await client.chat(MESSAGES)
            second = await client.chat(
                MESSAGES,
                model="other-model",
                temperature=0.9,
                max_tokens=45,
                timeout=3,
                stream=True,
                extra_params={"thinking": "disabled"},
                extra_body={"top_p": 0.6},
            )

        self.assertEqual(first.content, "ok")
        self.assertEqual(second.content, "ok")
        self.assertEqual(len(calls), 2)
        first_call, second_call = calls
        self.assertEqual(first_call["payload"]["model"], "cfg-model")
        self.assertEqual(first_call["payload"]["temperature"], 0.25)
        self.assertEqual(first_call["payload"]["max_tokens"], 123)
        self.assertEqual(first_call["payload"]["top_p"], 0.8)
        self.assertEqual(first_call["payload"]["thinking"], "enabled")
        self.assertFalse(first_call["payload"]["stream"])
        self.assertNotIn("stream_options", first_call["payload"])
        self.assertEqual(first_call["timeout"], 7)

        self.assertEqual(second_call["payload"]["model"], "other-model")
        self.assertEqual(second_call["payload"]["temperature"], 0.9)
        self.assertEqual(second_call["payload"]["max_tokens"], 45)
        self.assertEqual(second_call["payload"]["top_p"], 0.6)
        self.assertEqual(second_call["payload"]["thinking"], "disabled")
        self.assertTrue(second_call["payload"]["stream"])
        self.assertEqual(
            second_call["payload"]["stream_options"], {"include_usage": True}
        )
        self.assertEqual(second_call["timeout"], 3)

    async def test_legacy_keyword_call_and_response_defaults(self):
        legacy_config = LLMConfig(OPENAI_URL, "cfg-model", TEST_KEY)
        self.assertEqual(legacy_config.timeout, 60)
        self.assertEqual(legacy_config.style, "auto")
        self.assertEqual(legacy_config.temperature, 0.7)
        self.assertEqual(legacy_config.max_tokens, 32768)
        self.assertIsNone(legacy_config.extra_body)

        plain = LLMResponse(content="ok", tool_calls=[
            {"id": "call_1", "type": "function", "function": {"name": "ping", "arguments": "{}"}}
        ])
        self.assertFalse(plain.is_error)
        self.assertTrue(plain.has_tool_calls)
        self.assertIsNone(plain.reasoning)
        self.assertIsNone(plain.usage)
        self.assertIsNone(plain.raw)
        self.assertTrue(LLMResponse(content="x", finish_reason="error").is_error)

        sse = _openai_sse([
            {"choices": [{"delta": {"content": "旧调用"}, "finish_reason": "stop"}]},
        ])
        client = LLMClient(legacy_config)
        patcher, calls = _capture_post(
            OpenAIProvider, lambda: FakeResponse(lines=sse)
        )
        chunks = []
        with patcher:
            response = await client.chat(
                MESSAGES,
                model="runtime-model",
                tools=TOOLS,
                tool_choice="auto",
                temperature=0.7,
                max_tokens=4000,
                stream=True,
                on_content=chunks.append,
            )
        self.assertEqual(response.content, "旧调用")
        self.assertEqual(chunks, ["旧调用"])
        self.assertFalse(response.has_tool_calls)
        payload = calls[0]["payload"]
        self.assertEqual(payload["model"], "runtime-model")
        self.assertEqual(payload["max_tokens"], 4000)
        self.assertEqual(payload["tool_choice"], "auto")
        self.assertEqual(calls[0]["timeout"], 60)

    async def test_tool_calls_normalized_from_provider_internal_shape(self):
        async def fake_chat(provider, model, request, on_delta, on_reasoning, on_retry_wait=None):
            return ChatResult(
                content=None,
                tool_calls=[
                    {"name": "first", "arguments": {"a": 1}},
                    {"id": "known", "function": {"name": "second", "arguments": None}},
                    {"id": "third", "type": "tool_use", "name": "third_fn",
                     "input": {"b": [1, 2]}},
                ],
                finish_reason="tool_calls",
            )

        client = LLMClient(LLMConfig(api_url=OPENAI_URL, model="m", api_key=TEST_KEY))
        with mock.patch.object(OpenAIProvider, "chat", new=fake_chat):
            response = await client.chat(MESSAGES)

        self.assertTrue(response.has_tool_calls)
        self.assertEqual(len(response.tool_calls), 3)
        for tool_call in response.tool_calls:
            self.assertEqual(tool_call["type"], "function")
            self.assertIsInstance(tool_call["id"], str)
            self.assertTrue(tool_call["id"])
            self.assertIsInstance(tool_call["function"]["name"], str)
            self.assertIsInstance(tool_call["function"]["arguments"], str)
        self.assertEqual(response.tool_calls[0]["id"], "call_0")
        self.assertEqual(response.tool_calls[0]["function"]["name"], "first")
        self.assertEqual(
            json.loads(response.tool_calls[0]["function"]["arguments"]), {"a": 1}
        )
        self.assertEqual(response.tool_calls[1]["id"], "known")
        self.assertEqual(response.tool_calls[1]["function"]["name"], "second")
        self.assertEqual(response.tool_calls[1]["function"]["arguments"], "{}")
        self.assertEqual(response.tool_calls[2]["id"], "third")
        self.assertEqual(response.tool_calls[2]["function"]["name"], "third_fn")
        self.assertEqual(
            json.loads(response.tool_calls[2]["function"]["arguments"]), {"b": [1, 2]}
        )

    async def test_facade_converts_llm_error_and_reraises_unexpected(self):
        client = LLMClient(LLMConfig(api_url=OPENAI_URL, model="m", api_key=TEST_KEY))

        async def raise_error(error):
            async def fake_post(provider, url, headers, payload, timeout, retries=5, on_retry_wait=None):
                raise error
            return mock.patch.object(OpenAIProvider, "_post", new=fake_post)

        with await raise_error(ProviderLLMError(
            "鉴权失败，请检查 API Key（401）: invalid key", kind="auth", status=401
        )):
            response = await client.chat(MESSAGES)
        self.assertTrue(response.is_error)
        self.assertFalse(response.has_tool_calls)
        self.assertEqual(response.finish_reason, "error")
        self.assertEqual(response.error_kind, "auth")
        self.assertIn("API错误 [401]", response.content)
        self.assertIn("鉴权失败", response.content)
        self.assertIsNone(response.tool_calls)

        with await raise_error(ProviderLLMError(
            "模型请求超时（5 秒）", kind="network"
        )):
            response = await client.chat(MESSAGES)
        self.assertTrue(response.is_error)
        self.assertEqual(response.content, "网络请求失败: 模型请求超时（5 秒）")
        self.assertEqual(response.error_kind, "network")

        with await raise_error(ProviderLLMError("模型返回缺少 choices", kind="upstream")):
            response = await client.chat(MESSAGES)
        self.assertTrue(response.is_error)
        self.assertEqual(response.content, "API错误: 模型返回缺少 choices")
        self.assertEqual(response.error_kind, "upstream")

        with await raise_error(RuntimeError("unexpected boom")):
            with self.assertRaises(RuntimeError) as ctx:
                await client.chat(MESSAGES)
        self.assertEqual(str(ctx.exception), "unexpected boom")

        bad_client = LLMClient(LLMConfig(
            api_url=OPENAI_URL, model="m", api_key=TEST_KEY, style="unknown-protocol"
        ))
        with self.assertRaises(ValueError):
            await bad_client.chat(MESSAGES)

    async def test_openai_missing_choices_and_invalid_json_become_error_response(self):
        client = LLMClient(LLMConfig(api_url=OPENAI_URL, model="m", api_key=TEST_KEY))

        patcher, _ = _capture_post(
            OpenAIProvider, lambda: FakeResponse(body={"choices": []})
        )
        with patcher:
            response = await client.chat(MESSAGES)
        self.assertTrue(response.is_error)
        self.assertIn("缺少 choices", response.content)

        patcher, _ = _capture_post(
            OpenAIProvider, lambda: FakeResponse(body="<html>gateway error</html>")
        )
        with patcher:
            response = await client.chat(MESSAGES)
        self.assertTrue(response.is_error)
        self.assertIn("不是合法 JSON", response.content)

        stream_error = _openai_sse([
            {"error": {"message": "quota exceeded", "type": "insufficient_quota"}},
        ])
        patcher, _ = _capture_post(
            OpenAIProvider, lambda: FakeResponse(lines=stream_error)
        )
        with patcher:
            response = await client.chat(MESSAGES, stream=True)
        self.assertTrue(response.is_error)
        self.assertIn("quota exceeded", response.content)

    async def test_post_retries_transient_errors(self):
        created_sessions = []

        class ScriptedSession:
            def __init__(self, response):
                self._response = response
                self.closed = False
                created_sessions.append(self)

            async def post(self, url, json=None, headers=None, timeout=None):
                return self._response

            async def close(self):
                self.closed = True

        responses = [
            FakeResponse(status=500, body="internal error"),
            FakeResponse(status=429, body="slow down", headers={"Retry-After": "1.25"}),
            FakeResponse(status=200, body={"ok": True}),
        ]
        response_iter = iter(responses)
        provider = OpenAIProvider(OPENAI_URL, TEST_KEY)

        def make_session(*args, **kwargs):
            return ScriptedSession(next(response_iter))

        with (
            mock.patch.object(
                provider_base.aiohttp, "ClientSession", side_effect=make_session
            ),
            mock.patch.object(provider_base.asyncio, "sleep", new=mock.AsyncMock()) as sleep,
            mock.patch.object(provider_base.random, "random", return_value=0.5),
        ):
            session, response = await provider._post(
                OPENAI_URL, {"Content-Type": "application/json"}, {"model": "m"}, timeout=3
            )

        self.assertIs(response, responses[2])
        self.assertIs(session, created_sessions[2])
        self.assertEqual(len(created_sessions), 3)
        self.assertTrue(created_sessions[0].closed)
        self.assertTrue(created_sessions[1].closed)
        self.assertFalse(created_sessions[2].closed)
        self.assertEqual(sleep.await_args_list, [mock.call(0.5), mock.call(1.25)])
        self.assertTrue(responses[0].released)
        self.assertTrue(responses[1].released)

    async def test_post_does_not_retry_auth_and_stops_after_budget(self):
        created_sessions = []

        class ScriptedSession:
            def __init__(self, response):
                self._response = response
                self.closed = False
                created_sessions.append(self)

            async def post(self, url, json=None, headers=None, timeout=None):
                return self._response

            async def close(self):
                self.closed = True

        provider = OpenAIProvider(OPENAI_URL, TEST_KEY)

        auth_response = FakeResponse(status=401, body="invalid api key")
        with (
            mock.patch.object(
                provider_base.aiohttp,
                "ClientSession",
                side_effect=lambda *a, **k: ScriptedSession(auth_response),
            ),
            mock.patch.object(provider_base.asyncio, "sleep", new=mock.AsyncMock()) as sleep,
            mock.patch.object(provider_base.random, "random", return_value=0.5),
        ):
            with self.assertRaises(ProviderLLMError) as ctx:
                await provider._post(
                    OPENAI_URL, {"Content-Type": "application/json"}, {"model": "m"}, timeout=3
                )
        self.assertEqual(ctx.exception.kind, "auth")
        self.assertEqual(ctx.exception.status, 401)
        self.assertEqual(len(created_sessions), 1)
        self.assertTrue(created_sessions[0].closed)
        self.assertEqual(sleep.await_count, 0)

        created_sessions.clear()
        provider_responses = [
            FakeResponse(status=503, body="unavailable"),
            FakeResponse(status=503, body="unavailable"),
            FakeResponse(status=503, body="unavailable"),
            FakeResponse(status=503, body="unavailable"),
            FakeResponse(status=503, body="unavailable"),
            FakeResponse(status=503, body="unavailable"),
        ]
        response_iter = iter(provider_responses)
        waiter = mock.AsyncMock()
        with (
            mock.patch.object(
                provider_base.aiohttp,
                "ClientSession",
                side_effect=lambda *a, **k: ScriptedSession(next(response_iter)),
            ),
            mock.patch.object(provider_base.asyncio, "sleep", new=mock.AsyncMock()) as sleep,
            mock.patch.object(provider_base.random, "random", return_value=0.5),
        ):
            with self.assertRaises(ProviderLLMError) as ctx:
                await provider._post(
                    OPENAI_URL, {"Content-Type": "application/json"}, {"model": "m"},
                    timeout=3, on_retry_wait=waiter,
                )
        self.assertEqual(ctx.exception.kind, "upstream")
        self.assertEqual(ctx.exception.status, 503)
        self.assertEqual(len(created_sessions), 6)
        self.assertEqual(sleep.await_count, 0)
        self.assertEqual(
            waiter.await_args_list,
            [
                mock.call(1, 5, 0.5),
                mock.call(2, 5, 1.0),
                mock.call(3, 5, 2.0),
                mock.call(4, 5, 4.0),
                mock.call(5, 5, 8.0),
            ],
        )

    def test_error_classification(self):
        self.assertEqual(
            classify_status(400, '{"error":{"message":"maximum context length exceeded"}}')[0],
            "context_overflow",
        )
        self.assertEqual(classify_status(400, "上下文超长")[0], "context_overflow")
        self.assertEqual(classify_status(401, "")[0], "auth")
        self.assertEqual(classify_status(403, "")[0], "auth")
        kind, delay = classify_status(429, "rate limited", {"Retry-After": "1.5"})
        self.assertEqual(kind, "rate_limit")
        self.assertAlmostEqual(delay, 1.5)
        self.assertIsNone(classify_status(429, "")[1])
        self.assertIsNone(classify_status(429, "", {"Retry-After": "60"})[1])
        self.assertEqual(classify_status(503, "")[0], "upstream")
        self.assertIsNone(classify_status(503, "")[1])
        self.assertEqual(classify_status(400, "bad request")[0], "bad_request")
        self.assertEqual(classify_status(404, "missing")[0], "upstream")
        self.assertIs(ProviderLLMError, LLMError)

    def test_retry_delay_is_increasing_and_capped(self):
        with mock.patch.object(provider_base.random, "random", return_value=0.5):
            self.assertEqual(
                [retry_delay_seconds(retry) for retry in range(1, 8)],
                [0.5, 1.0, 2.0, 4.0, 8.0, 10.0, 10.0],
            )
            self.assertEqual(retry_delay_seconds(2, 1.25), 1.25)
            # 超过本地退避上限的 Retry-After 不采用
            self.assertEqual(retry_delay_seconds(2, 60.0), 1.0)

    async def test_token_counter_and_usage_calibration(self):
        counter = TokenCounter()
        self.assertEqual(counter.raw("你好 abcd"), 4)
        self.assertEqual(counter.count("你好 abcd"), 4)
        counter.calibrate(4, 8)
        self.assertEqual(counter.samples, 1)
        self.assertAlmostEqual(counter.scale, 2.0)
        self.assertEqual(counter.count("你好"), 4)
        counter.calibrate(4, 1000)
        self.assertEqual(counter.scale, 3.0)

        DEFAULT_COUNTER.scale = 1.0
        DEFAULT_COUNTER.samples = 0
        core = CoreLLMClient(api_url=OPENAI_URL, api_key=TEST_KEY, model="m")
        messages = [{"role": "user", "content": "你好世界"}]
        core._record_usage(messages, None, Usage(prompt_tokens=8))
        self.assertEqual(DEFAULT_COUNTER.samples, 1)
        self.assertAlmostEqual(DEFAULT_COUNTER.scale, 2.0)

        # 工具 schema 的估算也必须用未校准值，否则已有 scale 会把系数推偏
        DEFAULT_COUNTER.scale = 2.0
        DEFAULT_COUNTER.samples = 1
        raw_total = count_messages_raw(messages) + DEFAULT_COUNTER.raw(
            json.dumps(TOOLS, ensure_ascii=False)
        )
        core._record_usage(messages, TOOLS, Usage(prompt_tokens=raw_total * 2))
        self.assertAlmostEqual(DEFAULT_COUNTER.scale, 2.0)
        self.assertEqual(DEFAULT_COUNTER.samples, 2)


if __name__ == "__main__":
    unittest.main()
