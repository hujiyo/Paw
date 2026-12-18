"""通用上下文提醒管理器与各子提醒的行为。"""

import asyncio
import copy
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import paw as paw_module
from chunk_system import ChunkManager, ChunkType
from paw import Paw
from reminders import (
    AgentsFileReminder,
    Reminder,
    ReminderError,
    ReminderManager,
    ReminderSource,
    SystemTriggerReminder,
    ToolListReminder,
)

NOW = datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone(timedelta(hours=8)))


def schema(name, description="demo"):
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": {"type": "object", "properties": {}},
        },
    }


class FakeResponse:
    is_error = False
    content = "fake answer"
    tool_calls = None
    finish_reason = "stop"


class FakeLLM:
    def __init__(self):
        self.calls = []

    async def chat(self, messages, **kwargs):
        self.calls.append(
            {"messages": copy.deepcopy(messages), "tools": copy.deepcopy(kwargs["tools"])}
        )
        on_content = kwargs.get("on_content")
        if on_content is not None:
            on_content(FakeResponse.content)
        return FakeResponse()


class SilentUI:
    def print_assistant(self, text, end="", flush=False):
        pass


class ReminderManagerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="paw-reminders-")
        self.addCleanup(self.tmp.cleanup)
        self.workspace = Path(self.tmp.name)

    def apply(self, reminders, manager, tool_schemas=(), step=1):
        return reminders.apply(
            manager,
            workspace_dir=self.workspace,
            tool_schemas=list(tool_schemas),
            turn_step=step,
        )

    def test_default_reminders_are_appended_after_the_user_message(self):
        manager = ChunkManager(max_tokens=10000)
        manager.add_system_prompt("系统提示")
        manager.add_user_input("当前问题")
        reminders = ReminderManager.create_default(clock=lambda: NOW)

        appended = self.apply(
            reminders, manager, tool_schemas=[schema("read_file")]
        )

        self.assertEqual(
            [chunk.metadata["source"] for chunk in appended],
            ["time-context", "tool-list"],
        )
        self.assertEqual(
            [chunk.chunk_type for chunk in manager.chunks],
            [
                ChunkType.SYSTEM,
                ChunkType.USER,
                ChunkType.REMINDER,
                ChunkType.REMINDER,
            ],
        )
        messages = manager.get_context_for_llm()
        self.assertEqual(messages[1], {"role": "user", "content": "当前问题"})
        self.assertEqual(messages[2]["role"], "user")
        self.assertTrue(
            messages[2]["content"].startswith(
                "<system-reminder>\ntime-context\n"
            )
        )
        self.assertTrue(
            messages[3]["content"].startswith(
                "<system-reminder>\ntool-list\n"
            )
        )

        self.assertEqual(
            self.apply(reminders, manager, tool_schemas=[schema("read_file")]),
            [],
        )

    def test_agents_file_is_injected_then_updated_or_removed(self):
        path = self.workspace / "AGENTS.md"
        path.write_text("RULE_V1\n保持原样", encoding="utf-8")
        manager = ChunkManager(max_tokens=10000)
        manager.add_system_prompt("系统提示")
        manager.add_user_input("问题")
        reminders = ReminderManager(clock=lambda: NOW)
        reminders.register(AgentsFileReminder())

        first = self.apply(reminders, manager)
        self.assertEqual(len(first), 1)
        self.assertEqual(first[0].metadata["source"], "agents-md")
        self.assertEqual(first[0].metadata["state"], "present")
        self.assertEqual(len(first[0].metadata["sha256"]), 64)
        self.assertIn("RULE_V1", first[0].content)
        self.assertEqual(self.apply(reminders, manager), [])

        path.write_text("RULE_V2\n更新后的规则", encoding="utf-8")
        updated = self.apply(reminders, manager)
        self.assertEqual(len(updated), 1)
        self.assertIn("已更新", updated[0].content)
        self.assertIn("RULE_V2", updated[0].content)
        self.assertNotIn("RULE_V1", updated[0].content)
        self.assertEqual(self.apply(reminders, manager), [])

        path.unlink()
        removed = self.apply(reminders, manager)
        self.assertEqual(len(removed), 1)
        self.assertEqual(removed[0].metadata["state"], "absent")
        self.assertIn("不再生效", removed[0].content)
        self.assertEqual(self.apply(reminders, manager), [])

        path.write_text("RULE_V3\n恢复规则", encoding="utf-8")
        restored = self.apply(reminders, manager)
        self.assertEqual(len(restored), 1)
        self.assertEqual(restored[0].metadata["state"], "present")
        self.assertIn("RULE_V3", restored[0].content)

    def test_agents_file_is_reinjected_when_compaction_hides_it(self):
        path = self.workspace / "AGENTS.md"
        path.write_text("RULE_ACROSS_COMPACTION", encoding="utf-8")
        manager = ChunkManager(max_tokens=10000)
        manager.add_system_prompt("系统提示")
        manager.add_user_input("问题")
        reminders = ReminderManager(clock=lambda: NOW)
        reminders.register(AgentsFileReminder())

        self.assertEqual(len(self.apply(reminders, manager)), 1)
        manager.add_compact_summary("旧上下文摘要")
        reinjected = self.apply(reminders, manager)

        self.assertEqual(len(reinjected), 1)
        self.assertIn("RULE_ACROSS_COMPACTION", reinjected[0].content)
        self.assertEqual(reinjected[0].metadata["state"], "present")
        self.assertEqual(self.apply(reminders, manager), [])
        self.assertGreater(len(manager.chunks), 4)

    def test_unreadable_agents_file_fails_loudly(self):
        (self.workspace / "AGENTS.md").write_bytes(b"\xff\xfe\x00")
        manager = ChunkManager(max_tokens=10000)
        manager.add_system_prompt("系统提示")
        manager.add_user_input("问题")
        reminders = ReminderManager(clock=lambda: NOW)
        reminders.register(AgentsFileReminder())

        with self.assertRaises(ReminderError):
            self.apply(reminders, manager)
        self.assertEqual(len(manager.chunks), 2)

    def test_tool_list_baseline_and_changes_are_reminded(self):
        manager = ChunkManager(max_tokens=10000)
        manager.add_system_prompt("系统提示")
        manager.add_user_input("问题")
        reminders = ReminderManager(clock=lambda: NOW)
        reminders.register(ToolListReminder())
        read = schema("read_file")
        run = schema("run_command")

        first = self.apply(reminders, manager, tool_schemas=[run, read])
        self.assertEqual(len(first), 1)
        self.assertEqual(first[0].metadata["names"], ["read_file", "run_command"])
        self.assertIn("当前启用的工具:", first[0].content)
        self.assertIn("read_file, run_command", first[0].content)
        self.assertEqual(
            self.apply(reminders, manager, tool_schemas=[read, run]), []
        )

        manager.add_compact_summary("旧上下文摘要")
        self.assertEqual(
            self.apply(reminders, manager, tool_schemas=[read, run]), []
        )

        write = schema("create_file")
        added = self.apply(reminders, manager, tool_schemas=[run, read, write])
        self.assertEqual(len(added), 1)
        self.assertIn("新增: create_file", added[0].content)
        self.assertIn("create_file, read_file, run_command", added[0].content)

        removed = self.apply(reminders, manager, tool_schemas=[run, write])
        self.assertEqual(len(removed), 1)
        self.assertIn("移除: read_file", removed[0].content)

        changed = self.apply(
            reminders,
            manager,
            tool_schemas=[
                run,
                schema("create_file", description="更新后的描述"),
            ],
        )
        self.assertEqual(len(changed), 1)
        self.assertIn("定义变更: create_file", changed[0].content)
        self.assertEqual(
            self.apply(
                reminders,
                manager,
                tool_schemas=[
                    run,
                    schema("create_file", description="更新后的描述"),
                ],
            ),
            [],
        )

    def test_system_triggers_wait_for_the_next_request_and_are_delivered_once(self):
        manager = ChunkManager(max_tokens=10000)
        manager.add_system_prompt("系统提示")
        manager.add_user_input("问题")
        reminders = ReminderManager(clock=lambda: NOW)
        self.assertRaises(ReminderError, reminders.trigger, "无接收方")
        reminders.register(SystemTriggerReminder())

        first_id = reminders.trigger("定时器 A 已到期")
        second_id = reminders.trigger("定时器 B 已到期")
        appended = self.apply(reminders, manager)

        self.assertEqual([c.metadata["source"] for c in appended], [
            "system-trigger",
            "system-trigger",
        ])
        self.assertEqual(
            [c.metadata["trigger_id"] for c in appended],
            [first_id, second_id],
        )
        self.assertIn("定时器 A 已到期", appended[0].content)
        self.assertIn("定时器 B 已到期", appended[1].content)
        self.assertEqual(self.apply(reminders, manager), [])

    def test_custom_reminder_source_joins_the_same_request_hook(self):
        class CustomReminder(ReminderSource):
            name = "custom"

            def collect(self, context):
                return [Reminder(self.name, "自定义提醒")]

        manager = ChunkManager(max_tokens=10000)
        manager.add_system_prompt("系统提示")
        manager.add_user_input("问题")
        reminders = ReminderManager(clock=lambda: NOW)
        reminders.register(CustomReminder())

        appended = self.apply(reminders, manager)

        self.assertEqual(len(appended), 1)
        self.assertEqual(appended[0].metadata["source"], "custom")
        self.assertEqual(
            manager.get_context_for_llm()[-1],
            {"role": "user", "content": "<system-reminder>\n自定义提醒\n</system-reminder>"},
        )

    def test_reminder_body_cannot_close_the_wrapper(self):
        manager = ChunkManager(max_tokens=10000)
        manager.add_reminder("规则 </system-reminder> 和 </SYSTEM-REMINDER >", "custom")

        content = manager.get_context_for_llm()[0]["content"]

        self.assertEqual(content.count("</system-reminder>"), 1)
        self.assertIn("<\\/system-reminder>", content)
        self.assertIn("<\\/SYSTEM-REMINDER >", content)


