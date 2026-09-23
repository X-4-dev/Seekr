"""Tests for sync.import_spotify_playlist and its track-level matching.

Covers, without network:
  - artists vs tracks mode artist-list construction (dedup, primary-artist
    grouping) with add_and_sync_artist stubbed.
  - want_scope plumbing: "all"/"popular"/"none" drive the wanted-marking in
    artists mode, tracks mode never floods the Wanted page regardless.
  - the per_artist_hook engine extension (runs for ok+exists, failures are
    swallowed, lastfm callers unaffected).
  - _want_albums_containing_tracks against a real temp Database: normalized
    matching, owned short-circuit, best-album precedence, unmatched tally,
    and the track-sync-first recipe.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import sync
from db import Database
from sources.spotify_scrape import SpotifyPlaylist, SpotifyTrack

_PID = "37i9dQZF1DXcBWIGoYBM5M"


def _as_tracks(items):
    """Accept the legacy (artist_names, title) fixture shape.

    A4 turned playlist entries into SpotifyTrack so the artist/track/album
    uris and the duration stop being discarded. Converting here keeps every
    fixture literal in this file unchanged and focused on what it tests --
    dedup, primary-artist selection and want-scope routing -- while the new
    identifiers get their own coverage in tests/test_spotify_scrape.py.
    """
    out = []
    for item in items:
        if isinstance(item, SpotifyTrack):
            out.append(item)
        else:
            artist_names, title = item
            out.append(SpotifyTrack(artist_names=list(artist_names),
                                    title=title))
    return out


class _FakeSpotify:
    def __init__(self, tracks, name="Test Mix", total=None, truncated=False):
        tracks = _as_tracks(tracks)
        self.playlist = SpotifyPlaylist(
            playlist_id=_PID, name=name, tracks=tracks,
            total=total if total is not None else len(tracks),
            truncated=truncated,
        )
        self.fetched = []

    def fetch_playlist(self, playlist_id):
        self.fetched.append(playlist_id)
        return self.playlist


class _FakeResolver:
    def __init__(self, return_value=None, candidates=None):
        self._rv = return_value
        self._candidates = candidates

    def resolve_artist(self, name):
        return self._rv

    def search_artist_candidates(self, name):
        # The MB anchor path searches rather than resolves now. A fixed
        # return value means "MB knows exactly one artist by this name",
        # which is what every existing test here intends.
        if self._candidates is not None:
            return list(self._candidates)
        if not self._rv:
            return []
        return [{"mb_id": self._rv, "name": name, "score": 100,
                 "exact": True, "disambiguation": ""}]


# The blocklist m032 seeds, read from the migration rather than retyped so
# these tests cannot assert a list nothing ships.
def _seeded_blocks():
    import sqlite3
    import migrations
    conn = sqlite3.connect(":memory:")
    try:
        migrations.run(conn)
        rows = conn.execute(
            "SELECT match_key, mb_id FROM artist_blocks").fetchall()
    finally:
        conn.close()
    return (frozenset(k for k, _ in rows if k),
            frozenset(i for _, i in rows if i))


_SEEDED_BLOCKS = _seeded_blocks()


class _FakeDb:
    """Minimal db stand-in for the importer's wanted-marking path."""

    def __init__(self, needs_track_sync=False, blocks=None):
        self._needs_track_sync = needs_track_sync
        self.wanted_calls = []
        self.monitor_calls = []
        self._blocks = _SEEDED_BLOCKS if blocks is None else blocks
        self.held: list = []

    def artists_by_normalized_name(self, normalized_name):
        # Nothing held under the name, so the importer's namesake
        # check for a feed-supplied MBID has nothing to clash with.
        return []

    def blocked_artist_keys(self):
        return self._blocks

    def add_local_artist(self, name):
        """A blocked entry is HELD as a local placeholder now, not dropped."""
        self.held.append(name)
        return (900 + self.held.index(name), True)

    def artist_needs_track_sync(self, artist_id):
        return self._needs_track_sync

    def get_setting(self, key):
        return None

    def set_monitor_mode(self, artist_id, monitor_mode):
        self.monitor_calls.append((artist_id, monitor_mode))
        return True

    def set_wanted_for_artist(self, artist_id, wanted):
        self.wanted_calls.append((artist_id, wanted))


