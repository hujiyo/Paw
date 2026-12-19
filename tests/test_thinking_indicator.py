import asyncio
import io
import unittest
from contextlib import redirect_stdout

from ui.console import THINKING_FRAMES, ThinkingIndicator, UI, _format_thinking_duration


class _RecordingUI:
    def __init__(self):
        self.shown = []
        self.finished = []

    def show_thinking(self, glyph):
        self.shown.append(glyph)

    def finish_thinking(self, elapsed):
        self.finished.append(elapsed)


class ThinkingIndicatorTests(unittest.IsolatedAsyncioTestCase):
    def test_default_frames_and_interval(self):
        self.assertEqual(THINKING_FRAMES, ("·", "✢", "✶", "✻", "✽"))
        self.assertEqual(ThinkingIndicator(_RecordingUI()).interval, 0.15)

    async def test_spinner_cycles_and_finishes_once(self):
        ui = _RecordingUI()
        indicator = ThinkingIndicator(ui, interval=0.01)

        indicator.start()
        indicator.start()
        await asyncio.sleep(0.09)
        indicator.stop()
        indicator.stop()
        await indicator.aclose()
        self.assertIsNotNone(indicator.elapsed)
        shown_at_close = len(ui.shown)
        await asyncio.sleep(0.04)

        self.assertGreaterEqual(shown_at_close, 2)
        self.assertEqual(
            ui.shown,
            [
                THINKING_FRAMES[index % len(THINKING_FRAMES)]
                for index in range(shown_at_close)
            ],
        )
        self.assertEqual(len(ui.finished), 1)
        self.assertGreaterEqual(ui.finished[0], 0)
        self.assertEqual(len(ui.shown), shown_at_close)

    def test_duration_formatting(self):
        self.assertEqual(_format_thinking_duration(0), "1s")
        self.assertEqual(_format_thinking_duration(2.4), "2s")
        self.assertEqual(_format_thinking_duration(59.6), "1m")
        self.assertEqual(_format_thinking_duration(65), "1m 5s")
        self.assertEqual(_format_thinking_duration(3600), "1h 0m")


class ThinkingOutputTests(unittest.TestCase):
    def test_progress_replaces_same_line_and_final_line_shows_duration(self):
        ui = UI()
        output = io.StringIO()
        with redirect_stdout(output):
            ui.show_thinking(THINKING_FRAMES[0])
            ui.show_thinking(THINKING_FRAMES[1])
            ui.finish_thinking(2.4)

        raw = output.getvalue()
        self.assertEqual(raw.count("\x1b[2K\r"), 3)
        self.assertIn("· Thinking…", raw)
        self.assertIn("✢ Thinking…", raw)
        self.assertIn("✻ Thought for 2s", raw)
        self.assertTrue(raw.endswith("\n"))
