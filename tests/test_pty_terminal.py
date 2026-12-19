# -*- coding: utf-8 -*-
"""伪终端：通过 run_command(tty=True) 与 write_stdin 交互，保留状态与生命周期。"""

import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

from paw import Paw
from tools import definitions as td
from tools.base import BaseTools
from tools.registry import ToolRegistry


def running_session(result: str) -> int:
    marker = "Process running with session ID "
    if marker not in result:
        raise AssertionError(f"no running session in result: {result!r}")
    return int(result.split(marker, 1)[1].splitlines()[0])


class TtyCommandTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="paw-pty-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.tools = BaseTools(str(self.root))
        self.addCleanup(self.tools.close)

    def settle(self, session_id: int, until: str, timeout: float = 8.0) -> str:
        """轮询会话直到输出出现目标文本，返回最后一次完整结果。"""
        deadline = time.monotonic() + timeout
        collected = ""
        while time.monotonic() < deadline:
            collected = self.tools.write_stdin(session_id, yield_time_ms=300)
            if until in collected:
                return collected
        self.fail(f"{until!r} not found in: {collected!r}")

    def test_plain_command_has_pipes_and_ttys_are_opt_in(self):
        plain = self.tools.run_command("Write-Output plain")
        self.assertIn("Process exited with code 0", plain)
        self.assertIn("plain", plain)
        tty = self.tools.run_command("Write-Output tty-value", tty=True)
        self.assertIn("Process exited with code 0", tty)
        self.assertIn("tty-value", tty)

    def test_timeout_does_not_kill_interactive_command(self):
        started = time.monotonic()
        result = self.tools.run_command(
            "Start-Sleep -Milliseconds 3000; Write-Output done-later",
            tty=True,
            yield_time_ms=500,
        )
        self.assertLess(time.monotonic() - started, 2.0)
        session_id = running_session(result)
        self.assertNotIn("done-later", result)

        later = self.settle(session_id, "done-later")
        self.assertIn("done-later", later)
        finished = ""
        deadline = time.monotonic() + 10
        while "Process exited with code 0" not in finished and time.monotonic() < deadline:
            finished = self.tools.write_stdin(session_id, yield_time_ms=300)
        self.assertIn("Process exited with code 0", finished)
        self.assertIn("Unknown session ID", self.tools.write_stdin(session_id))

    def test_python_repl_keeps_state_and_accepts_ctrl_c_and_exit(self):
        started = self.tools.run_command(
            f"& '{sys.executable}' -i -q", tty=True, yield_time_ms=10000
        )
        session_id = running_session(started)
        self.assertIn(">>>", self.settle(session_id, ">>>"))

        self.tools.write_stdin(session_id, chars="x = 41\r", yield_time_ms=800)
        printed = ""
        for _ in range(20):
            printed = self.tools.write_stdin(
                session_id, chars="print(x + 1)\r", yield_time_ms=500
            )
            if "42" in printed:
                break
        self.assertIn("42", printed)
        self.assertIn("Process running with session ID", printed)

        self.tools.write_stdin(
            session_id, chars="import time; time.sleep(30)\r", yield_time_ms=500
        )
        interrupted = ""
        for _ in range(20):
            interrupted = self.tools.write_stdin(session_id, chars="\x03", yield_time_ms=600)
            if "KeyboardInterrupt" in interrupted:
                break
        self.assertIn("KeyboardInterrupt", interrupted)
        self.assertNotIn("Process exited", interrupted)

        alive = self.tools.write_stdin(
            session_id, chars="print('still-alive')\r", yield_time_ms=800
        )
        self.assertIn("still-alive", alive)
        finished = self.tools.write_stdin(
            session_id, chars="exit()\r", yield_time_ms=800
        )
        deadline = time.monotonic() + 6
        while "Process exited" not in finished and time.monotonic() < deadline:
            finished = self.tools.write_stdin(session_id, yield_time_ms=300)
            if finished.startswith("Error: Unknown session ID"):
                break
        self.assertIn("Process exited with code", finished)

    def test_editing_input_and_control_keys(self):
        started = self.tools.run_command(
            "Write-Output 'abc'", tty=True, yield_time_ms=8000
        )
        self.assertIn("abc", started)

        session_id = running_session(
            self.tools.run_command(
                f"& '{sys.executable}' -i -q", tty=True, yield_time_ms=10000
            )
        )
        self.settle(session_id, ">>>")
        self.tools.write_stdin(session_id, chars="pri", yield_time_ms=400)
        # Backspace deletes the unfinished word, then Enter submits the empty line.
        self.tools.write_stdin(session_id, chars="\x7f\x7f\x7f", yield_time_ms=400)
        rejected = self.tools.write_stdin(session_id, chars="\r", yield_time_ms=600)
        self.assertNotIn("pri", rejected.replace(">>>", ""))

        # Ctrl+C cancels the current line without killing the REPL.
        self.tools.write_stdin(session_id, chars="still-typing", yield_time_ms=300)
        cancelled = self.tools.write_stdin(session_id, chars="\x03", yield_time_ms=600)
        self.assertIn("KeyboardInterrupt", cancelled)
        self.assertNotIn("Process exited", cancelled)
        self.tools.write_stdin(session_id, chars="exit()\r", yield_time_ms=600)

    def test_long_output_delivers_new_lines_and_exit_code(self):
        result = self.tools.run_command(
            "1..80 | ForEach-Object { \"line-$_\" }", tty=True, yield_time_ms=10000
        )
        self.assertIn("line-1", result)
        self.assertIn("line-80", result)
        self.assertIn("Process exited with code 0", result)

    def test_close_terminates_tty_child_tree(self):
        marker = self.root / "child.pid"
        script = self.root / "child.py"
        script.write_text(
            "import pathlib, time, sys\n"
            f"pathlib.Path(r'{marker}').write_text(str(__import__('os').getpid()))\n"
            "time.sleep(60)\n",
            encoding="utf-8",
        )
        started = self.tools.run_command(
            f"& '{sys.executable}' '{script}'; Write-Output finished", tty=True, yield_time_ms=800
        )
        running_session(started)
        deadline = time.monotonic() + 5
        while not marker.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertTrue(marker.exists())
        pid = int(marker.read_text(encoding="utf-8"))
        self.assertTrue(self._pid_alive(pid))
        self.tools.close()
        deadline = time.monotonic() + 6
        while self._pid_alive(pid) and time.monotonic() < deadline:
            time.sleep(0.1)
        self.assertFalse(self._pid_alive(pid))

    @staticmethod
    def _pid_alive(pid: int) -> bool:
        if os.name == "nt":
            import subprocess

            out = subprocess.run(
                ["tasklist", "/FI", f"PID eq {pid}", "/NH"],
                capture_output=True,
                text=True,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                timeout=10,
            )
            return str(pid) in out.stdout
        try:
            os.kill(pid, 0)
        except OSError:
            return False
        return True

    def test_invalid_arguments_and_unknown_sessions(self):
        self.assertTrue(self.tools.run_command("echo hi", tty="yes").startswith("Error:"))
        self.assertTrue(self.tools.run_command("echo hi", tty=1).startswith("Error:"))
        self.assertTrue(self.tools.write_stdin(99999).startswith("Error: Unknown session ID"))
        self.assertTrue(self.tools.write_stdin("bad").startswith("Error:"))
        self.assertEqual(self.tools.terminal.active_session_ids, [])

    def test_new_session_and_workspace_change_close_tty_sessions(self):
        tid = running_session(
            self.tools.run_command("Start-Sleep 30", tty=True, yield_time_ms=500)
        )
        self.tools.reset_session_state()
        self.assertEqual(self.tools.terminal.active_session_ids, [])
        self.assertIn("Unknown session ID", self.tools.write_stdin(tid))

        tid = running_session(
            self.tools.run_command("Start-Sleep 30", tty=True, yield_time_ms=500)
        )
        other = self.root / "other"
        other.mkdir()
        self.tools.sandbox_dir = str(other)
        self.assertEqual(self.tools.terminal.active_session_ids, [])
        self.assertIn("Unknown session ID", self.tools.write_stdin(tid))


