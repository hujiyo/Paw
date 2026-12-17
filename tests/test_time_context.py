"""时间上下文的追加策略与模型消息形态。"""

import unittest
from datetime import datetime, timedelta

from chunk_system import ChunkManager, ChunkType
from paw import Paw, TIME_CONTEXT_REFRESH_SECONDS


class TimeContextTests(unittest.TestCase):
    def _paw(self):
        manager = ChunkManager(max_tokens=4096)
        manager.add_system_prompt("系统提示")
        manager.add_user_input("问题")
        paw = Paw.__new__(Paw)
        paw.chunk_manager = manager
        return paw, manager

    def test_new_turn_adds_time_context_as_user_reminder(self):
        paw, manager = self._paw()
        chunk = paw._maybe_add_time_context(force=True)

        self.assertIsNotNone(chunk)
        self.assertEqual(chunk.chunk_type, ChunkType.TIME_CONTEXT)
        self.assertIn("当前时间:", chunk.content)
        messages = manager.get_context_for_llm()
        self.assertEqual(messages[-2], {"role": "user", "content": "问题"})
        self.assertEqual(messages[-1]["role"], "user")
        self.assertTrue(
            messages[-1]["content"].startswith(
                "<system-reminder>\ntime-context\n"
            )
        )

    def test_tool_loop_refreshes_only_after_interval_and_keeps_prefix(self):
        paw, manager = self._paw()
        first = paw._maybe_add_time_context(force=True)
        self.assertIsNone(paw._maybe_add_time_context())

        first.timestamp = datetime.now() - timedelta(
            seconds=TIME_CONTEXT_REFRESH_SECONDS + 1
        )
        refreshed = paw._maybe_add_time_context()
        self.assertIsNotNone(refreshed)
        self.assertEqual(
            sum(c.chunk_type == ChunkType.TIME_CONTEXT for c in manager.chunks), 2
        )
        self.assertIs(manager.chunks[2], first)
        self.assertEqual(manager.chunks[1].content, "问题")

    def test_long_pause_adds_one_reading_not_missed_intervals(self):
        paw, manager = self._paw()
        first = paw._maybe_add_time_context(force=True)
        first.timestamp = datetime.now() - timedelta(hours=3, minutes=27)

        refreshed = paw._maybe_add_time_context()
        self.assertIsNotNone(refreshed)
        self.assertEqual(
            sum(c.chunk_type == ChunkType.TIME_CONTEXT for c in manager.chunks), 2
        )
        self.assertIn("3小时", refreshed.content)

        # 暂停后连续多步都只看到刚追加的那一条，不会补发错过的窗口
        for _ in range(20):
            self.assertIsNone(paw._maybe_add_time_context())
        self.assertEqual(
            sum(c.chunk_type == ChunkType.TIME_CONTEXT for c in manager.chunks), 2
        )
        self.assertIs(manager.chunks[2], first)
        self.assertIs(manager.chunks[3], refreshed)


if __name__ == "__main__":
    unittest.main()
