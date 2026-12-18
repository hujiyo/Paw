"""配置化对话模式注册表测试（标准库 unittest）。"""

import sys
import unittest
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from config.modes import (  # noqa: E402
    DEFAULT_MODE,
    ModeDefinition,
    build_mode_registry,
)


class ModeRegistryTests(unittest.TestCase):
    def test_no_config_has_only_default_mode(self):
        for raw in (None, {}):
            with self.subTest(raw=raw):
                registry = build_mode_registry(raw)
                self.assertEqual(registry.list_modes(), ["default"])
                self.assertEqual(registry.names, ("default",))
                self.assertEqual(
                    registry.get("default"),
                    ModeDefinition(name=DEFAULT_MODE, prompt="", replace_persona=False),
                )
                self.assertTrue(registry.is_valid_mode("  Default  "))
                with self.assertRaises(ValueError):
                    registry.get("coding")

    def test_custom_modes_support_append_and_replace(self):
        registry = build_mode_registry(
            {
                " Coding ": {
                    "prompt": "  你是专业编程工程师。\n",
                    "replace_persona": True,
                },
                "notes": {"prompt": "补充要求：先给结论。"},
                "plain": {"prompt": "保持克制。", "replace_persona": False},
            }
        )
        self.assertEqual(registry.list_modes(), ["default", "coding", "notes", "plain"])
        coding = registry.get(" CODING ")
        self.assertEqual(coding.name, "coding")
        self.assertEqual(coding.prompt, "你是专业编程工程师。")
        self.assertTrue(coding.replace_persona)

        notes = registry.get("notes")
        self.assertEqual(notes.prompt, "补充要求：先给结论。")
        self.assertFalse(notes.replace_persona)

        meta = registry.list_modes_with_meta()
        self.assertEqual(
            [(item["name"], item["desc"]) for item in meta],
            [
                ("default", "默认 Paw 角色"),
                ("coding", "替换默认角色"),
                ("notes", "附加到默认角色"),
                ("plain", "附加到默认角色"),
            ],
        )
        self.assertEqual(
            [item["replace_persona"] for item in meta],
            [False, True, False, False],
        )

    def test_registry_and_definitions_are_read_only(self):
        registry = build_mode_registry({"coding": {"prompt": "角色"}})
        returned = registry.list_modes()
        returned.append("injected")
        self.assertEqual(registry.list_modes(), ["default", "coding"])
        with self.assertRaises(TypeError):
            registry.definitions["coding"] = ModeDefinition("coding", "改掉")
        with self.assertRaises(AttributeError):
            registry.get("coding").prompt = "改掉"
        meta = registry.list_modes_with_meta()
        meta[1]["name"] = "mutated"
        meta[1]["desc"] = "mutated"
        self.assertEqual(registry.list_modes(), ["default", "coding"])

    def test_unknown_or_non_string_lookup_is_rejected(self):
        registry = build_mode_registry({"coding": {"prompt": "角色"}})
        for bad in ("unknown", "", "   ", "code", "default2"):
            with self.subTest(mode=bad):
                with self.assertRaises(ValueError) as ctx:
                    registry.get(bad)
                self.assertIn("未知对话模式", str(ctx.exception))
                self.assertIn("coding", str(ctx.exception))
        for bad in (None, 123, ["coding"]):
            with self.subTest(mode=bad):
                with self.assertRaises(TypeError):
                    registry.get(bad)
                self.assertFalse(registry.is_valid_mode(bad))

    def test_invalid_modes_shape_is_rejected(self):
        for bad in ([], "coding", 3):
            with self.subTest(modes=bad):
                with self.assertRaises(ValueError) as ctx:
                    build_mode_registry(bad)
                self.assertIn("modes", str(ctx.exception))

    def test_mode_name_validation_and_default_reservation(self):
        cases = [
            ({1: {"prompt": "角色"}}, "模式名必须是字符串"),
            ({"": {"prompt": "角色"}}, "模式名不能为空"),
            ({"   ": {"prompt": "角色"}}, "模式名不能为空"),
            ({"bad name": {"prompt": "角色"}}, "不能包含空白字符"),
            ({"default": {"prompt": "角色"}}, "modes.default"),
            ({"Coding": {"prompt": "A"}, " coding ": {"prompt": "B"}}, "重复"),
        ]
        for raw, expected in cases:
            with self.subTest(raw=raw):
                with self.assertRaises(ValueError) as ctx:
                    build_mode_registry(raw)
                self.assertIn(expected, str(ctx.exception))

    def test_mode_entry_validation_rejects_unknown_fields(self):
        cases = [
            ({"coding": "角色"}, "必须是映射"),
            ({"coding": None}, "必须是映射"),
            ({"coding": {}}, "prompt 必填"),
            ({"coding": {"prompt": ""}}, "不能为空"),
            ({"coding": {"prompt": "   \n"}}, "不能为空"),
            ({"coding": {"prompt": 123}}, "必须是字符串"),
            ({"coding": {"prompt": "角色", "replace_base": True}}, "未知字段 replace_base"),
            ({"coding": {"prompt": "角色", "replace_persona": "true"}}, "必须是 true 或 false"),
            ({"coding": {"prompt": "角色", "replace_persona": 1}}, "必须是 true 或 false"),
        ]
        for raw, expected in cases:
            with self.subTest(raw=raw):
                with self.assertRaises(ValueError) as ctx:
                    build_mode_registry(raw)
                self.assertIn(expected, str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
