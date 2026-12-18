# -*- coding: utf-8 -*-
import copy
import unittest

from call import LLMResponse
from context.compaction import (
    COMPACTION_INSTRUCTION,
    COMPACTION_SYSTEM_PROMPT,
    CompactionError,
    build_compaction_request,
    format_compact_summary,
    group_conversation_by_user,
    summarize_conversation,
)
from context.chunks import ChunkManager, ChunkType
from context.context_branch import ContextBranch


class CompactionRequestTests(unittest.TestCase):
    def test_request_drops_system_prompt_and_appends_optional_instructions(self):
        conversation = [
            {"role": "system", "content": "旧系统提示"},
            {"role": "user", "content": "第一问"},
            {"role": "assistant", "content": "第一答"},
        ]
        original = copy.deepcopy(conversation)

        request = build_compaction_request(conversation, "  保留 API 细节  ")

        self.assertEqual(request[0], {"role": "system", "content": COMPACTION_SYSTEM_PROMPT})
        self.assertEqual(request[1:3], conversation[1:])
        self.assertEqual(request[-1]["role"], "user")
        self.assertIn(COMPACTION_INSTRUCTION, request[-1]["content"])
        self.assertIn("保留 API 细节", request[-1]["content"])
        self.assertEqual(conversation, original)

    def test_request_without_instructions_uses_base_prompt(self):
        request = build_compaction_request(
            [{"role": "user", "content": "你好"}], "   "
        )
        self.assertEqual(request[-1]["content"], COMPACTION_INSTRUCTION)

    def test_groups_keep_tool_calls_and_results_together(self):
        messages = [
            {"role": "user", "content": "第一问"},
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "call_1",
                        "type": "function",
                        "function": {"name": "demo", "arguments": "{}"},
                    }
                ],
            },
            {"role": "tool", "content": "结果", "tool_call_id": "call_1"},
            {"role": "assistant", "content": "完成"},
            {"role": "user", "content": "第二问"},
            {"role": "assistant", "content": "第二答"},
        ]

        groups = group_conversation_by_user(messages)

        self.assertEqual([len(group) for group in groups], [4, 2])
        self.assertEqual(
            [message["role"] for message in groups[0]],
            ["user", "assistant", "tool", "assistant"],
        )
        self.assertEqual(groups[1][0]["content"], "第二问")

    def test_summary_message_has_explicit_history_wrapper(self):
        text = format_compact_summary("  摘要正文  ")
        self.assertIn("不是新的用户请求", text)
        self.assertTrue(text.endswith("摘要正文"))


class StubLLM:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    async def chat(self, messages, **kwargs):
        self.calls.append((messages, kwargs))
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response


