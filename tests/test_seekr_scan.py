"""Tests for the `seekr scan` filesystem importer and its matching helpers
(find_matching_album, artist_lookup_key, _contains_audio_files, _run_scan).

_run_scan walks a real temp music tree and drives a fake SeekrClient, so
the folder->album matching and the own-marking flow are exercised without
a server or real files beyond the tmpdir."""

from __future__ import annotations

import contextlib
import copy
import importlib.util
import io
import sys
import tempfile
import threading
import types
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

    def test_substring_must_land_on_token_boundaries(self):
        # Mirror of the matching.py guard — the CLI hand-copies this matcher and
        # the two drift silently. See tests/test_matching.py for the rationale.
        for local, candidate in (
            ("Minstrel in the Gallery", "A"),
            ("All We Know Is Falling", "Now"),
            ("God Forgives, I Don't", "Go"),
        ):
            with self.subTest(local=local, candidate=candidate):
                self.assertIsNone(
                    cli.find_matching_album(local, None, [{"title": candidate}]))

    def test_short_title_still_matches_as_a_whole_token(self):
        m = cli.find_matching_album(
            "C.M.B. (Expanded Edition)", None, [{"title": "C.M.B."}])
        self.assertIsNotNone(m)
        self.assertEqual(m["title"], "C.M.B.")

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

    def test_empty_normalized_local_title_returns_none(self):
        # "!!!" folds to "" — an empty needle is a substring of everything,
        # so without the guard a folder named "!!!" would match (and mark
        # owned) an arbitrary album. Mirrors the matching.py test.
        self.assertIsNone(
            cli.find_matching_album("!!!", None, [{"title": "Dummy", "year": 1994}]),
        )

    def test_empty_normalized_candidate_skipped(self):
        self.assertIsNone(
            cli.find_matching_album("Loud", None, [{"title": "!!!", "year": 2000}]),
        )

    def test_symbol_only_title_exact_match(self):
        # Symbol titles ("÷") normalize to "" but must match by symbol key.
        cands = [{"title": "+", "year": 2011}, {"title": "÷", "year": 2017}]
        self.assertEqual(
            cli.find_matching_album("÷", 2017, cands)["title"], "÷",
        )

    def test_symbol_title_no_false_match(self):
        self.assertIsNone(
            cli.find_matching_album("+", None, [{"title": "OK Computer", "year": 1997}]),
        )


class ClassifyNoMatchTest(unittest.TestCase):
    """_classify_no_match attributes a failed match (the scan's --diagnose
    mode) to one actionable bucket. Each case is a title pair the matcher is
    known to reject; we assert the bucket and the nearest-candidate report."""

    def test_unmatchable_title(self):
        diag = cli._classify_no_match("!!!", None, [{"title": "Dummy"}])
        self.assertEqual(diag.reason, "unmatchable-title")
        self.assertIsNone(diag.closest)

    def test_empty_discography(self):
        diag = cli._classify_no_match("Whatever", 2000, [])
        self.assertEqual(diag.reason, "empty-discography")
        self.assertIsNone(diag.closest)

    def test_discography_fetch_failed_is_not_reported_as_empty(self):
        # A failed GET /artists/{id}/albums leaves an empty candidate list,
        # which is indistinguishable from an artist row that genuinely holds
        # no albums. Reporting "the resolved artist row has no albums" for
        # Antonio Vivaldi (3,332 rows) sends the reader after a data problem
        # that does not exist. The 2026-07-29 scan did this 7 times.
        diag = cli._classify_no_match("Whatever", 2000, [], fetch_failed=True)
        self.assertEqual(diag.reason, "discography-fetch-failed")
        self.assertIsNone(diag.closest)
        self.assertIn("retried", diag.detail)

    def test_empty_discography_still_reported_when_the_fetch_succeeded(self):
        # The bucket keeps its meaning for the case it was written for.
        diag = cli._classify_no_match("Whatever", 2000, [], fetch_failed=False)
        self.assertEqual(diag.reason, "empty-discography")

    def test_digit_mismatch(self):
        # Near-identical title rejected only because the numbers differ.
        diag = cli._classify_no_match(
            "Greatest Hits Vol 2", None, [{"title": "Greatest Hits Vol 3"}],
        )
        self.assertEqual(diag.reason, "digit-mismatch")
        self.assertEqual(diag.closest, "Greatest Hits Vol 3")
        self.assertGreaterEqual(diag.ratio, cli.FUZZY_RATIO)

    def test_too_short_for_fuzzy(self):
        # High similarity but under MIN_FUZZY_LEN, so the fuzzy tier never ran.
        diag = cli._classify_no_match("abcdefg", None, [{"title": "abcdefx"}])
        self.assertEqual(diag.reason, "too-short-for-fuzzy")
        self.assertGreaterEqual(diag.ratio, cli.FUZZY_RATIO)
        self.assertIn("both titles are", diag.detail)

    def test_too_short_for_fuzzy_only_candidate_short(self):
        # Local title is long enough (>= MIN_FUZZY_LEN) but the nearest
        # candidate is under it, so the matcher's length guard still skipped
        # the fuzzy tier. The detail must blame the candidate, not the local
        # title (which is the right length). "nortwes" is not a substring of
        # "northwest", so no earlier tier catches it.
        diag = cli._classify_no_match("northwest", None, [{"title": "nortwes"}])
        self.assertEqual(diag.reason, "too-short-for-fuzzy")
        self.assertGreaterEqual(diag.ratio, cli.FUZZY_RATIO)
        self.assertIn("closest candidate", diag.detail)

    def test_too_short_takes_precedence_over_digit_mismatch(self):
        # When a candidate is both too short *and* has differing digits, the
        # length guard fires first in the matcher and gates the whole tier, so
        # the diagnosis must attribute to length — fixing the digits alone
        # would not let it match. "demos 7"/"demos 8" are highly similar
        # (ratio >= FUZZY_RATIO), differ only in their digit, and both fall
        # under MIN_FUZZY_LEN.
        diag = cli._classify_no_match("demos 7", None, [{"title": "demos 8"}])
        self.assertGreaterEqual(diag.ratio, cli.FUZZY_RATIO)
        self.assertEqual(diag.reason, "too-short-for-fuzzy")

    def test_near_miss_below_fuzzy_threshold(self):
        diag = cli._classify_no_match(
            "Wish You Were Here Tonight", None,
            [{"title": "Wish I Was There Tonight"}],
        )
        self.assertEqual(diag.reason, "near-miss")
        self.assertTrue(cli.NEAR_MISS_RATIO <= diag.ratio < cli.FUZZY_RATIO)

    def test_not_in_discography(self):
        diag = cli._classify_no_match(
            "Completely Unrelated Album", None,
            [{"title": "Nothing Alike At All"}],
        )
        self.assertEqual(diag.reason, "not-in-discography")
        self.assertLess(diag.ratio, cli.NEAR_MISS_RATIO)


class ArtistLookupKeyTest(unittest.TestCase):
    def test_nfc_casefold(self):
        self.assertEqual(cli.artist_lookup_key("  Björk "), cli.artist_lookup_key("björk"))


class ArtistPathFoldKeyTest(unittest.TestCase):
    """A tagger writing an artist to disk has to replace the characters a
    filesystem won't take, so the directory name is lossy: 'R.E.M.' arrives as
    'R.E.M_' and can never equal the stored name. This key folds every
    replaceable character to one placeholder so both sides compare equal."""

    def _same(self, a, b):
        self.assertEqual(cli.artist_path_fold_key(a), cli.artist_path_fold_key(b))

    def test_trailing_dot(self):
        self._same("R.E.M_", "R.E.M.")

    def test_slash(self):
        self._same("AC_DC", "AC/DC")
        self._same("GZA_Genius", "GZA/Genius")

    def test_colon(self):
        self._same("KAS_ST", "KAS:ST")
        self._same("[_SITD_]", "[:SITD:]")

    def test_question_mark_and_star(self):
        self._same("Mr.What_", "Mr.What?")
        self._same("_NSYNC", "*NSYNC")

    def test_double_trailing_dot(self):
        self._same("Fred again._", "Fred again..")

    def test_still_casefolds_and_normalises(self):
        self._same("  R.E.M_ ", "r.e.m.")

    def test_distinct_names_stay_distinct(self):
        self.assertNotEqual(cli.artist_path_fold_key("Portishead"),
                            cli.artist_path_fold_key("Radiohead"))

    def test_folding_does_not_erase_the_whole_name(self):
        # A name that is ALL replaceable characters must not collapse to the
        # same key as every other such name.
        self.assertNotEqual(cli.artist_path_fold_key("..."),
                            cli.artist_path_fold_key("...."))


class _FakeClient:
    def __init__(
        self, artists, albums_by_id, *, post_ok=True,
        search=None, add_response=None, bulk_own_unsupported=False,
    ):
        self._artists = artists
        self._albums = albums_by_id
        # SeekrClient carries one and the timed-out-add recovery reports it,
        # so the double has to as well.
        self.timeout = cli.SeekrClient.DEFAULT_TIMEOUT
        self.posts: list[str] = []
        self.post_payloads: list[tuple[str, dict | None]] = []
        self._post_ok = post_ok
        # Simulate a server that predates POST /albums/own (404), so the scan
        # falls back to per-album /albums/{id}/own posts.
        self._bulk_own_unsupported = bulk_own_unsupported
        # Discogs name-search results + the POST /artists response, used by
        # the add-missing-artist path. Default to "no search hits" so tests
        # that don't opt in see an unknown artist simply not get added.
        self._search = search if search is not None else []
        self._add_response = add_response or {"artist_id": 999, "albums_synced": 0}
        self.added_payloads: list[dict] = []
        # POST /artists/local -- the door a blocked bucket folder goes through.
        self.local_payloads: list[dict] = []

    def get(self, path, *, tolerate=(), **params):
        if path == "/artist-blocks":
            # The list the scan reads once, before it looks at a folder name.
            # Answering it (rather than letting load_artist_blocks fall back
            # on its unreachable-server path) is what lets a test drive the
            # blocked-folder path.
            #
            # The default MIRRORS the CLI's own built-ins deliberately. This
            # response replaces module-level state that outlives the test --
            # the CLI is loaded once per session -- so a shorter list here
            # would silently unblock names for every test that ran after,
            # including the ones in tests/test_artist_blocks.py that assert
            # the built-ins survive.
            return getattr(self, "blocks", [
                {"id": i, "name": key, "match_key": key, "mb_id": ""}
                for i, key in enumerate(sorted(cli._SKIP_ARTIST_NAMES), 1)
            ] + [
                {"id": 900 + i, "name": "by id", "match_key": "", "mb_id": u}
                for i, u in enumerate(sorted(cli._VA_MB_UUIDS), 1)
            ])
        if path == "/artists":
            return self._artists
        if path == "/artists/search":
            return self._search
        if path.startswith("/sources/musicbrainz/release-groups/"):
            # The cross-namespace bridge. Default None = "no such release
            # group", so tests that don't opt in see the bridge decline.
            return getattr(self, "xref", None)
        if path == "/albums/by-source-id":
            # The global id tier. Default [] = "nothing in the library carries
            # that id", so tests that don't opt in see it decline.
            return getattr(self, "by_source_id", [])
        # /artists/{id}/albums
        aid = int(path.split("/")[2])
        return self._albums.get(aid, [])

    def post(self, path, payload=None, *, tolerate=()):
        self.posts.append(path)
        self.post_payloads.append((path, payload))
        if path == "/artists":
            self.added_payloads.append(payload)
            if not self._post_ok:
                return cli._RequestFailed(500, "boom")
            resp = self._add_response
            return resp() if callable(resp) else resp
        if path == "/artists/local":
            self.local_payloads.append(payload)
            if not self._post_ok:
                return cli._RequestFailed(409, "not on the block list")
            return {
                "status": "ok", "artist_id": 500, "created": True,
                "albums": [{"id": 900 + i, "title": a["title"],
                            "created": True}
                           for i, a in enumerate(payload["albums"])],
            }
        if path == "/albums/own" and self._bulk_own_unsupported:
            return cli._RequestFailed(404, "no such route")
        if not self._post_ok:
            return cli._RequestFailed(500, "boom")
        if path == "/albums/own":
            # Bulk own: report nothing missing so every queued item lands.
            items = (payload or {}).get("items", [])
            return {"status": "ok", "updated": len(items), "missing": []}
        return {"status": "ok"}


def _music_tree(tmp: Path, layout: dict):
    """layout = {artist_name: [album_dir_name, ...]}; each album gets one mp3."""
    for artist, albums in layout.items():
        for album in albums:
            d = tmp / artist / album
            d.mkdir(parents=True)
            (d / "01 track.mp3").write_bytes(b"\x00")


