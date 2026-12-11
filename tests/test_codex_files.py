import os
from pathlib import Path
import tempfile
import unittest

from ai_agent_fabric.codex_files import backup_file, backup_name, observe_file


class CodexFilesTest(unittest.TestCase):
    def test_backups_are_exclusive_and_preserve_bytes(self):
        with tempfile.TemporaryDirectory() as directory:
            original = Path(directory) / "socrates.toml"
            original.write_bytes(b"user version")
            first = backup_name(original)
            backup_file(original, observe_file(original), first)
            second = backup_name(original)
            self.assertNotEqual(first, second)
            original.write_bytes(b"next version")
            backup_file(original, observe_file(original), second)
            self.assertEqual(first.read_bytes(), b"user version")
            self.assertEqual(second.read_bytes(), b"next version")
            with self.assertRaises(FileExistsError):
                backup_file(original, observe_file(original), first)

    def test_stale_preview_and_link_are_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            original = root / "socrates.toml"
            original.write_bytes(b"before")
            observed = observe_file(original)
            original.write_bytes(b"after")
            with self.assertRaises(ValueError):
                backup_file(original, observed, backup_name(original))
            link = root / "link.toml"
            try:
                os.symlink(original, link)
            except OSError:
                self.skipTest("Native symlinks unavailable")
            with self.assertRaises(ValueError):
                observe_file(link)
            self.assertEqual(original.read_bytes(), b"after")

