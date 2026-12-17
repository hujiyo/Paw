import io
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from terminal import ThreadedTerminal
from tools import BaseTools


class _FakeStdoutProcess:
    """只提供输出读取循环所需的 stdout 与 poll 行为，不启动真实进程。"""

    def __init__(self, text: str):
        self._text = text
        self.stdout = io.StringIO(text)
        self.pid = 1234

    def poll(self):
        return 0 if self.stdout.tell() >= len(self._text) else None


class TerminalBufferTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmpdir = Path(self._tmp.name)

    def test_default_buffer_size_is_24_kb(self):
        terminal = ThreadedTerminal(self.tmpdir)
        self.assertEqual(terminal.max_buffer_size, 24 * 1024)

    def test_buffer_size_is_clamped_to_4_64_kb(self):
        cases = [(1, 4), (4, 4), (8, 8), (24, 24), (64, 64), (100, 64)]
        for configured, expected_kb in cases:
            with self.subTest(configured=configured):
                terminal = ThreadedTerminal(
                    self.tmpdir, {"buffer_size": configured}
                )
                self.assertEqual(terminal.max_buffer_size, expected_kb * 1024)

    def test_invalid_buffer_size_is_rejected(self):
        with self.assertRaises(ValueError):
            ThreadedTerminal(self.tmpdir, {"buffer_size": "big"})

    def test_trim_limits_utf8_bytes_and_keeps_whole_lines(self):
        terminal = ThreadedTerminal(self.tmpdir, {"buffer_size": 4})
        lines = [
            f"第{i:03d}行 " + "中" * 40 + "\n"
            for i in range(100)
        ]
        text = "".join(lines)
        self.assertGreater(len(text.encode("utf-8")), terminal.max_buffer_size)

        terminal.process = _FakeStdoutProcess(text)
        terminal.is_running = True
        terminal._stop_flag = False
        terminal._read_output_loop()

        buffer = terminal.output_buffer
        total_bytes = sum(len(line.encode("utf-8")) for line in buffer)
        self.assertLessEqual(total_bytes, 4 * 1024)
        self.assertGreater(len(buffer), 1)
        self.assertEqual("".join(buffer), text[-len("".join(buffer)):])
        self.assertEqual(buffer[-1], lines[-1])
        for remaining, original in zip(buffer, lines[-len(buffer):]):
            self.assertEqual(remaining, original)
            self.assertTrue(remaining.endswith("\n"))

    def test_single_overlong_latest_line_is_kept_whole(self):
        terminal = ThreadedTerminal(self.tmpdir, {"buffer_size": 4})
        overlong = "长" * 3000 + "\n"
        self.assertGreater(len(overlong.encode("utf-8")), terminal.max_buffer_size)
        terminal.output_buffer = ["old line\n", overlong]

        with terminal.lock:
            terminal._trim_buffer_by_size()

        self.assertEqual(terminal.output_buffer, [overlong])

    def test_sandbox_getter_is_read_dynamically(self):
        dir_a = self.tmpdir / "a"
        dir_b = self.tmpdir / "b"
        current = {"dir": dir_a}
        terminal = ThreadedTerminal(lambda: current["dir"])

        self.assertEqual(terminal.sandbox_dir, dir_a)
        current["dir"] = dir_b
        self.assertEqual(terminal.sandbox_dir, dir_b)

    def test_direct_path_remains_supported(self):
        terminal = ThreadedTerminal(self.tmpdir)
        self.assertEqual(terminal.sandbox_dir, self.tmpdir)

    def test_close_releases_process_and_thread_state(self):
        terminal = ThreadedTerminal(self.tmpdir)
        process = mock.MagicMock()
        process.poll.return_value = None
        process.stdin.closed = False
        process.stdout.closed = False
        terminal.process = process
        terminal.is_running = True

        terminal.close()
        terminal.close()

        process.terminate.assert_called_once_with()
        process.wait.assert_called_once_with(timeout=2)
        process.stdin.close.assert_called_once_with()
        process.stdout.close.assert_called_once_with()
        self.assertIsNone(terminal.process)
        self.assertFalse(terminal.is_running)
        self.assertIsNone(terminal.worker_thread)
        self.assertFalse(terminal.is_shell_open())


class BaseToolsSandboxTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmpdir = Path(self._tmp.name)
        self.dir_a = self.tmpdir / "a"
        self.dir_b = self.tmpdir / "b"
        self.tools = BaseTools(sandbox_dir=str(self.dir_a))
        self.addCleanup(self.tools.close)

    def test_sandbox_setter_updates_directory_and_terminal_getter(self):
        self.assertEqual(self.tools.sandbox_dir, self.dir_a.resolve())
        self.assertEqual(self.tools.async_shell.sandbox_dir, self.dir_a.resolve())
        self.assertTrue(self.dir_a.is_dir())

        self.tools.sandbox_dir = self.dir_b

        self.assertEqual(self.tools.sandbox_dir, self.dir_b.resolve())
        self.assertEqual(self.tools.async_shell.sandbox_dir, self.dir_b.resolve())
        self.assertTrue(self.dir_b.is_dir())

    def test_sandbox_setter_does_not_close_on_same_directory(self):
        fake_shell = mock.Mock()
        self.tools.async_shell = fake_shell

        self.tools.sandbox_dir = self.dir_a

        fake_shell.close.assert_not_called()

    def test_sandbox_setter_closes_shell_when_directory_changes(self):
        fake_shell = mock.Mock()
        self.tools.async_shell = fake_shell

        self.tools.sandbox_dir = self.dir_b

        fake_shell.close.assert_called_once_with()
        self.assertEqual(self.tools.sandbox_dir, self.dir_b.resolve())

    def test_terminal_worker_uses_current_sandbox_directory(self):
        self.tools.sandbox_dir = self.dir_b
        seen = {}

        def fake_popen(command, **kwargs):
            seen["command"] = command
            seen["cwd"] = kwargs.get("cwd")
            raise RuntimeError("stop before launching a real shell")

        with mock.patch("terminal.subprocess.Popen", side_effect=fake_popen):
            self.tools.async_shell._worker_loop()

        self.assertEqual(Path(seen["cwd"]), self.dir_b.resolve())
        self.assertFalse(self.tools.async_shell.is_shell_open())

    def test_base_tools_close_closes_terminal(self):
        fake_shell = mock.Mock()
        self.tools.async_shell = fake_shell

        self.tools.close()
        self.tools.cleanup()

        self.assertEqual(fake_shell.close.call_count, 2)


if __name__ == "__main__":
    unittest.main()