class _StubID3:
    """A non-None ID3 stand-in for tests that exercise _run_scan's tag-reading
    branches (compilation skip, album-id matching). Those branches are gated on
    ``ID3 is not None``, so they only run when mutagen is importable — which it
    is not in the CI test image (mutagen is a CLI-only dependency). Patching
    _try_import_id3 to return this stub makes such tests hermetic: the
    per-test patches of _read_is_compilation / _read_album_ids_from_file drive
    the behaviour, and the unpatched genre read stays a clean no-op here.

    The stub is returned as (ID3, ID3NoHeaderError, MutagenFile) since the
    readers gained their Vorbis fallback; MutagenFile is None here, which is
    what a caller without mutagen sees and what keeps these hermetic."""

    def __init__(self, *_args, **_kwargs):
        pass

    def getall(self, _key):
        return []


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
        # The own write is batched into one bulk POST per artist; the item
        # carries the album dir relative to the scan root, POSIX form
        # regardless of host OS.
        own = [p for p in fake.post_payloads if p[0] == "/albums/own"]
        self.assertEqual(own, [
            ("/albums/own",
             {"items": [{"album_id": 10, "path": "Portishead/Dummy (1994)"}]}),
        ])

    def test_pushes_file_manifest_for_matched_album(self):
        # A matched album's full file manifest (all files, not just audio;
        # dir-relative; sorted) is pushed so a remote backend can list it.
        d = self.root / "Portishead" / "Dummy (1994)"
        (d / "CD1").mkdir(parents=True)
        (d / "01 track.flac").write_bytes(b"\x00" * 5)
        (d / "cover.jpg").write_bytes(b"\xff\xd8\xff")
        (d / "CD1" / "02.flac").write_bytes(b"\x00" * 7)
        fake = _FakeClient(
            artists=[{"id": 1, "name": "Portishead"}],
            albums_by_id={1: [{"id": 10, "title": "Dummy", "year": 1994,
                               "owned": 0}]},
        )
        with patch.object(cli, "client", return_value=fake):
            rc = cli._run_scan(self.root, dry_run=False)
        self.assertEqual(rc, 0)
        files_posts = [pl for p, pl in fake.post_payloads if p == "/albums/files"]
        self.assertEqual(len(files_posts), 1)
        items = files_posts[0]["items"]
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["album_id"], 10)
        got = [(f["relpath"], f["size"]) for f in items[0]["files"]]
        self.assertEqual(got, [
            ("01 track.flac", 5),
            ("CD1/02.flac", 7),
            ("cover.jpg", 3),
        ])
        self.assertIsInstance(items[0]["files"][0]["mtime"], float)

    def test_dry_run_pushes_no_manifest(self):
        _music_tree(self.root, {"Portishead": ["Dummy (1994)"]})
        fake = _FakeClient(
            artists=[{"id": 1, "name": "Portishead"}],
            albums_by_id={1: [{"id": 10, "title": "Dummy", "year": 1994,
                               "owned": 0}]},
        )
        with patch.object(cli, "client", return_value=fake):
            cli._run_scan(self.root, dry_run=True)
        self.assertNotIn("/albums/files", fake.posts)

    def test_marks_owned_by_release_group_id_when_title_differs(self):
        # The folder title ("No Answer") differs from the synced canonical
        # title ("The Electric Light Orchestra"), but the MB release-group-id
        # tag matches — so the scan must still mark it owned (id-first match,
        # mirroring import-collection). Without the id match, title-only
        # matching would miss it.
        _music_tree(self.root, {"Electric Light Orchestra": ["No Answer (1971)"]})
        fake = _FakeClient(
            artists=[{"id": 1, "name": "Electric Light Orchestra"}],
            albums_by_id={1: [{"id": 10, "title": "The Electric Light Orchestra",
                               "year": 1971, "owned": 0,
                               "mb_release_group_id": "rg-elo-debut"}]},
        )
        with patch.object(cli, "client", return_value=fake), \
             patch.object(cli, "_try_import_id3",
                          return_value=(_StubID3, Exception, None)), \
             patch.object(cli, "_read_album_ids_from_file",
                          return_value=(["rg-elo-debut"], [])):
            rc = cli._run_scan(self.root, dry_run=False)
        self.assertEqual(rc, 0)
        own = [p for p in fake.post_payloads if p[0] == "/albums/own"]
        self.assertEqual(own, [
            ("/albums/own",
             {"items": [{"album_id": 10,
                         "path": "Electric Light Orchestra/No Answer (1971)"}]}),
        ])

    def test_xref_bridge_owns_a_deezer_row_and_backfills_the_release_group(self):
        # The folder's files carry a MusicBrainz release-group id (beets matched
        # MB), but the Seekr row came from Deezer and holds no MB id — so the
        # cheap id tier can't bind it and the titles differ too much for the
        # title tier. The bridge translates through MusicBrainz, and the own
        # write carries the resolved id back so the next scan skips the lookup.
        _music_tree(self.root, {"Alesso": ["Forever (2015)"]})
        rg = "84e0fefe-ab7e-414c-a7d1-707ef357f3a4"
        fake = _FakeClient(
            artists=[{"id": 1, "name": "Alesso"}],
            # Deezer lists the release under a different name entirely — the
            # case the title tiers cannot bridge and the whole reason the id
            # tiers exist (cf. "No Answer" vs "The Electric Light Orchestra").
            albums_by_id={1: [{"id": 10, "title": "Sweet Escape",
                               "year": 2015, "owned": 0,
                               "mb_release_group_id": None,
                               "deezer_album_id": 8244766}]},
        )
        fake.xref = {"deezer_album_id": 8244766, "discogs_master_id": None}
        with patch.object(cli, "client", return_value=fake), \
             patch.object(cli, "_try_import_id3",
                          return_value=(_StubID3, Exception, None)), \
             patch.object(cli, "_read_album_ids_from_file",
                          return_value=([rg], [])):
            rc = cli._run_scan(self.root, dry_run=False)
        self.assertEqual(rc, 0)
        own = [p for p in fake.post_payloads if p[0] == "/albums/own"]
        self.assertEqual(own, [
            ("/albums/own",
             {"items": [{"album_id": 10, "path": "Alesso/Forever (2015)",
                         "mb_release_group_id": rg}]}),
        ])

    def test_xref_bridge_binds_on_a_discogs_release_id(self):
        # A Discogs standalone release has no master, so before m025 stored
        # discogs_release_id the bridge dropped MB's /release/ link and this
        # folder could not be bound at all.
        _music_tree(self.root, {"The Cure": ["Killing An Arab (1978)"]})
        rg = "84e0fefe-ab7e-414c-a7d1-707ef357f3a4"
        fake = _FakeClient(
            artists=[{"id": 1, "name": "The Cure"}],
            albums_by_id={1: [{"id": 10, "title": "A Different Spelling",
                               "year": 1978, "owned": 0,
                               "mb_release_group_id": None,
                               "discogs_master_id": None,
                               "discogs_release_id": 424930}]},
        )
        fake.xref = {"deezer_album_id": None, "discogs_master_id": None,
                     "discogs_release_id": 424930}
        with patch.object(cli, "client", return_value=fake), \
             patch.object(cli, "_try_import_id3",
                          return_value=(_StubID3, Exception, None)), \
             patch.object(cli, "_read_album_ids_from_file",
                          return_value=([rg], [])):
            rc = cli._run_scan(self.root, dry_run=False)
        self.assertEqual(rc, 0)
        own = [p for p in fake.post_payloads if p[0] == "/albums/own"]
        self.assertEqual(own, [
            ("/albums/own",
             {"items": [{"album_id": 10,
                         "path": "The Cure/Killing An Arab (1978)",
                         "mb_release_group_id": rg}]}),
        ])

    def test_xref_bridge_will_not_cross_the_discogs_id_spaces(self):
        # MB reports a release id; the candidate row holds the SAME number as
        # a master id. They are unrelated records and must not bind.
        _music_tree(self.root, {"The Cure": ["Killing An Arab (1978)"]})
        rg = "84e0fefe-ab7e-414c-a7d1-707ef357f3a4"
        fake = _FakeClient(
            artists=[{"id": 1, "name": "The Cure"}],
            albums_by_id={1: [{"id": 10, "title": "A Different Spelling",
                               "year": 1978, "owned": 0,
                               "mb_release_group_id": None,
                               "discogs_master_id": 21070,
                               "discogs_release_id": None}]},
        )
        fake.xref = {"deezer_album_id": None, "discogs_master_id": None,
                     "discogs_release_id": 21070}
        with patch.object(cli, "client", return_value=fake), \
             patch.object(cli, "_try_import_id3",
                          return_value=(_StubID3, Exception, None)), \
             patch.object(cli, "_read_album_ids_from_file",
                          return_value=([rg], [])):
            cli._run_scan(self.root, dry_run=False)
        self.assertEqual(
            [p for p in fake.post_payloads if p[0] == "/albums/own"], [])

    def test_a_title_match_does_not_carry_a_release_group_id(self):
        # Only the bridge has something to write back. An album bound by title
        # must not claim a release-group id it never resolved.
        _music_tree(self.root, {"Portishead": ["Dummy (1994)"]})
        fake = _FakeClient(
            artists=[{"id": 1, "name": "Portishead"}],
            albums_by_id={1: [{"id": 10, "title": "Dummy", "year": 1994,
                               "owned": 0}]},
        )
        with patch.object(cli, "client", return_value=fake):
            cli._run_scan(self.root, dry_run=False)
        own = [p for p in fake.post_payloads if p[0] == "/albums/own"][0]
        self.assertNotIn("mb_release_group_id", own[1]["items"][0])

    def test_sanitised_artist_dir_still_finds_the_artist(self):
        # 'R.E.M.' cannot exist as a directory name on most filesystems, so the
        # tagger wrote 'R.E.M_'. Exact-key lookup misses; the fold recovers it.
        _music_tree(self.root, {"R.E.M_": ["Automatic for the People (1992)"]})
        fake = _FakeClient(
            artists=[{"id": 1, "name": "R.E.M."}],
            albums_by_id={1: [{"id": 10, "title": "Automatic for the People",
                               "year": 1992, "owned": 0}]},
        )
        with patch.object(cli, "client", return_value=fake):
            rc = cli._run_scan(self.root, dry_run=False)
        self.assertEqual(rc, 0)
        own = [p for p in fake.post_payloads if p[0] == "/albums/own"]
        self.assertEqual(own[0][1]["items"][0]["album_id"], 10)

    def test_an_ambiguous_fold_is_refused_rather_than_guessed(self):
        # 'AC_DC' folds the same as both 'AC/DC' and 'AC.DC'. Binding the
        # folder to whichever the dict happened to keep would silently own an
        # album under the wrong artist, so the fold declines and the folder is
        # treated as an unknown artist.
        _music_tree(self.root, {"AC_DC": ["Back in Black (1980)"]})
        fake = _FakeClient(
            artists=[{"id": 1, "name": "AC/DC"}, {"id": 2, "name": "AC.DC"}],
            albums_by_id={
                1: [{"id": 10, "title": "Back in Black", "year": 1980, "owned": 0}],
                2: [{"id": 20, "title": "Back in Black", "year": 1980, "owned": 0}],
            },
        )
        with patch.object(cli, "client", return_value=fake):
            cli._run_scan(self.root, dry_run=False, add_artists=False)
        self.assertEqual(
            [p for p in fake.post_payloads if p[0] == "/albums/own"], [])

    def test_an_exact_name_match_is_never_displaced_by_a_fold(self):
        # A folder that matches a real artist exactly must bind to that artist
        # even when another artist's name folds onto the same key.
        _music_tree(self.root, {"AC.DC": ["Demo (1999)"]})
        fake = _FakeClient(
            artists=[{"id": 1, "name": "AC/DC"}, {"id": 2, "name": "AC.DC"}],
            albums_by_id={
                1: [{"id": 10, "title": "Demo", "year": 1999, "owned": 0}],
                2: [{"id": 20, "title": "Demo", "year": 1999, "owned": 0}],
            },
        )
        with patch.object(cli, "client", return_value=fake):
            cli._run_scan(self.root, dry_run=False)
        own = [p for p in fake.post_payloads if p[0] == "/albums/own"]
        self.assertEqual(own[0][1]["items"][0]["album_id"], 20)

    def test_compilation_album_skipped_by_tcmp_flag(self):
        # A compilation album (TCMP=1) under a non-bucket folder (e.g. a
        # composer-list folder resolved to one composer) must be skipped, not
        # owned under that artist — even though its title would match.
        _music_tree(self.root, {"Antonio Vivaldi": ["Rainy Day Classical (2025)"]})
        fake = _FakeClient(
            artists=[{"id": 1, "name": "Antonio Vivaldi"}],
            albums_by_id={1: [{"id": 10, "title": "Rainy Day Classical",
                               "year": 2025, "owned": 0}]},
        )
        with patch.object(cli, "client", return_value=fake), \
             patch.object(cli, "_try_import_id3",
                          return_value=(_StubID3, Exception, None)), \
             patch.object(cli, "_read_is_compilation", return_value=True):
            rc = cli._run_scan(self.root, dry_run=False)
        self.assertEqual(rc, 0)
        self.assertEqual(fake.post_payloads, [])  # skipped, not owned

    def test_bulk_own_falls_back_to_per_album_on_404(self):
        # An old server without POST /albums/own (404) makes the scan replay
        # the batch as per-album /albums/{id}/own posts.
        _music_tree(self.root, {"Portishead": ["Dummy (1994)", "Roseland (1998)"]})
        fake = _FakeClient(
            artists=[{"id": 1, "name": "Portishead"}],
            albums_by_id={1: [
                {"id": 10, "title": "Dummy", "year": 1994, "owned": 0},
                {"id": 11, "title": "Roseland", "year": 1998, "owned": 0},
            ]},
            bulk_own_unsupported=True,
        )
        with patch.object(cli, "client", return_value=fake):
            rc = cli._run_scan(self.root, dry_run=False)
        self.assertEqual(rc, 0)
        # One bulk attempt (404), then a per-album post for each matched album
        # (dirs scan in sorted order, so the per-album posts are deterministic).
        self.assertEqual(fake.posts.count("/albums/own"), 1)
        per_album = {p: payload for p, payload in fake.post_payloads
                     if p not in ("/albums/own", "/albums/files")
                     and not p.endswith("/files")}
        self.assertEqual(per_album, {
            "/albums/10/own": {"path": "Portishead/Dummy (1994)"},
            "/albums/11/own": {"path": "Portishead/Roseland (1998)"},
        })

    def test_dry_run_does_not_post(self):
        _music_tree(self.root, {"Portishead": ["Dummy (1994)"]})
        fake = _FakeClient(
            artists=[{"id": 1, "name": "Portishead"}],
            albums_by_id={1: [{"id": 10, "title": "Dummy", "year": 1994, "owned": 0}]},
        )
        with patch.object(cli, "client", return_value=fake):
            cli._run_scan(self.root, dry_run=True)
        self.assertEqual(fake.posts, [])

    def test_already_owned_with_matching_path_skips_own_write(self):
        _music_tree(self.root, {"Portishead": ["Dummy (1994)"]})
        fake = _FakeClient(
            artists=[{"id": 1, "name": "Portishead"}],
            albums_by_id={1: [{"id": 10, "title": "Dummy", "year": 1994,
                               "owned": 1, "path": "Portishead/Dummy (1994)"}]},
        )
        with patch.object(cli, "client", return_value=fake):
            cli._run_scan(self.root, dry_run=False)
        # No own write (already owned, path already correct), but the file
        # manifest is still recorded so a remote backend can list the album —
        # a full scan is how existing collections backfill their manifests.
        self.assertNotIn("/albums/own", fake.posts)
        self.assertEqual(fake.posts, ["/albums/files"])

    def test_already_owned_without_path_backfills(self):
        # Albums owned before path reporting existed get their location
        # backfilled by a full re-scan via the same own POST.
        _music_tree(self.root, {"Portishead": ["Dummy (1994)"]})
        fake = _FakeClient(
            artists=[{"id": 1, "name": "Portishead"}],
            albums_by_id={1: [{"id": 10, "title": "Dummy", "year": 1994, "owned": 1}]},
        )
        with patch.object(cli, "client", return_value=fake):
            cli._run_scan(self.root, dry_run=False)
        own = [p for p in fake.post_payloads if p[0] == "/albums/own"]
        self.assertEqual(own, [
            ("/albums/own",
             {"items": [{"album_id": 10, "path": "Portishead/Dummy (1994)"}]}),
        ])

    def test_already_owned_backfill_dry_run_does_not_post(self):
        _music_tree(self.root, {"Portishead": ["Dummy (1994)"]})
        fake = _FakeClient(
            artists=[{"id": 1, "name": "Portishead"}],
            albums_by_id={1: [{"id": 10, "title": "Dummy", "year": 1994, "owned": 1}]},
        )
        with patch.object(cli, "client", return_value=fake):
            cli._run_scan(self.root, dry_run=True)
        self.assertEqual(fake.posts, [])

    def test_artist_not_in_db_skipped_with_no_add(self):
        # --no-add-artists keeps the old lightweight behaviour: unknown
        # artists are skipped without any resolution attempt.
        _music_tree(self.root, {"Unknown Artist": ["Some Album (2000)"]})
        fake = _FakeClient(artists=[], albums_by_id={})
        with patch.object(cli, "client", return_value=fake):
            rc = cli._run_scan(self.root, dry_run=False, add_artists=False)
        self.assertEqual(rc, 0)
        self.assertEqual(fake.posts, [])

    def test_unresolvable_unknown_artist_not_added(self):
        # Default behaviour: try to add, but a name search with no hits
        # leaves the artist unadded (and no albums marked).
        _music_tree(self.root, {"Unknown Artist": ["Some Album (2000)"]})
        fake = _FakeClient(artists=[], albums_by_id={}, search=[])
        with patch.object(cli, "client", return_value=fake), \
             patch.object(cli, "_try_import_id3",
                          return_value=(None, None, None)):
            rc = cli._run_scan(self.root, dry_run=False)
        self.assertEqual(rc, 0)
        self.assertEqual(fake.added_payloads, [])
        self.assertEqual(fake.posts, [])

    def test_unknown_artist_resolved_added_and_marked_owned(self):
        # Default behaviour: an unknown artist is resolved via Discogs name
        # search, added the import-collection way, then its album marked owned.
        _music_tree(self.root, {"Boards of Canada": ["Geogaddi (2002)"]})
        fake = _FakeClient(
            artists=[],
            albums_by_id={
                2: [{"id": 22, "title": "Geogaddi", "year": 2002, "owned": 0}],
            },
            search=[{"name": "Boards of Canada", "discogs_id": 20, "thumb": None}],
            add_response={"artist_id": 2, "albums_synced": 1},
        )
        with patch.object(cli, "client", return_value=fake), \
             patch.object(cli, "_try_import_id3",
                          return_value=(None, None, None)):
            rc = cli._run_scan(self.root, dry_run=False)
        self.assertEqual(rc, 0)
        self.assertEqual(len(fake.added_payloads), 1)
        self.assertEqual(fake.added_payloads[0]["discogs_id"], 20)
        # Default monitor mode for scan-added artists is "all".
        self.assertEqual(fake.added_payloads[0]["monitor_mode"], "all")
        self.assertIn("/artists", fake.posts)
        self.assertIn("/albums/own", fake.posts)
        own = [p for p in fake.post_payloads if p[0] == "/albums/own"]
        self.assertEqual(
            own,
            [("/albums/own",
              {"items": [{"album_id": 22,
                          "path": "Boards of Canada/Geogaddi (2002)"}]})],
        )

    def test_dry_run_does_not_add_unknown_artist(self):
        _music_tree(self.root, {"Boards of Canada": ["Geogaddi (2002)"]})
        fake = _FakeClient(
            artists=[],
            albums_by_id={},
            search=[{"name": "Boards of Canada", "discogs_id": 20}],
        )
        with patch.object(cli, "client", return_value=fake), \
             patch.object(cli, "_try_import_id3",
                          return_value=(None, None, None)):
            rc = cli._run_scan(self.root, dry_run=True)
        self.assertEqual(rc, 0)
        self.assertEqual(fake.added_payloads, [])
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


