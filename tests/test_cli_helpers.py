"""Smoke tests for inline helpers in the `seekr` CLI script.

The CLI is a single executable file (no .py extension), so we load
it via importlib.util.spec_from_loader with an explicit SourceFileLoader.
Once loaded, the helpers are plain Python and testable like any module."""

from __future__ import annotations

import importlib.util
import os
import sys
import unittest
from importlib.machinery import SourceFileLoader
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent


def _load_seekr_cli():
    """Load the `seekr` script as a module and return it.

    Cached on the module-level singleton so the file is parsed once
    per test process.
    """
    cached = sys.modules.get("_seekr_cli_under_test")
    if cached is not None:
        return cached

    script_path = _REPO_ROOT / "seekr"
    loader = SourceFileLoader("_seekr_cli_under_test", str(script_path))
    spec = importlib.util.spec_from_loader("_seekr_cli_under_test", loader)
    mod = importlib.util.module_from_spec(spec)
    # Register BEFORE exec so @dataclass(slots=True) can resolve the
    # module by name (it looks up sys.modules[cls.__module__]).
    sys.modules["_seekr_cli_under_test"] = mod
    loader.exec_module(mod)
    return mod


cli = _load_seekr_cli()


class ClassifyIdTest(unittest.TestCase):
    def test_uuid_is_musicbrainz(self):
        self.assertEqual(
            cli._classify_id("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"),
            "musicbrainz",
        )

    def test_uppercase_uuid_accepted(self):
        self.assertEqual(
            cli._classify_id("AAAAAAAA-AAAA-AAAA-AAAA-AAAAAAAAAAAA"),
            "musicbrainz",
        )

    def test_numeric(self):
        self.assertEqual(cli._classify_id("12345"), "numeric")

    def test_unknown(self):
        self.assertEqual(cli._classify_id("not-an-id"), "unknown")

    def test_empty(self):
        self.assertEqual(cli._classify_id(""), "unknown")


class SplitMultiValueTest(unittest.TestCase):
    def test_semicolon_preferred(self):
        self.assertEqual(
            cli._split_multi_value("a; b; c"),
            ["a", "b", "c"],
        )

    def test_slash_fallback_for_non_uuid(self):
        self.assertEqual(
            cli._split_multi_value("a/b/c"),
            ["a", "b", "c"],
        )

    def test_uuid_not_slash_split(self):
        # A UUID looks like it has slashes-friendly punctuation but
        # actually has none — explicitly verify a UUID stays whole.
        uuid = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
        self.assertEqual(cli._split_multi_value(uuid), [uuid])

    def test_empty_string(self):
        self.assertEqual(cli._split_multi_value(""), [])

    def test_strips_whitespace(self):
        self.assertEqual(
            cli._split_multi_value(" foo ;  bar "),
            ["foo", "bar"],
        )


class CliNormalizeTitleTest(unittest.TestCase):
    """The CLI ships its own copy of normalize_title (intentional, so
    the CLI is a single self-contained file). Verify it produces the
    same canonical form as matching.normalize_title for representative
    inputs — drift between the two would silently break ownership
    matching for `seekr scan`."""

    def test_parity_with_server_module(self):
        from matching import normalize_title as server_normalize
        for s in (
            "Mötley Crüe",
            "Ágætis byrjun",
            "4:00 AM",
            "4_00 AM",
            "Hello, World!",
            "foo   bar",
            "PORTISHEAD",
            "Café Tacuba",
        ):
            with self.subTest(s=s):
                self.assertEqual(cli.normalize_title(s), server_normalize(s))


class RenderImportSummaryTest(unittest.TestCase):
    def setUp(self):
        self.body = cli._render_import_summary(
            music_root=Path("/music"),
            dry_run=False, workers=4, monitor_mode="all",
            rebuild_cache=False,
            total_artists=12, total_albums=87,
            stats={
                "albums_marked_owned": 50,
                "albums_matched_via_tag_id": 70,
                "albums_matched_via_title": 10,
            },
            unmatched=[
                ("Some Artist", "Lost Album", 1999),
                ("Other", "Other Title", None),
            ],
        )

    def test_header_lines_present(self):
        self.assertIn("IMPORT SUMMARY", self.body)
        self.assertIn("Music root:", self.body)
        self.assertIn("Workers:       4", self.body)
        self.assertIn("Monitor mode:  all", self.body)
        self.assertIn("Scanned:       12 artist(s), 87 album(s)", self.body)

    def test_stats_rendered(self):
        self.assertIn("Albums Marked Owned", self.body)
        self.assertIn("50", self.body)

    def test_unmatched_section_present(self):
        self.assertIn("UNMATCHED ALBUMS", self.body)
        self.assertIn("Some Artist", self.body)
        self.assertIn("Lost Album", self.body)
        self.assertIn("(1999)", self.body)

    def test_no_unmatched_section_when_empty(self):
        body = cli._render_import_summary(
            music_root=Path("/m"),
            dry_run=True, workers=1, monitor_mode="none",
            rebuild_cache=False,
            total_artists=0, total_albums=0,
            stats={"albums_marked_owned": 0},
            unmatched=[],
        )
        self.assertNotIn("UNMATCHED ALBUMS", body)


class DefaultSummaryPathTest(unittest.TestCase):
    def test_returns_existing_directory(self):
        path = cli._default_summary_path()
        self.assertTrue(path.parent.exists())
        self.assertTrue(path.name.startswith("import-collection-"))
        self.assertTrue(path.name.endswith(".txt"))

    def test_xdg_cache_home_honoured(self, monkeypatched=os.environ.copy()):
        # Point XDG_CACHE_HOME at the temp dir; the default path should
        # land beneath it. Restore env in tearDown via a fresh copy.
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            os.environ["XDG_CACHE_HOME"] = tmp
            try:
                path = cli._default_summary_path()
                self.assertTrue(
                    str(path).startswith(tmp),
                    f"{path} did not start with {tmp}",
                )
            finally:
                os.environ.clear()
                os.environ.update(monkeypatched)


class ParsePlaylistArgDuplicationTest(unittest.TestCase):
    """The CLI ships its own copy of parse_playlist_arg (the comment in
    the source acknowledges this). Verify the CLI copy stays in sync
    with sources/spotify.py on a representative input set."""

    def test_parity_with_server_module(self):
        from sources.spotify import parse_playlist_arg as server_parse

        ok_id = "37i9dQZF1DXcBWIGoYBM5M"
        for arg in (
            ok_id,
            f"spotify:playlist:{ok_id}",
            f"https://open.spotify.com/playlist/{ok_id}",
        ):
            with self.subTest(arg=arg):
                self.assertEqual(cli.parse_playlist_arg(arg), server_parse(arg))


if __name__ == "__main__":
    unittest.main()
