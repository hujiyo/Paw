"""时间提醒的触发、相对时长与消息形态。"""

import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from context.chunks import ChunkManager, ChunkType
from context.reminders import (
    TIME_CONTEXT_REFRESH_SECONDS,
    ReminderManager,
    TimeReminder,
)

TZ = timezone(timedelta(hours=8))


class TimeContextTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="paw-time-reminder-")
        self.addCleanup(self.tmp.cleanup)
        self.now = datetime(2026, 1, 2, 3, 4, 5, tzinfo=TZ)
        self.manager = ChunkManager(max_tokens=4096)
        self.manager.add_system_prompt("系统提示")
        self.reminders = ReminderManager(clock=lambda: self.now)
        self.reminders.register(TimeReminder())

    def apply(self, step=1):
        return self.reminders.apply(
            self.manager,
            workspace_dir=Path(self.tmp.name),
            tool_schemas=[],
            turn_step=step,
        )

    def test_time_is_a_separate_reminder_after_the_current_user_message(self):
        self.manager.add_user_input("问题")
        appended = self.apply()

        self.assertEqual(len(appended), 1)
        chunk = appended[0]
        self.assertEqual(chunk.chunk_type, ChunkType.REMINDER)
        self.assertEqual(chunk.metadata["source"], "time-context")
        self.assertEqual(chunk.timestamp, self.now)
        self.assertIn("当前时间: 2026-01-02T03:04:05+08:00", chunk.content)
        self.assertIn("时区偏移: UTC+08:00", chunk.content)
        self.assertIn("距上一条模型可见消息: unavailable", chunk.content)
        messages = self.manager.get_context_for_llm()
        self.assertEqual(messages[-2], {"role": "user", "content": "问题"})
        self.assertEqual(messages[-1]["role"], "user")
        self.assertTrue(
            messages[-1]["content"].startswith(
                "<system-reminder>\ntime-context\n"
            )
        )

    def test_preceding_model_message_is_measured_before_the_new_user_input(self):
        self.manager.add_user_input("旧问题")
        self.manager.add_assistant_response("旧回答")
        self.manager.chunks[-1].timestamp = self.now - timedelta(minutes=7, seconds=25)
        self.manager.add_user_input("新问题")

        appended = self.apply()

        self.assertEqual(len(appended), 1)
        self.assertIn("距上一条模型可见消息: 7分25秒", appended[0].content)

    def test_time_refresh_is_throttled_for_all_steps(self):
        self.manager.add_user_input("问题")
        first = self.apply(1)
        self.assertEqual(len(first), 1)

        self.now += timedelta(seconds=TIME_CONTEXT_REFRESH_SECONDS - 1)
        self.assertEqual(self.apply(2), [])

        self.now += timedelta(seconds=1)
        tool_result = self.manager.add_tool_result(
            "结果", tool_call_id="call_1", tool_name="demo"
        )
        tool_result.timestamp = self.now
        refreshed = self.apply(2)

        self.assertEqual(len(refreshed), 1)
        self.assertIn("距上一条时间上下文: 10分0秒", refreshed[0].content)
        self.assertEqual(
            sum(c.chunk_type == ChunkType.REMINDER for c in self.manager.chunks), 2
        )

    def test_long_pause_adds_one_reading_not_missed_intervals(self):
        self.manager.add_user_input("问题")
        first = self.apply(1)
        self.assertEqual(len(first), 1)

        self.now += timedelta(hours=3, minutes=27)
        refreshed = self.apply(2)

        self.assertEqual(len(refreshed), 1)
        self.assertIn("距上一条时间上下文: 3小时27分", refreshed[0].content)
        for _ in range(5):
            self.assertEqual(self.apply(2), [])
        self.assertEqual(
            sum(c.chunk_type == ChunkType.REMINDER for c in self.manager.chunks), 2
        )
        self.assertIs(self.manager.chunks[2], first[0])
        self.assertIs(self.manager.chunks[3], refreshed[0])


if __name__ == "__main__":
    unittest.main()