class ScanResolveAndAddTest(unittest.TestCase):
    """The helper that resolves+adds a missing artist the import-collection
    way. Reuses the shared resolve/add helpers, so this mainly covers the
    name-search fallback, cross-ref dedup, and the dry-run placeholder."""

    def _ctx(self, client, *, dry_run=False, **caches):
        return cli._CollectionCtx(
            client=client, dry_run=dry_run, monitor_mode="none",
            monitored_by_discogs=caches.get("by_discogs", {}),
            monitored_by_mb=caches.get("by_mb", {}),
            monitored_by_deezer=caches.get("by_deezer", {}),
            monitored_by_name=caches.get("by_name", {}),
            monitored_lock=threading.Lock(), stats={},
            stats_lock=threading.Lock(), unmatched=[],
            unmatched_lock=threading.Lock(),
        )

    def test_name_search_fallback_when_no_tags(self):
        fake = _FakeClient(
            artists=[], albums_by_id={},
            search=[{"name": "Aphex Twin", "discogs_id": 5, "thumb": None}],
            add_response={"artist_id": 42, "albums_synced": 3},
        )
        ctx = self._ctx(fake)
        self.assertEqual(cli._scan_resolve_and_add(ctx, "Aphex Twin", []), [42])
        self.assertEqual(ctx.stats.get("artists_added"), 1)

    def test_a_name_searched_id_is_posted_as_a_guess(self):
        # The scan's one guessing path. Without `origins` the server records
        # this Discogs id 'supplied' — a name-search hit stored as a fact,
        # and indistinguishable from one an operator typed on the merge page.
        fake = _FakeClient(
            artists=[], albums_by_id={},
            search=[{"name": "Aphex Twin", "discogs_id": 5, "thumb": None}],
            add_response={"artist_id": 42, "albums_synced": 3},
        )
        cli._scan_resolve_and_add(self._ctx(fake), "Aphex Twin", [])
        self.assertEqual(fake.added_payloads[0]["origins"],
                         {"discogs_id": "name"})

    def test_a_tag_resolved_id_carries_no_origins_key(self):
        # Ids read off the files' own tags are facts, so the server's
        # 'supplied' default already describes them and the key is omitted.
        fake = _FakeClient(
            artists=[], albums_by_id={},
            add_response={"artist_id": 43, "albums_synced": 0},
        )
        fake.mb_artist = {"name": "Aphex Twin"}
        ctx = self._ctx(fake)
        with patch.object(cli, "fetch_mb_artist",
                          return_value={"name": "Aphex Twin"}):
            cli._scan_resolve_and_add(
                ctx, "Aphex Twin", ["f22cd7c5-c5e5-4b4e-8d4b-4b0e0e8f0d5e"])
        self.assertNotIn("origins", fake.added_payloads[0])

    def test_existing_cross_ref_reused_not_readded(self):
        rec = cli.ArtistRecord(artist_id=7, name="Aphex Twin", discogs_id=5)
        fake = _FakeClient(
            artists=[], albums_by_id={},
            search=[{"name": "Aphex Twin", "discogs_id": 5, "thumb": None}],
        )
        ctx = self._ctx(fake, by_discogs={5: rec})
        self.assertEqual(cli._scan_resolve_and_add(ctx, "Aphex Twin", []), [7])
        self.assertEqual(fake.added_payloads, [])  # dedup: no POST /artists

    def test_dry_run_returns_placeholder(self):
        fake = _FakeClient(
            artists=[], albums_by_id={},
            search=[{"name": "Aphex Twin", "discogs_id": 5}],
        )
        ctx = self._ctx(fake, dry_run=True)
        self.assertEqual(cli._scan_resolve_and_add(ctx, "Aphex Twin", []), [-1])
        self.assertEqual(fake.added_payloads, [])


