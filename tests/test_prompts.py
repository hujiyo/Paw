"""系统提示词分层测试（标准库 unittest）。"""

import sys
import unittest
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from prompts import SystemPrompts  # noqa: E402


class PromptLayerTests(unittest.TestCase):
    def test_runtime_layer_keeps_environment_and_tool_contract(self):
        runtime = SystemPrompts.get_runtime_prompt(
            "demo_workspace",
            "工作目录: C:/demo；没有运行中的终端会话",
        )
        self.assertIn("RUNTIME AND TOOL CONTRACT", runtime)
        self.assertIn("demo_workspace", runtime)
        self.assertIn("工作目录: C:/demo", runtime)
        for marker in (
            "Windows + PowerShell",
            "create_file",
            "edit_file",
            "run_command",
            "write_stdin",
            "tty=true",
        ):
            self.assertIn(marker, runtime)
        for persona_marker in ("我是Paw", "猫娘", "ENTP", "AGI", "hujiyo", "老公"):
            self.assertNotIn(persona_marker, runtime)

    def test_default_persona_has_paw_identity_but_no_runtime_contract(self):
        persona = SystemPrompts.get_default_persona_prompt(
            "小爪", hujiyo="tester", honey="搭档"
        )
        self.assertIn("我是Paw，tester给我起的昵称是小爪", persona)
        self.assertIn("搭档", persona)
        for runtime_marker in (
            "RUNTIME AND TOOL CONTRACT",
            "<workspace>",
            "<tools>",
            "Windows + PowerShell",
            "create_file",
            "edit_file",
            "run_command",
            "write_stdin",
        ):
            self.assertNotIn(runtime_marker, persona)


if __name__ == "__main__":
    unittest.main()