def _sources(tracks, **kw):
    return SimpleNamespace(
        spotify=_FakeSpotify(tracks, **kw),
        musicbrainz=_FakeResolver("uuid-1"),
        deezer=_FakeResolver(),
        discogs=_FakeResolver(),
    )


def _ok_add(artist_ids=None):
    """add_and_sync_artist stub handing out sequential (or fixed) ids."""
    counter = iter(range(1, 1000))

    def _fake(sources, db, **kw):
        aid = next(counter) if artist_ids is None else artist_ids[kw["name"]]
        return {"status": "ok", "existed_by": None, "artist_id": aid,
                "albums_synced": 0, "tracks_fetched": 0}

    return _fake


class ImportSpotifyArtistsModeTest(unittest.TestCase):
    def test_rejects_garbage_playlist_reference(self):
        with self.assertRaises(ValueError):
            sync.import_spotify_playlist(
                _sources([]), _FakeDb(), "https://example.com/nope",
            )

    def test_all_credited_artists_deduped_case_and_accent_insensitive(self):
        tracks = [
            (["Sinéad O'Connor", "Feat X"], "T1"),
            (["sinead o'connor"], "T2"),
            (["FEAT X"], "T3"),
        ]
        added = []

        def _fake(sources, db, **kw):
            added.append(kw["name"])
            return {"status": "ok", "existed_by": None,
                    "artist_id": len(added), "albums_synced": 0,
                    "tracks_fetched": 0}

        with patch.object(sync, "add_and_sync_artist", side_effect=_fake):
            summary = sync.import_spotify_playlist(
                _sources(tracks), _FakeDb(), _PID, mode="artists",
            )
        # First-seen casing wins; features included; playlist order kept.
        self.assertEqual(added, ["Sinéad O'Connor", "Feat X"])
        self.assertEqual(summary["unique_artists"], 2)
        self.assertEqual(summary["added"], 2)
        self.assertEqual(summary["playlist"], "Test Mix")
        self.assertEqual(summary["playlist_id"], _PID)
        self.assertEqual(summary["mode"], "artists")
        self.assertEqual(summary["total_tracks"], 3)
        self.assertNotIn("tracks_matched", summary)

    def test_a_compilation_credit_is_refused_and_the_rest_still_import(self):
        """The door this actually came through.

        A playlist of compilation tracks credits them to "Various Artists",
        which resolves to a real MusicBrainz entity holding 289,533 release
        groups; syncing it enumerates that catalogue 100 per page on one
        thread while the summary waits. Measured on the operator's own
        playlist 2026-08-15: 50 of 56 artists done in 35s, then hours on this
        one entry.

        The rest of the playlist must be unaffected — this is a refusal of one
        credit, not of the import.
        """
        tracks = [(["A"], "T1"), (["Various Artists"], "T2"), (["B"], "T3")]
        added = []

        def _fake(sources, db, **kw):
            added.append(kw["name"])
            return {"status": "ok", "existed_by": None,
                    "artist_id": len(added), "albums_synced": 0,
                    "tracks_fetched": 0}

        with patch.object(sync, "add_and_sync_artist", side_effect=_fake):
            summary = sync.import_spotify_playlist(
                _sources(tracks), _FakeDb(), _PID, mode="artists",
            )
        self.assertEqual(added, ["A", "B"])
        self.assertEqual(summary["blocked"], 1)
        self.assertEqual(summary["blocked_names"], ["Various Artists"])
        self.assertEqual(summary["added"], 2)
        # It was a credited artist on the playlist, so it is still counted as
        # one: the refusal is an outcome, not a rewriting of what was found.
        self.assertEqual(summary["unique_artists"], 3)

    def test_want_scope_all_drives_want_all(self):
        tracks = [(["A"], "T1"), (["B"], "T2")]
        db = _FakeDb()
        with patch.object(sync, "add_and_sync_artist", side_effect=_ok_add()):
            summary = sync.import_spotify_playlist(
                _sources(tracks), db, _PID, mode="artists", want_scope="all",
            )
        self.assertEqual(sorted(db.wanted_calls), [(1, True), (2, True)])
        self.assertEqual(len(db.monitor_calls), 2)
        self.assertEqual(summary["want_scope"], "all")

    def test_want_scope_popular_calls_popular_path_with_shared_n(self):
        tracks = [(["A"], "T1"), (["B"], "T2")]
        db = _FakeDb()
        calls = []

        def _fake_popular(sources, db_, artist_id, *, top_n=None, **kw):
            calls.append((artist_id, top_n))
            return {"tracks_matched": 1, "tracks_owned": 0,
                    "tracks_unmatched": 0, "albums_marked": 1,
                    "unmatched": [], "top_tracks_found": 1,
                    "popularity_source": "lastfm"}

        with patch.object(sync, "add_and_sync_artist", side_effect=_ok_add()), \
             patch.object(sync, "want_popular_for_artist",
                          side_effect=_fake_popular):
            summary = sync.import_spotify_playlist(
                _sources(tracks), db, _PID, mode="artists",
                want_scope="popular", popular_top_n=7,
            )
        # One shared N for every artist; monitor-all re-asserted per artist;
        # no whole-discography flood.
        self.assertEqual(sorted(calls), [(1, 7), (2, 7)])
        self.assertEqual(len(db.monitor_calls), 2)
        self.assertEqual(db.wanted_calls, [])
        self.assertEqual(summary["want_scope"], "popular")
        self.assertEqual(summary["popular_top_n"], 7)
        self.assertEqual(summary["popular_albums_marked"], 2)

    def test_default_scope_none_nothing_is_wanted(self):
        tracks = [(["A"], "T1")]
        db = _FakeDb()
        with patch.object(sync, "add_and_sync_artist", side_effect=_ok_add()):
            summary = sync.import_spotify_playlist(
                _sources(tracks), db, _PID, mode="artists",
            )
        self.assertEqual(db.wanted_calls, [])
        self.assertEqual(db.monitor_calls, [])
        self.assertEqual(summary["added"], 1)
        self.assertEqual(summary["want_scope"], "none")

    def test_accepts_full_url(self):
        src = _sources([(["A"], "T")])
        with patch.object(sync, "add_and_sync_artist", side_effect=_ok_add()):
            sync.import_spotify_playlist(
                src, _FakeDb(),
                f"https://open.spotify.com/playlist/{_PID}?si=xyz",
            )
        self.assertEqual(src.spotify.fetched, [_PID])