class SummarizeConversationTests(unittest.IsolatedAsyncioTestCase):
    async def test_success_returns_trimmed_text_without_tools(self):
        llm = StubLLM([LLMResponse(content="  交接摘要  ", finish_reason="stop")])
        summary = await summarize_conversation(
            llm, [{"role": "user", "content": "继续工作"}], "关注测试"
        )
        self.assertEqual(summary, "交接摘要")
        self.assertEqual(
            llm.calls[0][1], {"stream": False, "responses_store": False}
        )
        self.assertIn("关注测试", llm.calls[0][0][-1]["content"])

    async def test_context_overflow_drops_oldest_user_group_and_retries(self):
        llm = StubLLM([
            LLMResponse(
                content="上下文超长",
                finish_reason="error",
                error_kind="context_overflow",
            ),
            LLMResponse(content="新摘要", finish_reason="stop"),
        ])
        conversation = [
            {"role": "user", "content": "旧问题"},
            {"role": "assistant", "content": "旧回答"},
            {"role": "user", "content": "新问题"},
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "call_2",
                        "type": "function",
                        "function": {"name": "demo", "arguments": "{}"},
                    }
                ],
            },
            {"role": "tool", "content": "新结果", "tool_call_id": "call_2"},
        ]

        summary = await summarize_conversation(llm, conversation)

        self.assertEqual(summary, "新摘要")
        self.assertEqual(len(llm.calls), 2)
        first_contents = [m.get("content") for m in llm.calls[0][0]]
        second_contents = [m.get("content") for m in llm.calls[1][0]]
        self.assertIn("旧问题", first_contents)
        self.assertNotIn("旧问题", second_contents)
        self.assertNotIn("旧回答", second_contents)
        self.assertIn("新结果", second_contents)

    async def test_overflow_trims_are_bounded(self):
        errors = [
            LLMResponse(
                content="上下文超长",
                finish_reason="error",
                error_kind="context_overflow",
            )
            for _ in range(3)
        ]
        llm = StubLLM(errors)
        conversation = [
            {"role": "user", "content": "第一问"},
            {"role": "user", "content": "第二问"},
            {"role": "user", "content": "第三问"},
        ]

        with self.assertRaises(CompactionError):
            await summarize_conversation(llm, conversation, max_overflow_trims=1)
        self.assertEqual(len(llm.calls), 2)

    async def test_non_overflow_errors_and_incomplete_responses_do_not_retry(self):
        cases = [
            LLMResponse(content="鉴权失败", finish_reason="error", error_kind="auth"),
            LLMResponse(
                content=None,
                finish_reason="stop",
                tool_calls=[{"id": "call_1", "type": "function", "function": {"name": "demo", "arguments": "{}"}}],
            ),
            LLMResponse(content="截断的摘要", finish_reason="length"),
            LLMResponse(content="   ", finish_reason="stop"),
        ]
        for response in cases:
            with self.subTest(response=response):
                llm = StubLLM([response])
                with self.assertRaises(CompactionError):
                    await summarize_conversation(
                        llm, [{"role": "user", "content": "问题"}]
                    )
                self.assertEqual(len(llm.calls), 1)

    async def test_exception_is_not_swallowed(self):
        llm = StubLLM([RuntimeError("boom")])
        with self.assertRaisesRegex(RuntimeError, "boom"):
            await summarize_conversation(llm, [{"role": "user", "content": "问题"}])


class CompactionBranchTests(unittest.TestCase):
    def test_branch_only_shows_and_edits_active_chunks(self):
        manager = ChunkManager(max_tokens=4096)
        manager.add_system_prompt("系统")
        manager.add_user_input("旧问题")
        manager.add_assistant_response("旧回答")
        old_user_index = 1
        summary = manager.add_compact_summary("压缩摘要")
        summary_index = manager.chunks.index(summary)
        manager.add_user_input("新问题")
        new_user_index = manager.chunks.index(manager.chunks[-1])

        branch = ContextBranch(manager, "系统")
        viewed = branch.view_context()
        self.assertEqual(
            [item["preview"] for item in viewed["chunks"]],
            ["压缩摘要", "新问题"],
        )
        branch_text = "\n".join(
            str(message.get("content", ""))
            for message in branch.branch_chunk_manager.get_context_for_llm()
        )
        self.assertNotIn("旧问题", branch_text)
        self.assertIn("压缩摘要", branch_text)
        self.assertIn("新问题", branch_text)
        self.assertFalse(branch.rewrite_chunk(old_user_index, "改写旧问题")["success"])
        self.assertFalse(branch.remove_chunks([old_user_index])["success"])
        self.assertFalse(branch.rewrite_chunk(summary_index, "改写摘要")["success"])
        self.assertFalse(branch.remove_chunks([summary_index])["success"])

        self.assertTrue(branch.rewrite_chunk(new_user_index, "改写新问题")["success"])
        self.assertTrue(branch.commit_changes()["success"])
        messages = manager.get_context_for_llm()
        content = "\n".join(str(message.get("content", "")) for message in messages)
        self.assertNotIn("旧问题", content)
        self.assertNotIn("旧回答", content)
        self.assertIn("改写新问题", content)
        self.assertEqual(
            manager.chunks[summary_index].chunk_type, ChunkType.COMPACT
        )


if __name__ == "__main__":
    unittest.main()