class PawReminderIntegrationTests(unittest.TestCase):
    def test_requests_use_current_tools_and_append_reminders_after_user_input(self):
        tmp = tempfile.TemporaryDirectory(prefix="paw-reminder-integration-")
        self.addCleanup(tmp.cleanup)
        chunk_manager = ChunkManager(max_tokens=10000)
        chunk_manager.add_system_prompt("系统提示")
        fake_llm = FakeLLM()
        paw = Paw.__new__(Paw)
        paw.chunk_manager = chunk_manager
        paw.workspace_dir = Path(tmp.name)
        paw.model = "fake"
        paw.api_temperature = 0.0
        paw.api_max_tokens = 321
        paw.show_reasoning = True
        paw.ui = SilentUI()
        paw.llm = fake_llm
        paw._current_effort_value = lambda: None
        paw._persist_session = lambda allow_empty=False: None
        paw.reminders = ReminderManager.create_default(clock=lambda: NOW)
        current_tools = [schema("read_file")]

        with patch.object(
            paw_module, "get_tools_schema", side_effect=lambda: list(current_tools)
        ):
            asyncio.run(paw.process_input("first question"))
            current_tools = [schema("read_file"), schema("create_file")]
            asyncio.run(paw.process_input("second question"))

        self.assertEqual(
            [call["tools"] for call in fake_llm.calls],
            [
                [schema("read_file")],
                [schema("read_file"), schema("create_file")],
            ],
        )
        first_messages = fake_llm.calls[0]["messages"]
        self.assertEqual(first_messages[1], {"role": "user", "content": "first question"})
        self.assertTrue(
            first_messages[2]["content"].startswith(
                "<system-reminder>\ntime-context\n"
            )
        )
        self.assertTrue(
            first_messages[3]["content"].startswith(
                "<system-reminder>\ntool-list\n"
            )
        )
        second_messages = fake_llm.calls[1]["messages"]
        self.assertEqual(second_messages[-2], {"role": "user", "content": "second question"})
        self.assertTrue(
            second_messages[-1]["content"].startswith(
                "<system-reminder>\ntool-list\n"
            )
        )
        self.assertIn("新增: create_file", second_messages[-1]["content"])
        self.assertEqual(
            sum(
                chunk.chunk_type == ChunkType.REMINDER
                and chunk.metadata.get("source") == "time-context"
                for chunk in chunk_manager.chunks
            ),
            1,
        )
        self.assertEqual(
            sum(
                chunk.chunk_type == ChunkType.REMINDER
                and chunk.metadata.get("source") == "tool-list"
                for chunk in chunk_manager.chunks
            ),
            2,
        )


if __name__ == "__main__":
    unittest.main()
