"""Tests for the `seekr scan` filesystem importer and its matching helpers
(find_matching_album, artist_lookup_key, _contains_audio_files, _run_scan).

_run_scan walks a real temp music tree and drives a fake SeekrClient, so
the folder->album matching and the own-marking flow are exercised without
a server or real files beyond the tmpdir."""

from __future__ import annotations

import importlib.util
import sys
import tempfile
import unittest
from importlib.machinery import SourceFileLoader
from pathlib import Path
from unittest.mock import patch

_REPO_ROOT = Path(__file__).resolve().parent.parent


def _load_seekr_cli():
    cached = sys.modules.get("_seekr_cli_under_test")
    if cached is not None:
        return cached
    loader = SourceFileLoader("_seekr_cli_under_test", str(_REPO_ROOT / "seekr"))
    spec = importlib.util.spec_from_loader("_seekr_cli_under_test", loader)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["_seekr_cli_under_test"] = mod
    loader.exec_module(mod)
    return mod


cli = _load_seekr_cli()


class FindMatchingAlbumTest(unittest.TestCase):
    def test_exact_title_and_year(self):
        cands = [{"title": "Dummy", "year": 1994}, {"title": "Other", "year": 2000}]
        self.assertEqual(
            cli.find_matching_album("Dummy", 1994, cands)["title"], "Dummy",
        )

    def test_exact_title_year_ignored_when_no_year(self):
        cands = [{"title": "Dummy", "year": 1994}]
        self.assertEqual(
            cli.find_matching_album("dummy!", None, cands)["title"], "Dummy",
        )

    def test_substring_shortest_wins(self):
        cands = [
            {"title": "Greatest Hits Deluxe Edition", "year": None},
            {"title": "Greatest Hits", "year": None},
        ]
        self.assertEqual(
            cli.find_matching_album("Greatest Hits", None, cands)["title"],
            "Greatest Hits",
        )

    def test_no_match_returns_none(self):
        self.assertIsNone(
            cli.find_matching_album("Nothing", 2000, [{"title": "X", "year": 1}]),
        )


class ArtistLookupKeyTest(unittest.TestCase):
    def test_nfc_casefold(self):
        self.assertEqual(cli.artist_lookup_key("  Björk "), cli.artist_lookup_key("björk"))


class _FakeClient:
    def __init__(self, artists, albums_by_id, *, post_ok=True):
        self._artists = artists
        self._albums = albums_by_id
        self.posts: list[str] = []
        self._post_ok = post_ok

    def get(self, path):
        if path == "/artists":
            return self._artists
        # /artists/{id}/albums
        aid = int(path.split("/")[2])
        return self._albums.get(aid, [])

    def post(self, path):
        self.posts.append(path)
        if self._post_ok:
            return {"status": "ok"}
        return cli._RequestFailed(500, "boom")


def _music_tree(tmp: Path, layout: dict):
    """layout = {artist_name: [album_dir_name, ...]}; each album gets one mp3."""
    for artist, albums in layout.items():
        for album in albums:
            d = tmp / artist / album
            d.mkdir(parents=True)
            (d / "01 track.mp3").write_bytes(b"\x00")


class RunScanTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def test_marks_unowned_match_owned(self):
        _music_tree(self.root, {"Portishead": ["Dummy (1994)"]})
        fake = _FakeClient(
            artists=[{"id": 1, "name": "Portishead"}],
            albums_by_id={1: [{"id": 10, "title": "Dummy", "year": 1994, "owned": 0}]},
        )
        with patch.object(cli, "client", return_value=fake):
            rc = cli._run_scan(self.root, dry_run=False)
        self.assertEqual(rc, 0)
        self.assertEqual(fake.posts, ["/albums/10/own"])

    def test_dry_run_does_not_post(self):
        _music_tree(self.root, {"Portishead": ["Dummy (1994)"]})
        fake = _FakeClient(
            artists=[{"id": 1, "name": "Portishead"}],
            albums_by_id={1: [{"id": 10, "title": "Dummy", "year": 1994, "owned": 0}]},
        )
        with patch.object(cli, "client", return_value=fake):
            cli._run_scan(self.root, dry_run=True)
        self.assertEqual(fake.posts, [])

    def test_already_owned_skipped(self):
        _music_tree(self.root, {"Portishead": ["Dummy (1994)"]})
        fake = _FakeClient(
            artists=[{"id": 1, "name": "Portishead"}],
            albums_by_id={1: [{"id": 10, "title": "Dummy", "year": 1994, "owned": 1}]},
        )
        with patch.object(cli, "client", return_value=fake):
            cli._run_scan(self.root, dry_run=False)
        self.assertEqual(fake.posts, [])

    def test_artist_not_in_db_skipped(self):
        _music_tree(self.root, {"Unknown Artist": ["Some Album (2000)"]})
        fake = _FakeClient(artists=[], albums_by_id={})
        with patch.object(cli, "client", return_value=fake):
            rc = cli._run_scan(self.root, dry_run=False)
        self.assertEqual(rc, 0)
        self.assertEqual(fake.posts, [])

    def test_album_without_audio_skipped(self):
        # Album dir with no audio file -> not considered.
        (self.root / "Portishead" / "Empty (1994)").mkdir(parents=True)
        fake = _FakeClient(
            artists=[{"id": 1, "name": "Portishead"}],
            albums_by_id={1: [{"id": 10, "title": "Empty", "year": 1994, "owned": 0}]},
        )
        with patch.object(cli, "client", return_value=fake):
            cli._run_scan(self.root, dry_run=False)
        self.assertEqual(fake.posts, [])

    def test_artists_fetch_failure_returns_2(self):
        fake = _FakeClient(artists=cli._RequestFailed(500, "down"), albums_by_id={})
        with patch.object(cli, "client", return_value=fake):
            rc = cli._run_scan(self.root, dry_run=False)
        self.assertEqual(rc, 2)


class ContainsAudioTest(unittest.TestCase):
    def test_detects_audio(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            (d / "song.mp3").write_bytes(b"\x00")
            self.assertTrue(cli._contains_audio_files(d))

    def test_no_audio(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            (d / "notes.txt").write_text("x")
            self.assertFalse(cli._contains_audio_files(d))


class CmdScanValidationTest(unittest.TestCase):
    def test_no_root_exits(self):
        with patch.object(cli, "MUSIC_ROOT", None), \
             patch.object(sys, "stderr"):
            with self.assertRaises(SystemExit):
                cli.cmd_scan([])

    def test_invalid_root_exits(self):
        with patch.object(sys, "stderr"):
            with self.assertRaises(SystemExit):
                cli.cmd_scan(["/no/such/path/really/seekr-test"])


if __name__ == "__main__":
    unittest.main()
