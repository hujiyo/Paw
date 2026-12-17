"""对话模式提示词测试（标准库 unittest）。"""

import sys
import unittest
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import mode_prompts  # noqa: E402
from mode_prompts import (  # noqa: E402
    AVAILABLE_MODES,
    DEFAULT_MODE,
    MODE_META,
    MODE_PROMPTS,
    get_mode_prompt,
    is_valid_mode,
    list_modes,
    list_modes_with_meta,
    normalize_mode,
)


class ModePromptsTest(unittest.TestCase):
    def test_available_modes_are_stable_and_read_only(self):
        expected = ["default", "coding", "chatting", "learning"]
        self.assertEqual(list_modes(), expected)
        self.assertEqual(list(AVAILABLE_MODES), expected)
        self.assertEqual(list(MODE_PROMPTS.keys()), expected)
        self.assertEqual(DEFAULT_MODE, "default")

        returned = list_modes()
        returned.append("injected")
        self.assertEqual(list_modes(), expected)
        with self.assertRaises(TypeError):
            MODE_PROMPTS["default"] = "mutated"
        with self.assertRaises(TypeError):
            MODE_META["default"]["label"] = "mutated"

    def test_default_mode_returns_empty_prompt(self):
        self.assertEqual(get_mode_prompt("default"), "")
        self.assertEqual(get_mode_prompt("  Default  "), "")
        self.assertEqual(MODE_PROMPTS["default"], "")

    def test_specialized_modes_have_bounded_prompts(self):
        for name in ("coding", "chatting", "learning"):
            with self.subTest(mode=name):
                prompt = get_mode_prompt(name)
                self.assertTrue(prompt.strip())
                self.assertIn(f'<mode name="{name}">', prompt)
                self.assertIn("</mode>", prompt)
                self.assertIn("当前模式", prompt)
                self.assertEqual(get_mode_prompt(f" {name.upper()} "), prompt)

        self.assertIn("Coding", get_mode_prompt("coding"))
        self.assertIn("不直接解题", get_mode_prompt("learning"))
        self.assertIn("减少工具调用", get_mode_prompt("chatting"))

    def test_unknown_or_non_string_mode_is_rejected_explicitly(self):
        for bad in ("unknown", "", "   ", "code", "default2"):
            with self.subTest(mode=bad):
                with self.assertRaises(ValueError) as ctx:
                    get_mode_prompt(bad)
                self.assertIn("未知对话模式", str(ctx.exception))
                self.assertIn("coding", str(ctx.exception))

        for bad in (None, 123, ["coding"]):
            with self.subTest(mode=bad):
                with self.assertRaises(TypeError):
                    get_mode_prompt(bad)

    def test_normalize_mode_and_validation_helper(self):
        self.assertEqual(normalize_mode(" CoDiNg "), "coding")
        self.assertEqual(normalize_mode("LEARNING"), "learning")
        for valid in ("default", "coding", "CHATTING", " learning "):
            self.assertTrue(is_valid_mode(valid))
        for invalid in ("unknown", "", None, 1, []):
            self.assertFalse(is_valid_mode(invalid))
        with self.assertRaises(ValueError):
            normalize_mode("unknown")

    def test_meta_listing_is_complete_and_returns_copies(self):
        expected = [
            {"name": "default", "label": "Default", "desc": "标准模式"},
            {"name": "coding", "label": "Coding", "desc": "工程代码优先"},
            {"name": "chatting", "label": "Chatting", "desc": "轻松对话陪伴"},
            {"name": "learning", "label": "Learning", "desc": "引导式学习"},
        ]
        meta = list_modes_with_meta()
        self.assertEqual(meta, expected)

        meta[0]["label"] = "mutated"
        meta.append({"name": "injected"})
        self.assertEqual(list_modes_with_meta(), expected)


if __name__ == "__main__":
    unittest.main()