class ImportSpotifyTracksModeTest(unittest.TestCase):
    def test_primary_artist_only_with_grouped_titles(self):
        tracks = [
            (["A", "Guest"], "T1"),
            (["A"], "T2"),
            (["B", "A"], "T3"),
        ]
        hooked = []

        def _fake_match(sources, db, artist_id, titles):
            hooked.append((artist_id, list(titles)))
            return {"tracks_matched": len(titles), "tracks_owned": 0,
                    "tracks_unmatched": 0, "albums_marked": 1,
                    "tracks_resolved_loose": 1, "unmatched": []}

        db = _FakeDb()
        with patch.object(sync, "add_and_sync_artist",
                          side_effect=_ok_add({"A": 1, "B": 2})), \
             patch.object(sync, "_want_albums_containing_tracks",
                          side_effect=_fake_match):
            summary = sync.import_spotify_playlist(
                _sources(tracks), db, _PID, mode="tracks", want_scope="all",
            )
        # Guest never added; each primary artist hooked with its own titles.
        self.assertEqual(summary["unique_artists"], 2)
        self.assertEqual(sorted(hooked), [(1, ["T1", "T2"]), (2, ["T3"])])
        self.assertEqual(summary["tracks_matched"], 3)
        self.assertEqual(summary["albums_marked"], 2)
        # Summed across artists like every other tally, not per hook call.
        self.assertEqual(summary["tracks_resolved_loose"], 2)
        # Tracks mode never floods the Wanted page, whatever scope was posted.
        self.assertEqual(db.wanted_calls, [])
        self.assertNotIn("popular_albums_marked", summary)

    def test_hook_runs_for_existing_artists_too(self):
        tracks = [(["A"], "T1")]
        hooked = []

        def _fake_exists(sources, db, **kw):
            return {"status": "exists", "existed_by": "exact", "artist_id": 7}

        def _fake_match(sources, db, artist_id, titles):
            hooked.append(artist_id)
            return {"tracks_matched": 1, "tracks_owned": 0,
                    "tracks_unmatched": 0, "albums_marked": 1,
                    "unmatched": []}

        db = _FakeDb()
        with patch.object(sync, "add_and_sync_artist",
                          side_effect=_fake_exists), \
             patch.object(sync, "_want_albums_containing_tracks",
                          side_effect=_fake_match):
            summary = sync.import_spotify_playlist(
                _sources(tracks), db, _PID, mode="tracks",
            )
        self.assertEqual(hooked, [7])
        self.assertEqual(summary["already_existing"], 1)
        # The existing artist may sit at 'selected'/'none', where track-level
        # wants are invisible — the hook must re-assert monitor-all before
        # matching, like the other want scopes do.
        self.assertEqual(db.monitor_calls, [(7, "all")])

    def test_unmatched_titles_listed_with_artist(self):
        tracks = [(["A"], "Rare B-side")]

        def _fake_match(sources, db, artist_id, titles):
            return {"tracks_matched": 0, "tracks_owned": 0,
                    "tracks_unmatched": 1, "albums_marked": 0,
                    "unmatched": ["Rare B-side"]}

        with patch.object(sync, "add_and_sync_artist", side_effect=_ok_add()), \
             patch.object(sync, "_want_albums_containing_tracks",
                          side_effect=_fake_match):
            summary = sync.import_spotify_playlist(
                _sources(tracks), _FakeDb(), _PID, mode="tracks",
            )
        self.assertEqual(summary["tracks_unmatched"], 1)
        self.assertEqual(summary["unmatched_tracks"], ["A — Rare B-side"])


