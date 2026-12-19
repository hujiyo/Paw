# -*- coding: utf-8 -*-
import os
import re
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tools.base import BaseTools
from tools.terminal import _TerminalSession


def shell_command(script_path: Path) -> str:
    if os.name == "nt":
        return f'& "{sys.executable}" "{script_path}"'
    return f'"{sys.executable}" "{script_path}"'


class TerminalSessionTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.tools = BaseTools(str(self.root))
        self.addCleanup(self.tools.close)

    def write_script(self, name: str, body: str) -> Path:
        path = self.root / name
        path.write_text(body, encoding="utf-8")
        return path

    @staticmethod
    def session_id(result: str) -> int:
        match = re.search(r"Process running with session ID (\d+)", result)
        if not match:
            raise AssertionError(f"no running session in result: {result!r}")
        return int(match.group(1))

    def test_short_command_returns_output_and_exit_code(self):
        result = self.tools.run_command("echo hello")
        self.assertIn("Process exited with code 0", result)
        self.assertIn("hello", result)
        self.assertNotIn("Process running with session ID", result)
        self.assertEqual(self.tools.terminal.active_session_ids, [])

    def test_running_command_returns_session_and_polls_only_new_output(self):
        script = self.write_script(
            "incremental.py",
            "import time\n"
            "print('first', flush=True)\n"
            "time.sleep(2.0)\n"
            "print('second', flush=True)\n",
        )
        result = self.tools.run_command(
            shell_command(script), yield_time_ms=1200
        )
        session_id = self.session_id(result)
        self.assertIn("first", result.splitlines())
        self.assertNotIn("second", result.splitlines())

        polled = self.tools.write_stdin(session_id, yield_time_ms=5000)
        self.assertIn("Process exited with code 0", polled)
        self.assertIn("second", polled.splitlines())
        self.assertNotIn("first", polled.splitlines())
        self.assertEqual(self.tools.terminal.active_session_ids, [])

    def test_write_stdin_sends_input_to_running_process(self):
        script = self.write_script(
            "stdin_probe.py",
            "import sys\n"
            "line = sys.stdin.readline()\n"
            "print('got:' + line.strip(), flush=True)\n",
        )
        result = self.tools.run_command(
            shell_command(script), yield_time_ms=500
        )
        session_id = self.session_id(result)
        completed = self.tools.write_stdin(
            session_id, chars="hello\n", yield_time_ms=5000
        )
        self.assertIn("Process exited with code 0", completed)
        self.assertIn("got:hello", completed)

    def test_interrupt_stops_only_the_target_session(self):
        script = self.write_script(
            "sleep_probe.py",
            "import time\n"
            "print('started', flush=True)\n"
            "time.sleep(30)\n",
        )
        first = self.session_id(
            self.tools.run_command(shell_command(script), yield_time_ms=800)
        )
        second = self.session_id(
            self.tools.run_command(shell_command(script), yield_time_ms=800)
        )
        message = self.tools.interrupt_command(first)
        self.assertIn(f"session {first}", message)

        first_result = self.tools.write_stdin(first, yield_time_ms=5000)
        self.assertIn("Process exited with code", first_result)
        second_result = self.tools.write_stdin(second, yield_time_ms=500)
        self.assertIn("Process running with session ID", second_result)
        self.assertIn(second, self.tools.terminal.active_session_ids)

        self.tools.interrupt_command(second)
        self.assertIn(
            "Process exited with code",
            self.tools.write_stdin(second, yield_time_ms=5000),
        )

    def test_workdir_and_no_implicit_cd_between_calls(self):
        (self.root / "sub").mkdir()
        script = self.write_script(
            "where.py", "import os\nprint(os.getcwd(), flush=True)\n"
        )
        in_sub = self.tools.run_command(
            shell_command(script), workdir="sub", yield_time_ms=10000
        )
        self.assertIn(str((self.root / "sub").resolve()).lower(), in_sub.lower())

        in_root = self.tools.run_command(
            shell_command(script), yield_time_ms=10000
        )
        self.assertIn(str(self.root.resolve()).lower(), in_root.lower())

        cd_result = self.tools.run_command(
            "Set-Location sub", yield_time_ms=10000
        )
        self.assertIn("Process exited with code 0", cd_result)
        after_cd = self.tools.run_command(
            shell_command(script), yield_time_ms=10000
        )
        self.assertIn(str(self.root.resolve()).lower(), after_cd.lower())

    def test_output_budget_keeps_head_tail_and_reports_truncation(self):
        script = self.write_script(
            "noise.py",
            "for index in range(400):\n"
            "    print(f'{index:04d}' + 'x' * 120)\n",
        )
        result = self.tools.run_command(
            shell_command(script),
            yield_time_ms=10000,
            max_output_tokens=120,
        )
        self.assertIn("Process exited with code 0", result)
        self.assertIn("Warning: output truncated (original token count:", result)
        self.assertIn("[... output omitted ...]", result)
        self.assertIn("0000", result)
        self.assertIn("0399", result)

    def test_empty_poll_can_wait_up_to_five_minutes(self):
        script = self.write_script(
            "wait_probe.py",
            "import time\nprint('started', flush=True)\ntime.sleep(30)\n",
        )
        waits = []

        def fake_collect(session, yield_time_ms):
            waits.append(yield_time_ms)
            return "", False, None, 100.0

        with patch.object(_TerminalSession, "collect", fake_collect):
            started = self.tools.run_command(shell_command(script), yield_time_ms=600_000)
            session_id = self.session_id(started)
            self.tools.write_stdin(session_id, yield_time_ms=600_000)
            self.tools.write_stdin(session_id, chars="x", yield_time_ms=600_000)

        self.assertEqual(waits, [30_000, 300_000, 30_000])

    def test_runtime_timeout_budget_follows_wait_cap(self):
        from paw import Paw

        paw = Paw.__new__(Paw)
        paw.tool_timeout = 30.0
        self.assertEqual(paw._tool_timeout_for("run_command", {"yield_time_ms": 600_000}), 35.0)
        self.assertEqual(
            paw._tool_timeout_for("write_stdin", {"yield_time_ms": 600_000}), 305.0
        )
        self.assertEqual(
            paw._tool_timeout_for(
                "write_stdin", {"chars": "x", "yield_time_ms": 600_000}
            ),
            35.0,
        )
        self.assertEqual(paw._tool_timeout_for("write_stdin", {}), 30.0)

    def test_invalid_session_and_arguments_return_errors(self):
        self.assertTrue(
            self.tools.write_stdin(99999).startswith("Error: Unknown session ID")
        )
        self.assertTrue(
            self.tools.write_stdin("bad").startswith("Error: session_id must be")
        )
        self.assertTrue(
            self.tools.run_command("").startswith("Error: command must be")
        )
        self.assertTrue(
            self.tools.run_command("echo hi", yield_time_ms="soon").startswith("Error:")
        )
        self.assertTrue(
            self.tools.run_command("echo hi", max_output_tokens=0).startswith("Error:")
        )

    def test_close_terminates_sessions_and_is_idempotent(self):
        script = self.write_script(
            "sleep_close.py",
            "import time\nprint('started', flush=True)\ntime.sleep(30)\n",
        )
        result = self.tools.run_command(shell_command(script), yield_time_ms=800)
        session_id = self.session_id(result)
        session = self.tools.terminal._sessions[session_id]
        self.assertIsNone(session.process.poll())

        self.tools.close()
        self.tools.close()
        self.assertEqual(self.tools.terminal.active_session_ids, [])
        self.assertIsNotNone(session.process.poll())

    def test_invalid_encoding_is_rejected(self):
        with self.assertRaises(ValueError):
            BaseTools(str(self.root), {"terminal": {"encoding": "not-a-real-codec"}})

    def test_new_session_state_closes_terminal(self):
        script = self.write_script(
            "sleep_reset.py",
            "import time\nprint('started', flush=True)\ntime.sleep(30)\n",
        )
        result = self.tools.run_command(shell_command(script), yield_time_ms=800)
        self.session_id(result)

        self.tools.reset_session_state()
        self.assertEqual(self.tools.terminal.active_session_ids, [])


if __name__ == "__main__":
    unittest.main()
