"""Tests for import_spotify.py — the server-side Spotify importer.

Covers the pure helpers (_artist_key, Discogs disambiguation), the
_ensure_artist resolve/add/dedup state machine, _mark_wanted, and an
end-to-end run_spotify_import with a fake Spotify client + fake source
registry against a real temp DB. sync_artist is patched out where a real
discography fetch would otherwise be required."""

from __future__ import annotations

import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import import_spotify as imp
from db import Database
from sources.spotify import PlaylistArtist


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------


class _FakeDiscogs:
    def __init__(self, results_by_name=None):
        self._results = results_by_name or {}

    def search_artists(self, name):
        return self._results.get(name, [])


class _FakeResolver:
    """Stand-in for the MB/Deezer clients' resolve_artist."""

    def __init__(self, value=None):
        self.value = value

    def resolve_artist(self, name):
        return self.value


class _FakeSources:
    def __init__(self, discogs=None, mb=None, deezer=None):
        self.discogs = discogs or _FakeDiscogs()
        self.musicbrainz = mb or _FakeResolver()
        self.deezer = deezer or _FakeResolver()


def _ctx(db, sources, *, dry_run=False, by_discogs=None, by_name=None):
    return imp._Ctx(
        db=db,
        sources=sources,
        dry_run=dry_run,
        monitored_by_discogs=by_discogs or {},
        monitored_by_name=by_name or {},
        monitored_lock=threading.Lock(),
        stats={},
        stats_lock=threading.Lock(),
        unmatched=[],
        unmatched_lock=threading.Lock(),
    )


# ---------------------------------------------------------------------------
# Pure helpers
# ---------------------------------------------------------------------------


class ArtistKeyTest(unittest.TestCase):
    def test_casefold_and_strip(self):
        self.assertEqual(imp._artist_key("  Portishead "), "portishead")

    def test_nfc_normalisation(self):
        # Decomposed vs composed "é" must produce the same key.
        self.assertEqual(imp._artist_key("Beyoncé"), imp._artist_key("Beyoncé"))


class DisambiguationTest(unittest.TestCase):
    def _search(self, name, results):
        sources = _FakeSources(discogs=_FakeDiscogs({name: results}))
        return imp._search_discogs_with_disambiguation(sources, name)

    def test_no_results_returns_none(self):
        self.assertIsNone(self._search("Nobody", []))

    def test_exact_normalized_match_preferred(self):
        r = self._search("Nirvana", [
            {"name": "Nirvana (2)", "discogs_id": 2},
            {"name": "Nirvana", "discogs_id": 1},
        ])
        # No suffix locally -> prefer the suffix-free exact hit.
        self.assertEqual(r["discogs_id"], 1)

    def test_falls_back_to_first_when_no_exact(self):
        r = self._search("Wanted", [
            {"name": "Something Else", "discogs_id": 9},
        ])
        self.assertEqual(r["discogs_id"], 9)


# ---------------------------------------------------------------------------
# _ensure_artist state machine (real DB)
# ---------------------------------------------------------------------------