class AlbumSignatureTest(unittest.TestCase):
    def test_none_without_audio(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            (d / "cover.jpg").write_bytes(b"\x00")
            self.assertIsNone(cli._album_signature(d))

    def test_changes_when_track_retagged(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            f = d / "01 track.mp3"
            f.write_bytes(b"\x00")
            before = cli._album_signature(d)
            # A re-tag grows the file (and bumps mtime); either moves the sig.
            f.write_bytes(b"\x00\x01\x02\x03")
            self.assertIsNotNone(before)
            self.assertNotEqual(before, cli._album_signature(d))

    def test_changes_when_track_added(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            (d / "01 track.mp3").write_bytes(b"\x00")
            before = cli._album_signature(d)
            (d / "02 track.mp3").write_bytes(b"\x00")
            self.assertNotEqual(before, cli._album_signature(d))


class IncrementalScanTest(unittest.TestCase):
    """The signature-cache fast path: a second --incremental run over an
    unchanged tree touches no API, a re-tag reprocesses just that album, and
    a no-match is never cached (retry-on-no-match)."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = Path(self._tmp.name)
        self._state_tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.state_file = Path(self._state_tmp.name) / "state.json"
        self._patch = patch.object(
            cli, "_scan_state_path", lambda music_root: self.state_file,
        )
        self._patch.start()

    def tearDown(self):
        self._patch.stop()
        self._tmp.cleanup()
        self._state_tmp.cleanup()

    def _fake(self, owned):
        return _FakeClient(
            artists=[{"id": 1, "name": "Portishead"}],
            albums_by_id={1: [{"id": 10, "title": "Dummy", "year": 1994,
                               "owned": owned}]},
        )

    def test_second_run_skips_unchanged(self):
        _music_tree(self.root, {"Portishead": ["Dummy (1994)"]})

        first = self._fake(owned=0)
        with patch.object(cli, "client", return_value=first):
            cli._run_scan(self.root, dry_run=False, incremental=True)
        # The match marks owned (during the scan) and flushes its file manifest
        # (at end of run).
        self.assertEqual(first.posts, ["/albums/own", "/albums/files"])
        self.assertTrue(self.state_file.exists())

        # Nothing changed on disk; the second run must not hit the API at all.
        second = self._fake(owned=0)
        with patch.object(cli, "client", return_value=second):
            cli._run_scan(self.root, dry_run=False, incremental=True)
        self.assertEqual(second.posts, [])

    def test_retag_reprocesses_only_that_album(self):
        _music_tree(self.root, {"Portishead": ["Dummy (1994)"]})
        first = self._fake(owned=0)
        with patch.object(cli, "client", return_value=first):
            cli._run_scan(self.root, dry_run=False, incremental=True)

        # Re-tag the track -> signature changes -> the album is reprocessed.
        (self.root / "Portishead" / "Dummy (1994)" / "01 track.mp3").write_bytes(
            b"\x00\x01\x02\x03",
        )
        second = self._fake(owned=0)
        with patch.object(cli, "client", return_value=second):
            cli._run_scan(self.root, dry_run=False, incremental=True)
        self.assertEqual(second.posts, ["/albums/own", "/albums/files"])

    def test_no_match_not_cached_and_retried(self):
        import json

        # Album folder the DB has no matching row for -> no match.
        _music_tree(self.root, {"Portishead": ["Nonesuch (1999)"]})
        fake = _FakeClient(
            artists=[{"id": 1, "name": "Portishead"}],
            albums_by_id={1: [{"id": 10, "title": "Dummy", "year": 1994,
                               "owned": 0}]},
        )
        with patch.object(cli, "client", return_value=fake):
            cli._run_scan(self.root, dry_run=False, incremental=True)
        # Retry-on-no-match: the unmatched dir is absent from the saved cache.
        with self.state_file.open() as f:
            saved = json.load(f)
        self.assertEqual(saved["albums"], {})

    def test_diagnose_prints_no_match_breakdown(self):
        import contextlib
        import io

        # Folder the DB has no comparable row for -> --diagnose classifies it
        # and prints the per-cause breakdown. "Nonesuch" has no similar title
        # in the discography, so it lands in "not-in-discography".
        _music_tree(self.root, {"Portishead": ["Nonesuch (1999)"]})
        fake = _FakeClient(
            artists=[{"id": 1, "name": "Portishead"}],
            albums_by_id={1: [{"id": 10, "title": "Dummy", "year": 1994,
                               "owned": 0}]},
        )
        out = io.StringIO()
        with patch.object(cli, "client", return_value=fake), \
                contextlib.redirect_stdout(out):
            rc = cli._run_scan(self.root, dry_run=False, diagnose=True)
        self.assertEqual(rc, 0)
        text = out.getvalue()
        self.assertIn("NO-MATCH DIAGNOSIS", text)
        self.assertIn("not-in-discography", text)
        self.assertIn("Nonesuch", text)

    def test_no_diagnose_omits_breakdown(self):
        import contextlib
        import io

        _music_tree(self.root, {"Portishead": ["Nonesuch (1999)"]})
        fake = _FakeClient(
            artists=[{"id": 1, "name": "Portishead"}],
            albums_by_id={1: [{"id": 10, "title": "Dummy", "year": 1994,
                               "owned": 0}]},
        )
        out = io.StringIO()
        with patch.object(cli, "client", return_value=fake), \
                contextlib.redirect_stdout(out):
            cli._run_scan(self.root, dry_run=False)
        self.assertNotIn("NO-MATCH DIAGNOSIS", out.getvalue())

    def test_failed_path_backfill_retried_next_run(self):
        import json

        # An already-owned album whose path-update POST fails must stay out
        # of the signature cache so the next incremental run retries it.
        _music_tree(self.root, {"Portishead": ["Dummy (1994)"]})
        fake = _FakeClient(
            artists=[{"id": 1, "name": "Portishead"}],
            albums_by_id={1: [{"id": 10, "title": "Dummy", "year": 1994,
                               "owned": 1}]},
            post_ok=False,
        )
        with patch.object(cli, "client", return_value=fake):
            cli._run_scan(self.root, dry_run=False, incremental=True)
        with self.state_file.open() as f:
            saved = json.load(f)
        self.assertEqual(saved["albums"], {})

    def test_dry_run_does_not_write_state(self):
        _music_tree(self.root, {"Portishead": ["Dummy (1994)"]})
        fake = self._fake(owned=0)
        with patch.object(cli, "client", return_value=fake):
            cli._run_scan(self.root, dry_run=True, incremental=True)
        self.assertFalse(self.state_file.exists())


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


class CacheHitForTagIdTest(unittest.TestCase):
    """_cache_hit_for_tag_id must reject numeric Discogs/Deezer id collisions
    (a numeric tag for one artist that equals a *different* artist's id in the
    other namespace) by name-validating the hit, while leaving globally-unique
    MB UUID hits unconditional."""

    def _ctx(self, *, mb=None, discogs=None, deezer=None):
        return types.SimpleNamespace(
            monitored_by_mb=mb or {},
            monitored_by_discogs=discogs or {},
            monitored_by_deezer=deezer or {},
        )

    def test_mb_uuid_hit_is_unconditional(self):
        uuid = "974781ac-0f7d-4922-a537-ac1f611ea247"
        rec = cli.ArtistRecord(artist_id=1, name="Savage", mb_id=uuid)
        ctx = self._ctx(mb={uuid: rec})
        # A UUID can't collide, so the name need not match the folder.
        self.assertIs(
            cli._cache_hit_for_tag_id(ctx, uuid, "Totally Different"), rec)

    def test_numeric_hit_when_name_matches(self):
        rec = cli.ArtistRecord(artist_id=2, name="Vini Vici", discogs_id=5119)
        ctx = self._ctx(discogs={5119: rec})
        self.assertIs(
            cli._cache_hit_for_tag_id(ctx, "5119", "Vini Vici"), rec)

    def test_numeric_collision_is_rejected(self):
        # 5119 is McCoy Tyner's Deezer id; the folder is an Armin collab whose
        # numeric tag happens to equal it. Must NOT bind to McCoy Tyner.
        rec = cli.ArtistRecord(artist_id=3, name="McCoy Tyner", deezer_id=5119)
        ctx = self._ctx(deezer={5119: rec})
        self.assertIsNone(cli._cache_hit_for_tag_id(
            ctx, "5119", "Armin van Buuren, Vini Vici, Alok"))

    def test_numeric_prefers_name_matching_namespace(self):
        # Same integer: wrong artist in Discogs, right one in Deezer.
        wrong = cli.ArtistRecord(artist_id=4, name="McCoy Tyner", discogs_id=42)
        right = cli.ArtistRecord(artist_id=5, name="Vini Vici", deezer_id=42)
        ctx = self._ctx(discogs={42: wrong}, deezer={42: right})
        self.assertIs(cli._cache_hit_for_tag_id(
            ctx, "42", "Armin van Buuren, Vini Vici"), right)

    def test_numeric_matches_collab_component(self):
        # Folder names the whole credit; a single-component match should hit.
        rec = cli.ArtistRecord(artist_id=6, name="Vini Vici", discogs_id=7)
        ctx = self._ctx(discogs={7: rec})
        self.assertIs(cli._cache_hit_for_tag_id(
            ctx, "7", "Armin van Buuren, Vini Vici, Alok"), rec)

    def test_no_hit_returns_none(self):
        ctx = self._ctx()
        self.assertIsNone(cli._cache_hit_for_tag_id(ctx, "999", "Whoever"))


class IsSkippableCollectionDirTest(unittest.TestCase):
    def test_known_buckets_are_skipped(self):
        for name in ("Various Artists", "VA", "Various", "Compilations",
                     "compilation", "#Compilations", "Non-Album",
                     "Verschillende artiesten", "  Compilations  "):
            self.assertTrue(cli._is_skippable_collection_dir(name), name)

    def test_real_artists_are_not_skipped(self):
        # Names that merely resemble a bucket must NOT be skipped.
        for name in ("Portishead", "Various Cruelties", "Compiler", "Non",
                     "Non-Album Hero"):
            self.assertFalse(cli._is_skippable_collection_dir(name), name)


class ScanSkipsCompilationTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def test_compilation_folder_skipped_before_binding(self):
        # A "Compilations" bucket folder must be skipped entirely, even though
        # a same-named artist row is monitored and its album would match —
        # otherwise every compilation reads back as not-in-discography.
        _music_tree(self.root, {"Compilations": ["Now Dance 2001 (2001)"]})
        fake = _FakeClient(
            artists=[{"id": 2, "name": "Compilations"}],
            albums_by_id={2: [
                {"id": 20, "title": "Now Dance 2001", "year": 2001, "owned": 0},
            ]},
        )
        with patch.object(cli, "client", return_value=fake):
            rc = cli._run_scan(self.root, dry_run=False)
        self.assertEqual(rc, 0)
        # Never BOUND to the same-named row: no own write, no album fetch for
        # artist 2. The folder is instead held as a local placeholder, which
        # is the whole point -- the album exists somewhere without the bucket
        # having captured a real artist's row.
        self.assertEqual([p for p, _ in fake.post_payloads],
                         ["/artists/local"])
        self.assertNotIn("/albums/own", fake.posts)

    def test_real_artist_alongside_compilation_still_matches(self):
        # The skip must not disturb a normal artist scanned in the same run.
        _music_tree(self.root, {
            "Compilations": ["Now Dance 2001 (2001)"],
            "Portishead": ["Dummy (1994)"],
        })
        fake = _FakeClient(
            artists=[{"id": 2, "name": "Compilations"},
                     {"id": 1, "name": "Portishead"}],
            albums_by_id={
                2: [{"id": 20, "title": "Now Dance 2001", "year": 2001, "owned": 0}],
                1: [{"id": 10, "title": "Dummy", "year": 1994, "owned": 0}],
            },
        )
        with patch.object(cli, "client", return_value=fake):
            rc = cli._run_scan(self.root, dry_run=False)
        self.assertEqual(rc, 0)
        own = [p for p in fake.post_payloads if p[0] == "/albums/own"]
        self.assertEqual(own, [
            ("/albums/own",
             {"items": [{"album_id": 10, "path": "Portishead/Dummy (1994)"}]}),
        ])


class TagIdentityOverrideTest(unittest.TestCase):
    """_scan_tag_identity_override: when a folder binds by name to a monitored
    row but its files' MB album-artist tag names a *different* MB artist, prefer
    the tag — rebind (to an existing row) or add the correct artist. Scoped to
    MB UUIDs; conservative everywhere else."""

    UUID_A = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"  # the wrong, bound row
    UUID_B = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"  # the correct, tagged artist

    def _ctx(self, client=None, *, dry_run=False, **caches):
        return cli._CollectionCtx(
            client=client, dry_run=dry_run, monitor_mode="none",
            monitored_by_discogs=caches.get("by_discogs", {}),
            monitored_by_mb=caches.get("by_mb", {}),
            monitored_by_deezer=caches.get("by_deezer", {}),
            monitored_by_name=caches.get("by_name", {}),
            monitored_lock=threading.Lock(), stats={},
            stats_lock=threading.Lock(), unmatched=[],
            unmatched_lock=threading.Lock(),
        )

    def test_tag_agrees_no_override(self):
        # Bound row's mb_id == the tag → no rebind, and no API call (the client
        # is None, so any fetch would raise).
        rec = cli.ArtistRecord(artist_id=1, name="Mísia", mb_id=self.UUID_A)
        ctx = self._ctx()
        self.assertIsNone(
            cli._scan_tag_identity_override(ctx, "Mísia", rec, [self.UUID_A]))
        self.assertNotIn("artists_rebound_by_tag", ctx.stats)

    def test_row_without_mb_id_no_override(self):
        rec = cli.ArtistRecord(artist_id=1, name="Mísia", discogs_id=99)
        ctx = self._ctx()
        self.assertIsNone(
            cli._scan_tag_identity_override(ctx, "Mísia", rec, [self.UUID_B]))

    def test_numeric_tag_ignored(self):
        # Numeric Discogs/Deezer tags are out of scope in v1 → no override.
        rec = cli.ArtistRecord(artist_id=1, name="Mísia", mb_id=self.UUID_A)
        ctx = self._ctx()
        self.assertIsNone(
            cli._scan_tag_identity_override(ctx, "Mísia", rec, ["123456"]))

    def test_va_uuid_ignored(self):
        rec = cli.ArtistRecord(artist_id=1, name="Mísia", mb_id=self.UUID_A)
        ctx = self._ctx()
        va = next(iter(cli._VA_MB_UUIDS))
        self.assertIsNone(
            cli._scan_tag_identity_override(ctx, "Mísia", rec, [va]))

    def test_rebind_to_existing_monitored_row(self):
        # The correct same-named artist is already monitored under UUID_B as a
        # different row → rebind to it via the cache, no POST /artists.
        wrong = cli.ArtistRecord(artist_id=1, name="Mísia", mb_id=self.UUID_A)
        right = cli.ArtistRecord(artist_id=2, name="Mísia", mb_id=self.UUID_B)
        fake = _FakeClient(artists=[], albums_by_id={})
        ctx = self._ctx(fake, by_mb={self.UUID_A: wrong, self.UUID_B: right})
        self.assertEqual(
            cli._scan_tag_identity_override(ctx, "Mísia", wrong, [self.UUID_B]),
            [2])
        self.assertEqual(fake.added_payloads, [])  # no add: pure rebind
        self.assertEqual(ctx.stats.get("artists_rebound_by_tag"), 1)

    def test_rebind_adds_missing_artist(self):
        # The correct artist isn't monitored at all (true Mode A) → resolve the
        # tag and add it, then bind there.
        wrong = cli.ArtistRecord(artist_id=1, name="Mísia", mb_id=self.UUID_A)
        fake = _FakeClient(
            artists=[], albums_by_id={},
            add_response={"artist_id": 77, "albums_synced": 5},
        )
        ctx = self._ctx(fake, by_mb={self.UUID_A: wrong})
        with patch.object(cli, "fetch_mb_artist",
                          return_value={"name": "Mísia"}):
            ids = cli._scan_tag_identity_override(
                ctx, "Mísia", wrong, [self.UUID_B])
        self.assertEqual(ids, [77])
        self.assertEqual(len(fake.added_payloads), 1)
        self.assertEqual(fake.added_payloads[0]["mb_id"], self.UUID_B)
        self.assertEqual(ctx.stats.get("artists_rebound_by_tag"), 1)

    def test_rebind_dry_run_returns_placeholder(self):
        wrong = cli.ArtistRecord(artist_id=1, name="Mísia", mb_id=self.UUID_A)
        fake = _FakeClient(artists=[], albums_by_id={})
        ctx = self._ctx(fake, dry_run=True, by_mb={self.UUID_A: wrong})
        with patch.object(cli, "fetch_mb_artist",
                          return_value={"name": "Mísia"}):
            ids = cli._scan_tag_identity_override(
                ctx, "Mísia", wrong, [self.UUID_B])
        self.assertEqual(ids, [-1])
        self.assertEqual(fake.added_payloads, [])  # dry-run: no POST

    def test_server_fusion_back_to_same_row_no_rebind(self):
        # The correct artist isn't monitored, so the override POSTs to add it —
        # but the server dedups by name-resolved cross-refs and returns the very
        # row we're escaping (rec.artist_id), "synced 0 albums". That's a no-op:
        # the override must NOT claim a rebind, so the album stays a visible
        # no-match rather than silently binding to the wrong row again.
        wrong = cli.ArtistRecord(artist_id=1, name="Mísia", mb_id=self.UUID_A)
        fake = _FakeClient(
            artists=[], albums_by_id={},
            add_response={"artist_id": 1, "albums_synced": 0},  # server fuses → id 1
        )
        ctx = self._ctx(fake, by_mb={self.UUID_A: wrong})
        with patch.object(cli, "fetch_mb_artist",
                          return_value={"name": "Mísia"}):
            ids = cli._scan_tag_identity_override(
                ctx, "Mísia", wrong, [self.UUID_B])
        self.assertIsNone(ids)
        self.assertNotIn("artists_rebound_by_tag", ctx.stats)

    def test_mistag_different_name_no_override(self):
        # The tag resolves to an unrelated artist (a beets mistag) → must NOT
        # drag the folder off its binding. Only same-named rebinds are allowed.
        wrong = cli.ArtistRecord(artist_id=1, name="Mísia", mb_id=self.UUID_A)
        fake = _FakeClient(artists=[], albums_by_id={})
        ctx = self._ctx(fake, by_mb={self.UUID_A: wrong})
        with patch.object(cli, "fetch_mb_artist",
                          return_value={"name": "Taylor Swift"}):
            ids = cli._scan_tag_identity_override(
                ctx, "Mísia", wrong, [self.UUID_B])
        self.assertIsNone(ids)
        self.assertEqual(fake.added_payloads, [])


class MarkOwnedMultiContributorTest(unittest.TestCase):
    """A collaboration folder resolves to several artist_ids; the release must
    be owned under every contributor that lists it, not just the first."""

    def _ctx(self, client):
        return cli._CollectionCtx(
            client=client, dry_run=False, monitor_mode="none",
            monitored_by_discogs={}, monitored_by_mb={}, monitored_by_deezer={},
            monitored_by_name={}, monitored_lock=threading.Lock(), stats={},
            stats_lock=threading.Lock(), unmatched=[],
            unmatched_lock=threading.Lock(),
        )

    def _dir(self, tmp, artist, album):
        d = Path(tmp) / artist / album
        d.mkdir(parents=True)
        (d / "01 track.mp3").write_bytes(b"\x00")
        return d

    def test_owned_under_every_contributor_that_lists_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = self._dir(tmp, "DJ Vadim, Sena Dagadu", "Work Hard (2015)")
            fake = _FakeClient(artists=[], albums_by_id={
                1: [{"id": 10, "title": "Work Hard", "year": 2015, "owned": 0}],
                2: [{"id": 20, "title": "Work Hard", "year": 2015, "owned": 0}],
            })
            ctx = self._ctx(fake)
            matched = cli._scan_mark_owned_for_dir(
                ctx, "DJ Vadim, Sena Dagadu", [d], [1, 2])
            self.assertEqual(matched, {d})
            own = [p for p in fake.post_payloads if p[0] == "/albums/own"]
            self.assertEqual(len(own), 1)  # one bulk POST
            self.assertEqual(
                {it["album_id"] for it in own[0][1]["items"]}, {10, 20})
            self.assertEqual(ctx.stats.get("albums_marked_owned"), 2)
            self.assertEqual(ctx.stats.get("albums_matched_via_title"), 1)  # per dir

    def test_only_owned_under_contributor_that_has_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = self._dir(tmp, "A, B", "Solo (2015)")
            fake = _FakeClient(artists=[], albums_by_id={
                1: [{"id": 10, "title": "Solo", "year": 2015, "owned": 0}],
                2: [{"id": 99, "title": "Other Thing", "year": 2000, "owned": 0}],
            })
            ctx = self._ctx(fake)
            matched = cli._scan_mark_owned_for_dir(ctx, "A, B", [d], [1, 2])
            self.assertEqual(matched, {d})
            own = [p for p in fake.post_payloads if p[0] == "/albums/own"]
            self.assertEqual({it["album_id"] for it in own[0][1]["items"]}, {10})
            self.assertNotIn("albums_not_matched", ctx.stats)  # folder matched

    def test_no_contributor_has_it_is_a_single_no_match(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = self._dir(tmp, "A, B", "Missing (2015)")
            fake = _FakeClient(artists=[], albums_by_id={
                1: [{"id": 10, "title": "Unrelated", "year": 2015, "owned": 0}],
                2: [{"id": 20, "title": "Also Unrelated", "year": 2000, "owned": 0}],
            })
            ctx = self._ctx(fake)
            matched = cli._scan_mark_owned_for_dir(ctx, "A, B", [d], [1, 2])
            self.assertEqual(matched, set())
            self.assertEqual(ctx.stats.get("albums_not_matched"), 1)
            self.assertEqual(
                [p for p in fake.post_payloads if p[0] == "/albums/own"], [])


class DegradedScanReportTest(unittest.TestCase):
    """A scan that hit transport failures produced INCOMPLETE results, and
    the only sign of it was one counter among twenty in the summary. The
    2026-07-29 scan lost 7 artist album-fetches to a 48s server outage and
    reported them as `empty-discography`; nothing said the run was degraded."""

    def test_a_clean_run_reports_nothing(self):
        self.assertEqual(cli._degraded_report({"albums_marked_owned": 5}), [])

    def test_no_failures_key_is_not_enough_to_trigger(self):
        # Counters that merely *mention* a failure mode but are zero.
        self.assertEqual(cli._degraded_report({"artists_failed": 0}), [])

    def test_a_failed_fetch_produces_a_banner(self):
        out = "\n".join(cli._degraded_report({"artists_failed": 7}))
        self.assertIn("DEGRADED SCAN", out)
        self.assertIn("7", out)
        self.assertIn("incremental cache", out)

    def test_named_failures_are_listed(self):
        out = "\n".join(cli._degraded_report(
            {"artists_failed": 2},
            {"artists_failed": ["818 (Antonio Vivaldi)", "1104 (Astrix)"]}))
        self.assertIn("818 (Antonio Vivaldi)", out)
        self.assertIn("1104 (Astrix)", out)

    def test_named_failures_are_capped(self):
        names = [f"{i} (Artist {i})" for i in range(50)]
        out = "\n".join(cli._degraded_report(
            {"artists_failed": 50}, {"artists_failed": names},
            max_named=20))
        self.assertIn("Artist 0", out)
        self.assertNotIn("Artist 30", out)
        self.assertIn("and 30 more", out)

    def test_every_failing_category_is_reported(self):
        out = "\n".join(cli._degraded_report({
            "artists_failed": 1, "albums_failed": 2,
            "album_xref_api_failures": 3, "scan_workers_failed": 4,
        }))
        for token in ("artists_failed", "albums_failed",
                      "album_xref_api_failures", "scan_workers_failed"):
            with self.subTest(token):
                self.assertIn(token, out)

    def test_the_most_serious_category_is_listed_first(self):
        lines = cli._degraded_report(
            {"album_xref_api_failures": 9, "scan_workers_failed": 1})
        body = "\n".join(lines)
        self.assertLess(body.index("scan_workers_failed"),
                        body.index("album_xref_api_failures"))

    def test_repeated_entries_collapse_with_a_count(self):
        # One artist can fail once per folder that resolved to it — artist
        # 818 (Antonio Vivaldi) failed 4 times in the 2026-07-29 scan. Four
        # identical lines is noise; "x4" is the information.
        out = "\n".join(cli._degraded_report(
            {"artists_failed": 4},
            {"artists_failed": ["818 (Vivaldi)"] * 3 + ["1104 (Astrix)"]}))
        self.assertIn("818 (Vivaldi)  x3", out)
        self.assertIn("1104 (Astrix)", out)
        self.assertNotIn("1104 (Astrix)  x", out)

    def test_no_line_exceeds_the_banner_width(self):
        # The explanatory text is long; unwrapped it ran off the box and the
        # banner stopped looking like a banner.
        lines = cli._degraded_report(
            {"albums_failed": 1, "scan_workers_failed": 1,
             "artists_failed": 1, "album_xref_api_failures": 1})
        for line in lines:
            with self.subTest(line=line):
                self.assertLessEqual(len(line), 60)

    def test_ownership_write_failures_say_the_album_stays_re_wantable(self):
        # This is the one that feeds the duplicate-download loop.
        out = "\n".join(cli._degraded_report({"albums_failed": 3}))
        self.assertIn("re-wantable", out)


class DegradedScanIntegrationTest(unittest.TestCase):
    """The banner has to actually reach the operator, and the exit code has
    to stay 0 — the operator runs `seekr scan` after every batch and a
    non-zero exit would break that chain."""

    def _ctx(self, client):
        return cli._CollectionCtx(
            client=client, dry_run=False, monitor_mode="none",
            monitored_by_discogs={}, monitored_by_mb={}, monitored_by_deezer={},
            monitored_by_name={}, monitored_lock=threading.Lock(), stats={},
            stats_lock=threading.Lock(), unmatched=[],
            unmatched_lock=threading.Lock(),
        )

    def test_a_failed_album_fetch_records_the_artist_by_name(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp) / "Astrix" / "Luminous (2025)"
            d.mkdir(parents=True)
            (d / "01 t.mp3").write_bytes(b"\x00")

            class _Failing(_FakeClient):
                def get(self, path, *, tolerate=(), **params):
                    if "/albums" in path and path.startswith("/artists/"):
                        return cli._RequestFailed(0, "connection refused")
                    return super().get(path, tolerate=tolerate, **params)

            fake = _Failing(artists=[], albums_by_id={})
            ctx = self._ctx(fake)
            cli._scan_mark_owned_for_dir(ctx, "Astrix", [d], [1104])

            self.assertEqual(ctx.stats.get("artists_failed"), 1)
            named = ctx.degraded_details.get("artists_failed", [])
            self.assertTrue(any("1104" in n and "Astrix" in n for n in named),
                            msg=repr(named))

    def test_run_scan_prints_the_banner_and_still_exits_zero(self):
        # The operator's explicit decision: a scan runs after every download
        # batch, so a non-zero exit would break that chain. Visibility comes
        # from the banner, not the exit code. Do not "improve" this into a
        # hard failure without asking.
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            root = Path(tmp)
            _music_tree(root, {"Astrix": ["Luminous (2025)"]})

            class _Failing(_FakeClient):
                def get(self, path, *, tolerate=(), **params):
                    if path.startswith("/artists/") and path.endswith("/albums"):
                        return cli._RequestFailed(0, "connection refused")
                    return super().get(path, tolerate=tolerate, **params)

            fake = _Failing(artists=[{"id": 1104, "name": "Astrix"}],
                            albums_by_id={})
            buf = io.StringIO()
            with patch.object(cli, "client", return_value=fake), \
                    contextlib.redirect_stdout(buf):
                rc = cli._run_scan(root, dry_run=False)

            self.assertEqual(rc, 0)
            out = buf.getvalue()
            self.assertIn("DEGRADED SCAN", out)
            self.assertIn("1104 (Astrix)", out)
            # ...and it is the LAST thing on screen, after the summary.
            self.assertGreater(out.index("DEGRADED SCAN"), out.index("SCAN SUMMARY"))

    def test_run_scan_prints_no_banner_when_clean(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            root = Path(tmp)
            _music_tree(root, {"Portishead": ["Dummy (1994)"]})
            fake = _FakeClient(
                artists=[{"id": 1, "name": "Portishead"}],
                albums_by_id={1: [{"id": 10, "title": "Dummy",
                                   "year": 1994, "owned": 0}]},
            )
            buf = io.StringIO()
            with patch.object(cli, "client", return_value=fake), \
                    contextlib.redirect_stdout(buf):
                rc = cli._run_scan(root, dry_run=False)
            self.assertEqual(rc, 0)
            self.assertNotIn("DEGRADED", buf.getvalue())

    def test_recorded_details_are_bounded(self):
        ctx = self._ctx(None)
        for i in range(500):
            cli._record_degraded(ctx, "artists_failed", f"{i} (A{i})")
        # Bounded so a total outage can't grow the list without limit.
        self.assertLessEqual(len(ctx.degraded_details["artists_failed"]),
                             cli._MAX_DEGRADED_DETAILS)


class GlobalIdTierEndToEndTest(unittest.TestCase):
    """The scan reaches a release filed under an artist the folder never
    bound to. Reproduces the production shape: a collaboration folder whose
    release the sync filed under ONE contributor, so every per-artist tier
    misses it while the files' tags carry an exact id for it."""

    RG = "84e0fefe-ab7e-414c-a7d1-707ef357f3a4"

    def _ctx(self, client):
        return cli._CollectionCtx(
            client=client, dry_run=False, monitor_mode="none",
            monitored_by_discogs={}, monitored_by_mb={}, monitored_by_deezer={},
            monitored_by_name={}, monitored_lock=threading.Lock(), stats={},
            stats_lock=threading.Lock(), unmatched=[],
            unmatched_lock=threading.Lock(),
        )

    def _dir(self, tmp, artist, album):
        d = Path(tmp) / artist / album
        d.mkdir(parents=True)
        (d / "01 track.mp3").write_bytes(b"\x00")
        return d

    def test_release_filed_under_another_artist_is_found_and_owned(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = self._dir(tmp, "Captain Hook, Freedom Fighters",
                          "Marshmallows (2016)")
            # Artist 1 is what the folder bound to; it does NOT hold the
            # release. Album 20 lives under artist 2 and is unowned.
            fake = _FakeClient(artists=[], albums_by_id={
                1: [{"id": 10, "title": "Something Else", "year": 2011,
                     "owned": 0}],
            })
            fake.by_source_id = [{"id": 20, "title": "Marshmallows",
                                  "year": 2016, "artist_id": 2, "owned": 0}]
            ctx = self._ctx(fake)
            with patch.object(cli, "_read_album_ids_from_file",
                              return_value=([self.RG], [])):
                matched = cli._scan_mark_owned_for_dir(
                    ctx, "Captain Hook, Freedom Fighters", [d], [1],
                    ID3=object(), ID3NoHeaderError=Exception)

            self.assertEqual(matched, {d})
            self.assertEqual(ctx.stats.get("albums_matched_via_global_id"), 1)
            self.assertNotIn("albums_not_matched", ctx.stats)
            own = [p for p in fake.post_payloads if p[0] == "/albums/own"]
            self.assertEqual(
                [it["album_id"] for it in own[0][1]["items"]], [20])

    def test_it_runs_only_after_every_per_artist_tier_has_failed(self):
        # A folder the bound artist DOES hold must never reach the global
        # lookup — it is the last tier and costs a round trip.
        with tempfile.TemporaryDirectory() as tmp:
            d = self._dir(tmp, "Solo Artist", "Marshmallows (2016)")
            fake = _FakeClient(artists=[], albums_by_id={
                1: [{"id": 10, "title": "Marshmallows", "year": 2016,
                     "owned": 0}],
            })
            fake.by_source_id = [{"id": 99, "title": "Marshmallows",
                                  "year": 2016, "artist_id": 7, "owned": 0}]
            ctx = self._ctx(fake)
            with patch.object(cli, "_read_album_ids_from_file",
                              return_value=([self.RG], [])):
                cli._scan_mark_owned_for_dir(
                    ctx, "Solo Artist", [d], [1],
                    ID3=object(), ID3NoHeaderError=Exception)
            self.assertNotIn("albums_matched_via_global_id", ctx.stats)
            own = [p for p in fake.post_payloads if p[0] == "/albums/own"]
            self.assertEqual(
                [it["album_id"] for it in own[0][1]["items"]], [10])

    def test_no_global_hit_is_still_a_no_match(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = self._dir(tmp, "A, B", "Missing (2015)")
            fake = _FakeClient(artists=[], albums_by_id={
                1: [{"id": 10, "title": "Unrelated", "year": 2015, "owned": 0}],
            })
            ctx = self._ctx(fake)
            with patch.object(cli, "_read_album_ids_from_file",
                              return_value=([self.RG], [])):
                matched = cli._scan_mark_owned_for_dir(
                    ctx, "A, B", [d], [1],
                    ID3=object(), ID3NoHeaderError=Exception)
            self.assertEqual(matched, set())
            self.assertEqual(ctx.stats.get("albums_not_matched"), 1)

    def test_a_duplicated_release_is_owned_on_every_row(self):
        # Owning only one of two contributor rows leaves the other unowned
        # and re-wantable — the §5a duplicate-row class this also closes.
        with tempfile.TemporaryDirectory() as tmp:
            d = self._dir(tmp, "A, B", "Marshmallows (2016)")
            fake = _FakeClient(artists=[], albums_by_id={1: []})
            fake.by_source_id = [
                {"id": 20, "title": "Marshmallows", "year": 2016,
                 "artist_id": 2, "owned": 0},
                {"id": 21, "title": "Marshmallows", "year": 2016,
                 "artist_id": 3, "owned": 0},
            ]
            ctx = self._ctx(fake)
            with patch.object(cli, "_read_album_ids_from_file",
                              return_value=([self.RG], [])):
                cli._scan_mark_owned_for_dir(
                    ctx, "A, B", [d], [1],
                    ID3=object(), ID3NoHeaderError=Exception)
            own = [p for p in fake.post_payloads if p[0] == "/albums/own"]
            self.assertEqual(
                {it["album_id"] for it in own[0][1]["items"]}, {20, 21})
            # ...and the per-dir counter is bumped once, not per row.
            self.assertEqual(ctx.stats.get("albums_matched_via_global_id"), 1)


class SameNamedArtistBindingTest(unittest.TestCase):
    """A folder name held by SEVERAL monitored rows must not bind to an
    arbitrary one. MusicBrainz genuinely has multiple artists of the same name,
    and the discovery importers mint a bare-MB twin alongside the established
    row, so the index routinely holds 2-3 rows for one name. The files' own
    artist-id tags say which one the folder belongs to; use them."""

    UUID_A = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
    UUID_B = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"

    def _ctx(self, **caches):
        return cli._CollectionCtx(
            client=None, dry_run=False, monitor_mode="none",
            monitored_by_discogs=caches.get("by_discogs", {}),
            monitored_by_mb=caches.get("by_mb", {}),
            monitored_by_deezer=caches.get("by_deezer", {}),
            monitored_by_name=caches.get("by_name", {}),
            monitored_lock=threading.Lock(), stats={},
            stats_lock=threading.Lock(), unmatched=[],
            unmatched_lock=threading.Lock(),
        )

    def test_deezer_tag_picks_the_twin_that_owns_the_catalogue(self):
        # The real shape: an established row carrying the Deezer cross-ref, and
        # a newer bare-MB twin of the same name. The files carry the numeric
        # Deezer artist id, which names the established row.
        established = cli.ArtistRecord(
            artist_id=3137, name="Culture Shock", deezer_id=410770)
        twin = cli.ArtistRecord(
            artist_id=16089, name="Culture Shock", mb_id=self.UUID_B)
        ctx = self._ctx(by_deezer={410770: established})
        self.assertEqual(
            cli._narrow_same_named_by_tags(
                ctx, "Culture Shock", [established, twin], ["410770"]),
            [established])
        self.assertEqual(ctx.stats.get("artists_same_named_narrowed_by_tag"), 1)

    def test_mb_tag_picks_the_named_twin(self):
        wrong = cli.ArtistRecord(artist_id=16732, name="Channel X",
                                 mb_id=self.UUID_A)
        right = cli.ArtistRecord(artist_id=16404, name="Channel X",
                                 mb_id=self.UUID_B)
        ctx = self._ctx(by_mb={self.UUID_A: wrong, self.UUID_B: right})
        self.assertEqual(
            cli._narrow_same_named_by_tags(
                ctx, "Channel X", [wrong, right], [self.UUID_B]),
            [right])

    def test_tags_naming_none_of_them_keeps_every_row(self):
        # No evidence either way: search BOTH rather than guess one. The album
        # matcher already owns under every artist that lists the release, so a
        # superset is safe where an arbitrary pick is silently wrong.
        a = cli.ArtistRecord(artist_id=1, name="Signs", mb_id=self.UUID_A)
        b = cli.ArtistRecord(artist_id=2, name="Signs", mb_id=self.UUID_B)
        ctx = self._ctx()
        self.assertEqual(
            cli._narrow_same_named_by_tags(ctx, "Signs", [a, b], ["999999"]),
            [a, b])
        self.assertEqual(ctx.stats.get("artists_same_named_ambiguous"), 1)

    def test_no_tags_keeps_every_row(self):
        a = cli.ArtistRecord(artist_id=1, name="Signs", mb_id=self.UUID_A)
        b = cli.ArtistRecord(artist_id=2, name="Signs", mb_id=self.UUID_B)
        ctx = self._ctx()
        self.assertEqual(
            cli._narrow_same_named_by_tags(ctx, "Signs", [a, b], []), [a, b])

    def test_single_row_is_returned_untouched(self):
        only = cli.ArtistRecord(artist_id=1, name="Portishead", deezer_id=7)
        ctx = self._ctx(by_deezer={7: only})
        self.assertEqual(
            cli._narrow_same_named_by_tags(ctx, "Portishead", [only], ["7"]),
            [only])
        # Not an ambiguity, so neither counter moves.
        self.assertEqual(ctx.stats, {})

    def test_tag_naming_a_differently_named_row_is_ignored(self):
        # A numeric tag can collide across the Discogs/Deezer id spaces. Only
        # rows already in the same-named set are eligible, so a collision onto
        # an unrelated artist can never drag the folder off its name.
        a = cli.ArtistRecord(artist_id=1, name="Signs", mb_id=self.UUID_A)
        b = cli.ArtistRecord(artist_id=2, name="Signs", mb_id=self.UUID_B)
        stranger = cli.ArtistRecord(artist_id=3, name="Someone Else",
                                    discogs_id=555)
        ctx = self._ctx(by_discogs={555: stranger})
        self.assertEqual(
            cli._narrow_same_named_by_tags(ctx, "Signs", [a, b], ["555"]),
            [a, b])


class SameNamedArtistScanTest(unittest.TestCase):
    """End-to-end: the album lives under the established twin, but the /artists
    list returns the bare twin last. Before the fix the last-wins name index
    bound the folder to the empty twin and the album was reported 'no match'."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def test_unique_name_reads_no_tags_when_not_adding_artists(self):
        # Narrowing is the only reason --no-add-artists needs artist tags, so a
        # name only one row holds must not pay an ID3 parse per artist dir.
        _music_tree(self.root, {"Portishead": ["Dummy (1994)"]})
        fake = _FakeClient(
            artists=[{"id": 1, "name": "Portishead"}],
            albums_by_id={1: [{"id": 10, "title": "Dummy", "year": 1994,
                               "owned": 0}]},
        )
        with patch.object(cli, "client", return_value=fake), \
             patch.object(cli, "_try_import_id3",
                          return_value=(_StubID3, Exception, None)), \
             patch.object(cli, "_read_album_ids_from_file",
                          return_value=([], [])), \
             patch.object(cli, "_read_artist_dir_tag_ids",
                          return_value=[]) as tags:
            cli._run_scan(self.root, dry_run=False, add_artists=False)
        tags.assert_not_called()

    def test_twinned_name_reads_tags_even_when_not_adding_artists(self):
        _music_tree(self.root, {"Culture Shock": ["Holiday (2015)"]})
        fake = _FakeClient(
            artists=[
                {"id": 3137, "name": "Culture Shock", "deezer_id": 410770},
                {"id": 16089, "name": "Culture Shock",
                 "mb_id": "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"},
            ],
            albums_by_id={
                3137: [{"id": 100, "title": "Holiday", "year": 2015,
                        "owned": 0}],
                16089: [],
            },
        )
        with patch.object(cli, "client", return_value=fake), \
             patch.object(cli, "_try_import_id3",
                          return_value=(_StubID3, Exception, None)), \
             patch.object(cli, "_read_album_ids_from_file",
                          return_value=([], [])), \
             patch.object(cli, "_read_artist_dir_tag_ids",
                          return_value=["410770"]) as tags:
            cli._run_scan(self.root, dry_run=False, add_artists=False)
        tags.assert_called_once()
        own = [pl for p, pl in fake.post_payloads if p == "/albums/own"]
        self.assertEqual(own[0]["items"][0]["album_id"], 100)

    def test_album_owned_under_the_twin_the_tags_name(self):
        _music_tree(self.root, {"Culture Shock": ["Holiday (2015)"]})
        fake = _FakeClient(
            artists=[
                {"id": 3137, "name": "Culture Shock", "deezer_id": 410770},
                # Written last → wins the last-wins index today.
                {"id": 16089, "name": "Culture Shock",
                 "mb_id": "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"},
            ],
            albums_by_id={
                3137: [{"id": 100, "title": "Holiday", "year": 2015,
                        "owned": 0}],
                16089: [],
            },
        )
        with patch.object(cli, "client", return_value=fake), \
             patch.object(cli, "_try_import_id3",
                          return_value=(_StubID3, Exception, None)), \
             patch.object(cli, "_read_artist_dir_tag_ids",
                          return_value=["410770"]), \
             patch.object(cli, "_read_album_ids_from_file",
                          return_value=([], [])):
            rc = cli._run_scan(self.root, dry_run=False)
        self.assertEqual(rc, 0)
        own = [pl for p, pl in fake.post_payloads if p == "/albums/own"]
        self.assertEqual(
            own, [{"items": [{"album_id": 100,
                              "path": "Culture Shock/Holiday (2015)"}]}])


class AddTimeoutRecoveryTest(unittest.TestCase):
    """A POST /artists that times out client-side is not a failed add.

    The server adds and initial-syncs inline, inserting the row BEFORE the
    long sync, and POST is never retried (re-sending it would double-add). So
    a read timeout leaves the row written, the CLI told nothing, and the whole
    folder unowned -- production, 2026-08-05: the add ran 771s against a 300s
    timeout, `artists_api_failures=1` flew a DEGRADED banner, and row 18912
    exists with 486 albums.

    The recovery asks the server what it now holds and decides on the
    CROSS-REFERENCE, never on the name: two artists may legitimately share a
    name, and adopting a same-named row would bind the folder to the wrong
    artist -- the exact defect this project exists to remove.
    """

    def _ctx(self, client, **caches):
        return cli._CollectionCtx(
            client=client, dry_run=False, monitor_mode="none",
            monitored_by_discogs=caches.get("by_discogs", {}),
            monitored_by_mb=caches.get("by_mb", {}),
            monitored_by_deezer=caches.get("by_deezer", {}),
            monitored_by_name=caches.get("by_name", {}),
            monitored_lock=threading.Lock(), stats={},
            stats_lock=threading.Lock(), unmatched=[],
            unmatched_lock=threading.Lock(),
        )

    def _resolved(self):
        return cli.ResolvedArtist(
            source="discogs", source_artist_id="20", name="Lee Perry",
            discogs_id=20,
        )

    def _timing_out(self, artists):
        """A client whose POST /artists times out the way requests does --
        _RequestFailed(0, ...) -- and whose GET reflects the server state."""
        fake = _FakeClient(artists=artists, albums_by_id={}, post_ok=False)
        fake._post_ok = False

        def post(path, payload=None, *, tolerate=()):
            fake.posts.append(path)
            if path == "/artists":
                fake.added_payloads.append(payload)
                return cli._RequestFailed(
                    0, "HTTPConnectionPool(host='100.64.10.10', port=8001): "
                       "Read timed out. (read timeout=300)")
            return {"status": "ok"}

        fake.post = post
        return fake

    def test_a_timed_out_add_that_landed_is_adopted(self):
        fake = self._timing_out(
            [{"id": 18912, "name": "Lee Perry", "discogs_id": 20}])
        ctx = self._ctx(fake)
        self.assertEqual(cli._add_resolved_artist(ctx, self._resolved()), 18912)
        self.assertEqual(ctx.stats.get("artists_add_recovered"), 1)
        self.assertIsNone(ctx.stats.get("artists_api_failures"))

    def test_an_adopted_row_is_registered_so_the_folder_can_be_owned(self):
        """The point of the fix: without the id in the cache the whole
        directory is skipped and its albums stay unowned."""
        fake = self._timing_out(
            [{"id": 18912, "name": "Lee Perry", "discogs_id": 20}])
        ctx = self._ctx(fake)
        cli._add_resolved_artist(ctx, self._resolved())
        self.assertEqual(ctx.monitored_by_discogs[20].artist_id, 18912)

    def test_a_timed_out_add_that_did_NOT_land_still_fails(self):
        fake = self._timing_out([])
        ctx = self._ctx(fake)
        self.assertIsNone(cli._add_resolved_artist(ctx, self._resolved()))
        self.assertEqual(ctx.stats.get("artists_api_failures"), 1)
        self.assertIsNone(ctx.stats.get("artists_add_recovered"))

    def test_a_same_named_row_with_OTHER_ids_is_never_adopted(self):
        """The row the server returns shares the name and is a different
        artist. Adopting it would own this folder's albums under a namesake."""
        fake = self._timing_out(
            [{"id": 777, "name": "Lee Perry", "discogs_id": 99,
              "mb_id": "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"}])
        ctx = self._ctx(fake)
        self.assertIsNone(cli._add_resolved_artist(ctx, self._resolved()))
        self.assertEqual(ctx.stats.get("artists_api_failures"), 1)

    def test_a_permanent_rejection_is_not_probed(self):
        """A 4xx means the server decided, not that it was interrupted. Asking
        again would turn every rejection into an extra request."""
        fake = _FakeClient(artists=[], albums_by_id={})

        def post(path, payload=None, *, tolerate=()):
            fake.posts.append(path)
            return cli._RequestFailed(422, "unprocessable")

        fake.post = post
        gets = []
        real_get = fake.get
        fake.get = lambda p, **kw: (gets.append(p), real_get(p, **kw))[1]
        ctx = self._ctx(fake)
        self.assertIsNone(cli._add_resolved_artist(ctx, self._resolved()))
        self.assertEqual(gets, [])
        self.assertEqual(ctx.stats.get("artists_add_rejected"), 1)

    def test_a_failing_recovery_lookup_degrades_to_todays_behaviour(self):
        """The server being down is the likeliest reason the POST timed out,
        so the probe must not raise on top of it."""
        fake = self._timing_out(cli._RequestFailed(503, "down"))
        ctx = self._ctx(fake)
        self.assertIsNone(cli._add_resolved_artist(ctx, self._resolved()))
        self.assertEqual(ctx.stats.get("artists_api_failures"), 1)


class ScanReferenceSetTest(unittest.TestCase):
    """A3's evidence must reach the gate from the SCAN path too.

    `seekr scan` adds artists through _scan_resolve_and_add, and only
    _process_collection_artist (import-collection) ever built a reference set.
    So with SEEKR_PROVE_IDENTITY on, every scan-added artist reached
    prove_identity empty-handed: both cross-references refused with "no
    reference set", and the anchor door -- guarded on a non-empty reference
    set -- never examined the Discogs name-search guess it was created under.
    Measured on the 2026-08-05 production scan: 63 artists added that way, ~23
    of them on a bare name search.

    These tests assert on the POST /artists payload, because that is the only
    place the evidence can still be lost.
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def _ctx(self, client, *, dry_run=False, **caches):
        return cli._CollectionCtx(
            client=client, dry_run=dry_run, monitor_mode="none",
            monitored_by_discogs=caches.get("by_discogs", {}),
            monitored_by_mb=caches.get("by_mb", {}),
            monitored_by_deezer=caches.get("by_deezer", {}),
            monitored_by_name=caches.get("by_name", {}),
            monitored_lock=threading.Lock(), stats={},
            stats_lock=threading.Lock(), unmatched=[],
            unmatched_lock=threading.Lock(),
        )

    def test_album_meta_from_dir_reads_the_title_year_and_release_keys(self):
        d = self.root / "Dummy (1994)"
        d.mkdir(parents=True)
        (d / "01 track.mp3").write_bytes(b"\x00")
        # `_album_meta_from_dir` reads all six answers from ONE open via
        # `_read_file_tags`, so that is the seam now; the five per-answer
        # readers still exist and are still what it agrees with.
        with patch.object(cli, "_read_file_tags",
                          return_value=cli._FileTags(
                              release_keys={"isrc": "GBAAA0000001",
                                            "barcode": "042282539229"})):
            meta = cli._album_meta_from_dir(d, None, None, None)
        self.assertEqual((meta.title, meta.year), ("Dummy", 1994))
        self.assertEqual(meta.isrc, "GBAAA0000001")
        self.assertEqual(meta.barcode, "042282539229")
        self.assertEqual(meta.path, str(d))

    def test_album_meta_from_dir_is_none_without_audio(self):
        d = self.root / "Sleeve scans"
        d.mkdir(parents=True)
        (d / "front.jpg").write_bytes(b"\xff\xd8\xff")
        self.assertIsNone(cli._album_meta_from_dir(d, None, None, None))

    def test_the_reference_set_carries_every_album_dir(self):
        _music_tree(self.root, {"Videoclub": ["Euphories (2022)",
                                              "Amour plastique (2018)"]})
        dirs = sorted((self.root / "Videoclub").iterdir())
        with patch.object(cli, "_read_file_tags",
                          side_effect=lambda p, *a, **k: cli._FileTags(
                              release_keys={"isrc": "FR" + p.parent.name[:4]})):
            ref = cli._scan_reference_set(dirs, _StubID3, Exception, None)
        self.assertEqual(ref["origin"], "files")
        self.assertEqual(
            sorted(r["title"] for r in ref["releases"]),
            ["Amour plastique", "Euphories"])

    def test_no_reference_set_without_a_tag_reader(self):
        """Nothing to read means nothing to send -- and it must not cost a
        filesystem walk per artist directory to discover that."""
        _music_tree(self.root, {"Videoclub": ["Euphories (2022)"]})
        dirs = sorted((self.root / "Videoclub").iterdir())
        self.assertIsNone(cli._scan_reference_set(dirs, None, None, None))

    def test_scan_resolve_and_add_posts_the_reference_set(self):
        ref = {"version": 1, "origin": "files",
               "releases": [{"title": "Euphories", "isrc": "FRX000000001"}]}
        fake = _FakeClient(
            artists=[], albums_by_id={},
            search=[{"name": "Videoclub", "discogs_id": 5, "thumb": None}],
            add_response={"artist_id": 42, "albums_synced": 3},
        )
        cli._scan_resolve_and_add(self._ctx(fake), "Videoclub", [],
                                  make_reference_set=lambda: ref)
        self.assertEqual(fake.added_payloads[0]["reference_set"], ref)

    def test_the_reference_set_is_not_built_when_nothing_is_added(self):
        """The build reads tags off every album dir, so it must be paid only
        by an add. A folder whose artist is already monitored dedups against
        the cross-ref cache without a POST."""
        calls = []
        rec = cli.ArtistRecord(artist_id=7, name="Videoclub", discogs_id=5)
        fake = _FakeClient(
            artists=[], albums_by_id={},
            search=[{"name": "Videoclub", "discogs_id": 5, "thumb": None}],
        )
        ctx = self._ctx(fake, by_discogs={5: rec})

        def _build():
            calls.append(1)
            return {"version": 1, "origin": "files", "releases": []}

        cli._scan_resolve_and_add(ctx, "Videoclub", [],
                                  make_reference_set=_build)
        self.assertEqual(fake.added_payloads, [])
        self.assertEqual(calls, [])

    # -- P0.6's lead rule (item 9). A row credited on a release but not FIRST
    # is a participant, not the subject: identity anchors on the credit's
    # first entry, so a release the row does not lead is evidence about
    # whoever does lead it. Measured cost of getting this wrong: 11 of 553
    # applied corrections wrote another artist's id (C141), and non-lead
    # reference sets account for 69.4% of all defended overturns (C145).

    def _ref(self, *releases):
        return {"version": 1, "origin": "files", "releases": list(releases)}

    def test_a_single_artist_credit_is_kept_whoever_asks(self):
        """No `credited_artist_ids` means a one-name credit -- there is no
        lead question to answer, so the release stands."""
        ref = self._ref({"title": "Solo", "artist_id": "mb-a"})
        who = cli.ResolvedArtist(source="musicbrainz", source_artist_id="mb-b",
                                 name="Someone Else", mb_id="mb-b")
        got = cli._reference_set_for_lead(ref, who)
        self.assertEqual([r["title"] for r in got["releases"]], ["Solo"])

    def test_a_collaboration_is_kept_for_the_artist_that_leads_it(self):
        ref = self._ref({"title": "Together", "artist_id": "mb-lead",
                         "credited_artist_ids": ["mb-lead", "mb-guest"]})
        lead = cli.ResolvedArtist(source="musicbrainz",
                                  source_artist_id="mb-lead",
                                  name="The Lead", mb_id="mb-lead")
        got = cli._reference_set_for_lead(ref, lead)
        self.assertEqual([r["title"] for r in got["releases"]], ["Together"])

    def test_a_collaboration_is_dropped_for_a_guest(self):
        """The RWBY case: Casey Lee Williams proved from Jeff Williams'
        soundtracks, and took his Deezer id (C141)."""
        ref = self._ref({"title": "Together", "artist_id": "mb-lead",
                         "credited_artist_ids": ["mb-lead", "mb-guest"]})
        guest = cli.ResolvedArtist(source="musicbrainz",
                                   source_artist_id="mb-guest",
                                   name="The Guest", mb_id="mb-guest")
        self.assertIsNone(cli._reference_set_for_lead(ref, guest))

    def test_a_guest_keeps_the_releases_it_does_lead(self):
        """The 24 of 131 that still prove: a guest elsewhere is a lead here."""
        ref = self._ref(
            {"title": "Their Record", "artist_id": "mb-lead",
             "credited_artist_ids": ["mb-lead", "mb-guest"]},
            {"title": "My Record", "artist_id": "mb-guest"},
        )
        guest = cli.ResolvedArtist(source="musicbrainz",
                                   source_artist_id="mb-guest",
                                   name="The Guest", mb_id="mb-guest")
        got = cli._reference_set_for_lead(ref, guest)
        self.assertEqual([r["title"] for r in got["releases"]], ["My Record"])

    def test_the_lead_is_matched_on_any_id_the_row_holds(self):
        """A tag MBID can resolve to a Discogs-anchored row, so
        source_artist_id is not the only place the credit's id can live."""
        ref = self._ref({"title": "Together", "artist_id": "mb-lead",
                         "credited_artist_ids": ["mb-lead", "mb-guest"]})
        lead = cli.ResolvedArtist(source="discogs", source_artist_id="99",
                                  name="The Lead", discogs_id=99,
                                  mb_id="mb-lead")
        got = cli._reference_set_for_lead(ref, lead)
        self.assertEqual([r["title"] for r in got["releases"]], ["Together"])

    def test_the_shared_reference_set_is_never_mutated(self):
        """_add_resolved_list builds ONCE and hands the same object to every
        artist a collaboration folder resolves to. Filtering in place would
        make the first artist's verdict decide everyone else's."""
        ref = self._ref(
            {"title": "Together", "artist_id": "mb-lead",
             "credited_artist_ids": ["mb-lead", "mb-guest"]},
            {"title": "Solo", "artist_id": "mb-lead"},
        )
        before = copy.deepcopy(ref)
        guest = cli.ResolvedArtist(source="musicbrainz",
                                   source_artist_id="mb-guest",
                                   name="The Guest", mb_id="mb-guest")
        cli._reference_set_for_lead(ref, guest)
        self.assertEqual(ref, before)

    def test_add_resolved_list_gives_the_guest_no_evidence(self):
        """End to end, at the level the defect was observed: one folder, two
        artists, and only the lead is identified from it."""
        ref = self._ref({"title": "Together", "artist_id": "mb-lead",
                         "credited_artist_ids": ["mb-lead", "mb-guest"]})
        fake = _FakeClient(artists=[], albums_by_id={}, search=[],
                           add_response={"artist_id": 42, "albums_synced": 1})
        ctx = self._ctx(fake)
        cli._add_resolved_list(
            ctx,
            [cli.ResolvedArtist(source="musicbrainz",
                                source_artist_id="mb-lead",
                                name="The Lead", mb_id="mb-lead"),
             cli.ResolvedArtist(source="musicbrainz",
                                source_artist_id="mb-guest",
                                name="The Guest", mb_id="mb-guest")],
            make_reference_set=lambda: ref)
        payloads = {p["name"]: p for p in fake.added_payloads}
        self.assertEqual(payloads["The Lead"]["reference_set"], ref)
        self.assertNotIn("reference_set", payloads["The Guest"])
        self.assertEqual(ctx.stats.get("artists_added_non_lead_credit"), 1)

    def test_run_scan_add_carries_the_folders_reference_set(self):
        """End to end: the production defect, at the level it was observed."""
        _music_tree(self.root, {"Boards of Canada": ["Geogaddi (2002)"]})
        fake = _FakeClient(
            artists=[], albums_by_id={2: []},
            search=[{"name": "Boards of Canada", "discogs_id": 20,
                     "thumb": None}],
            add_response={"artist_id": 2, "albums_synced": 1},
        )
        with patch.object(cli, "client", return_value=fake), \
             patch.object(cli, "_try_import_id3",
                          return_value=(_StubID3, Exception, None)), \
             patch.object(cli, "_read_file_tags",
                          return_value=cli._FileTags(
                              release_keys={"isrc": "GBAAA0000001",
                                            "label": "Warp"})):
            cli._run_scan(self.root, dry_run=False)
        releases = fake.added_payloads[0]["reference_set"]["releases"]
        self.assertEqual(len(releases), 1)
        self.assertEqual(releases[0]["title"], "Geogaddi")
        self.assertEqual(releases[0]["isrc"], "GBAAA0000001")

    def test_reusing_a_monitored_row_is_counted(self):
        """The scan's silent path. `_resolve_or_add_for_album` bumps
        artists_already_monitored on exactly this branch and
        `_add_resolved_list` bumped nothing, so a name search that landed on a
        row the scan already holds left no trace at all.

        That gap produced a wrong number in the spec: 41 fallbacks minus 18
        failures was read as 23 rows created from a name search, and the
        production DB has 4. The other 19 came through here."""
        rec = cli.ArtistRecord(artist_id=7, name="Videoclub", discogs_id=5)
        fake = _FakeClient(
            artists=[], albums_by_id={},
            search=[{"name": "Videoclub", "discogs_id": 5, "thumb": None}],
        )
        ctx = self._ctx(fake, by_discogs={5: rec})
        self.assertEqual(cli._scan_resolve_and_add(ctx, "Videoclub", []), [7])
        self.assertEqual(fake.added_payloads, [])
        self.assertEqual(ctx.stats.get("artists_already_monitored"), 1)

    def test_the_summary_decomposes_adds_by_whether_evidence_was_sent(self):
        """`Artists Added` alone cannot say whether the gate got anything to
        work with, and the CLI never sees the server's verdict. These two
        counters must sum to the adds, so a production scan reports its own
        evidence coverage."""
        fake = _FakeClient(
            artists=[], albums_by_id={},
            search=[{"name": "Videoclub", "discogs_id": 5, "thumb": None}],
            add_response={"artist_id": 42, "albums_synced": 3},
        )
        ctx = self._ctx(fake)
        cli._scan_resolve_and_add(
            ctx, "Videoclub", [],
            make_reference_set=lambda: {
                "version": 1, "origin": "files",
                "releases": [{"title": "Euphories", "isrc": "FRX000000001"}]})
        self.assertEqual(ctx.stats.get("artists_added_with_reference_set"), 1)

        bare = _FakeClient(
            artists=[], albums_by_id={},
            search=[{"name": "Nobody", "discogs_id": 6, "thumb": None}],
            add_response={"artist_id": 43, "albums_synced": 0},
        )
        ctx2 = self._ctx(bare)
        cli._scan_resolve_and_add(
            ctx2, "Nobody", [],
            make_reference_set=lambda: {"version": 1, "origin": "files",
                                        "releases": []})
        self.assertEqual(ctx2.stats.get("artists_added_without_evidence"), 1)
        self.assertIsNone(ctx2.stats.get("artists_added_with_reference_set"))

    def test_a_tag_rebind_add_carries_the_reference_set(self):
        """The scan's second add path: Mode-A rebinds a folder whose files
        name a different MB artist than the row that captured it by name."""
        ref = {"version": 1, "origin": "files",
               "releases": [{"title": "Dummy", "isrc": "GBAAA0000001"}]}
        mb_tag = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
        rec = cli.ArtistRecord(
            artist_id=7, name="Nico",
            mb_id="bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb")
        fake = _FakeClient(
            artists=[], albums_by_id={},
            add_response={"artist_id": 8, "albums_synced": 2},
        )
        ctx = self._ctx(fake)
        with patch.object(cli, "fetch_mb_artist", return_value={"name": "Nico"}):
            out = cli._scan_tag_identity_override(
                ctx, "Nico", rec, [mb_tag],
                make_reference_set=lambda: ref)
        self.assertEqual(out, [8])
        self.assertEqual(fake.added_payloads[0]["reference_set"], ref)


if __name__ == "__main__":
    unittest.main()


class ScanDropsEmptyArtistTest(unittest.TestCase):
    """C70: the scan is a guesser, so it asks the server to drop a row whose
    sync found no releases at all.

    Measured on the 2026-08-05 production run: of the 64 artists it created,
    17 hold zero albums with `synced_at` stamped -- and the other 18,188 rows
    in the database hold none, because `drop_if_empty`'s only callers were the
    importers. A stamped `synced_at` then puts the shell permanently outside
    --skip-synced-within, so nothing ever revisits it.

    The verdict is NOT a failure. It must not reach `artists_api_failures`,
    which flies the DEGRADED banner over a run that did exactly the right
    thing -- the same mistake C63 produced from a timeout.
    """

    def _ctx(self, client):
        return cli._CollectionCtx(
            client=client, dry_run=False, monitor_mode="none",
            monitored_by_discogs={}, monitored_by_mb={},
            monitored_by_deezer={}, monitored_by_name={},
            monitored_lock=threading.Lock(), stats={},
            stats_lock=threading.Lock(), unmatched=[],
            unmatched_lock=threading.Lock(),
        )

    def _resolved(self):
        return cli.ResolvedArtist(
            source="discogs", source_artist_id="20", name="Galadriel",
            discogs_id=20,
        )

    def _empty_verdict_client(self):
        return _FakeClient(
            artists=[], albums_by_id={},
            add_response={"status": "empty", "artist_id": None,
                          "albums_synced": 0, "tracks_fetched": 0},
        )

    def test_the_scan_asks_the_server_to_drop_an_empty_artist(self):
        client = _FakeClient(artists=[], albums_by_id={})
        ctx = self._ctx(client)
        cli._add_resolved_artist(ctx, self._resolved())
        self.assertIs(client.added_payloads[0]["drop_if_empty"], True)

    def test_an_empty_verdict_yields_no_artist_id(self):
        ctx = self._ctx(self._empty_verdict_client())
        self.assertIsNone(cli._add_resolved_artist(ctx, self._resolved()))

    def test_an_empty_verdict_is_not_counted_as_an_add(self):
        ctx = self._ctx(self._empty_verdict_client())
        cli._add_resolved_artist(ctx, self._resolved())
        self.assertEqual(ctx.stats.get("artists_added", 0), 0)

    def test_an_empty_verdict_is_counted_on_its_own(self):
        ctx = self._ctx(self._empty_verdict_client())
        cli._add_resolved_artist(ctx, self._resolved())
        self.assertEqual(ctx.stats.get("artists_dropped_empty", 0), 1)

    def test_an_empty_verdict_is_not_an_api_failure(self):
        """It must not fly DEGRADED: nothing failed."""
        ctx = self._ctx(self._empty_verdict_client())
        cli._add_resolved_artist(ctx, self._resolved())
        self.assertEqual(ctx.stats.get("artists_api_failures", 0), 0)
        self.assertEqual(ctx.stats.get("artists_add_rejected", 0), 0)

    def test_a_dropped_artist_is_not_registered_in_the_monitored_cache(self):
        """A later folder must not dedup against a row that does not exist."""
        ctx = self._ctx(self._empty_verdict_client())
        cli._add_resolved_artist(ctx, self._resolved())
        self.assertEqual(ctx.monitored_by_discogs, {})
        self.assertEqual(ctx.monitored_by_name, {})

    def test_the_drop_counter_is_not_a_degraded_counter(self):
        """A dropped shell is the guard working, not an incomplete run. C63
        is the precedent: a counter that meant 'nothing broke' flew a DEGRADED
        banner and cost a session chasing a transport failure that was really
        a successful add."""
        degraded = {k for k, _, _ in cli._DEGRADED_COUNTERS}
        self.assertNotIn("artists_dropped_empty", degraded)

    def test_the_drop_counter_reaches_the_scan_summary(self):
        """_run_scan prints every bumped key of a bare defaultdict, so a new
        counter surfaces without being registered anywhere -- pinned because
        an unprinted counter is invisible for a whole production run."""
        ctx = self._ctx(self._empty_verdict_client())
        cli._add_resolved_artist(ctx, self._resolved())
        printed = {k.replace("_", " ").title() for k in ctx.stats}
        self.assertIn("Artists Dropped Empty", printed)


class BlockedFolderScanTest(unittest.TestCase):
    """A bucket folder used to be dropped whole. It is now held as a local
    placeholder so the albums under it have somewhere to live."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def test_a_bucket_folder_becomes_a_local_placeholder(self):
        _music_tree(self.root, {"Various Artists": ["Now 42 (2001)"]})
        fake = _FakeClient(artists=[], albums_by_id={})
        with patch.object(cli, "client", return_value=fake):
            rc = cli._run_scan(self.root, dry_run=False)
        self.assertEqual(rc, 0)
        self.assertEqual(len(fake.local_payloads), 1)
        payload = fake.local_payloads[0]
        self.assertEqual(payload["name"], "Various Artists")
        album = payload["albums"][0]
        self.assertEqual(album["title"], "Now 42")
        self.assertEqual(album["year"], 2001)
        self.assertEqual(album["path"], "Various Artists/Now 42 (2001)")
        self.assertEqual([f["relpath"] for f in album["files"]],
                         ["01 track.mp3"])

    def test_nothing_is_resolved_or_added_for_it(self):
        """The refusal the blocklist exists for is untouched: no name search,
        no POST /artists."""
        _music_tree(self.root, {"Various Artists": ["Now 42 (2001)"]})
        fake = _FakeClient(
            artists=[], albums_by_id={},
            search=[{"discogs_id": 7, "name": "Various Artists"}],
        )
        with patch.object(cli, "client", return_value=fake):
            cli._run_scan(self.root, dry_run=False)
        self.assertEqual(fake.added_payloads, [])
        self.assertNotIn("/artists", fake.posts)

    def test_dry_run_posts_nothing(self):
        _music_tree(self.root, {"Various Artists": ["Now 42 (2001)"]})
        fake = _FakeClient(artists=[], albums_by_id={})
        with patch.object(cli, "client", return_value=fake):
            cli._run_scan(self.root, dry_run=True)
        self.assertEqual(fake.local_payloads, [])

    def test_no_add_artists_leaves_the_folder_alone(self):
        _music_tree(self.root, {"Various Artists": ["Now 42 (2001)"]})
        fake = _FakeClient(artists=[], albums_by_id={})
        with patch.object(cli, "client", return_value=fake):
            cli._run_scan(self.root, dry_run=False, add_artists=False)
        self.assertEqual(fake.local_payloads, [])

    def test_a_refused_post_does_not_end_the_scan(self):
        """A 409 (the server does not block this name -- most likely the CLI
        is running on its built-in fallback list) leaves the folder exactly as
        it was before: skipped."""
        _music_tree(self.root, {"Various Artists": ["Now 42 (2001)"]})
        fake = _FakeClient(artists=[], albums_by_id={}, post_ok=False)
        with patch.object(cli, "client", return_value=fake):
            rc = cli._run_scan(self.root, dry_run=False)
        self.assertEqual(rc, 0)
        self.assertEqual(len(fake.local_payloads), 1)

    def test_an_ordinary_folder_is_untouched(self):
        _music_tree(self.root, {"Portishead": ["Dummy (1994)"]})
        fake = _FakeClient(
            artists=[{"id": 1, "name": "Portishead"}],
            albums_by_id={1: [{"id": 10, "title": "Dummy", "year": 1994,
                               "owned": 0}]},
        )
        with patch.object(cli, "client", return_value=fake):
            cli._run_scan(self.root, dry_run=False)
        self.assertEqual(fake.local_payloads, [])

    def test_every_album_of_the_folder_is_carried(self):
        _music_tree(self.root, {
            "Compilations": ["Chillout 2003 (2003)", "Summer Hits"],
        })
        fake = _FakeClient(artists=[], albums_by_id={})
        with patch.object(cli, "client", return_value=fake):
            cli._run_scan(self.root, dry_run=False)
        albums = fake.local_payloads[0]["albums"]
        self.assertEqual(
            sorted((a["title"], a["year"]) for a in albums),
            [("Chillout 2003", 2003), ("Summer Hits", None)],
        )
