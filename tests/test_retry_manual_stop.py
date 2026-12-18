"""用户手动中断 Agent 循环后的重试行为。"""

import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import paw as paw_module
from context.chunks import ChunkManager, ChunkType
from paw import Paw


class SilentUI:
    def print_assistant(self, text, end="", flush=False):
        pass

    def print_dim(self, text):
        pass

    def print_error(self, text):
        pass

    def show_reminder_indicator(self, source):
        pass

    def show_tool_start(self, name, args):
        pass

    def show_tool_result(self, name, display, success=True):
        pass


class RecordingReminders:
    def __init__(self):
        self.calls = []

    def apply(self, chunk_manager, *, workspace_dir, tool_schemas, turn_step):
        self.calls.append(turn_step)
        return []


class ManualStopRetryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="paw-retry-stop-")
        self.addCleanup(self.tmp.cleanup)
        self.paw = Paw.__new__(Paw)
        self.paw.chunk_manager = ChunkManager(max_tokens=10000)
        self.paw.chunk_manager.add_system_prompt("系统提示")
        self.paw.workspace_dir = Path(self.tmp.name)
        self.paw.model = "fake"
        self.paw.api_temperature = 0.0
        self.paw.api_max_tokens = 100
        self.paw.show_reasoning = True
        self.paw.ui = SilentUI()
        self.paw.reminders = RecordingReminders()
        self.paw._persist_session = lambda allow_empty=False: None
        self.paw._current_effort_value = lambda: None
        patcher = patch.object(paw_module, "get_tools_schema", return_value=[])
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_stream_stop_retry_discards_partial_and_replays_request(self):
        calls = []

        async def fake_call(messages, tools):
            calls.append(messages)
            if len(calls) == 1:
                return {
                    "content": "半截回复",
                    "tool_calls": [],
                    "finish_reason": "stopped",
                }
            return {
                "content": "完整回复",
                "tool_calls": [],
                "finish_reason": "stop",
            }

        self.paw._call_llm_with_tools = fake_call
        asyncio.run(self.paw.process_input("问题"))

        pending = self.paw._infer_pending_retry()
        self.assertEqual(pending.step, 1)
        self.assertTrue(pending.discard_partial)
        self.assertEqual(self.paw.chunk_manager.chunks[-1].content, "半截回复")
        self.assertTrue(
            self.paw.chunk_manager.chunks[-1].metadata.get("interrupted")
        )

        self.assertTrue(asyncio.run(self.paw.retry_pending_request()))
        self.assertIsNone(self.paw._infer_pending_retry())
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[1], calls[0])
        self.assertNotIn("半截回复", str(calls[1]))
        self.assertEqual(self.paw.chunk_manager.chunks[-1].content, "完整回复")
        self.assertEqual(
            [chunk.chunk_type for chunk in self.paw.chunk_manager.chunks].count(
                ChunkType.ASSISTANT
            ),
            1,
        )
        self.assertEqual(self.paw.reminders.calls, [1, 1])

    def test_stop_during_first_tool_replays_request_before_partial_reply(self):
        calls = []

        async def fake_call(messages, tools):
            calls.append(messages)
            if len(calls) == 1:
                return {
                    "content": "准备调用工具",
                    "tool_calls": [
                        {
                            "id": "call_t1",
                            "type": "function",
                            "function": {"name": "read_file", "arguments": "{}"},
                        }
                    ],
                    "finish_reason": "tool_calls",
                }
            return {
                "content": "重新完成",
                "tool_calls": [],
                "finish_reason": "stop",
            }

        async def interrupt_tool(tool_call):
            raise KeyboardInterrupt

        self.paw._call_llm_with_tools = fake_call
        self.paw._execute_tool = interrupt_tool
        asyncio.run(self.paw.process_input("问题"))

        pending = self.paw._infer_pending_retry()
        self.assertEqual(pending.step, 1)
        self.assertTrue(pending.discard_partial)
        last = self.paw.chunk_manager.chunks[-1]
        self.assertEqual(last.content, "准备调用工具")
        self.assertTrue(last.metadata.get("interrupted"))
        self.assertNotIn("tool_calls", last.metadata)

        self.assertTrue(asyncio.run(self.paw.retry_pending_request()))
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[1], calls[0])
        self.assertNotIn("准备调用工具", str(calls[1]))
        self.assertEqual(self.paw.chunk_manager.chunks[-1].content, "重新完成")
        self.assertEqual(self.paw.reminders.calls, [1, 1])

    def test_stop_after_completed_tool_resumes_next_step_with_progress(self):
        calls = []

        async def fake_call(messages, tools):
            calls.append(messages)
            if len(calls) == 1:
                return {
                    "content": None,
                    "tool_calls": [
                        {
                            "id": "call_t1",
                            "type": "function",
                            "function": {
                                "name": "read_file",
                                "arguments": '{"file_path":"first.txt"}',
                            },
                        },
                        {
                            "id": "call_t2",
                            "type": "function",
                            "function": {
                                "name": "read_file",
                                "arguments": '{"file_path":"second.txt"}',
                            },
                        },
                    ],
                    "finish_reason": "tool_calls",
                }
            return {"content": "工具完成", "tool_calls": [], "finish_reason": "stop"}

        async def execute_tool(tool_call):
            if tool_call["args"].get("file_path") == "second.txt":
                raise KeyboardInterrupt
            return {"success": True, "result": "第一次结果"}

        self.paw._call_llm_with_tools = fake_call
        self.paw._execute_tool = execute_tool
        asyncio.run(self.paw.process_input("问题"))

        pending = self.paw._infer_pending_retry()
        self.assertEqual(pending.step, 2)
        self.assertFalse(pending.discard_partial)

        self.assertTrue(asyncio.run(self.paw.retry_pending_request()))
        self.assertEqual(len(calls), 2)
        self.assertEqual(self.paw.reminders.calls, [1, 2])
        assistant_messages = [
            message
            for message in calls[1]
            if message.get("role") == "assistant"
        ]
        self.assertEqual(
            [call["id"] for call in assistant_messages[0]["tool_calls"]],
            ["call_t1"],
        )
        self.assertTrue(
            any(
                message.get("role") == "tool"
                and message.get("content") == "第一次结果"
                for message in calls[1]
            )
        )
        self.assertEqual(self.paw.chunk_manager.chunks[-1].content, "工具完成")

    def test_unexpected_loop_failure_can_be_retried_from_history(self):
        calls = []

        async def fake_call(messages, tools):
            calls.append(messages)
            if len(calls) == 1:
                raise RuntimeError("boom")
            return {
                "content": "恢复完成",
                "tool_calls": [],
                "finish_reason": "stop",
            }

        self.paw._call_llm_with_tools = fake_call
        with self.assertRaises(RuntimeError):
            asyncio.run(self.paw.process_input("问题"))
        self.assertEqual(self.paw._infer_pending_retry().step, 1)

        self.assertTrue(asyncio.run(self.paw.retry_pending_request()))
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[1], calls[0])
        self.assertEqual(self.paw.chunk_manager.chunks[-1].content, "恢复完成")
        self.assertIsNone(self.paw._infer_pending_retry())


if __name__ == "__main__":
    unittest.main()
