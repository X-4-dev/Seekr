"""Tests for the 'popular releases only' wanted scope.

Covers, without network:
  - _fetch_top_track_titles source chain: Last.fm keyed on mb_id, the
    name retry when an mbid attempt returns nothing, the Deezer fallback,
    the all-empty ([], None) outcome, and per-hop exception swallowing.
  - want_popular_for_artist against a real temp Database: best-album
    marking, the owned short-circuit, unmonitored candidates skipped, the
    no-data path (marks nothing, top_tracks_found=0), and top_n=None
    resolving SEEKR_POPULAR_TRACKS_DEFAULT (including a DB override).
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import settings
import sync
from db import Database
from sources import RemoteTopTrack


def _tracks(*titles):
    return [RemoteTopTrack(title=t, rank=i + 1)
            for i, t in enumerate(titles)]


class _FakeLastfm:
    """Records top_tracks calls; per-key return values keyed on 'mbid:<x>' /
    'name:<x>'."""

    def __init__(self, by_key=None, raises=False):
        self._by_key = by_key or {}
        self._raises = raises
        self.calls = []

    def top_tracks(self, *, mbid=None, name=None, limit=10):
        self.calls.append({"mbid": mbid, "name": name, "limit": limit})
        if self._raises:
            raise RuntimeError("lastfm exploded")
        key = f"mbid:{mbid}" if mbid else f"name:{name}"
        return self._by_key.get(key, [])


class _FakeDeezer:
    def __init__(self, tracks=None, raises=False):
        self._tracks = tracks or []
        self._raises = raises
        self.calls = []

    def top_tracks(self, deezer_artist_id, limit=10):
        self.calls.append({"id": deezer_artist_id, "limit": limit})
        if self._raises:
            raise RuntimeError("deezer exploded")
        return self._tracks


class _FakeArtistDb:
    """get_artist-only stand-in for the fetch-chain tests."""

    def __init__(self, mb_id=None, deezer_id=None, name="The Artist"):
        self._row = {"mb_id": mb_id, "deezer_id": deezer_id, "name": name}

    def get_artist(self, artist_id):
        return dict(self._row)


class FetchTopTrackTitlesTest(unittest.TestCase):
    def test_mbid_hit_returns_lastfm(self):
        lastfm = _FakeLastfm({"mbid:u1": _tracks("A", "B")})
        sources = SimpleNamespace(lastfm=lastfm, deezer=_FakeDeezer())
        titles, src = sync._fetch_top_track_titles(
            sources, _FakeArtistDb(mb_id="u1", deezer_id=5), 1, 10,
        )
        self.assertEqual(titles, ["A", "B"])
        self.assertEqual(src, "lastfm")
        # One request, keyed on the mbid; Deezer never consulted.
        self.assertEqual(lastfm.calls, [{"mbid": "u1", "name": None,
                                         "limit": 10}])
        self.assertEqual(sources.deezer.calls, [])

    def test_mbid_miss_retries_by_name(self):
        lastfm = _FakeLastfm({"name:The Artist": _tracks("A")})
        sources = SimpleNamespace(lastfm=lastfm, deezer=_FakeDeezer())
        titles, src = sync._fetch_top_track_titles(
            sources, _FakeArtistDb(mb_id="u1"), 1, 10,
        )
        self.assertEqual((titles, src), (["A"], "lastfm"))
        self.assertEqual([c["mbid"] for c in lastfm.calls], ["u1", None])
        self.assertEqual(lastfm.calls[1]["name"], "The Artist")

    def test_name_strips_disambiguation(self):
        lastfm = _FakeLastfm()
        sources = SimpleNamespace(lastfm=lastfm, deezer=_FakeDeezer())
        sync._fetch_top_track_titles(
            sources, _FakeArtistDb(name="Nirvana (2)"), 1, 10,
        )
        self.assertEqual(lastfm.calls[0]["name"], "Nirvana")

    def test_lastfm_empty_falls_back_to_deezer(self):
        deezer = _FakeDeezer(_tracks("D1", "D2"))
        sources = SimpleNamespace(lastfm=_FakeLastfm(), deezer=deezer)
        titles, src = sync._fetch_top_track_titles(
            sources, _FakeArtistDb(mb_id="u1", deezer_id=42), 1, 5,
        )
        self.assertEqual((titles, src), (["D1", "D2"], "deezer"))
        self.assertEqual(deezer.calls, [{"id": 42, "limit": 5}])

    def test_no_deezer_id_skips_deezer(self):
        deezer = _FakeDeezer(_tracks("D1"))
        sources = SimpleNamespace(lastfm=_FakeLastfm(), deezer=deezer)
        titles, src = sync._fetch_top_track_titles(
            sources, _FakeArtistDb(mb_id="u1"), 1, 5,
        )
        self.assertEqual((titles, src), ([], None))
        self.assertEqual(deezer.calls, [])

    def test_unknown_everywhere_returns_empty(self):
        sources = SimpleNamespace(lastfm=_FakeLastfm(), deezer=_FakeDeezer())
        titles, src = sync._fetch_top_track_titles(
            sources, _FakeArtistDb(mb_id="u1", deezer_id=42), 1, 10,
        )
        self.assertEqual((titles, src), ([], None))

    def test_lastfm_exception_swallowed_chain_continues(self):
        deezer = _FakeDeezer(_tracks("D1"))
        sources = SimpleNamespace(lastfm=_FakeLastfm(raises=True),
                                  deezer=deezer)
        titles, src = sync._fetch_top_track_titles(
            sources, _FakeArtistDb(mb_id="u1", deezer_id=42), 1, 10,
        )
        self.assertEqual((titles, src), (["D1"], "deezer"))

    def test_deezer_exception_swallowed(self):
        sources = SimpleNamespace(lastfm=_FakeLastfm(),
                                  deezer=_FakeDeezer(raises=True))
        titles, src = sync._fetch_top_track_titles(
            sources, _FakeArtistDb(mb_id="u1", deezer_id=42), 1, 10,
        )
        self.assertEqual((titles, src), ([], None))

    def test_result_truncated_to_limit(self):
        lastfm = _FakeLastfm({"mbid:u1": _tracks("A", "B", "C")})
        sources = SimpleNamespace(lastfm=lastfm, deezer=_FakeDeezer())
        titles, _ = sync._fetch_top_track_titles(
            sources, _FakeArtistDb(mb_id="u1"), 1, 2,
        )
        self.assertEqual(titles, ["A", "B"])


def _album_record(title, year=2000, *, release_type="Album"):
    return {
        "title": title, "year": year, "thumb": None,
        "release_type": release_type, "source": "discogs",
        "source_priority": 0, "discogs_master_id": None,
        "mb_release_group_id": None, "deezer_album_id": None,
    }


class WantPopularForArtistTest(unittest.TestCase):
    """want_popular_for_artist against a real on-disk Database — same harness
    as WantAlbumsContainingTracksTest in test_spotify_import.py."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db = Database(str(Path(self._tmp.name) / "test.db"))
        self.db.init()
        self.artist_id, _ = self.db.add_artist(
            source="musicbrainz", source_artist_id="u1", name="A",
            mb_id="u1", monitor_mode="all",
        )

    def tearDown(self):
        self.db.close()
        self._tmp.cleanup()

    def _add_album(self, title, tracks, **kw):
        self.db.upsert_albums(self.artist_id, [_album_record(title, **kw)])
        album = next(
            a for a in self.db.get_albums_for_artist(self.artist_id)
            if a["title"] == title
        )
        self.db.save_tracks(album["id"], [
            {"medium_number": 1, "position": i, "title": t}
            for i, t in enumerate(tracks, start=1)
        ])
        return album["id"]

    def _wanted_ids(self):
        return {
            a["id"] for a in self.db.get_albums_for_artist(self.artist_id)
            if a["wanted"]
        }

    def _sources(self, lastfm_tracks):
        return SimpleNamespace(
            lastfm=_FakeLastfm({"mbid:u1": lastfm_tracks}),
            deezer=_FakeDeezer(),
        )

    def test_marks_best_containing_albums(self):
        studio = self._add_album("Debut", ["Hit One", "Deep Cut"], year=2000)
        self._add_album("Greatest Hits", ["Hit One"], year=2010,
                        release_type="Compilation")
        other = self._add_album("Second", ["Hit Two"], year=2004)
        stats = sync.want_popular_for_artist(
            self._sources(_tracks("Hit One", "Hit Two")), self.db,
            self.artist_id, top_n=2,
        )
        self.assertEqual(stats["top_tracks_found"], 2)
        self.assertEqual(stats["popularity_source"], "lastfm")
        self.assertEqual(stats["albums_marked"], 2)
        # Studio release preferred over the compilation for "Hit One".
        self.assertEqual(self._wanted_ids(), {studio, other})

    def test_owned_album_satisfies_track(self):
        owned = self._add_album("Debut", ["Hit One"])
        self.db.set_owned(owned, True)
        stats = sync.want_popular_for_artist(
            self._sources(_tracks("Hit One")), self.db, self.artist_id,
            top_n=1,
        )
        self.assertEqual(stats["tracks_owned"], 1)
        self.assertEqual(stats["albums_marked"], 0)
        self.assertEqual(self._wanted_ids(), set())

    def test_unmonitored_album_not_marked(self):
        # want_popular_for_artist itself does NOT force monitor-all (that's
        # the importer wrapper's job) — unmonitored candidates are skipped.
        self._add_album("Debut", ["Hit One"])
        self.db.set_monitor_mode(self.artist_id, "none")
        stats = sync.want_popular_for_artist(
            self._sources(_tracks("Hit One")), self.db, self.artist_id,
            top_n=1,
        )
        self.assertEqual(stats["albums_marked"], 0)
        self.assertEqual(self._wanted_ids(), set())

    def test_no_popularity_data_marks_nothing(self):
        self._add_album("Debut", ["Hit One"])
        stats = sync.want_popular_for_artist(
            self._sources([]), self.db, self.artist_id, top_n=5,
        )
        self.assertEqual(stats["top_tracks_found"], 0)
        self.assertIsNone(stats["popularity_source"])
        self.assertEqual(stats["albums_marked"], 0)
        self.assertEqual(self._wanted_ids(), set())

    def test_top_n_none_resolves_setting_default(self):
        # A DB override of SEEKR_POPULAR_TRACKS_DEFAULT drives how many SONGS
        # are considered when top_n isn't given. The request itself reads
        # further than that (see _POPULAR_VARIANT_OVERFETCH) so that
        # collapsing variant spellings still yields that many distinct songs.
        self.db.set_setting(
            settings.db_key("SEEKR_POPULAR_TRACKS_DEFAULT"), "3",
        )
        self._add_album("Debut", ["Hit One"])
        lastfm = _FakeLastfm({"mbid:u1": _tracks(
            "Hit One", "Two", "Three", "Four", "Five",
        )})
        sources = SimpleNamespace(lastfm=lastfm, deezer=_FakeDeezer())
        stats = sync.want_popular_for_artist(sources, self.db, self.artist_id)
        self.assertEqual(stats["top_tracks_found"], 3)
        self.assertEqual(
            lastfm.calls[0]["limit"], 3 * sync._POPULAR_VARIANT_OVERFETCH,
        )
        self.assertEqual(stats["albums_marked"], 1)

    def test_top_n_none_without_override_uses_builtin_10(self):
        self._add_album("Debut", ["Hit One"])
        lastfm = _FakeLastfm({"mbid:u1": _tracks(
            *[f"Song {i}" for i in range(15)]
        )})
        sources = SimpleNamespace(lastfm=lastfm, deezer=_FakeDeezer())
        # Blank the env var so only the built-in default can apply.
        with patch.dict("os.environ", {"SEEKR_POPULAR_TRACKS_DEFAULT": ""}):
            stats = sync.want_popular_for_artist(
                sources, self.db, self.artist_id,
            )
        self.assertEqual(stats["top_tracks_found"], 10)
        self.assertEqual(
            lastfm.calls[0]["limit"], 10 * sync._POPULAR_VARIANT_OVERFETCH,
        )


if __name__ == "__main__":
    unittest.main()