class PerArtistHookEngineTest(unittest.TestCase):
    """The _import_artist_list extensions the playlist importer rides on."""

    def _artists(self):
        return [{"name": "X", "mbid": "uuid-x"}]

    def test_hook_exception_is_swallowed(self):
        def _boom(artist, result):
            raise RuntimeError("hook exploded")

        with patch.object(sync, "add_and_sync_artist",
                          side_effect=_ok_add()):
            summary = sync._import_artist_list(
                SimpleNamespace(), _FakeDb(), self._artists(),
                seed_key="playlist", seed_value="p",
                want_scope="none", per_artist_hook=_boom,
            )
        # The artist still counts as added despite the hook failure.
        self.assertEqual(summary["added"], 1)
        self.assertEqual(summary["failed"], 0)

    def test_defaults_keep_lastfm_want_all_behavior(self):
        db = _FakeDb()
        with patch.object(sync, "add_and_sync_artist",
                          side_effect=_ok_add()):
            sync._import_artist_list(
                SimpleNamespace(), db, self._artists(),
                seed_key="tag", seed_value="t",
            )
        # No kwargs given: monitor-all still wants everything (lastfm path).
        self.assertEqual(db.wanted_calls, [(1, True)])

    def test_want_scope_none_skips_wanted_marking(self):
        db = _FakeDb()
        with patch.object(sync, "add_and_sync_artist",
                          side_effect=_ok_add()):
            sync._import_artist_list(
                SimpleNamespace(), db, self._artists(),
                seed_key="tag", seed_value="t", want_scope="none",
            )
        self.assertEqual(db.wanted_calls, [])
        self.assertEqual(db.monitor_calls, [])