class TtyScreenAndToolSchemaTests(unittest.TestCase):
    def test_alternate_screen_isolation_and_restore(self):
        import pyte
        from tools.pty_terminal import _SessionScreen

        screen = _SessionScreen(30, 5, history_lines=20)
        stream = pyte.Stream(screen)
        stream.feed("MAIN-1\r\nMAIN-2\r\n")
        stream.feed("\x1b[?1049h\x1b[2J\x1b[HALT-ONLY")
        self.assertTrue(screen.in_alternate_screen)
        self.assertEqual(
            [line.rstrip() for line in screen.display if line.strip()],
            ["ALT-ONLY"],
        )
        stream.feed("\x1b[?1049l")
        self.assertFalse(screen.in_alternate_screen)
        text = "\n".join(screen.display)
        self.assertIn("MAIN-1", text)
        self.assertIn("MAIN-2", text)
        self.assertNotIn("ALT-ONLY", text)

    def test_tty_uses_existing_tools_without_extra_terminal_tools(self):
        ToolRegistry.clear()
        self.addCleanup(ToolRegistry.clear)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        tools = BaseTools(tmp.name)
        self.addCleanup(tools.close)
        td.register_all_tools(tools)

        dynamic = [schema["function"]["name"] for schema in td.get_tools_schema()]
        static = [schema["function"]["name"] for schema in td.TOOLS_SCHEMA]
        self.assertEqual(len(dynamic), len(set(dynamic)))
        self.assertEqual(len(static), len(set(static)))
        self.assertEqual(
            [name for name in dynamic if name in td.MAIN_TOOL_NAMES and name.startswith("terminal_")],
            [],
        )
        self.assertIn("run_command", dynamic)
        self.assertIn("write_stdin", dynamic)
        for name in ("run_command", "write_stdin", "interrupt_command"):
            config = ToolRegistry.get(name)
            self.assertIsNotNone(config)
            self.assertTrue(config.enabled)
            self.assertEqual(config.category, "terminal")
            self.assertIs(config.handler.__self__, tools)
            self.assertIn(name, td.MAIN_TOOL_NAMES)
        for removed in (
            "terminal_open",
            "terminal_send",
            "terminal_keys",
            "terminal_read",
            "terminal_close",
            "terminal_list",
        ):
            self.assertNotIn(removed, dynamic)
            self.assertNotIn(removed, static)
            self.assertIsNone(ToolRegistry.get(removed))

        schemas = {s["function"]["name"]: s["function"] for s in td.TOOLS_SCHEMA}
        tty_prop = schemas["run_command"]["parameters"]["properties"]["tty"]
        self.assertEqual(tty_prop["type"], "boolean")
        self.assertFalse(tty_prop["default"])
        self.assertNotIn("tty", schemas["run_command"]["parameters"]["required"])
        self.assertEqual(
            schemas["run_command"]["parameters"]["required"], ["command"]
        )
        self.assertIn("\\r", schemas["write_stdin"]["description"])
        self.assertIn("\\u0003", schemas["write_stdin"]["description"])
        self.assertIn("\\r", schemas["write_stdin"]["parameters"]["properties"]["chars"]["description"])

    def test_runtime_timeout_budget_covers_tty_waits(self):
        paw = Paw.__new__(Paw)
        paw.tool_timeout = 30.0
        self.assertEqual(
            paw._tool_timeout_for("run_command", {"yield_time_ms": 600_000}), 35.0
        )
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


if __name__ == "__main__":
    unittest.main()