class _DBFixture(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db = Database(str(Path(self._tmp.name) / "test.db"))
        self.db.init()

    def tearDown(self):
        self.db.close()
        self._tmp.cleanup()


class EnsureArtistTest(_DBFixture):
    def test_name_cache_hit_short_circuits(self):
        ctx = _ctx(self.db, _FakeSources(), by_name={"portishead": 42})
        self.assertEqual(imp._ensure_artist(ctx, "Portishead"), 42)
        self.assertEqual(ctx.stats.get("artists_already_monitored"), 1)

    def test_not_found_on_discogs(self):
        ctx = _ctx(self.db, _FakeSources())  # empty search results
        self.assertIsNone(imp._ensure_artist(ctx, "Ghost"))
        self.assertEqual(ctx.stats.get("artists_not_found_on_discogs"), 1)

    def test_search_exception_counted(self):
        class Boom(_FakeDiscogs):
            def search_artists(self, name):
                raise RuntimeError("api down")

        ctx = _ctx(self.db, _FakeSources(discogs=Boom()))
        self.assertIsNone(imp._ensure_artist(ctx, "X"))
        self.assertEqual(ctx.stats.get("artists_api_failures"), 1)

    def test_dry_run_does_not_write(self):
        sources = _FakeSources(discogs=_FakeDiscogs({
            "New Artist": [{"name": "New Artist", "discogs_id": 7}],
        }))
        ctx = _ctx(self.db, sources, dry_run=True)
        self.assertEqual(imp._ensure_artist(ctx, "New Artist"), -1)
        self.assertEqual(ctx.stats.get("artists_added"), 1)
        self.assertEqual(self.db.get_artists(), [])

    def test_adds_and_syncs_new_artist(self):
        sources = _FakeSources(
            discogs=_FakeDiscogs({
                "New Artist": [{"name": "New Artist", "discogs_id": 7, "thumb": None}],
            }),
            mb=_FakeResolver("mb-uuid"),
            deezer=_FakeResolver(555),
        )
        ctx = _ctx(self.db, sources)
        with patch.object(imp, "sync_artist") as sync_mock:
            aid = imp._ensure_artist(ctx, "New Artist")
        self.assertIsNotNone(aid)
        sync_mock.assert_called_once()
        self.assertEqual(ctx.stats.get("artists_added"), 1)
        # Cross-refs from the resolvers landed on the row.
        row = self.db.get_artist(aid)
        self.assertEqual(row["discogs_id"], 7)
        self.assertEqual(row["mb_id"], "mb-uuid")
        self.assertEqual(row["deezer_id"], 555)

    def test_existing_artist_skips_sync(self):
        # Pre-create the artist so add_artist reports created=False.
        existing, _ = self.db.add_artist(
            source="discogs", source_artist_id="7", name="New Artist",
            discogs_id=7,
        )
        sources = _FakeSources(discogs=_FakeDiscogs({
            "New Artist": [{"name": "New Artist", "discogs_id": 7}],
        }))
        ctx = _ctx(self.db, sources)
        with patch.object(imp, "sync_artist") as sync_mock:
            aid = imp._ensure_artist(ctx, "New Artist")
        self.assertEqual(aid, existing)
        sync_mock.assert_not_called()
        self.assertEqual(ctx.stats.get("artists_already_monitored"), 1)

    def test_discogs_id_cache_hit_memoizes_name(self):
        ctx = _ctx(
            self.db, _FakeSources(discogs=_FakeDiscogs({
                "Spelling Variant": [{"name": "Canonical", "discogs_id": 7}],
            })),
            by_discogs={7: 99},
        )
        aid = imp._ensure_artist(ctx, "Spelling Variant")
        self.assertEqual(aid, 99)
        # The spotify-name variant is now memoized for the next worker.
        self.assertEqual(ctx.monitored_by_name[imp._artist_key("Spelling Variant")], 99)


class _FakeDB:
    """Controllable DB stand-in for _ensure_artist's add/dup/rollback paths."""

    def __init__(self, *, add_result=(1, True), add_raises=False, dup=None):
        self._add_result = add_result
        self._add_raises = add_raises
        self._dup = dup
        self.removed = []

    def add_artist(self, **kwargs):
        if self._add_raises:
            raise RuntimeError("UNIQUE constraint failed")
        return self._add_result

    def find_artist_by_any_cross_ref(self, **kwargs):
        return self._dup

    def remove_artist(self, artist_id):
        self.removed.append(artist_id)


class EnsureArtistErrorPathsTest(unittest.TestCase):
    def _sources(self):
        return _FakeSources(discogs=_FakeDiscogs({
            "New": [{"name": "New", "discogs_id": 7}],
        }))

    def test_add_raises_but_cross_ref_dup_found(self):
        db = _FakeDB(add_raises=True, dup={"id": 55})
        ctx = _ctx(db, self._sources())
        aid = imp._ensure_artist(ctx, "New")
        self.assertEqual(aid, 55)
        self.assertEqual(ctx.stats.get("artists_already_monitored"), 1)

    def test_add_raises_and_no_dup_rejected(self):
        db = _FakeDB(add_raises=True, dup=None)
        ctx = _ctx(db, self._sources())
        self.assertIsNone(imp._ensure_artist(ctx, "New"))
        self.assertEqual(ctx.stats.get("artists_add_rejected"), 1)

    def test_sync_failure_rolls_back(self):
        db = _FakeDB(add_result=(99, True))
        ctx = _ctx(db, self._sources())
        with patch.object(imp, "sync_artist", side_effect=RuntimeError("sync boom")):
            self.assertIsNone(imp._ensure_artist(ctx, "New"))
        self.assertEqual(db.removed, [99])  # rolled the artist back
        self.assertEqual(ctx.stats.get("artists_add_rejected"), 1)


class MarkWantedTest(_DBFixture):
    def test_dry_run_counts_only(self):
        ctx = _ctx(self.db, _FakeSources(), dry_run=True)
        imp._mark_wanted(ctx, 1, "X")
        self.assertEqual(ctx.stats.get("artists_marked_wanted"), 1)

    def test_sets_wanted_on_real_artist(self):
        aid, _ = self.db.add_artist(
            source="discogs", source_artist_id="1", name="A", monitor_mode="all",
        )
        self.db.upsert_albums(aid, [{
            "title": "Alb", "year": 2000, "thumb": None, "release_type": "Album",
            "source": "discogs", "source_priority": 0, "discogs_master_id": 1,
            "mb_release_group_id": None, "deezer_album_id": None,
        }])
        ctx = _ctx(self.db, _FakeSources())
        # artist_needs_track_sync is True (no tracks) -> fetch attempted; patch it.
        with patch.object(imp, "fetch_tracks_only_for_artist", return_value=0):
            imp._mark_wanted(ctx, aid, "A")
        self.assertEqual(ctx.stats.get("artists_marked_wanted"), 1)
        self.assertEqual(len(self.db.get_all_wanted_missing()), 1)


# ---------------------------------------------------------------------------
# run_spotify_import end-to-end
# ---------------------------------------------------------------------------


class _FakeSpotify:
    def __init__(self, artists, meta=None):
        self._artists = artists
        self._meta = meta or {
            "name": "My Playlist",
            "owner": {"display_name": "me"},
            "tracks": {"total": len(artists)},
        }
        self.closed = False

    def playlist_meta(self, playlist_id):
        return self._meta

    def playlist_unique_artists(self, playlist_id):
        return self._artists

    def close(self):
        self.closed = True


class RunImportTest(_DBFixture):
    def test_empty_playlist_returns_zero_seen(self):
        fake = _FakeSpotify([])
        with patch.object(imp, "SpotifyClient", return_value=fake):
            result = imp.run_spotify_import(
                db=self.db, sources=_FakeSources(),
                spotify_client_id="id", spotify_client_secret="s",
                playlist_id="pl",
            )
        self.assertEqual(result.artists_seen, 0)
        self.assertEqual(result.playlist_name, "My Playlist")
        self.assertTrue(fake.closed)

    def test_full_run_resolves_and_marks_wanted(self):
        artists = [
            PlaylistArtist(name="Artist One", spotify_id="s1"),
            PlaylistArtist(name="Artist Two", spotify_id="s2"),
        ]
        fake = _FakeSpotify(artists)
        sources = _FakeSources(discogs=_FakeDiscogs({
            "Artist One": [{"name": "Artist One", "discogs_id": 11}],
            "Artist Two": [{"name": "Artist Two", "discogs_id": 12}],
        }))
        progress_calls = []

        with patch.object(imp, "SpotifyClient", return_value=fake), \
             patch.object(imp, "sync_artist"), \
             patch.object(imp, "fetch_tracks_only_for_artist", return_value=0):
            result = imp.run_spotify_import(
                db=self.db, sources=sources,
                spotify_client_id="id", spotify_client_secret="s",
                playlist_id="pl", workers=1,
                progress=lambda d, t: progress_calls.append((d, t)),
            )

        self.assertEqual(result.artists_seen, 2)
        self.assertEqual(result.stats.get("artists_added"), 2)
        self.assertEqual(result.stats.get("artists_marked_wanted"), 2)
        self.assertEqual(len(self.db.get_artists()), 2)
        # progress fired once per artist, ending at (2, 2).
        self.assertEqual(progress_calls[-1], (2, 2))

    def test_unmatched_artist_recorded(self):
        artists = [PlaylistArtist(name="Ghost", spotify_id="s1")]
        fake = _FakeSpotify(artists)
        with patch.object(imp, "SpotifyClient", return_value=fake):
            result = imp.run_spotify_import(
                db=self.db, sources=_FakeSources(),  # empty discogs -> no match
                spotify_client_id="id", spotify_client_secret="s",
                playlist_id="pl", workers=1,
            )
        self.assertEqual(result.unmatched_artists, ["Ghost"])


if __name__ == "__main__":
    unittest.main()