def _album_record(title, year=2000, *, release_type="Album"):
    return {
        "title": title, "year": year, "thumb": None,
        "release_type": release_type, "source": "discogs",
        "source_priority": 0, "discogs_master_id": None,
        "mb_release_group_id": None, "deezer_album_id": None,
    }


class WantAlbumsContainingTracksTest(unittest.TestCase):
    """_want_albums_containing_tracks against a real on-disk Database."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db = Database(str(Path(self._tmp.name) / "test.db"))
        self.db.init()
        self.artist_id, _ = self.db.add_artist(
            source="discogs", source_artist_id="1", name="A",
            monitor_mode="all",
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

    def test_marks_best_album_studio_over_compilation(self):
        comp = self._add_album(
            "Greatest Hits", ["Song A"], year=2010, release_type="Compilation",
        )
        studio = self._add_album("Debut", ["Song A", "Song B"], year=2000)
        stats = sync._want_albums_containing_tracks(
            SimpleNamespace(), self.db, self.artist_id, ["Song A"],
        )
        self.assertEqual(stats["tracks_matched"], 1)
        self.assertEqual(stats["albums_marked"], 1)
        self.assertEqual(self._wanted_ids(), {studio})
        self.assertNotIn(comp, self._wanted_ids())

    def test_normalized_matching(self):
        album = self._add_album("Debut", ["Café del Mar"])
        stats = sync._want_albums_containing_tracks(
            SimpleNamespace(), self.db, self.artist_id, ["cafe del mar"],
        )
        self.assertEqual(stats["tracks_matched"], 1)
        self.assertEqual(self._wanted_ids(), {album})

    def test_owned_album_satisfies_track(self):
        owned = self._add_album("Debut", ["Song A"])
        self.db.set_owned(owned, True)
        other = self._add_album("Live at X", ["Song A"], release_type="Live")
        stats = sync._want_albums_containing_tracks(
            SimpleNamespace(), self.db, self.artist_id, ["Song A"],
        )
        self.assertEqual(stats["tracks_owned"], 1)
        self.assertEqual(stats["tracks_matched"], 0)
        self.assertEqual(stats["albums_marked"], 0)
        self.assertEqual(self._wanted_ids(), set())

    def test_unmatched_titles_tallied(self):
        self._add_album("Debut", ["Song A"])
        stats = sync._want_albums_containing_tracks(
            SimpleNamespace(), self.db, self.artist_id,
            ["Song A", "Never Heard Of It"],
        )
        self.assertEqual(stats["tracks_matched"], 1)
        self.assertEqual(stats["tracks_unmatched"], 1)
        self.assertEqual(stats["unmatched"], ["Never Heard Of It"])

    def test_same_album_marked_once(self):
        album = self._add_album("Debut", ["Song A", "Song B"])
        stats = sync._want_albums_containing_tracks(
            SimpleNamespace(), self.db, self.artist_id, ["Song A", "Song B"],
        )
        self.assertEqual(stats["tracks_matched"], 2)
        self.assertEqual(stats["albums_marked"], 1)
        self.assertEqual(self._wanted_ids(), {album})

    def test_fetches_tracks_first_when_needed(self):
        # Album without stored tracks: artist_needs_track_sync is true, so
        # the matcher must try a track fetch before matching.
        self.db.upsert_albums(self.artist_id, [_album_record("Debut")])
        with patch.object(sync, "fetch_tracks_only_for_artist") as fetch:
            stats = sync._want_albums_containing_tracks(
                SimpleNamespace(), self.db, self.artist_id, ["Song A"],
            )
        fetch.assert_called_once()
        self.assertEqual(stats["tracks_unmatched"], 1)


if __name__ == "__main__":
    unittest.main()
