import asyncio
import io
import unittest
from contextlib import redirect_stdout
from unittest import mock

from ui import console as ui_module
from ui.console import RetryIndicator, UI


class _RecordingUI:
    def __init__(self):
        self.waits = []
        self.running = []
        self.finished = []

    def show_retry_wait(self, attempt, max_retries, remaining):
        self.waits.append((attempt, max_retries, remaining))

    def show_retry_running(self, attempt, max_retries):
        self.running.append((attempt, max_retries))

    def finish_retry(self, attempt, max_retries, cancelled=False):
        self.finished.append((attempt, max_retries, cancelled))


class RetryIndicatorTests(unittest.IsolatedAsyncioTestCase):
    async def test_countdown_runs_and_finishes_once(self):
        ui = _RecordingUI()
        indicator = RetryIndicator(ui, tick=0.25)
        clock = [0.0]

        def fake_monotonic():
            return clock[0]

        async def fake_sleep(delay):
            clock[0] += delay

        with (
            mock.patch.object(ui_module.time, "monotonic", side_effect=fake_monotonic),
            mock.patch.object(ui_module.asyncio, "sleep", side_effect=fake_sleep),
        ):
            await indicator.wait(1, 5, 2.0)

        self.assertEqual(ui.waits, [(1, 5, 2), (1, 5, 1)])
        self.assertEqual(ui.running, [(1, 5)])
        self.assertEqual(ui.finished, [])
        indicator.finish()
        indicator.finish()
        self.assertEqual(ui.finished, [(1, 5, False)])

    async def test_cancellation_marks_retry_cancelled(self):
        ui = _RecordingUI()
        indicator = RetryIndicator(ui, tick=0.25)

        async def cancelled_sleep(delay):
            raise asyncio.CancelledError

        with (
            mock.patch.object(ui_module.time, "monotonic", return_value=0.0),
            mock.patch.object(ui_module.asyncio, "sleep", side_effect=cancelled_sleep),
        ):
            with self.assertRaises(asyncio.CancelledError):
                await indicator.wait(2, 5, 1.0)

        self.assertEqual(ui.finished, [(2, 5, True)])
        indicator.finish()
        self.assertEqual(ui.finished, [(2, 5, True)])


class RetryOutputTests(unittest.TestCase):
    def test_output_updates_same_line_and_finishes_with_newline(self):
        ui = UI()
        output = io.StringIO()
        with redirect_stdout(output):
            ui.show_retry_wait(1, 5, 2)
            ui.show_retry_wait(1, 5, 1)
            ui.show_retry_running(1, 5)
            ui.finish_retry(1, 5)

        raw = output.getvalue()
        self.assertEqual(raw.count("\x1b[2K\r"), 4)
        self.assertIn("正在重试模型请求（1/5） · 2s", raw)
        self.assertIn("正在重试模型请求（1/5） · 1s", raw)
        self.assertIn("正在重试模型请求（1/5）…", raw)
        self.assertIn("已重试模型请求（1/5）", raw)
        self.assertTrue(raw.endswith("\n"))

    def test_cancelled_output(self):
        ui = UI()
        output = io.StringIO()
        with redirect_stdout(output):
            ui.finish_retry(2, 5, cancelled=True)
        self.assertIn("模型请求重试已取消", output.getvalue())


if __name__ == "__main__":
    unittest.main()
