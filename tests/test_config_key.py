import os
import unittest
from unittest.mock import patch

from config.utils import resolve_api_key


class ResolveApiKeyTests(unittest.TestCase):
    def test_key_env_reads_environment_and_ignores_plaintext_key(self):
        with patch.dict(os.environ, {"PAW_TEST_KEY": "from-env"}, clear=False):
            self.assertEqual(
                resolve_api_key({"key_env": "PAW_TEST_KEY", "key": "plaintext"}),
                "from-env",
            )

    def test_missing_key_env_does_not_fall_back_to_plaintext_key(self):
        env = {k: v for k, v in os.environ.items() if k != "PAW_TEST_MISSING_KEY"}
        with patch.dict(os.environ, env, clear=True):
            with self.assertRaisesRegex(ValueError, "PAW_TEST_MISSING_KEY"):
                resolve_api_key(
                    {"key_env": "PAW_TEST_MISSING_KEY", "key": "plaintext"}
                )

    def test_blank_key_env_raises(self):
        with patch.dict(os.environ, {"PAW_TEST_BLANK_KEY": "  "}, clear=False):
            with self.assertRaisesRegex(ValueError, "PAW_TEST_BLANK_KEY"):
                resolve_api_key({"key_env": "PAW_TEST_BLANK_KEY"})

    def test_plaintext_key_remains_supported_without_key_env(self):
        env = {k: v for k, v in os.environ.items() if k != "OPENAI_API_KEY"}
        with patch.dict(os.environ, env, clear=True):
            self.assertEqual(resolve_api_key({"key": "plaintext"}), "plaintext")

    def test_explicit_key_takes_precedence(self):
        with self.assertRaises(ValueError):
            resolve_api_key({"key_env": "PAW_TEST_ABSENT"}, explicit_key=None)
        self.assertEqual(
            resolve_api_key({"key_env": "PAW_TEST_ABSENT"}, explicit_key="direct"),
            "direct",
        )


if __name__ == "__main__":
    unittest.main()
