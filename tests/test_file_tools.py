# -*- coding: utf-8 -*-
import os
import tempfile
import unittest
import re
from pathlib import Path
from unittest.mock import patch

from tools import definitions as td
from tools.base import BaseTools


class FileToolTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.tools = BaseTools(str(self.root))
        self.addCleanup(self.tools.close)

    def test_create_read_edit_and_existing_paths(self):
        result = self.tools.create_file("nested/demo.txt", "alpha\nbeta\nalpha\n")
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

        duplicate = self.tools.create_file("nested/demo.txt", "final\n")
        self.assertEqual(duplicate, "Error: File already exists: nested/demo.txt")
        self.assertEqual(target.read_text(encoding="utf-8"), "omega\nbeta\nomega\n")

        directory = self.tools.create_file("nested", "not a file")
        self.assertEqual(directory, "Error: File already exists: nested")
        self.assertTrue((self.root / "nested").is_dir())

    def test_edit_uses_current_file_without_reading_first(self):
        target = self.root / "existing.txt"
        target.write_text("old1\nold2\n", encoding="utf-8")

        first = self.tools.edit_file("existing.txt", "old2", "changed")
        self.assertIn("Replaced 1 occurrence(s)", first)
        self.assertEqual(target.read_text(encoding="utf-8"), "old1\nchanged\n")

        target.write_text("old1\nchanged\nexternal\n", encoding="utf-8")
        second = self.tools.edit_file("existing.txt", "changed", "updated")
        self.assertIn("Replaced 1 occurrence(s)", second)
        self.assertEqual(target.read_text(encoding="utf-8"), "old1\nupdated\nexternal\n")

        self.tools.close()
        resumed = BaseTools(str(self.root))
        self.addCleanup(resumed.close)
        third = resumed.edit_file("existing.txt", "external", "resumed")
        self.assertIn("Replaced 1 occurrence(s)", third)
        self.assertEqual(target.read_text(encoding="utf-8"), "old1\nupdated\nresumed\n")

    def test_edit_requires_unique_match_and_failure_does_not_write(self):
        target = self.root / "sample.txt"
        target.write_text("foo foo\n", encoding="utf-8")

        ambiguous = self.tools.edit_file("sample.txt", "foo", "bar")
        self.assertEqual(ambiguous, "Error: old_string matched 2 times")
        self.assertEqual(target.read_text(encoding="utf-8"), "foo foo\n")

        identical = self.tools.edit_file("sample.txt", "foo", "foo", replace_all=True)
        self.assertTrue(identical.startswith("Error:"))
        self.assertIn("different", identical)

        missing = self.tools.edit_file("sample.txt", "absent", "bar")
        self.assertEqual(missing, "Error: old_string not found")
        self.assertEqual(target.read_text(encoding="utf-8"), "foo foo\n")

        replaced = self.tools.edit_file(
            "sample.txt", "foo", "bar", replace_all=True
        )
        self.assertIn("Replaced 2 occurrence(s)", replaced)
        self.assertEqual(target.read_text(encoding="utf-8"), "bar bar\n")

        follow_up = self.tools.edit_file("sample.txt", "bar bar", "baz")
        self.assertIn("Replaced 1 occurrence(s)", follow_up)
        self.assertEqual(target.read_text(encoding="utf-8"), "baz\n")

    def test_edit_preserves_crlf_and_utf8_bom(self):
        target = self.root / "windows.txt"
        target.write_bytes(b"\xef\xbb\xbfone\r\ntwo\r\nthree\r\n")

        edited = self.tools.edit_file(
            "windows.txt", "one\ntwo", "ONE\nTWO"
        )
        self.assertIn("Replaced 1 occurrence(s)", edited)
        self.assertEqual(
            target.read_bytes(),
            b"\xef\xbb\xbfONE\r\nTWO\r\nthree\r\n",
        )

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
        os.utime(self.root / "src" / "a.py", (500, 500))
        os.utime(self.root / "src" / "sub" / "b.py", (100, 100))
        os.utime(self.root / "src" / "sub" / "c.ts", (200, 200))
        os.utime(self.root / "src", (250, 250))
        os.utime(self.root / "README.md", (300, 300))

        python_files = self.tools.glob("**/*.py")
        self.assertEqual(python_files.splitlines(), ["src/a.py", "src/sub/b.py"])

        top_level = self.tools.glob("*")
        self.assertEqual(top_level.splitlines(), ["README.md", "src/"])

        no_match = self.tools.glob("**/*.rs")
        self.assertIn("No matches found", no_match)

        many = self.root / "many"
        many.mkdir()
        for index in range(105):
            target = many / f"{index:03}.txt"
            target.write_text("", encoding="utf-8")
            os.utime(target, (1_600_000_000 + index, 1_600_000_000 + index))
        capped = self.tools.glob("*.txt", path="many")
        self.assertEqual(len(capped.splitlines()), 101)
        self.assertIn("many/104.txt", capped.splitlines())
        self.assertIn("many/005.txt", capped.splitlines())
        self.assertNotIn("many/004.txt", capped.splitlines())
        self.assertIn("Results truncated", capped)
        self.assertIn("showing the 100 most recently modified matches", capped)

    def test_glob_sorts_by_modification_time_with_path_tiebreak(self):
        (self.root / "docs").mkdir()
        for name, mtime in (
            ("old.py", 1_600_000_000),
            ("tie-b.py", 1_600_000_100),
            ("tie-a.py", 1_600_000_100),
            ("new.py", 1_600_000_200),
        ):
            target = self.root / name
            target.write_text("", encoding="utf-8")
            os.utime(target, (mtime, mtime))
        os.utime(self.root / "docs", (1_600_000_150, 1_600_000_150))

        self.assertEqual(
            self.tools.glob("**/*.py").splitlines(),
            ["new.py", "tie-a.py", "tie-b.py", "old.py"],
        )
        self.assertEqual(
            self.tools.glob("*").splitlines(),
            ["new.py", "docs/", "tie-a.py", "tie-b.py", "old.py"],
        )

    def test_grep_groups_matches_and_respects_ripgrep_ignores(self):
        (self.root / ".git").mkdir()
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
        (self.root / ".gitignore").write_text(
            "ignored.txt\nignored_dir/\n", encoding="utf-8"
        )
        (self.root / "ignored.txt").write_text("foo ignored\n", encoding="utf-8")
        (self.root / "ignored_dir").mkdir()
        (self.root / "ignored_dir" / "x.py").write_text("foo ignored\n", encoding="utf-8")
        (self.root / ".hidden.txt").write_text("foo hidden\n", encoding="utf-8")

        exact = self.tools.grep("Foo")
        self.assertEqual(
            exact,
            "Found 1 match\n\nsrc/a.py\nLine 1: def Foo():",
        )

        filtered = self.tools.grep(r"foo\d+", path="src", include="*.py")
        self.assertTrue(filtered.startswith("Found 2 matches\n\n"))
        self.assertIn("src/a.py\nLine 2:     return foo123", filtered)
        self.assertIn("src/sub/b.py\nLine 1: print('foo456')", filtered)
        self.assertNotIn("c.ts", filtered)

        all_matches = self.tools.grep("foo")
        for skipped in (
            "binary.dat",
            "ignored.txt",
            "ignored_dir",
            ".hidden.txt",
        ):
            self.assertNotIn(skipped, all_matches)

        self.assertEqual(
            self.tools.grep("does-not-exist"),
            "No matches found",
        )

    def test_grep_validates_include_and_uses_ripgrep_regex(self):
        (self.root / "sample.py").write_text("foo\n", encoding="utf-8")
        for include in ("!*.py", "*.py,*.txt", "   "):
            result = self.tools.grep("foo", include=include)
            self.assertTrue(result.startswith("Error:"), result)
            self.assertIn("include", result)

        listed = self.tools.grep("foo", include=["*.py"])
        self.assertTrue(listed.startswith("Error:"))
        self.assertIn("single glob string", listed)

        invalid = self.tools.grep("(")
        self.assertTrue(invalid.startswith("Error:"))
        self.assertIn("rejected by ripgrep", invalid)

    def test_grep_reports_missing_ripgrep(self):
        with patch("tools.base._ripgrep_executable", return_value=None):
            result = self.tools.grep("foo")
        self.assertTrue(result.startswith("Error:"))
        self.assertIn("ripgrep executable not found", result)

    def test_grep_truncates_long_lines_and_spills_complete_results(self):
        (self.root / "long.txt").write_text(
            "hit " + "x" * 2500 + "\n", encoding="utf-8"
        )
        previewed = self.tools.grep("^hit", path="long.txt")
        self.assertIn("(line truncated)", previewed)
        self.assertNotIn("x" * 2100, previewed)

        (self.root / "many.log").write_text(
            "\n".join(f"hit {index}" for index in range(260)),
            encoding="utf-8",
        )
        capped = self.tools.grep("^hit", path="many.log")
        self.assertTrue(capped.startswith("Found 250 of 260 matches\n\n"))
        self.assertIn("Line 250: hit 249", capped)
        self.assertNotIn("Line 251: hit 250", capped)
        spill = re.search(
            r"Full grep result stored at: (\S+\.txt)\.",
            capped,
        )
        self.assertIsNotNone(spill, capped)
        spill_path = spill.group(1)
        self.assertTrue(spill_path.startswith(".paw/spill/grep-"))
        full = (self.root / spill_path).read_text(encoding="utf-8")
        self.assertIn("Found 260 matches", full)
        self.assertIn("Line 260: hit 259", full)

    def test_paths_outside_workspace_are_rejected(self):
        outside = self.root.parent / "outside.txt"
        if outside.exists():
            outside.unlink()
        self.addCleanup(lambda: outside.unlink(missing_ok=True))

        for result in (
            self.tools.read_file("../outside.txt"),
            self.tools.create_file("../outside.txt", "bad"),
            self.tools.glob("*", path=".."),
            self.tools.grep("x", path=".."),
        ):
            self.assertTrue(result.startswith("Error:"), result)
            self.assertIn("outside the workspace", result)

        self.assertFalse(outside.exists())

    def test_public_file_tool_names_replace_old_crud_tools(self):
        names = [schema["function"]["name"] for schema in td.TOOLS_SCHEMA]
        for name in ("read_file", "create_file", "edit_file", "glob", "grep"):
            self.assertIn(name, names)
        self.assertNotIn("write_file", names)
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
        self.assertIn("already exists", functions["create_file"]["description"])
        self.assertIn("line-number prefix", functions["edit_file"]["description"])
        self.assertIn("exactly once", functions["edit_file"]["description"])
        self.assertIn("regular expression", functions["grep"]["description"])
        grep_properties = functions["grep"]["parameters"]["properties"]
        self.assertEqual(set(grep_properties), {"pattern", "path", "include"})
        self.assertEqual(grep_properties["include"]["type"], "string")
        self.assertFalse(hasattr(self.tools, "_file_snapshots"))


if __name__ == "__main__":
    unittest.main()
