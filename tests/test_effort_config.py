import unittest

from config.effort import AUTO_EFFORT, build_effort_settings


class EffortConfigTests(unittest.TestCase):
    def test_absent_config_disables_effort(self):
        settings = build_effort_settings(None)
        self.assertFalse(settings.enabled)
        self.assertEqual(settings.names, ())
        self.assertIsNone(settings.default)
        self.assertFalse(settings.is_valid_level("high"))
        self.assertEqual(AUTO_EFFORT, "auto")

    def test_levels_map_names_to_native_values_and_default_is_optional(self):
        settings = build_effort_settings(
            {
                "default": "  High ",
                "levels": {"low": "low", "High": "high", "深": "max"},
            }
        )
        self.assertTrue(settings.enabled)
        self.assertEqual(settings.names, ("low", "high", "深"))
        self.assertEqual(settings.default, "high")
        self.assertEqual(settings.value_for("深"), "max")
        self.assertEqual(settings.value_for(" HIGH "), "high")
        self.assertTrue(settings.is_valid_level("Low"))
        self.assertFalse(settings.is_valid_level("auto"))

        without_default = build_effort_settings({"levels": {"low": "low"}})
        self.assertIsNone(without_default.default)
        self.assertTrue(without_default.enabled)

    def test_invalid_config_is_rejected(self):
        bad_configs = [
            "high",
            [],
            {},
            {"default": "high"},
            {"levels": {}},
            {"levels": ["low"]},
            {"levels": {"low": ""}},
            {"levels": {"low": "   "}},
            {"levels": {"low": 1}},
            {"levels": {"low": True}},
            {"levels": {"": "low"}},
            {"levels": {" low ": "low", "LOW": "low"}},
            {"levels": {"a b": "low"}},
            {"levels": {1: "low"}},
            {"levels": {"auto": "low"}},
            {"levels": {"low": "low"}, "default": "high"},
            {"levels": {"low": "low"}, "default": ""},
            {"levels": {"low": "low"}, "default": 1},
            {"levels": {"low": "low"}, "extra": True},
        ]
        for config in bad_configs:
            with self.subTest(config=config):
                with self.assertRaises(ValueError):
                    build_effort_settings(config)

    def test_null_default_means_interface_default(self):
        settings = build_effort_settings(
            {"levels": {"low": "low"}, "default": None}
        )
        self.assertIsNone(settings.default)


if __name__ == "__main__":
    unittest.main()
