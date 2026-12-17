# -*- coding: utf-8 -*-
import tempfile
import unittest
from pathlib import Path

import tool_definitions as td
from tools import BaseTools


class FileToolTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.tools = BaseTools(str(self.root))
        self.addCleanup(self.tools.close)

    def test_write_read_edit_and_full_replace(self):
        result = self.tools.write_file("nested/demo.txt", "alpha\nbeta\nalpha\n")
        self.assertIn("Success: Created", result)
        target = self.root / "nested" / "demo.txt"
        self.assertEqual(target.read_text(encoding="utf-8"), "alpha\nbeta\nalpha\n")

        read = self.tools.read_file("nested/demo.txt")
        self.assertIn("   1→alpha", read)
        self.assertIn("   2→beta", read)
        self.assertIn("   3→alpha", read)

        edited = self.tools.edit_file(
            "nested/demo.txt", "alpha", "omega", replace_all=True
        )
        self.assertIn("Replaced 2 occurrence(s)", edited)
        self.assertEqual(target.read_text(encoding="utf-8"), "omega\nbeta\nomega\n")

        read_small = self.tools.read_file("nested/demo.txt", offset=2, limit=1)
        self.assertIn("   2→beta", read_small)
        self.assertIn("Read lines 2-2 of 3", read_small)

        replaced = self.tools.write_file("nested/demo.txt", "final\n")
        self.assertIn("Success: Updated", replaced)
        self.assertEqual(target.read_text(encoding="utf-8"), "final\n")

    def test_existing_file_requires_read_and_detects_external_change(self):
        target = self.root / "existing.txt"
        target.write_text("old1\nold2\n", encoding="utf-8")

        before_read = self.tools.write_file("existing.txt", "replacement")
        self.assertTrue(before_read.startswith("Error:"))
        self.assertIn("read_file", before_read)

        partial = self.tools.read_file("existing.txt", offset=2, limit=1)
        self.assertIn("old2", partial)
        allowed = self.tools.write_file("existing.txt", "replacement\n")
        self.assertIn("Success: Updated", allowed)
        self.assertEqual(target.read_text(encoding="utf-8"), "replacement\n")

        target.write_text("changed on disk\n", encoding="utf-8")
        stale = self.tools.edit_file("existing.txt", "changed", "updated")
        self.assertTrue(stale.startswith("Error:"))
        self.assertIn("changed on disk", stale)

        self.tools.read_file("existing.txt")
        refreshed = self.tools.edit_file("existing.txt", "changed", "updated")
        self.assertIn("Replaced 1 occurrence(s)", refreshed)
        self.assertEqual(target.read_text(encoding="utf-8"), "updated on disk\n")

    def test_edit_requires_read_unique_match_and_atomic_failure(self):
        target = self.root / "sample.txt"
        target.write_text("foo foo\n", encoding="utf-8")

        unread = self.tools.edit_file("sample.txt", "foo", "bar")
        self.assertTrue(unread.startswith("Error:"))
        self.assertIn("read_file", unread)

        self.tools.read_file("sample.txt")
        ambiguous = self.tools.edit_file("sample.txt", "foo", "bar")
        self.assertTrue(ambiguous.startswith("Error:"))
        self.assertIn("occurs 2 times", ambiguous)
        self.assertEqual(target.read_text(encoding="utf-8"), "foo foo\n")

        identical = self.tools.edit_file("sample.txt", "foo", "foo", replace_all=True)
        self.assertTrue(identical.startswith("Error:"))
        self.assertIn("different", identical)

        replaced = self.tools.edit_file(
            "sample.txt", "foo", "bar", replace_all=True
        )
        self.assertIn("Replaced 2 occurrence(s)", replaced)
        self.assertEqual(target.read_text(encoding="utf-8"), "bar bar\n")

        # A successful edit refreshes the snapshot for a follow-up edit.
        follow_up = self.tools.edit_file("sample.txt", "bar bar", "baz")
        self.assertIn("Replaced 1 occurrence(s)", follow_up)
        self.assertEqual(target.read_text(encoding="utf-8"), "baz\n")

    def test_edit_preserves_crlf_and_utf8_bom(self):
        target = self.root / "windows.txt"
        target.write_bytes(b"\xef\xbb\xbfone\r\ntwo\r\nthree\r\n")

        read = self.tools.read_file("windows.txt")
        self.assertIn("one", read)
        self.assertIn("two", read)
        self.assertIn("three", read)

        edited = self.tools.edit_file(
            "windows.txt", "one\ntwo", "ONE\nTWO"
        )
        self.assertIn("Replaced 1 occurrence(s)", edited)
        self.assertEqual(
            target.read_bytes(),
            b"\xef\xbb\xbfONE\r\nTWO\r\nthree\r\n",
        )

        self.assertIn(
            "Success: Updated", self.tools.write_file("windows.txt", "x\ny\n")
        )
        self.assertEqual(target.read_bytes(), b"\xef\xbb\xbfx\r\ny\r\n")

    def test_read_range_truncation_and_out_of_range(self):
        target = self.root / "long.txt"
        lines = [f"line{i}" for i in range(1, 2051)]
        target.write_text("\n".join(lines), encoding="utf-8")

        truncated = self.tools.read_file("long.txt")
        self.assertIn("line1", truncated)
        self.assertIn("line2000", truncated)
        self.assertNotIn("line2001", truncated)
        self.assertIn("PARTIAL view", truncated)

        continued = self.tools.read_file("long.txt", offset=2001, limit=10)
        self.assertIn("line2001", continued)
        self.assertIn("line2010", continued)
        self.assertIn("Read lines 2001-2010 of 2050", continued)
        self.assertNotIn("line2011", continued)

        beyond = self.tools.read_file("long.txt", offset=3000)
        self.assertTrue(beyond.startswith("Error:"))
        self.assertIn("beyond the end", beyond)

    def test_glob_matches_files_and_directories_with_cap_notice(self):
        (self.root / "src" / "sub").mkdir(parents=True)
        (self.root / "src" / "a.py").write_text("", encoding="utf-8")
        (self.root / "src" / "sub" / "b.py").write_text("", encoding="utf-8")
        (self.root / "src" / "sub" / "c.ts").write_text("", encoding="utf-8")
        (self.root / "README.md").write_text("", encoding="utf-8")

        python_files = self.tools.glob("**/*.py")
        self.assertEqual(python_files.splitlines(), ["src/a.py", "src/sub/b.py"])

        top_level = self.tools.glob("*")
        self.assertEqual(top_level.splitlines(), ["README.md", "src/"])

        no_match = self.tools.glob("**/*.rs")
        self.assertIn("No matches found", no_match)

        many = self.root / "many"
        many.mkdir()
        for index in range(105):
            (many / f"{index:03}.txt").write_text("", encoding="utf-8")
        capped = self.tools.glob("*.txt", path="many")
        self.assertEqual(len(capped.splitlines()), 101)
        self.assertIn("many/000.txt", capped.splitlines())
        self.assertIn("Results truncated", capped)
        self.assertIn("showing first 100", capped)

    def test_grep_regex_include_case_binary_and_cap(self):
        (self.root / "src" / "sub").mkdir(parents=True)
        (self.root / "src" / "a.py").write_text(
            "def Foo():\n    return foo123\n", encoding="utf-8"
        )
        (self.root / "src" / "sub" / "b.py").write_text(
            "print('foo456')\n", encoding="utf-8"
        )
        (self.root / "src" / "sub" / "c.ts").write_text(
            "const value = 'foo123';\n", encoding="utf-8"
        )
        (self.root / "binary.dat").write_bytes(b"foo\x00foo")

        case_sensitive = self.tools.grep("Foo", case_sensitive=True)
        self.assertEqual(
            case_sensitive.splitlines(),
            ["src/a.py:1: def Foo():"],
        )

        filtered = self.tools.grep(r"foo\d+", path="src", include=["*.py"])
        self.assertEqual(
            filtered.splitlines(),
            [
                "src/a.py:2:     return foo123",
                "src/sub/b.py:1: print('foo456')",
            ],
        )

        insensitive = self.tools.grep("FOO", include=["*.py"], case_sensitive=False)
        self.assertEqual(len(insensitive.splitlines()), 3)

        no_match = self.tools.grep("does-not-exist")
        self.assertIn("No matches found", no_match)

        invalid = self.tools.grep("(")
        self.assertTrue(invalid.startswith("Error:"))
        self.assertIn("Invalid regular expression", invalid)

        (self.root / "many.log").write_text(
            "\n".join(f"hit {index}" for index in range(105)),
            encoding="utf-8",
        )
        capped = self.tools.grep("^hit", path="many.log")
        self.assertIn("Results truncated", capped)
        self.assertIn("showing first 100", capped)

    def test_paths_outside_workspace_are_rejected(self):
        outside = self.root.parent / "outside.txt"
        if outside.exists():
            outside.unlink()
        self.addCleanup(lambda: outside.unlink(missing_ok=True))

        for result in (
            self.tools.read_file("../outside.txt"),
            self.tools.write_file("../outside.txt", "bad"),
            self.tools.glob("*", path=".."),
            self.tools.grep("x", path=".."),
        ):
            self.assertTrue(result.startswith("Error:"), result)
            self.assertIn("outside the workspace", result)

        self.assertFalse(outside.exists())

    def test_public_file_tool_names_replace_old_crud_tools(self):
        names = [schema["function"]["name"] for schema in td.TOOLS_SCHEMA]
        for name in ("read_file", "write_file", "edit_file", "glob", "grep"):
            self.assertIn(name, names)
        for old_name in (
            "write_to_file",
            "delete_file",
            "multi_edit",
            "find_by_name",
            "grep_search",
            "list_dir",
        ):
            self.assertNotIn(old_name, names)
        functions = {
            schema["function"]["name"]: schema["function"] for schema in td.TOOLS_SCHEMA
        }
        self.assertIn("PARTIAL notice", functions["read_file"]["description"])
        self.assertIn("read it with read_file", functions["write_file"]["description"])
        self.assertIn("exactly once", functions["edit_file"]["description"])
        self.assertIn("regular expression", functions["grep"]["description"])


if __name__ == "__main__":
    unittest.main()
