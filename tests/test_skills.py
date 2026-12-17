import io
import os
import tempfile
import textwrap
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest import mock

import tools_schema
from tool_definitions import (
    MAIN_TOOL_NAMES,
    TOOLS_SCHEMA,
    get_tools_schema,
    register_all_tools,
)
from tool_registry import ToolRegistry
from tools import BaseTools


class SkillTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.home = self.root / "home"
        self.home.mkdir()
        self.env_patch = mock.patch.dict(
            os.environ,
            {"HOME": str(self.home), "USERPROFILE": str(self.home)},
        )
        self.env_patch.start()
        self.addCleanup(self.env_patch.stop)
        self.skills_dir = self.home / ".paw" / "skills"
        self.workspace = self.root / "workspace"
        self.tools = BaseTools(sandbox_dir=str(self.workspace))
        self.addCleanup(self.tools.close)
        self.skill_dir = self.skills_dir / "demo-skill"
        self._write_demo_skill()

    def _write_demo_skill(self):
        scripts_dir = self.skill_dir / "scripts"
        scripts_dir.mkdir(parents=True, exist_ok=True)
        (self.skill_dir / "SKILL.md").write_text(
            "---\n"
            "name: Demo Skill\n"
            "description: 演示技能\n"
            "---\n"
            "# Demo\n"
            "\n"
            "正文内容。\n"
            "\n"
            "---\n"
            "\n"
            "结尾内容。\n",
            encoding="utf-8",
        )
        (self.skill_dir / "reference.md").write_text("参考内容", encoding="utf-8")
        (self.skill_dir / "examples.md").write_text("示例内容", encoding="utf-8")
        (scripts_dir / "helper.py").write_text(
            textwrap.dedent(
                """
                import os
                import sys
                print("CWD=" + os.getcwd())
                print("ARGS=" + "|".join(sys.argv[1:]))
                """
            ).lstrip(),
            encoding="utf-8",
        )
        (scripts_dir / "fail.py").write_text(
            "import sys\nprint('oops', file=sys.stderr)\nsys.exit(3)\n",
            encoding="utf-8",
        )
        (scripts_dir / "sleep.py").write_text(
            "import time\ntime.sleep(5)\n",
            encoding="utf-8",
        )
        (scripts_dir / ".hidden.py").write_text("print('hidden')\n", encoding="utf-8")
        (scripts_dir / "notes.txt").write_text("not a script\n", encoding="utf-8")

    def test_load_skill_returns_body_and_sections_without_frontmatter(self):
        result = self.tools.load_skill("demo-skill")
        self.assertIn("Base Path:", result)
        self.assertIn("## SKILL.md", result)
        self.assertIn("# Demo", result)
        self.assertIn("正文内容。", result)
        self.assertIn("结尾内容。", result)
        self.assertNotIn("description: 演示技能", result)
        self.assertNotIn("name: Demo Skill", result)
        self.assertIn("## reference.md (Detailed Documentation)", result)
        self.assertIn("参考内容", result)
        self.assertIn("## examples.md (Usage Examples)", result)
        self.assertIn("示例内容", result)
        self.assertIn("## Available Scripts", result)
        self.assertIn("helper.py", result)
        self.assertNotIn(".hidden.py", result)

    def test_load_skill_optional_sections_can_be_omitted(self):
        no_reference = self.tools.load_skill("demo-skill", include_reference=False)
        self.assertNotIn("参考内容", no_reference)
        self.assertIn("示例内容", no_reference)

        no_examples = self.tools.load_skill("demo-skill", include_examples=False)
        self.assertIn("参考内容", no_examples)
        self.assertNotIn("示例内容", no_examples)

        body_only = self.tools.load_skill(
            "demo-skill", include_reference=False, include_examples=False
        )
        self.assertNotIn("参考内容", body_only)
        self.assertNotIn("示例内容", body_only)
        self.assertIn("正文内容。", body_only)

    def test_list_skills_and_prompt_use_frontmatter(self):
        alpha = self.skills_dir / "alpha-skill"
        alpha.mkdir(parents=True)
        (alpha / "SKILL.md").write_text(
            "---\nname: Alpha\ndescription: 另一个技能\n---\n# Alpha\n",
            encoding="utf-8",
        )

        skills = self.tools.list_skills()
        self.assertEqual(
            [skill["skill_name"] for skill in skills],
            ["alpha-skill", "demo-skill"],
        )
        demo = skills[1]
        self.assertEqual(demo["name"], "Demo Skill")
        self.assertEqual(demo["description"], "演示技能")
        self.assertEqual(demo["path"], str(self.skill_dir.resolve()))

        prompt = self.tools.get_skills_prompt()
        self.assertIn("# Available Skills", prompt)
        self.assertIn('load_skill(skill_name="...")', prompt)
        self.assertIn("- demo-skill（Demo Skill）: 演示技能", prompt)
        self.assertIn("- alpha-skill（Alpha）: 另一个技能", prompt)

    def test_list_skills_empty_home(self):
        other_home = self.root / "empty-home"
        other_home.mkdir()
        with mock.patch.dict(
            os.environ,
            {"HOME": str(other_home), "USERPROFILE": str(other_home)},
        ):
            self.assertEqual(self.tools.list_skills(), [])
            self.assertEqual(self.tools.get_skills_prompt(), "")

    def test_skill_without_frontmatter_uses_directory_name(self):
        plain = self.skills_dir / "plain-skill"
        plain.mkdir(parents=True)
        (plain / "SKILL.md").write_text(
            "# Plain\n\nNo frontmatter.\n", encoding="utf-8"
        )

        result = self.tools.load_skill("plain-skill")
        self.assertIn("No frontmatter.", result)
        summary = next(
            skill for skill in self.tools.list_skills()
            if skill["skill_name"] == "plain-skill"
        )
        self.assertEqual(summary["name"], "plain-skill")
        self.assertEqual(summary["description"], "No description")

    def test_malformed_frontmatter_fails_clearly(self):
        broken = self.skills_dir / "broken"
        broken.mkdir()
        (broken / "SKILL.md").write_text(
            "---\nname: [unclosed\n---\nbody\n", encoding="utf-8"
        )

        result = self.tools.load_skill("broken")
        self.assertTrue(result.startswith("Error:"), result)
        self.assertIn("YAML frontmatter", result)

        with redirect_stderr(io.StringIO()) as captured:
            names = [skill["skill_name"] for skill in self.tools.list_skills()]
        self.assertNotIn("broken", names)
        self.assertIn("broken", captured.getvalue())

    def test_load_skill_rejects_path_traversal_and_missing(self):
        secret = self.home / ".paw" / "secret"
        secret.mkdir(parents=True)
        (secret / "SKILL.md").write_text("SECRET_MARKER", encoding="utf-8")
        cases = [
            "../secret",
            "..\\secret",
            "..",
            ".",
            "",
            "demo-skill/nested",
            str(secret),
            "missing-skill",
            "demo-skill\\..\\secret",
        ]
        for name in cases:
            with self.subTest(name=name):
                result = self.tools.load_skill(name)
                self.assertTrue(result.startswith("Error:"), result)
                self.assertNotIn("SECRET_MARKER", result)

        link = self.skills_dir / "link-skill"
        try:
            os.symlink(secret, link, target_is_directory=True)
        except (OSError, NotImplementedError):
            return
        result = self.tools.load_skill("link-skill")
        self.assertTrue(result.startswith("Error:"), result)
        self.assertNotIn("SECRET_MARKER", result)

    def test_run_skill_script_rejects_unsafe_or_unsupported_scripts(self):
        outside = self.root / "evil.py"
        outside.write_text("print('OUTSIDE')\n", encoding="utf-8")
        cases = [
            ("../demo-skill", "helper.py"),
            ("..", "helper.py"),
            ("demo-skill", "../evil.py"),
            ("demo-skill", "..\\evil.py"),
            ("demo-skill", "sub/../../evil.py"),
            ("demo-skill", str(outside)),
            ("demo-skill", ""),
            ("missing-skill", "helper.py"),
            ("demo-skill", "missing.py"),
            ("demo-skill", "notes.txt"),
            ("demo-skill", 123),
        ]
        with mock.patch("tools.subprocess.run") as run_mock:
            for skill_name, script_name in cases:
                with self.subTest(skill_name=skill_name, script_name=script_name):
                    result = self.tools.run_skill_script(skill_name, script_name)
                    self.assertTrue(result.startswith("Error:"), result)
            run_mock.assert_not_called()

        with mock.patch("tools.subprocess.run") as run_mock:
            result = self.tools.run_skill_script(
                "demo-skill", "helper.py", ["not", "a", "string"]
            )
            self.assertTrue(result.startswith("Error:"), result)
            run_mock.assert_not_called()

    def test_run_skill_script_rejects_symlink_outside_scripts_dir(self):
        outside = self.root / "evil.py"
        outside.write_text("print('OUTSIDE')\n", encoding="utf-8")
        link = self.skill_dir / "scripts" / "link.py"
        try:
            os.symlink(outside, link)
        except (OSError, NotImplementedError):
            self.skipTest("当前环境无法创建符号链接")

        with mock.patch("tools.subprocess.run") as run_mock:
            result = self.tools.run_skill_script("demo-skill", "link.py")
        self.assertTrue(result.startswith("Error:"), result)
        self.assertIn("escapes", result)
        run_mock.assert_not_called()

    def test_run_skill_script_runs_python_in_skill_directory(self):
        self.tools.script_timeout = 10
        result = self.tools.run_skill_script("demo-skill", "helper.py", "one two")
        self.assertFalse(result.startswith("Error:"), result)
        values = dict(
            line.split("=", 1)
            for line in result.splitlines()
            if "=" in line
        )
        self.assertEqual(Path(values["CWD"]).resolve(), self.skill_dir.resolve())
        self.assertEqual(values["ARGS"], "one|two")

    def test_run_skill_script_nonzero_exit_is_error(self):
        self.tools.script_timeout = 10
        result = self.tools.run_skill_script("demo-skill", "fail.py")
        self.assertTrue(result.startswith("Error:"), result)
        self.assertIn("exited with code 3", result)
        self.assertIn("STDERR:", result)
        self.assertIn("oops", result)

    def test_run_skill_script_timeout_is_error(self):
        self.tools.script_timeout = 0.2
        result = self.tools.run_skill_script("demo-skill", "sleep.py")
        self.assertTrue(result.startswith("Error:"), result)
        self.assertIn("timed out", result)

    def test_skill_tools_registered_and_schema_lists_consistent(self):
        ToolRegistry.clear()
        self.addCleanup(ToolRegistry.clear)
        register_all_tools(self.tools)

        dynamic = [schema["function"]["name"] for schema in get_tools_schema()]
        static = [schema["function"]["name"] for schema in TOOLS_SCHEMA]
        self.assertEqual(len(dynamic), len(set(dynamic)))
        self.assertEqual(len(static), len(set(static)))
        self.assertEqual(tools_schema.TOOLS_SCHEMA, TOOLS_SCHEMA)

        for name in ("load_skill", "run_skill_script"):
            config = ToolRegistry.get(name)
            self.assertIsNotNone(config)
            self.assertTrue(config.enabled)
            self.assertEqual(config.category, "skill")
            self.assertIs(config.handler.__self__, self.tools)
            self.assertIn(name, dynamic)
            self.assertIn(name, static)
            self.assertIn(name, MAIN_TOOL_NAMES)


if __name__ == "__main__":
    unittest.main()
