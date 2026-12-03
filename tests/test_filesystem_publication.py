"""Atomic metadata replacement tolerates bounded Windows reader contention."""

from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from gitdx.filesystem import replace_file
import gitdx.filesystem as filesystem


def sharing_error(code=5):
    error = PermissionError("reader sharing denied replacement")
    error.winerror = code
    return error


class MetadataPublicationTests(unittest.TestCase):
    def test_transient_windows_reader_conflicts_reuse_the_complete_temporary_file(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary);path = root / "tables.list";path.write_bytes(b"before\n")
            original = filesystem.os.replace
            seen = []
            def replace(source, target):
                self.assertEqual(path.read_bytes(), b"before\n")
                self.assertEqual(source.read_bytes(), b"after\n")
                seen.append(source)
                if len(seen) < 3:raise sharing_error(5 if len(seen) == 1 else 32)
                original(source, target)
            with patch.object(filesystem, "_WINDOWS", True), patch.object(filesystem.os, "replace", replace), patch.object(filesystem.time, "sleep"):
                replace_file(root, path, b"after\n")
            self.assertEqual(len(set(seen)), 1)
            self.assertEqual(path.read_bytes(), b"after\n")
            self.assertEqual(list(root.iterdir()), [path])

    def test_exhausted_contention_preserves_destination_and_cleans_temporary_file(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary);path = root / "tables.list";path.write_bytes(b"before\n")
            with patch.object(filesystem, "_WINDOWS", True), patch.object(filesystem.os, "replace", side_effect=sharing_error()) as replace, patch.object(filesystem.time, "sleep") as sleep:
                with self.assertRaises(PermissionError):replace_file(root, path, b"after\n")
            self.assertEqual(replace.call_count, 8)
            self.assertLess(sum(call.args[0] for call in sleep.call_args_list), 0.5)
            self.assertEqual(path.read_bytes(), b"before\n")
            self.assertEqual(list(root.iterdir()), [path])

    def test_other_errors_and_platforms_refuse_immediately(self):
        for windows, error in ((False, sharing_error()), (True, sharing_error(19)), (True, OSError("disk error"))):
            with self.subTest(windows=windows, error=error), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary);path = root / "tables.list";path.write_bytes(b"before\n")
                with patch.object(filesystem, "_WINDOWS", windows), patch.object(filesystem.os, "replace", side_effect=error) as replace, patch.object(filesystem.time, "sleep") as sleep:
                    with self.assertRaises(type(error)):replace_file(root, path, b"after\n")
                self.assertEqual(replace.call_count, 1);sleep.assert_not_called()
                self.assertEqual(path.read_bytes(), b"before\n")
                self.assertEqual(list(root.iterdir()), [path])


if __name__ == "__main__":unittest.main()
