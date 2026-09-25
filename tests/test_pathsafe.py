"""pathsafe: the shared syntactic gate and containment check."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import pathsafe


class IsSafeRelTest(unittest.TestCase):
    def test_accepts_a_plain_relative_path(self):
        self.assertTrue(pathsafe.is_safe_rel("Artist/Album/01.flac"))

    def test_rejects_hostile_shapes(self):
        for rel in ("", "/etc/passwd", "a\\b", "a/../b", "..",
                    "a\x00b"):
            self.assertFalse(pathsafe.is_safe_rel(rel), repr(rel))


class ResolveUnderTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        (self.root / "a").mkdir()

    def test_resolves_inside_root(self):
        self.assertEqual(pathsafe.resolve_under(self.root, "a"),
                         (self.root / "a").resolve())

    def test_nul_byte_is_refused_not_raised(self):
        # On Linux Path.resolve raises ValueError for an embedded NUL, which
        # used to escape resolve_under as a 500.
        self.assertIsNone(pathsafe.resolve_under(self.root, "a\x00b"))

    def test_value_error_from_resolve_is_refused(self):
        with patch.object(Path, "resolve",
                          side_effect=ValueError("embedded null byte")):
            self.assertIsNone(pathsafe.resolve_under(self.root, "a"))


if __name__ == "__main__":
    unittest.main()
