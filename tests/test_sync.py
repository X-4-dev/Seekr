"""Smoke tests for sync.py — parse_duration and _clamp_workers.

These are the validators behind /sync's ?skip_synced_within=… and
?workers=… query params. A regression that accepts a bad duration or
miscomputes worker bounds would silently change behaviour of every
full-sync invocation."""

from __future__ import annotations

import os
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import art_cache
import artistresolve
import settings as settings_module
import sync
from db import Database
from sync import (
    MAX_PARALLEL_ARTISTS,
    SourceRegistry,
    _clamp_workers,
    build_sources_from_env,
    default_parallel_artists,
    parse_duration,
)


class ParseDurationTest(unittest.TestCase):
    def test_each_unit(self):
        self.assertEqual(parse_duration("45s"), timedelta(seconds=45))
        self.assertEqual(parse_duration("30m"), timedelta(minutes=30))
        self.assertEqual(parse_duration("12h"), timedelta(hours=12))
        self.assertEqual(parse_duration("7d"), timedelta(days=7))
        self.assertEqual(parse_duration("2w"), timedelta(weeks=2))

    def test_whitespace_tolerated(self):
        self.assertEqual(parse_duration("  7d  "), timedelta(days=7))

    def test_uppercase_unit(self):
        self.assertEqual(parse_duration("7D"), timedelta(days=7))

    def test_bare_integer_rejected(self):
        with self.assertRaises(ValueError):
            parse_duration("7")

    def test_empty_rejected(self):
        with self.assertRaises(ValueError):
            parse_duration("")

    def test_bad_unit_rejected(self):
        with self.assertRaises(ValueError):
            parse_duration("7x")

    def test_garbage_rejected(self):
        with self.assertRaises(ValueError):
            parse_duration("seven days")


class ClampWorkersTest(unittest.TestCase):
    def test_within_range_unchanged(self):
        self.assertEqual(_clamp_workers(4), 4)
        self.assertEqual(_clamp_workers(1), 1)
        self.assertEqual(_clamp_workers(MAX_PARALLEL_ARTISTS), MAX_PARALLEL_ARTISTS)

    def test_below_floor_clamped_to_one(self):
        self.assertEqual(_clamp_workers(0), 1)
        self.assertEqual(_clamp_workers(-5), 1)

    def test_above_ceiling_clamped_to_max(self):
        self.assertEqual(_clamp_workers(999), MAX_PARALLEL_ARTISTS)
        self.assertEqual(_clamp_workers(MAX_PARALLEL_ARTISTS + 1), MAX_PARALLEL_ARTISTS)


def _album_record(title: str, year: int = 2000) -> dict:
    return {
        "title": title, "year": year, "thumb": None,
        "release_type": "Album", "source": "discogs", "source_priority": 0,
        "discogs_master_id": 1, "mb_release_group_id": None,
        "deezer_album_id": None,
    }


# ---------------------------------------------------------------------------
# Fake source clients + registry for orchestration tests
# ---------------------------------------------------------------------------

from sources import (  # noqa: E402
    RemoteAlbum, RemoteArtistMeta, RemoteTrack, SourceUnavailable,
)


class _FakeDiscogs:
    def __init__(self, albums=None, tracks=None, raises=False, meta=None,
                 resolve_map=None, release_tracks=None):
        # albums: list of (RemoteAlbum, master_id); tracks: {master_id: [RemoteTrack]}
        # release_tracks: {release_id: [RemoteTrack]} for standalone releases.
        self._albums = albums or []
        self._tracks = tracks or {}
        self._release_tracks = release_tracks or {}
        # Records the `classify` flag of each list_albums call, so a caller
        # that only wants titles can be held to not paying for typing.
        self.classify_calls: list[bool] = []
        self.concurrent_calls: list[bool] = []
        self.known_types_calls: list = []
        self._raises = raises
        self._meta = meta if meta is not None else RemoteArtistMeta()
        # resolve_map: {name -> discogs_id} for resolve_artist; unknown -> None.
        self._resolve_map = resolve_map or {}

    def get_artist_meta(self, artist_id):
        return self._meta

    def resolve_artist(self, name):
        return self._resolve_map.get(name)

    def list_albums(self, discogs_id, *, classify=True, known_types=None,
                    concurrent=True):
        if self._raises:
            raise RuntimeError("discogs boom")
        self.classify_calls.append(classify)
        self.concurrent_calls.append(concurrent)
        self.known_types_calls.append(known_types)
        return iter(self._albums)

    def fetch_tracks(self, master_id, strict=False):
        return self._tracks.get(int(master_id))

    def fetch_tracks_for_release(self, release_id, strict=False):
        return self._release_tracks.get(int(release_id))


class _FakeMB:
    def __init__(self, albums=None, tracks=None, resolve_map=None,
                 candidate_map=None, rg_titles=None):
        self._albums = albums or []
        self._tracks = tracks or {}
        self._resolve_map = resolve_map or {}
        # candidate_map: {name -> list[dict]} as search_artist_candidates
        # returns them; rg_titles: {mb_id -> set[str]} for the bounded probe.
        self._candidate_map = candidate_map or {}
        self._rg_titles = rg_titles or {}
        self.search_calls: list[str] = []
        self.probe_calls: list[str] = []

    def resolve_artist(self, name):
        return self._resolve_map.get(name)

    def search_artist_candidates(self, name):
        self.search_calls.append(name)
        return list(self._candidate_map.get(name, []))

    def release_group_titles(self, mb_id, limit=100):
        self.probe_calls.append(mb_id)
        return set(self._rg_titles.get(mb_id, set()))

    def list_albums(self, mb_id):
        return iter(self._albums)

    def fetch_tracks(self, rg_id, strict=False):
        return self._tracks.get(rg_id)


class _FakeDeezer:
    def __init__(self, albums=None, tracks=None, meta=None, resolve_map=None):
        # albums: list of (RemoteAlbum, deezer_album_id)
        self._albums = albums or []
        self._tracks = tracks or {}
        self._meta = meta if meta is not None else RemoteArtistMeta()
        self._resolve_map = resolve_map or {}

    def resolve_artist(self, name):
        return self._resolve_map.get(name)

    def get_artist_meta(self, deezer_artist_id):
        return self._meta

    def list_albums_with_catalog(self, deezer_id):
        return iter(self._albums)

    def list_albums(self, deezer_id):
        # The anchor-catalogue probe reads this; the real client yields bare
        # RemoteAlbums here and (album, id) pairs from the _with_catalog form.
        for album, _ in self._albums:
            yield album

    def build_catalog(self, deezer_id):
        from matching import normalize_title
        return {
            normalize_title(a.title): aid
            for a, aid in self._albums if aid
        }

    def fetch_tracks(self, album_id, strict=False):
        return self._tracks.get(int(album_id))


class _FakeLastfm:
    def __init__(self, bio=None, similar=None):
        self._bio = bio
        # similar: ranked list[dict] {name, mbid} the sync/related paths read.
        self._similar = similar or []
        self.calls: list[dict] = []
        self.similar_calls: list[dict] = []

    def artist_bio(self, *, mbid=None, name=None):
        self.calls.append({"mbid": mbid, "name": name})
        return self._bio

    def similar_artists(self, name, count=25, *, offset=0):
        self.similar_calls.append(
            {"name": name, "count": count, "offset": offset}
        )
        return list(self._similar)[offset:offset + count]


class _FakeListenBrainz:
    """Minimal ListenBrainz stand-in for the similar-artist union."""

    def __init__(self, similar_map=None):
        # similar_map: {seed_mbid -> list[dict] {name, mbid}}
        self._similar_map = similar_map or {}
        self.similar_calls: list[dict] = []

    def similar_artists(self, mbid, count=25, *, offset=0):
        self.similar_calls.append(
            {"mbid": mbid, "count": count, "offset": offset}
        )
        return list(self._similar_map.get(mbid, []))[offset:offset + count]


class _FakeRegistry:
    """Stand-in for sync.SourceRegistry: holds the source fakes and the
    same priority/ordered_sources surface sync.py consults."""

    def __init__(self, *, discogs=None, musicbrainz=None, deezer=None,
                 lastfm=None, listenbrainz=None,
                 order=("discogs", "musicbrainz", "deezer")):
        self.discogs = discogs or _FakeDiscogs()
        self.musicbrainz = musicbrainz or _FakeMB()
        self.deezer = deezer or _FakeDeezer()
        self.lastfm = lastfm or _FakeLastfm()
        # None models a partial registry (sync.py getattr-guards it).
        self.listenbrainz = listenbrainz
        self._order = list(order)

    def priority(self, source):
        try:
            return self._order.index(source.lower())
        except ValueError:
            return len(self._order)

    def ordered_sources(self):
        return list(self._order)


class CollectHelpersTest(unittest.TestCase):
    def test_collect_discogs_shape(self):
        reg = _FakeRegistry(discogs=_FakeDiscogs(albums=[
            (RemoteAlbum("Alpha", 2000, "Album", thumb="t", source_album_id="m1"), 100),
        ]))
        recs = sync._collect_discogs(reg, 10)
        self.assertEqual(len(recs), 1)
        self.assertEqual(recs[0]["title"], "Alpha")
        self.assertEqual(recs[0]["discogs_master_id"], 100)
        self.assertEqual(recs[0]["source"], "discogs")
        self.assertEqual(recs[0]["source_priority"], 0)

    def test_collect_discogs_keeps_standalone_release_id(self):
        # A Discogs type='release' item has no master page, so master_id is
        # None — but it does carry a release id, and /releases/{id} serves its
        # tracklist. Dropping it left the row with no source id at all, which
        # made the album permanently untrackable and its artist permanently
        # unstampable.
        reg = _FakeRegistry(discogs=_FakeDiscogs(albums=[
            (RemoteAlbum("Single", 1984, "Single", source_album_id="1469870"),
             None),
        ]))
        recs = sync._collect_discogs(reg, 10)
        self.assertIsNone(recs[0]["discogs_master_id"])
        self.assertEqual(recs[0]["discogs_release_id"], 1469870)

    def test_collect_discogs_keeps_release_id_for_masters_too(self):
        # For a master, list_albums resolves source_album_id to the master's
        # main_release — a real release id, NOT the master id, which belongs
        # to a separate id space and would fetch an unrelated record.
        reg = _FakeRegistry(discogs=_FakeDiscogs(albums=[
            (RemoteAlbum("Alpha", 2000, "Album", source_album_id="424930"), 100),
        ]))
        recs = sync._collect_discogs(reg, 10)
        self.assertEqual(recs[0]["discogs_master_id"], 100)
        self.assertEqual(recs[0]["discogs_release_id"], 424930)

    def test_anchor_probe_does_not_pay_for_release_typing(self):
        # The probe wants titles only. Discogs types a master by fetching its
        # main_release, so classifying here would cost one extra request per
        # item across the whole probe window on the artist-add path.
        dc = _FakeDiscogs(albums=[
            (RemoteAlbum("Alpha", 2000, "Album", source_album_id="1"), 100),
        ])
        from matching import normalize_title
        reg = _FakeRegistry(discogs=dc)
        titles = sync._anchor_titles(reg, "discogs", "10")
        self.assertEqual(titles, {normalize_title("Alpha")})
        self.assertEqual(dc.classify_calls, [False])
        # islice stops early: pages fetched ahead in parallel would be paid
        # for and never read.
        self.assertEqual(dc.concurrent_calls, [False])

    def test_collect_discogs_asks_for_typing(self):
        dc = _FakeDiscogs(albums=[
            (RemoteAlbum("Alpha", 2000, "Album", source_album_id="1"), 100),
        ])
        sync._collect_discogs(_FakeRegistry(discogs=dc), 10)
        self.assertEqual(dc.classify_calls, [True])

    def test_collect_discogs_forwards_known_types(self):
        dc = _FakeDiscogs(albums=[
            (RemoteAlbum("Alpha", 2000, "Album", source_album_id="1"), 100),
        ])
        known = {"alpha": "Single"}
        sync._collect_discogs(_FakeRegistry(discogs=dc), 10, known_types=known)
        self.assertEqual(dc.known_types_calls, [known])

    def test_collect_discogs_tolerates_master_without_main_release(self):
        reg = _FakeRegistry(discogs=_FakeDiscogs(albums=[
            (RemoteAlbum("Alpha", 2000, "Album", source_album_id=None), 100),
        ]))
        recs = sync._collect_discogs(reg, 10)
        self.assertEqual(recs[0]["discogs_master_id"], 100)
        self.assertIsNone(recs[0]["discogs_release_id"])

    def test_collect_musicbrainz_uses_source_album_id_as_rg(self):
        reg = _FakeRegistry(musicbrainz=_FakeMB(albums=[
            RemoteAlbum("Beta", 2001, "EP", source_album_id="rg-uuid"),
        ]))
        recs = sync._collect_musicbrainz(reg, "mbid")
        self.assertEqual(recs[0]["mb_release_group_id"], "rg-uuid")
        self.assertEqual(recs[0]["source"], "musicbrainz")

    def test_collect_deezer_returns_catalog(self):
        reg = _FakeRegistry(deezer=_FakeDeezer(albums=[
            (RemoteAlbum("Gamma", 2002, "Album", source_album_id="55"), 55),
        ]))
        recs, catalog = sync._collect_deezer(reg, 20)
        self.assertEqual(recs[0]["deezer_album_id"], 55)
        # catalog maps normalized title -> deezer id for later track fetch.
        self.assertEqual(set(catalog.values()), {55})


def _stub_art_cache(case):
    """Neutralise the art-cache warm-up for a fixture that runs sync_artist.

    `sync_artist` ends in `_warm_art_for_artist`, which builds a REAL
    `ArtCache` and fetches every album's cover. A fixture album carrying an
    `mb_release_group_id` gets a Cover Art Archive URL derived from it, so
    these tests were opening live HTTPS connections to coverartarchive.org --
    a couple of seconds each (most of it building an SSL context), and a
    dependency on the internet that no assertion here wants. Warming failures
    are swallowed, so nothing ever went red to say so.

    Tests that are actually ABOUT warming patch `art_cache.cache_for`
    themselves inside the test; that patch nests inside this one and wins.
    """
    patcher = patch("art_cache.cache_for",
                    return_value=SimpleNamespace(warm=lambda *a, **kw: 0))
    patcher.start()
    case.addCleanup(patcher.stop)


class _SyncDBFixture(unittest.TestCase):
    def setUp(self):
        # ignore_cleanup_errors: sync_all_artists runs work on pool threads,
        # each of which caches its own SQLite connection (Database closes only
        # the calling thread's). Those linger briefly after the pool shuts
        # down, and on Windows an open handle blocks deleting the file. The
        # connections are released when the threads exit; tolerating the
        # transient cleanup error keeps the test from flaking on that race.
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db = Database(str(Path(self._tmp.name) / "test.db"))
        self.db.init()
        _stub_art_cache(self)

    def tearDown(self):
        self.db.close()
        self._tmp.cleanup()


class _GateOffFixture(_SyncDBFixture):
    """Fixture with the A5 identity gate turned OFF.

    `SEEKR_PROVE_IDENTITY` is ON by default since v2, and with it on the add
    path never runs a name search — which is the whole point of the gate, and
    which would make every assertion in these classes vacuously pass. What
    they cover is the FALLBACK path, the one an operator gets when they turn
    the gate off. That path is still reachable, so it still has to work, and
    it is pinned here rather than left to a default that has now moved once.
    """

    def setUp(self):
        super().setUp()
        self.db.set_setting("config.SEEKR_PROVE_IDENTITY", "0")


class SyncArtistTest(_SyncDBFixture):
    def _add_discogs_artist(self):
        aid, _ = self.db.add_artist(
            source="discogs", source_artist_id="10",
            name="Test", discogs_id=10, monitor_mode="all",
        )
        return aid

    def test_full_sync_upserts_albums_and_tracks_and_stamps(self):
        aid = self._add_discogs_artist()
        reg = _FakeRegistry(
            order=("discogs",),
            discogs=_FakeDiscogs(
                albums=[(RemoteAlbum("Alpha", 2000, "Album", source_album_id="100"), 100)],
                tracks={100: [RemoteTrack(1, 1, "Song A")]},
            ),
        )
        report = sync.sync_artist(reg, self.db, aid)
        self.assertEqual(report.albums_synced, 1)
        self.assertEqual(report.tracks_fetched, 1)
        self.assertEqual(report.errors, [])
        # Album + tracks persisted.
        albums = self.db.get_albums_for_artist(aid)
        self.assertEqual(albums[0]["title"], "Alpha")
        self.assertIsNotNone(albums[0]["tracks_synced_at"])
        # synced_at stamped because everything completed cleanly.
        self.assertIsNotNone(self.db.get_artist(aid)["synced_at"])

    def test_error_prevents_synced_at_stamp(self):
        aid = self._add_discogs_artist()
        reg = _FakeRegistry(order=("discogs",), discogs=_FakeDiscogs(raises=True))
        report = sync.sync_artist(reg, self.db, aid)
        self.assertTrue(report.errors)
        self.assertIsNone(self.db.get_artist(aid)["synced_at"])

    def _alpha_registry(self, discogs):
        return _FakeRegistry(order=("discogs",), discogs=discogs)

    def _alpha(self):
        return [(RemoteAlbum("Alpha", 2000, "Album", source_album_id="100"), 100)]

    def test_a_source_outage_on_the_check_prevents_stamp(self):
        # No tracks, and the strict check could not hear from Discogs: that
        # is an outage, not a verdict -- nothing is stamped, so the album and
        # the artist are both retried next sync.
        class _Down(_FakeDiscogs):
            def fetch_tracks(self, master_id, strict=False):
                if strict:
                    raise SourceUnavailable("discogs down")
                return None

        aid = self._add_discogs_artist()
        sync.sync_artist(self._alpha_registry(_Down(albums=self._alpha())),
                         self.db, aid)
        self.assertIsNone(self.db.get_artist(aid)["synced_at"])
        album = self.db.get_albums_for_artist(aid)[0]
        self.assertIsNone(album["tracks_checked_at"])
        self.assertTrue(self.db.artist_needs_track_sync(aid))

    def test_every_source_answering_empty_stamps_and_parks_the_album(self):
        # Every source answered and none has a tracklist: the album is
        # recorded as checked, so it no longer blocks synced_at -- before
        # m048 such an album kept its artist unstamped forever.
        aid = self._add_discogs_artist()
        sync.sync_artist(
            self._alpha_registry(_FakeDiscogs(albums=self._alpha(), tracks={})),
            self.db, aid)
        self.assertIsNotNone(self.db.get_artist(aid)["synced_at"])
        album = self.db.get_albums_for_artist(aid)[0]
        self.assertIsNotNone(album["tracks_checked_at"])
        self.assertIsNone(album["tracks_synced_at"])
        self.assertFalse(self.db.artist_needs_track_sync(aid))

    def test_a_parked_album_is_not_asked_again_inside_the_window(self):
        calls: list[bool] = []

        class _Counting(_FakeDiscogs):
            def fetch_tracks(self, master_id, strict=False):
                calls.append(strict)
                return None

        aid = self._add_discogs_artist()
        reg = self._alpha_registry(_Counting(albums=self._alpha()))
        sync.sync_artist(reg, self.db, aid)
        # One strict fetch: every source answered it, so its "no tracklist"
        # is the verdict -- no second round to confirm what was just said.
        self.assertEqual(calls, [True])
        self.assertIsNotNone(self.db.get_albums_for_artist(aid)[0]["tracks_checked_at"])
        sync.sync_artist(reg, self.db, aid)
        self.assertEqual(calls, [True])

    def test_a_parked_album_is_asked_again_after_the_window(self):
        from db import TRACKS_RECHECK_DAYS
        aid = self._add_discogs_artist()
        sync.sync_artist(
            self._alpha_registry(_FakeDiscogs(albums=self._alpha(), tracks={})),
            self.db, aid)
        album = self.db.get_albums_for_artist(aid)[0]
        stale = album["tracks_checked_at"] - TRACKS_RECHECK_DAYS * 86400 - 1
        with self.db._tx() as conn:
            conn.execute("UPDATE albums SET tracks_checked_at = ? WHERE id = ?",
                         (stale, album["id"]))
        self.assertTrue(self.db.artist_needs_track_sync(aid))
        self.assertEqual(
            [a["id"] for a in self.db.get_albums_needing_tracks(aid)],
            [album["id"]])

    def test_the_strict_check_saves_a_tracklist_the_fetch_missed(self):
        # The fetch met a transient failure and moved on with nothing; the
        # check asks again and saves what it gets rather than parking the
        # album.
        class _Flaky(_FakeDiscogs):
            asked = 0

            def fetch_tracks(self, master_id, strict=False):
                type(self).asked += 1
                if type(self).asked == 1:
                    raise SourceUnavailable("discogs: transient")
                return [RemoteTrack(1, 1, "Song A", 200)]

        aid = self._add_discogs_artist()
        report = sync.sync_artist(
            self._alpha_registry(_Flaky(albums=self._alpha())), self.db, aid)
        self.assertEqual(report.tracks_fetched, 1)
        album = self.db.get_albums_for_artist(aid)[0]
        self.assertIsNotNone(album["tracks_synced_at"])
        self.assertIsNone(album["tracks_checked_at"])

    def test_an_album_with_no_source_id_does_not_block_the_stamp(self):
        # The measured case (m048): a row no source lists any more, with
        # every id NULL. Nothing can be asked, so it is checked at no cost.
        aid = self._add_discogs_artist()
        self.db.upsert_albums(aid, [{
            "title": "Orphan", "year": 1990, "thumb": None,
            "release_type": "Album", "source": "discogs", "source_priority": 0,
            "discogs_master_id": None, "discogs_release_id": None,
            "mb_release_group_id": None, "deezer_album_id": None,
        }])
        reg = self._alpha_registry(_FakeDiscogs(
            albums=self._alpha(),
            tracks={100: [RemoteTrack(1, 1, "Song A", 200)]}))
        sync.sync_artist(reg, self.db, aid)
        self.assertIsNotNone(self.db.get_artist(aid)["synced_at"])

    def test_deezer_unconsulted_for_an_idless_album_is_an_outage(self):
        # The artist has a Deezer id, but the catalog that would resolve the
        # album's Deezer id by title was never built (listing failed): Deezer
        # was not asked, so no verdict may be recorded.
        aid, _ = self.db.add_artist(
            source="discogs", source_artist_id="10", name="Test",
            discogs_id=10, deezer_id=77, monitor_mode="all")

        class _DeezerDown(_FakeDeezer):
            def list_albums_with_catalog(self, deezer_id):
                raise SourceUnavailable("deezer down")

        reg = _FakeRegistry(
            order=("discogs", "deezer"),
            discogs=_FakeDiscogs(albums=self._alpha(), tracks={}),
            deezer=_DeezerDown())
        sync.sync_artist(reg, self.db, aid)
        album = self.db.get_albums_for_artist(aid)[0]
        self.assertIsNone(album["deezer_album_id"])
        self.assertIsNone(album["tracks_checked_at"])

    def test_fetch_tracks_false_skips_track_phase(self):
        aid = self._add_discogs_artist()
        reg = _FakeRegistry(
            order=("discogs",),
            discogs=_FakeDiscogs(
                albums=[(RemoteAlbum("Alpha", 2000, "Album", source_album_id="100"), 100)],
                tracks={100: [RemoteTrack(1, 1, "Song A")]},
            ),
        )
        report = sync.sync_artist(reg, self.db, aid, fetch_tracks=False)
        self.assertEqual(report.tracks_fetched, 0)
        album = self.db.get_albums_for_artist(aid)[0]
        self.assertIsNone(album["tracks_synced_at"])

    def test_missing_artist_raises(self):
        reg = _FakeRegistry()
        with self.assertRaises(ValueError):
            sync.sync_artist(reg, self.db, 999_999)


class AddAndSyncArtistFusionTest(_GateOffFixture):
    """add_and_sync_artist must not fuse a distinct same-named artist into an
    existing row via a *name-resolved* cross-ref (the conflation that defeated
    the Mode-A rebind: Portuguese 'Mísia' collapsing into Japanese 'MISIA')."""

    JP = "11111111-1111-4111-8111-111111111111"
    PT = "22222222-2222-4222-8222-222222222222"

    def _seed_existing(self, *, mb_id, deezer_id):
        aid, _ = self.db.add_artist(
            source="musicbrainz" if mb_id else "deezer",
            source_artist_id=mb_id or str(deezer_id),
            name="MISIA", mb_id=mb_id, deezer_id=deezer_id, monitor_mode="all",
        )
        return aid

    def test_distinct_mb_artist_is_added_not_fused(self):
        # Existing JP MISIA owns Deezer id 999. Adding the PT Mísia (its own MB
        # id) must NOT borrow 999 by name and collapse into the JP row.
        jp = self._seed_existing(mb_id=self.JP, deezer_id=999)
        reg = _FakeRegistry(
            order=("musicbrainz",),
            musicbrainz=_FakeMB(albums=[
                RemoteAlbum("Animal Sentimental", 2022, "Album",
                            source_album_id="rg1")],
                tracks={"rg1": [RemoteTrack(1, 1, "t")]}),
            deezer=_FakeDeezer(resolve_map={"Mísia": 999}),  # name-collision
            discogs=_FakeDiscogs(resolve_map={}),
        )
        result = sync.add_and_sync_artist(
            reg, self.db, source="musicbrainz", source_artist_id=self.PT,
            name="Mísia", mb_id=self.PT)
        self.assertEqual(result["status"], "ok")
        self.assertNotEqual(result["artist_id"], jp)
        new = self.db.get_artist(result["artist_id"])
        self.assertIsNone(new["deezer_id"])   # colliding cross-ref dropped
        self.assertEqual(new["mb_id"], self.PT)
        # JP row untouched.
        self.assertEqual(self.db.get_artist(jp)["deezer_id"], 999)

    def test_same_artist_not_over_dropped(self):
        # When the colliding row can't be proven distinct (it has no mb_id),
        # keep the old behaviour: attach the cross-ref and let dedup merge, so
        # one artist isn't duplicated.
        owner = self._seed_existing(mb_id=None, deezer_id=999)
        reg = _FakeRegistry(
            order=("musicbrainz",),
            musicbrainz=_FakeMB(),
            deezer=_FakeDeezer(resolve_map={"Mísia": 999}),
            discogs=_FakeDiscogs(resolve_map={}),
        )
        result = sync.add_and_sync_artist(
            reg, self.db, source="musicbrainz", source_artist_id=self.PT,
            name="Mísia", mb_id=self.PT)
        # deezer 999 still attached → add_artist dedups into the owner row.
        self.assertEqual(result["status"], "exists")
        self.assertEqual(result["artist_id"], owner)


class AddAndSyncArtistEmptyResolutionTest(_SyncDBFixture):
    """An add whose initial sync succeeds and finds NOTHING resolved to the
    wrong identity.

    add_and_sync_artist only rolled the new row back when sync_artist *raised*.
    A sync that completed cleanly with zero albums returned "ok", so the row was
    kept — and because it had no errors, synced_at was stamped, which puts it
    permanently outside --skip-synced-within. The result is a shell row nothing
    ever revisits, for an identity with no catalogue: exactly what the importers
    produced (an MB entity of the right name holding no release groups).

    The distinction that must survive: zero albums *with* errors is a transient
    source failure, not a bad identity. synced_at is withheld there, so the next
    sync heals it, and the row must be kept.
    """

    MB = "33333333-3333-4333-8333-333333333333"

    def _registry(self, albums=(), explode_deezer=False):
        deezer = _FakeDeezer(resolve_map={})
        if explode_deezer:
            def _boom(_name):
                raise RuntimeError("deezer down")
            deezer.resolve_artist = _boom
        return _FakeRegistry(
            order=("musicbrainz",),
            musicbrainz=_FakeMB(
                albums=list(albums),
                tracks={"rg1": [RemoteTrack(1, 1, "t")]}),
            deezer=deezer,
            discogs=_FakeDiscogs(resolve_map={}),
        )

    def test_clean_sync_finding_no_releases_is_not_persisted(self):
        reg = self._registry(albums=())
        result = sync.add_and_sync_artist(
            reg, self.db, source="musicbrainz", source_artist_id=self.MB,
            name="Ghost", mb_id=self.MB, drop_if_empty=True)
        self.assertEqual(result["status"], "empty")
        # The row is gone: an identity with no catalogue is a failed
        # resolution, not an artist.
        self.assertIsNone(self.db.get_artist(result["artist_id"]))

    def test_a_sync_that_found_releases_is_kept(self):
        reg = self._registry(albums=[
            RemoteAlbum("Real Record", 2020, "Album", source_album_id="rg1")])
        result = sync.add_and_sync_artist(
            reg, self.db, source="musicbrainz", source_artist_id=self.MB,
            name="Ghost", mb_id=self.MB, drop_if_empty=True)
        self.assertEqual(result["status"], "ok")
        self.assertIsNotNone(self.db.get_artist(result["artist_id"]))

    def test_zero_releases_after_a_source_error_is_kept_for_retry(self):
        # Nothing was found because a source failed, not because the identity is
        # wrong. sync_artist withholds synced_at when it has errors, so a later
        # sync fills this row in — dropping it would discard a real artist over
        # a transient outage.
        reg = self._registry(albums=(), explode_deezer=True)
        reg.musicbrainz.list_albums = MagicMock(
            side_effect=RuntimeError("mb down"))
        result = sync.add_and_sync_artist(
            reg, self.db, source="musicbrainz", source_artist_id=self.MB,
            name="Ghost", mb_id=self.MB, drop_if_empty=True)
        self.assertEqual(result["status"], "ok")
        row = self.db.get_artist(result["artist_id"])
        self.assertIsNotNone(row)
        self.assertIsNone(row["synced_at"])   # so a later sync revisits it

    def test_default_keeps_the_row_so_the_add_page_is_unchanged(self):
        # POST /artists and the Add page hand over an artist the operator picked
        # deliberately; refusing it is a separate product decision. The guard is
        # opt-in and only the importers ask for it.
        reg = self._registry(albums=())
        result = sync.add_and_sync_artist(
            reg, self.db, source="musicbrainz", source_artist_id=self.MB,
            name="Ghost", mb_id=self.MB)
        self.assertEqual(result["status"], "ok")
        self.assertIsNotNone(self.db.get_artist(result["artist_id"]))


class AddAndSyncArtistCrossRefBackfillTest(_GateOffFixture):
    """An add that dedups into an existing row must leave the cross-refs it
    resolved *on* that row, instead of discarding them and re-resolving them
    on the next run.

    The production shape is the `Tiësto` collection folder: Seekr holds row
    'DJ Tiësto' (source=discogs, discogs 6197, deezer 434, mb_id NULL). The
    folder matches it by no cheap tier, so every scan resolves the MB artist
    from the file's tag, POSTs it, and the server name-resolves Discogs 6197
    straight back onto the same row — three upstream calls, every run, for an
    answer nothing keeps.
    """

    MB = "aabb1d9f-be12-45b3-a84d-a1fc3e8181fd"

    def test_a_dedup_by_index_collision_backfills_the_missing_mb_id(self):
        existing, _ = self.db.add_artist(
            source="discogs", source_artist_id="6197", name="DJ Tiësto",
            discogs_id=6197, deezer_id=434, monitor_mode="all",
        )
        reg = _FakeRegistry(
            order=("musicbrainz",),
            musicbrainz=_FakeMB(),
            # The name search finds the same artist's Discogs id, so the INSERT
            # collides with the unique partial index on discogs_id.
            discogs=_FakeDiscogs(resolve_map={"Tiësto": 6197}),
            deezer=_FakeDeezer(resolve_map={}),
        )
        result = sync.add_and_sync_artist(
            reg, self.db, source="musicbrainz", source_artist_id=self.MB,
            name="Tiësto", mb_id=self.MB)

        self.assertEqual(result["status"], "exists")
        self.assertEqual(result["artist_id"], existing)
        # discogs_id is reported but refused — the row already holds 6197,
        # which is how the INSERT collided in the first place.
        self.assertEqual(result["cross_refs_written"],
                         {"mb_id": True, "discogs_id": False})
        # The point of the exercise: the next scan binds on the tag.
        self.assertEqual(self.db.get_artist(existing)["mb_id"], self.MB)

    def test_the_cross_ref_pre_check_path_backfills_too(self):
        # Caller supplies deezer 434 (a fact from the file's tag), which finds
        # the row before any name resolution runs; its mb_id is still missing.
        existing, _ = self.db.add_artist(
            source="discogs", source_artist_id="6197", name="DJ Tiësto",
            discogs_id=6197, deezer_id=434, monitor_mode="all",
        )
        reg = _FakeRegistry(order=("musicbrainz",), musicbrainz=_FakeMB(),
                            discogs=_FakeDiscogs(), deezer=_FakeDeezer())
        result = sync.add_and_sync_artist(
            reg, self.db, source="musicbrainz", source_artist_id=self.MB,
            name="Tiësto", mb_id=self.MB, deezer_id=434)

        self.assertEqual(result["status"], "exists")
        self.assertEqual(result["existed_by"], "cross_ref")
        self.assertEqual(result["cross_refs_written"],
                         {"mb_id": True, "deezer_id": False})
        self.assertEqual(self.db.get_artist(existing)["mb_id"], self.MB)

    def test_an_existing_mb_id_is_left_alone(self):
        # Reached via the pre-check: the caller supplies deezer 434, which
        # finds the row outright. The row's own mb_id stands.
        other = "99999999-9999-4999-8999-999999999999"
        existing, _ = self.db.add_artist(
            source="discogs", source_artist_id="6197", name="DJ Tiësto",
            discogs_id=6197, deezer_id=434, mb_id=other, monitor_mode="all",
        )
        reg = _FakeRegistry(order=("musicbrainz",), musicbrainz=_FakeMB(),
                            discogs=_FakeDiscogs(), deezer=_FakeDeezer())
        result = sync.add_and_sync_artist(
            reg, self.db, source="musicbrainz", source_artist_id=self.MB,
            name="Tiësto", mb_id=self.MB, deezer_id=434)

        self.assertEqual(result["status"], "exists")
        self.assertEqual(result["cross_refs_written"],
                         {"mb_id": False, "deezer_id": False})
        self.assertEqual(self.db.get_artist(existing)["mb_id"], other)

    def test_the_fusion_guard_keeps_the_collision_path_to_rows_without_an_mb_id(self):
        # Not a backfill case, but the reason the collision path is safe to
        # persist from: when the colliding row HAS an mb_id and it differs,
        # _resolve_distinct drops the name-resolved id, no collision happens,
        # and the artist lands as its own row. So the inference is only ever
        # stored on a row that had no mb_id to contradict it.
        other = "99999999-9999-4999-8999-999999999999"
        existing, _ = self.db.add_artist(
            source="discogs", source_artist_id="6197", name="DJ Tiësto",
            discogs_id=6197, mb_id=other, monitor_mode="all",
        )
        reg = _FakeRegistry(order=("musicbrainz",), musicbrainz=_FakeMB(),
                            discogs=_FakeDiscogs(resolve_map={"Tiësto": 6197}),
                            deezer=_FakeDeezer())
        result = sync.add_and_sync_artist(
            reg, self.db, source="musicbrainz", source_artist_id=self.MB,
            name="Tiësto", mb_id=self.MB)

        self.assertEqual(result["status"], "ok")
        self.assertNotEqual(result["artist_id"], existing)
        self.assertEqual(self.db.get_artist(existing)["mb_id"], other)

    def test_a_fresh_add_reports_no_backfill(self):
        reg = _FakeRegistry(
            order=("musicbrainz",),
            musicbrainz=_FakeMB(albums=[
                RemoteAlbum("Elements of Life", 2007, "Album",
                            source_album_id="rg1")],
                tracks={"rg1": [RemoteTrack(1, 1, "t")]}),
            discogs=_FakeDiscogs(), deezer=_FakeDeezer(),
        )
        result = sync.add_and_sync_artist(
            reg, self.db, source="musicbrainz", source_artist_id=self.MB,
            name="Tiësto", mb_id=self.MB)
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["cross_refs_written"], {})


class SyncAllArtistsTest(_SyncDBFixture):
    def _seed(self):
        ids = {}
        for sid, name in (("1", "Apple"), ("2", "Apricot"), ("3", "Banana")):
            aid, _ = self.db.add_artist(
                source="discogs", source_artist_id=sid, name=name,
                discogs_id=int(sid), monitor_mode="none",  # no albums to sync
            )
            ids[name] = aid
        return ids

    def test_no_filter_syncs_all(self):
        self._seed()
        reg = _FakeRegistry(order=("discogs",))
        reports = sync.sync_all_artists(reg, self.db, max_workers=2)
        self.assertEqual(len(reports), 3)

    def test_name_prefix_filter(self):
        self._seed()
        reg = _FakeRegistry(order=("discogs",))
        reports = sync.sync_all_artists(
            reg, self.db, max_workers=2, name_prefix="Ap",
        )
        self.assertEqual(
            {r.artist_name for r in reports}, {"Apple", "Apricot"},
        )

    def test_skip_synced_within_excludes_recent(self):
        ids = self._seed()
        # Mark one as just-synced; it should be skipped.
        self.db.update_artist_synced_at(ids["Apple"])
        reg = _FakeRegistry(order=("discogs",))
        reports = sync.sync_all_artists(
            reg, self.db, max_workers=2,
            skip_synced_within=timedelta(days=1),
        )
        self.assertNotIn("Apple", {r.artist_name for r in reports})
        self.assertEqual(len(reports), 2)

    def test_no_matches_returns_empty(self):
        self._seed()
        reg = _FakeRegistry(order=("discogs",))
        reports = sync.sync_all_artists(
            reg, self.db, max_workers=2, name_prefix="zzz",
        )
        self.assertEqual(reports, [])


class BackfillDiscogsIdsTest(_SyncDBFixture):
    def _add_mb_artist(self, name, mb_id):
        aid, _ = self.db.add_artist(
            source="musicbrainz", source_artist_id=mb_id, name=name,
            mb_id=mb_id, monitor_mode="none",
        )
        return aid

    def test_fills_missing_discogs_id(self):
        aid = self._add_mb_artist("Radiohead", "mb-1")
        reg = _FakeRegistry(
            order=("musicbrainz",),
            discogs=_FakeDiscogs(resolve_map={"Radiohead": 45}),
        )
        summary = sync.backfill_discogs_ids(reg, self.db)
        self.assertEqual(self.db.get_artist(aid)["discogs_id"], 45)
        self.assertEqual(summary["filled"], 1)
        self.assertEqual(summary["unresolved"], 0)

    def test_strips_disambiguation_before_resolving(self):
        # Stored name keeps the Discogs "(2)" suffix; resolution uses the
        # stripped name, so the map keys on the bare name.
        aid = self._add_mb_artist("Nirvana (2)", "mb-2")
        reg = _FakeRegistry(
            order=("musicbrainz",),
            discogs=_FakeDiscogs(resolve_map={"Nirvana": 7}),
        )
        sync.backfill_discogs_ids(reg, self.db)
        self.assertEqual(self.db.get_artist(aid)["discogs_id"], 7)

    def test_unresolved_left_null(self):
        aid = self._add_mb_artist("Obscure", "mb-3")
        reg = _FakeRegistry(order=("musicbrainz",), discogs=_FakeDiscogs())
        summary = sync.backfill_discogs_ids(reg, self.db)
        self.assertIsNone(self.db.get_artist(aid)["discogs_id"])
        self.assertEqual(summary["unresolved"], 1)
        self.assertEqual(summary["filled"], 0)

    def test_existing_id_not_clobbered_and_skipped(self):
        # An artist that already has a discogs_id isn't re-resolved.
        aid, _ = self.db.add_artist(
            source="discogs", source_artist_id="99", name="Anchored",
            discogs_id=99, monitor_mode="none",
        )
        reg = _FakeRegistry(
            order=("discogs",),
            discogs=_FakeDiscogs(resolve_map={"Anchored": 1234}),
        )
        summary = sync.backfill_discogs_ids(reg, self.db)
        self.assertEqual(self.db.get_artist(aid)["discogs_id"], 99)
        self.assertEqual(summary["without_discogs_id"], 0)

    def test_collision_with_existing_owner_skipped(self):
        # Resolved id already belongs to another artist -> skip, don't fight
        # the UNIQUE index.
        self.db.add_artist(
            source="discogs", source_artist_id="500", name="Owner",
            discogs_id=500, monitor_mode="none",
        )
        aid = self._add_mb_artist("Duplicate", "mb-4")
        reg = _FakeRegistry(
            order=("musicbrainz",),
            discogs=_FakeDiscogs(resolve_map={"Duplicate": 500}),
        )
        summary = sync.backfill_discogs_ids(reg, self.db)
        self.assertIsNone(self.db.get_artist(aid)["discogs_id"])
        self.assertEqual(summary["skipped_collision"], 1)
        self.assertEqual(summary["filled"], 0)

    def test_concurrent_claim_counted_as_collision_and_walk_continues(self):
        # The owner pre-check isn't atomic with the UPDATE: simulate a row
        # claiming the id in that window by blinding the pre-check while the
        # UNIQUE index still sees the owner. The IntegrityError must be
        # absorbed as a collision, not abort the walk.
        self.db.add_artist(
            source="discogs", source_artist_id="500", name="Owner",
            discogs_id=500, monitor_mode="none",
        )
        racer = self._add_mb_artist("Racer", "mb-r")
        survivor = self._add_mb_artist("Survivor", "mb-s")
        reg = _FakeRegistry(
            order=("musicbrainz",),
            discogs=_FakeDiscogs(resolve_map={"Racer": 500, "Survivor": 7}),
        )
        with patch.object(self.db, "find_artist_by_any_cross_ref",
                          return_value=None):
            summary = sync.backfill_discogs_ids(reg, self.db)
        self.assertIsNone(self.db.get_artist(racer)["discogs_id"])
        self.assertEqual(self.db.get_artist(survivor)["discogs_id"], 7)
        self.assertEqual(summary["skipped_collision"], 1)
        self.assertEqual(summary["filled"], 1)

    def test_name_prefix_narrows_scope(self):
        a = self._add_mb_artist("Apple", "mb-a")
        b = self._add_mb_artist("Banana", "mb-b")
        reg = _FakeRegistry(
            order=("musicbrainz",),
            discogs=_FakeDiscogs(resolve_map={"Apple": 1, "Banana": 2}),
        )
        sync.backfill_discogs_ids(reg, self.db, name_prefix="App")
        self.assertEqual(self.db.get_artist(a)["discogs_id"], 1)
        self.assertIsNone(self.db.get_artist(b)["discogs_id"])


class FetchSingleAlbumTest(_SyncDBFixture):
    def _album(self, **cols):
        aid, _ = self.db.add_artist(
            source="discogs", source_artist_id="1", name="A",
            discogs_id=10, monitor_mode="all",
        )
        self.db.upsert_albums(aid, [{
            "title": "Alb", "year": 2000, "thumb": None, "release_type": "Album",
            "source": "discogs", "source_priority": 0,
            "discogs_master_id": cols.get("discogs_master_id", 100),
            "mb_release_group_id": None, "deezer_album_id": None,
        }])
        return self.db.get_albums_for_artist(aid)[0]["id"]

    def test_returns_tracks_for_existing_album(self):
        album_id = self._album()
        reg = _FakeRegistry(
            order=("discogs",),
            discogs=_FakeDiscogs(tracks={100: [RemoteTrack(1, 1, "X")]}),
        )
        tracks = sync.fetch_tracks_for_single_album(reg, self.db, album_id)
        self.assertEqual(len(tracks), 1)

    def test_none_for_missing_album(self):
        reg = _FakeRegistry(order=("discogs",))
        self.assertIsNone(
            sync.fetch_tracks_for_single_album(reg, self.db, 999_999),
        )


class FetchTracksOnlyCatalogTest(_SyncDBFixture):
    def test_builds_deezer_catalog_when_album_lacks_id(self):
        # Artist has a deezer_id and an album with no deezer_album_id and no
        # tracks -> the lazy catalog build path runs and resolves the id.
        aid, _ = self.db.add_artist(
            source="deezer", source_artist_id="77", name="A",
            deezer_id=77, monitor_mode="all",
        )
        self.db.upsert_albums(aid, [{
            "title": "Gamma", "year": 2002, "thumb": None, "release_type": "Album",
            "source": "deezer", "source_priority": 0, "discogs_master_id": None,
            "mb_release_group_id": None, "deezer_album_id": None,
        }])
        reg = _FakeRegistry(
            order=("deezer",),
            deezer=_FakeDeezer(
                albums=[(RemoteAlbum("Gamma", 2002, "Album", source_album_id="55"), 55)],
                tracks={55: [RemoteTrack(1, 1, "Song")]},
            ),
        )
        fetched = sync.fetch_tracks_only_for_artist(reg, self.db, aid)
        self.assertEqual(fetched, 1)


class SourceRegistryTest(unittest.TestCase):
    """priority/ordered_sources are pure parsing over SOURCE_PRIORITY; the
    clients are constructed but make no network calls at init."""

    def _registry(self, priority_str):
        return SourceRegistry(
            discogs_token="", mb_token="", deezer_token="",
            user_agent="ua", mb_user_agent="ua ( e@x.com )",
            priority_str=priority_str,
        )

    def test_priority_order(self):
        reg = self._registry("deezer,discogs,musicbrainz")
        try:
            self.assertEqual(reg.priority("deezer"), 0)
            self.assertEqual(reg.priority("musicbrainz"), 2)
            # Unknown source sorts after all configured ones.
            self.assertEqual(reg.priority("unknown"), 3)
            self.assertEqual(
                reg.ordered_sources(), ["deezer", "discogs", "musicbrainz"],
            )
        finally:
            reg.close()


class DefaultParallelArtistsTest(unittest.TestCase):
    def _resolve(self, db=None, **env):
        full = {"MAX_WORKERS": "", "PROXY_IP_COUNT": ""}
        full.update(env)
        with patch.dict(os.environ, full, clear=False):
            return default_parallel_artists(db)

    def test_falls_back_to_four(self):
        self.assertEqual(self._resolve(), 4)

    def test_tracks_proxy_ip_count(self):
        self.assertEqual(self._resolve(PROXY_IP_COUNT="6"), 6)

    def test_max_workers_wins(self):
        self.assertEqual(self._resolve(MAX_WORKERS="10", PROXY_IP_COUNT="6"), 10)

    def test_clamped_to_max(self):
        self.assertEqual(self._resolve(MAX_WORKERS="999"), MAX_PARALLEL_ARTISTS)

    def test_invalid_max_workers_falls_through(self):
        self.assertEqual(self._resolve(MAX_WORKERS="abc", PROXY_IP_COUNT="6"), 6)


class DefaultParallelArtistsDbOverrideTest(unittest.TestCase):
    """The worker default resolves DB overrides (UI edits) before the env,
    at call time — the live-apply half of the editable-settings work."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db = Database(str(Path(self._tmp.name) / "test.db"))
        self.db.init()

    def tearDown(self):
        self.db.close()
        self._tmp.cleanup()

    def _resolve(self, **env):
        full = {"MAX_WORKERS": "", "PROXY_IP_COUNT": ""}
        full.update(env)
        with patch.dict(os.environ, full, clear=False):
            return default_parallel_artists(self.db)

    def test_db_max_workers_beats_env(self):
        self.db.set_setting("config.MAX_WORKERS", "12")
        self.assertEqual(self._resolve(MAX_WORKERS="3"), 12)

    def test_db_proxy_ip_count_beats_env(self):
        self.db.set_setting("config.PROXY_IP_COUNT", "8")
        self.assertEqual(self._resolve(PROXY_IP_COUNT="2"), 8)

    def test_no_override_falls_back_to_env_chain(self):
        self.assertEqual(self._resolve(PROXY_IP_COUNT="6"), 6)
        self.assertEqual(self._resolve(), 4)


class BuildSourcesFromEnvTest(unittest.TestCase):
    def test_builds_registry_with_defaults(self):
        with patch.dict(os.environ, {
            "DISCOGS_TOKEN": "", "MB_TOKEN": "", "DEEZER_TOKEN": "",
            "PROXY_URL": "", "RATE_LIMIT_PROFILE": "default",
        }, clear=False):
            reg = build_sources_from_env()
        try:
            self.assertIsInstance(reg, SourceRegistry)
            self.assertEqual(reg.ordered_sources(), ["discogs", "musicbrainz", "deezer"])
        finally:
            reg.close()

    def test_proxy_mode_runs_lane_self_check_when_enabled(self):
        with patch.dict(os.environ, {
            "DISCOGS_TOKEN": "", "MB_TOKEN": "", "DEEZER_TOKEN": "",
            "PROXY_URL": "http://proxy:8080", "RATE_LIMIT_PROFILE": "proxy",
            "PROXY_IP_COUNT": "3", "PROXY_VERIFY_LANES": "1",
            "PROXY_VERIFY_ECHO_URL": "",
        }, clear=False), patch.object(sync, "_verify_proxy_lanes") as verify:
            reg = build_sources_from_env()
        try:
            verify.assert_called_once_with("http://proxy:8080", 3, echo_url=None)
        finally:
            reg.close()

    def test_overrides_beat_environment(self):
        """DB-stored UI edits, handed in as `overrides`, win over env values
        for non-sensitive keys when the registry is built."""
        with patch.dict(os.environ, {
            "DISCOGS_TOKEN": "", "MB_TOKEN": "", "DEEZER_TOKEN": "",
            "PROXY_URL": "", "RATE_LIMIT_PROFILE": "default",
            "SOURCE_PRIORITY": "discogs,musicbrainz,deezer",
        }, clear=False):
            reg = build_sources_from_env(
                {"SOURCE_PRIORITY": "deezer,discogs,musicbrainz"}
            )
        try:
            self.assertEqual(
                reg.ordered_sources(), ["deezer", "discogs", "musicbrainz"],
            )
        finally:
            reg.close()

    def test_proxy_lane_overrides_apply(self):
        """RATE_LIMIT_PROFILE / PROXY_IP_COUNT / PROXY_VERIFY_LANES overrides
        feed the lane self-check gating exactly like env values."""
        with patch.dict(os.environ, {
            "DISCOGS_TOKEN": "", "MB_TOKEN": "", "DEEZER_TOKEN": "",
            "PROXY_URL": "http://proxy:8080", "RATE_LIMIT_PROFILE": "default",
            "PROXY_IP_COUNT": "1", "PROXY_VERIFY_LANES": "",
            "PROXY_VERIFY_ECHO_URL": "",
        }, clear=False), patch.object(sync, "_verify_proxy_lanes") as verify:
            reg = build_sources_from_env({
                "RATE_LIMIT_PROFILE": "proxy",
                "PROXY_IP_COUNT": "5",
                "PROXY_VERIFY_LANES": "1",
                "PROXY_VERIFY_ECHO_URL": "https://echo.example/ip",
            })
        try:
            verify.assert_called_once_with(
                "http://proxy:8080", 5, echo_url="https://echo.example/ip",
            )
        finally:
            reg.close()


class ProxyWarningTest(unittest.TestCase):
    def test_proxy_profile_without_url_warns(self):
        with self.assertLogs("sync", level="WARNING") as cm:
            reg = SourceRegistry(
                discogs_token="", mb_token="", deezer_token="",
                user_agent="ua", mb_user_agent="ua ( e@x.com )",
                priority_str="discogs,musicbrainz,deezer",
                rate_limit_profile="proxy", proxy_url=None,
            )
        reg.close()
        self.assertTrue(any("PROXY_URL is unset" in m for m in cm.output))


class RateFloorWiringTest(unittest.TestCase):
    """Configured floors reach the clients, and unset ones change nothing.

    Compiled-in defaults asserted here on purpose: this feature adds a knob,
    it does not retune anything, so an unset install must pace exactly as it
    did before.
    """

    _BASE_ENV = {
        "DISCOGS_TOKEN": "", "MB_TOKEN": "", "DEEZER_TOKEN": "",
        "PROXY_URL": "", "RATE_LIMIT_PROFILE": "default",
        "MUSICBRAINZ_API_BASE": "",
    }

    def _floors(self, reg, client_attr):
        client = getattr(reg, client_attr)
        return {lane.limiter.min_sleep for lane in client._pool.lanes}

    def test_configured_floor_is_applied_at_boot(self):
        with patch.dict(os.environ, self._BASE_ENV, clear=False):
            reg = build_sources_from_env({"RATE_FLOOR_DEEZER": "0.25"})
        try:
            self.assertEqual(self._floors(reg, "deezer"), {0.25})
        finally:
            reg.close()

    def test_unset_floors_leave_every_compiled_default(self):
        with patch.dict(os.environ, self._BASE_ENV, clear=False):
            reg = build_sources_from_env({})
        try:
            for attr, expected in (
                ("deezer", 0.2), ("discogs", 1.05), ("musicbrainz", 1.05),
                ("lastfm", 0.25), ("listenbrainz", 0.35),
            ):
                self.assertEqual(
                    self._floors(reg, attr), {expected},
                    f"{attr} floor moved without being configured",
                )
        finally:
            reg.close()

    def test_mirror_floor_applies_when_pointed_at_a_forwarder(self):
        # Against a mirror the public floor is the wrong knob: the budget
        # being spent belongs to the operator's own box, not to
        # musicbrainz.org, and the two differ by 20x.
        with patch.dict(os.environ, self._BASE_ENV, clear=False):
            reg = build_sources_from_env({
                "MUSICBRAINZ_API_BASE": "http://100.64.10.3:5001/ws/2",
                "RATE_FLOOR_MUSICBRAINZ": "9.0",
                "RATE_FLOOR_MUSICBRAINZ_LOCAL": "0.02",
            })
        try:
            # 0.02 is the rate of ALL the mirror's lanes together, so each
            # lane carries its share: 0.02 x lanes between its own calls.
            lanes = len(reg.musicbrainz._pool.lanes)
            (floor,) = self._floors(reg, "musicbrainz")
            self.assertAlmostEqual(floor, 0.02 * lanes)
        finally:
            reg.close()

    def test_public_floor_applies_when_not_pointed_at_a_forwarder(self):
        with patch.dict(os.environ, self._BASE_ENV, clear=False):
            reg = build_sources_from_env({
                "RATE_FLOOR_MUSICBRAINZ": "2.5",
                "RATE_FLOOR_MUSICBRAINZ_LOCAL": "0.02",
            })
        try:
            self.assertEqual(self._floors(reg, "musicbrainz"), {2.5})
        finally:
            reg.close()

    def test_clearing_a_floor_reverts_the_client_to_its_default(self):
        with patch.dict(os.environ, self._BASE_ENV, clear=False):
            reg = build_sources_from_env({"RATE_FLOOR_DEEZER": "0.25"})
        try:
            self.assertEqual(self._floors(reg, "deezer"), {0.25})
            # What the settings page hands back after the field is blanked.
            reg.apply_rate_floors(dict.fromkeys(sync.RATE_FLOOR_SETTINGS))
            self.assertEqual(self._floors(reg, "deezer"), {0.2})
        finally:
            reg.close()

    def test_a_malformed_floor_never_reaches_the_limiter(self):
        # float() parses more than a floor can mean. -5 is clamped to 0.0
        # downstream, i.e. NO pacing at all on the one source whose pacing is
        # the problem; inf is not clamped and parks every lane for ever.
        for bad in ("-5", "inf", "nan", "not-a-number"):
            with self.subTest(value=bad):
                with patch.dict(os.environ, self._BASE_ENV, clear=False):
                    reg = build_sources_from_env({"RATE_FLOOR_DEEZER": bad})
                try:
                    self.assertEqual(
                        self._floors(reg, "deezer"), {0.2},
                        f"{bad!r} was applied as a floor",
                    )
                finally:
                    reg.close()

    def test_boot_resolves_a_floor_exactly_as_the_live_path_would(self):
        """The same raw value must mean the same floor on both paths.

        Boot reads config itself; the live push resolves through the settings
        catalog. When the two validators disagree, the floor SILENTLY CHANGES
        the first time an operator saves any setting in any section — the
        configuration did not change, only which resolver last spoke.
        """
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        db = Database(str(Path(tmp.name) / "floors.db"))
        db.init()
        self.addCleanup(db.close)

        for raw in ("-5", "inf", "nan", "0.35", "junk", ""):
            with self.subTest(value=raw):
                env = dict(self._BASE_ENV, RATE_FLOOR_DEEZER=raw)
                with patch.dict(os.environ, env, clear=False):
                    reg = build_sources_from_env({})
                    try:
                        booted = self._floors(reg, "deezer")
                        # Exactly what /ui/settings/save pushes afterwards.
                        reg.apply_rate_floors(sync.resolve_rate_floors(db))
                        self.assertEqual(
                            booted, self._floors(reg, "deezer"),
                            f"{raw!r} resolves differently at boot than live",
                        )
                    finally:
                        reg.close()

    def test_every_throttled_client_receives_its_configured_floor(self):
        # Guards the hand-written client list inside apply_rate_floors. A
        # client present in RATE_FLOOR_SETTINGS but missing from it would ship
        # a setting that is documented, rendered on the settings page, and
        # completely inert.
        with patch.dict(os.environ, self._BASE_ENV, clear=False):
            reg = build_sources_from_env(
                {name: "0.77" for name in sync.RATE_FLOOR_SETTINGS.values()}
            )
        try:
            for attr in ("deezer", "discogs", "musicbrainz",
                         "lastfm", "listenbrainz"):
                self.assertEqual(
                    self._floors(reg, attr), {0.77},
                    f"{attr}'s configured floor never reached its lanes",
                )
        finally:
            reg.close()

    def test_every_rate_limited_source_has_a_floor_setting(self):
        """A new source must not be able to arrive without a floor.

        rate_limit_hits() is the registry's own list of throttled clients;
        anything on it spends a per-IP budget and so needs the knob.
        """
        with patch.dict(os.environ, self._BASE_ENV, clear=False):
            reg = build_sources_from_env({})
        try:
            throttled = set(reg.rate_limit_hits())
        finally:
            reg.close()
        self.assertTrue(
            throttled <= set(sync.RATE_FLOOR_SETTINGS),
            f"no rate floor setting for: {throttled - set(sync.RATE_FLOOR_SETTINGS)}",
        )

    def test_every_floor_setting_is_a_live_editable_catalog_key(self):
        for name in sync.RATE_FLOOR_SETTINGS.values():
            setting = settings_module.get(name)
            self.assertTrue(setting.editable, f"{name} must be editable")
            self.assertFalse(
                setting.restart_required,
                f"{name} must apply live — a restart discards a running scan",
            )


class DeezerDirectWiringTest(unittest.TestCase):
    """DEEZER_DIRECT reaches the client, and reaches nothing else.

    The point of the switch is that ONE source leaves the rotator. A change
    that also moved Discogs or MusicBrainz would be invisible here unless
    their lanes are asserted too, so they are.
    """

    _PROXY_ENV = {
        "DISCOGS_TOKEN": "", "MB_TOKEN": "", "DEEZER_TOKEN": "",
        "PROXY_URL": "http://p:3128", "RATE_LIMIT_PROFILE": "proxy",
        "PROXY_IP_COUNT": "12", "MUSICBRAINZ_API_BASE": "",
    }

    def _registry(self, overrides):
        with patch.dict(os.environ, self._PROXY_ENV, clear=False):
            reg = build_sources_from_env(overrides)
        self.addCleanup(reg.close)
        return reg

    def _floors(self, client) -> set:
        return {lane.limiter.min_sleep for lane in client._pool.lanes}

    def _proxied(self, client) -> bool:
        return all(lane.session.proxies for lane in client._pool.lanes)

    def test_deezer_leaves_the_rotator_by_default(self):
        reg = self._registry({})
        self.assertTrue(reg.deezer.direct)
        self.assertFalse(self._proxied(reg.deezer))
        self.assertEqual(len(reg.deezer._pool.lanes), 4)
        self.assertEqual(self._floors(reg.deezer), {0.5})

    def test_the_other_sources_keep_their_lanes_and_their_proxy(self):
        reg = self._registry({})
        for client in (reg.discogs, reg.musicbrainz, reg.lastfm,
                       reg.listenbrainz):
            self.assertTrue(
                self._proxied(client),
                f"{client.source_name} lost its proxy",
            )
            self.assertEqual(
                len(client._pool.lanes), 12,
                f"{client.source_name}'s lane count moved",
            )

    def test_turning_it_off_puts_deezer_back_on_the_rotator(self):
        reg = self._registry({"DEEZER_DIRECT": "0"})
        self.assertFalse(reg.deezer.direct)
        self.assertTrue(self._proxied(reg.deezer))
        self.assertEqual(len(reg.deezer._pool.lanes), 12)
        self.assertEqual(self._floors(reg.deezer), {0.12})

    def test_the_lane_count_is_configurable(self):
        reg = self._registry({"DEEZER_DIRECT_LANES": "2"})
        self.assertEqual(len(reg.deezer._pool.lanes), 2)
        self.assertEqual(self._floors(reg.deezer), {0.25})

    def test_the_direct_floor_applies_in_direct_mode(self):
        # Both floors configured: the mode decides which is live, exactly as
        # it does for the MusicBrainz mirror pair.
        reg = self._registry({
            "RATE_FLOOR_DEEZER": "0.3",
            "RATE_FLOOR_DEEZER_DIRECT": "0.2",
        })
        self.assertEqual(self._floors(reg.deezer), {0.8})  # 0.2 x 4 lanes

    def test_the_proxy_floor_applies_when_direct_is_off(self):
        reg = self._registry({
            "DEEZER_DIRECT": "0",
            "RATE_FLOOR_DEEZER": "0.3",
            "RATE_FLOOR_DEEZER_DIRECT": "0.2",
        })
        self.assertEqual(self._floors(reg.deezer), {0.3})

    def test_a_live_push_keeps_a_direct_client_on_its_direct_floor(self):
        """What /ui/settings/save hands the running registry.

        The live path resolves every floor from the DB, so a direct client
        whose DIRECT floor is unset must revert to its compiled direct value
        -- not adopt the proxied floor, and not keep an override the operator
        just cleared.
        """
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        db = Database(str(Path(tmp.name) / "direct-floors.db"))
        db.init()
        self.addCleanup(db.close)

        reg = self._registry({"RATE_FLOOR_DEEZER_DIRECT": "0.2"})
        self.assertEqual(self._floors(reg.deezer), {0.8})
        reg.apply_rate_floors(sync.resolve_rate_floors(db))
        self.assertEqual(self._floors(reg.deezer), {0.5})

    def test_a_live_push_scales_a_saved_direct_floor(self):
        """Saving the floor mid-run must land on the lanes already scaled.

        This is the path an operator uses while watching a scan, and the one
        where an unscaled value does real damage: saving Deezer's published
        ceiling (0.1) would put FOUR lanes at 10 req/s each -- 40 from one
        address -- live, with no restart to notice it at. Boot coverage does
        not reach here; the scaling lives in set_rate_floor, which the live
        push calls and the constructor does not.
        """
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        db = Database(str(Path(tmp.name) / "live-direct-floor.db"))
        db.init()
        self.addCleanup(db.close)
        db.set_setting("config.RATE_FLOOR_DEEZER_DIRECT", "0.2")

        reg = self._registry({})
        self.assertEqual(self._floors(reg.deezer), {0.5})   # compiled default
        reg.apply_rate_floors(sync.resolve_rate_floors(db))
        self.assertEqual(self._floors(reg.deezer), {0.8})   # 0.2 per IP x 4

    def test_a_live_push_ignores_the_proxy_floor_while_direct(self):
        # Both keys live in the DB at once. The proxied floor must not reach
        # a direct client: per-lane and per-IP are different units, and 0.15
        # read as per-lane is ~26 req/s from one address.
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        db = Database(str(Path(tmp.name) / "live-both-floors.db"))
        db.init()
        self.addCleanup(db.close)
        db.set_setting("config.RATE_FLOOR_DEEZER", "0.15")

        reg = self._registry({})
        reg.apply_rate_floors(sync.resolve_rate_floors(db))
        self.assertEqual(self._floors(reg.deezer), {0.5})

    def test_boot_resolves_the_direct_flag_exactly_as_the_catalog_would(self):
        # Same trap as the floors: a hand-rolled truthiness test at boot that
        # disagrees with the catalog means the route silently changes the
        # first time anyone saves any setting.
        for raw, expected_direct in (
            ("1", True), ("true", True), ("on", True), ("yes", True),
            ("0", False), ("false", False), ("off", False),
            ("", True),           # unset -> the catalog default
            ("perhaps", True),    # junk -> the catalog default, not "off"
        ):
            with self.subTest(value=raw):
                reg = self._registry({"DEEZER_DIRECT": raw})
                self.assertEqual(
                    reg.deezer.direct, expected_direct,
                    f"DEEZER_DIRECT={raw!r} resolved wrongly",
                )

    def test_the_catalog_and_the_client_agree_on_the_defaults(self):
        """Both spellings of each default decide the same request rate.

        The catalog carries what an operator reads and what boot falls back
        to; the client carries what a direct caller (a diagnostic, a probe)
        gets. A drift between them is a rate change nobody edited, and the
        direction that matters -- lanes up or floor down -- is the ban.
        """
        from sources import deezer as deezer_module

        self.assertEqual(
            int(settings_module.get("DEEZER_DIRECT_LANES").default),
            deezer_module._DEEZER_DIRECT_LANES,
        )
        self.assertEqual(
            float(settings_module.get("RATE_FLOOR_DEEZER_DIRECT")
                  .default_label),
            deezer_module._DEEZER_DIRECT_IP_FLOOR,
        )

    def test_a_malformed_lane_count_falls_back_to_the_default(self):
        for raw in ("0", "-3", "many", ""):
            with self.subTest(value=raw):
                reg = self._registry({"DEEZER_DIRECT_LANES": raw})
                self.assertEqual(len(reg.deezer._pool.lanes), 4)
                self.assertEqual(self._floors(reg.deezer), {0.5})


class VerifyProxyLanesTest(unittest.TestCase):
    def test_warns_when_fewer_distinct_ips_than_lanes(self):
        with patch.object(sync, "probe_exit_ips", return_value=["1.1.1.1", "1.1.1.1"]), \
             self.assertLogs("sync", level="WARNING") as cm:
            sync._verify_proxy_lanes("http://proxy", 2)
        self.assertTrue(any("SHARE IPs" in m for m in cm.output))

    def test_ok_when_distinct_matches_lanes(self):
        with patch.object(sync, "probe_exit_ips", return_value=["1.1.1.1", "2.2.2.2"]), \
             self.assertLogs("sync", level="INFO") as cm:
            sync._verify_proxy_lanes("http://proxy", 2)
        self.assertTrue(any("OK" in m for m in cm.output))

    def test_warns_when_no_ips_readable(self):
        with patch.object(sync, "probe_exit_ips", return_value=[None, None]), \
             self.assertLogs("sync", level="WARNING") as cm:
            sync._verify_proxy_lanes("http://proxy", 2)
        self.assertTrue(any("could not read any exit IP" in m for m in cm.output))

    def test_probe_exception_is_swallowed(self):
        with patch.object(sync, "probe_exit_ips", side_effect=RuntimeError("boom")), \
             self.assertLogs("sync", level="WARNING"):
            sync._verify_proxy_lanes("http://proxy", 2)  # must not raise

    def test_the_self_check_never_blocks_startup(self):
        """It is advisory, and it is called from the registry build.

        The echo URL now comes from the settings catalog, which means the
        resolution itself can raise. Anything that escapes here takes the
        whole process down at boot over a check whose entire contract is to
        log and continue.
        """
        with patch.object(sync.settings, "get", side_effect=KeyError("gone")), \
             patch.object(sync, "probe_exit_ips", return_value=["1.1.1.1"]), \
             patch.dict(os.environ, {"PROXY_VERIFY_ECHO_URL": ""}, clear=False), \
             self.assertLogs("sync", level="WARNING"):
            sync._verify_proxy_lanes("http://proxy", 2)  # must not raise

    def test_empty_env_echo_url_falls_back_to_the_catalog_default(self):
        """A present-but-EMPTY PROXY_VERIFY_ECHO_URL must resolve to the
        default, not to "".

        os.environ.get(name, default) returns `default` only when the key is
        ABSENT; an empty value comes back as "". The call site passes
        echo_url=None precisely to ask for the default, so this fallback was
        handing probe_exit_ips a URL requests cannot fetch. Every probe then
        raised MissingSchema, was swallowed as a RequestException, and the
        check reported "could not read any exit IP from " — so the lane/IP
        over-subscription it exists to catch went unmeasured on a deployment
        that had explicitly enabled it.
        """
        with patch.dict(os.environ, {"PROXY_VERIFY_ECHO_URL": ""}, clear=False), \
             patch.object(
                 sync, "probe_exit_ips", return_value=["1.1.1.1", "2.2.2.2"],
             ) as probe, \
             self.assertLogs("sync", level="INFO"):
            sync._verify_proxy_lanes("http://proxy", 2)
        self.assertEqual(
            probe.call_args.kwargs["echo_url"],
            settings_module.get("PROXY_VERIFY_ECHO_URL").default,
        )


class FetchTracksForAlbumFallbackTest(_SyncDBFixture):
    def test_deezer_catalog_resolves_and_persists_id(self):
        # Album has no deezer_album_id; the catalog supplies it, the fetch
        # succeeds, and the resolved id is written back to the row.
        aid, _ = self.db.add_artist(
            source="deezer", source_artist_id="1", name="A",
            deezer_id=7, monitor_mode="all",
        )
        self.db.upsert_albums(aid, [{
            "title": "Gamma", "year": 2002, "thumb": None, "release_type": "Album",
            "source": "deezer", "source_priority": 0, "discogs_master_id": None,
            "mb_release_group_id": None, "deezer_album_id": None,
        }])
        album = self.db.get_albums_for_artist(aid)[0]
        artist = self.db.get_artist(aid)
        from matching import normalize_title
        reg = _FakeRegistry(
            order=("deezer",),
            deezer=_FakeDeezer(tracks={55: [RemoteTrack(1, 1, "Song")]}),
        )
        catalog = {normalize_title("Gamma"): 55}
        tracks = sync._fetch_tracks_for_album(reg, self.db, album, artist, catalog)
        self.assertEqual(len(tracks), 1)
        # The resolved deezer_album_id was persisted on the row.
        self.assertEqual(self.db.get_album(album["id"])["deezer_album_id"], 55)

    def _discogs_album(self, *, master_id, release_id):
        aid, _ = self.db.add_artist(
            source="discogs", source_artist_id="1", name="A",
            discogs_id=10, monitor_mode="all",
        )
        self.db.upsert_albums(aid, [{
            "title": "Alb", "year": 2000, "thumb": None, "release_type": "Album",
            "source": "discogs", "source_priority": 0,
            "discogs_master_id": master_id, "discogs_release_id": release_id,
            "mb_release_group_id": None, "deezer_album_id": None,
        }])
        return (
            self.db.get_albums_for_artist(aid)[0],
            self.db.get_artist(aid),
        )

    def test_standalone_release_falls_back_to_release_endpoint(self):
        # No master id: the album is only reachable via /releases/{id}.
        # Before the fallback existed no request was made at all, so the
        # album returned no tracks without ever logging a failure.
        album, artist = self._discogs_album(master_id=None, release_id=1469870)
        reg = _FakeRegistry(
            order=("discogs",),
            discogs=_FakeDiscogs(
                release_tracks={1469870: [RemoteTrack(1, 1, "Shake Dog Shake")]},
            ),
        )
        tracks = sync._fetch_tracks_for_album(reg, self.db, album, artist, None)
        self.assertEqual([t.title for t in tracks], ["Shake Dog Shake"])

    def test_master_id_preferred_over_release_id(self):
        # The master is the canonical, de-duplicated tracklist; the release id
        # is only a fallback. Both present -> the master is used.
        album, artist = self._discogs_album(master_id=100, release_id=1469870)
        reg = _FakeRegistry(
            order=("discogs",),
            discogs=_FakeDiscogs(
                tracks={100: [RemoteTrack(1, 1, "From Master")]},
                release_tracks={1469870: [RemoteTrack(1, 1, "From Release")]},
            ),
        )
        tracks = sync._fetch_tracks_for_album(reg, self.db, album, artist, None)
        self.assertEqual([t.title for t in tracks], ["From Master"])

    def test_release_id_used_when_master_returns_nothing(self):
        # A master with an unparseable or absent tracklist must not strand the
        # album when the release page has one.
        album, artist = self._discogs_album(master_id=100, release_id=1469870)
        reg = _FakeRegistry(
            order=("discogs",),
            discogs=_FakeDiscogs(
                tracks={},  # master yields nothing
                release_tracks={1469870: [RemoteTrack(1, 1, "From Release")]},
            ),
        )
        tracks = sync._fetch_tracks_for_album(reg, self.db, album, artist, None)
        self.assertEqual([t.title for t in tracks], ["From Release"])

    def test_one_album_fetch_swallows_exception(self):
        aid, _ = self.db.add_artist(
            source="discogs", source_artist_id="1", name="A",
            discogs_id=10, monitor_mode="all",
        )
        self.db.upsert_albums(aid, [{
            "title": "Alb", "year": 2000, "thumb": None, "release_type": "Album",
            "source": "discogs", "source_priority": 0, "discogs_master_id": 100,
            "mb_release_group_id": None, "deezer_album_id": None,
        }])
        album = self.db.get_albums_for_artist(aid)[0]
        artist = self.db.get_artist(aid)

        class _BoomDiscogs(_FakeDiscogs):
            def fetch_tracks(self, master_id, strict=False):
                raise RuntimeError("fetch boom")

        reg = _FakeRegistry(order=("discogs",), discogs=_BoomDiscogs())
        # Exception is swallowed -> returns False, never propagates.
        self.assertFalse(
            sync._fetch_one_album_tracks(reg, self.db, artist, album, None),
        )


class FetchTracksDurationFillTest(_SyncDBFixture):
    """A tracklist without durations borrows them from another source that
    lines up with it.

    MEASURED 2026-09-23 on the test stack: with source order discogs ->
    musicbrainz -> deezer, OK Computer's Discogs master (a vinyl pressing, split
    into sides) came back with 0 of 12 durations while MusicBrainz and Deezer
    had all 12. The first source that returns tracks wins, so the album was
    stored with none -- and Soularr's duration gate had nothing to check.

    The winning source keeps its structure and titles; only missing durations
    are filled, and only from a tracklist with the same length whose titles
    match in order. A tracklist that does not line up lends nothing.

    Pinned to the Discogs-first TRACKLIST order these cases were measured
    under, so Discogs' durationless vinyl wins and the borrowing is what is
    exercised. The default order now asks MusicBrainz first (see
    TrackSourceOrderTest), which on these albums would simply win outright.
    """

    def setUp(self):
        super().setUp()
        self.db.set_setting("config.TRACK_SOURCE_PRIORITY",
                            "discogs,musicbrainz,deezer")

    def _album(self):
        aid, _ = self.db.add_artist(
            source="discogs", source_artist_id="1", name="Radiohead",
            discogs_id=10, monitor_mode="all",
        )
        self.db.upsert_albums(aid, [{
            "title": "OK Computer", "year": 1997, "thumb": None, "release_type": "Album",
            "source": "discogs", "source_priority": 0, "discogs_master_id": 100,
            "discogs_release_id": None, "mb_release_group_id": "rg-1",
            "deezer_album_id": 55,
        }])
        return self.db.get_albums_for_artist(aid)[0], self.db.get_artist(aid)

    def _vinyl(self):
        return [RemoteTrack(1, 1, "Airbag"), RemoteTrack(1, 2, "Paranoid Android"),
                RemoteTrack(2, 3, "Fitter Happier")]

    def _cd(self, durations=(284, 383, 117), titles=("Airbag", "Paranoid Android", "Fitter Happier")):
        return [RemoteTrack(1, i + 1, t, d) for i, (t, d) in enumerate(zip(titles, durations))]

    def test_durations_are_filled_from_a_source_that_lines_up(self):
        album, artist = self._album()
        reg = _FakeRegistry(discogs=_FakeDiscogs(tracks={100: self._vinyl()}),
                            musicbrainz=_FakeMB(tracks={"rg-1": self._cd()}))
        tracks = sync._fetch_tracks_for_album(reg, self.db, album, artist, None)
        self.assertEqual([(t.medium_number, t.title, t.duration_s) for t in tracks],
                         [(1, "Airbag", 284), (1, "Paranoid Android", 383),
                          (2, "Fitter Happier", 117)])

    def test_a_tracklist_of_another_length_lends_nothing(self):
        album, artist = self._album()
        reg = _FakeRegistry(
            discogs=_FakeDiscogs(tracks={100: self._vinyl()}),
            musicbrainz=_FakeMB(tracks={"rg-1": self._cd()[:2]}),
            deezer=_FakeDeezer(tracks={55: self._cd(durations=(285, 384, 118))}),
        )
        tracks = sync._fetch_tracks_for_album(reg, self.db, album, artist, None)
        # MusicBrainz is two tracks short; Deezer lines up and fills.
        self.assertEqual([t.duration_s for t in tracks], [285, 384, 118])

    def test_titles_that_disagree_lend_nothing(self):
        album, artist = self._album()
        reg = _FakeRegistry(
            discogs=_FakeDiscogs(tracks={100: self._vinyl()}),
            musicbrainz=_FakeMB(tracks={"rg-1": self._cd(titles=("Airbag", "Lucky", "Fitter Happier"))}),
            deezer=_FakeDeezer(tracks={}),
        )
        tracks = sync._fetch_tracks_for_album(reg, self.db, album, artist, None)
        self.assertEqual([t.duration_s for t in tracks], [None, None, None])

    def test_typography_does_not_stop_the_alignment(self):
        album, artist = self._album()
        reg = _FakeRegistry(
            discogs=_FakeDiscogs(tracks={100: [RemoteTrack(1, 1, "Exit Music (For A Film)")]}),
            musicbrainz=_FakeMB(tracks={"rg-1": [RemoteTrack(1, 1, "Exit Music (for a film)", 264)]}),
        )
        tracks = sync._fetch_tracks_for_album(reg, self.db, album, artist, None)
        self.assertEqual(tracks[0].duration_s, 264)

    def test_durations_already_present_are_kept_and_others_not_asked(self):
        album, artist = self._album()
        asked = []

        class _CountingMB(_FakeMB):
            def fetch_tracks(self, rg_id, strict=False):
                asked.append(rg_id)
                return super().fetch_tracks(rg_id)

        complete = self._cd(durations=(280, 380, 110))
        reg = _FakeRegistry(discogs=_FakeDiscogs(tracks={100: complete}),
                            musicbrainz=_CountingMB(tracks={"rg-1": self._cd()}))
        tracks = sync._fetch_tracks_for_album(reg, self.db, album, artist, None)
        self.assertEqual([t.duration_s for t in tracks], [280, 380, 110])
        self.assertEqual(asked, [], "a complete tracklist must not cost another source call")

    def test_only_the_missing_durations_are_filled(self):
        album, artist = self._album()
        partial = [RemoteTrack(1, 1, "Airbag", 290), RemoteTrack(1, 2, "Paranoid Android"),
                   RemoteTrack(2, 3, "Fitter Happier")]
        reg = _FakeRegistry(discogs=_FakeDiscogs(tracks={100: partial}),
                            musicbrainz=_FakeMB(tracks={"rg-1": self._cd()}))
        tracks = sync._fetch_tracks_for_album(reg, self.db, album, artist, None)
        self.assertEqual([t.duration_s for t in tracks], [290, 383, 117])

    def test_a_failing_second_source_does_not_lose_the_first_tracklist(self):
        album, artist = self._album()

        class _BoomMB(_FakeMB):
            def fetch_tracks(self, rg_id, strict=False):
                raise RuntimeError("mb down")

        reg = _FakeRegistry(discogs=_FakeDiscogs(tracks={100: self._vinyl()}),
                            musicbrainz=_BoomMB())
        tracks = sync._fetch_tracks_for_album(reg, self.db, album, artist, None)
        self.assertEqual([t.title for t in tracks], ["Airbag", "Paranoid Android", "Fitter Happier"])


class FetchTracksScopeTest(unittest.TestCase):
    """track_scope selects which albums fetch_tracks_only_for_artist feeds
    into the track fetcher. We patch the fetcher itself and assert on the
    album set it was handed — this exercises the full scope plumbing
    (CLI/API value -> db.get_track_candidates -> fetch) without needing to
    mock the source clients."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db = Database(str(Path(self._tmp.name) / "test.db"))
        self.db.init()
        self.aid, _ = self.db.add_artist(
            source="discogs", source_artist_id="1",
            name="Test", monitor_mode="all",
        )
        self.db.upsert_albums(self.aid, [
            _album_record("Missing"), _album_record("Owned"),
        ])
        rows = self.db.get_albums_for_artist(self.aid)
        owned_id = next(r["id"] for r in rows if r["title"] == "Owned")
        self.db.set_owned(owned_id, True)

    def tearDown(self):
        self.db.close()
        self._tmp.cleanup()

    def _selected_titles(self, scope: str) -> set[str]:
        captured: dict[str, set[str]] = {}

        def fake_fetch(sources, db, artist, missing, deezer_catalog, **kw):
            captured["titles"] = {a["title"] for a in missing}
            return len(missing)

        with patch.object(sync, "_fetch_tracks_for_artist", side_effect=fake_fetch):
            sync.fetch_tracks_only_for_artist(
                None, self.db, self.aid, track_scope=scope,
            )
        return captured.get("titles", set())

    def test_missing_scope(self):
        self.assertEqual(self._selected_titles("missing"), {"Missing"})

    def test_owned_scope(self):
        self.assertEqual(self._selected_titles("owned"), {"Owned"})

    def test_all_scope(self):
        self.assertEqual(self._selected_titles("all"), {"Missing", "Owned"})

    def test_default_is_missing(self):
        # No track_scope passed -> the historic missing-only behaviour.
        captured: dict[str, set[str]] = {}

        def fake_fetch(sources, db, artist, missing, deezer_catalog, **kw):
            captured["titles"] = {a["title"] for a in missing}
            return 0

        with patch.object(sync, "_fetch_tracks_for_artist", side_effect=fake_fetch):
            sync.fetch_tracks_only_for_artist(None, self.db, self.aid)
        self.assertEqual(captured.get("titles"), {"Missing"})


class FetchArtistMetaTest(_SyncDBFixture):
    """_fetch_artist_meta: source merge precedence, the staleness gate, the
    bio-source setting, and the no-answer retry path."""

    def _add(self, **cols):
        aid, _ = self.db.add_artist(
            source="discogs", source_artist_id="10", name="Meta",
            discogs_id=10, **cols,
        )
        return aid

    def test_deezer_images_win_discogs_fills_bio(self):
        aid = self._add(deezer_id=20)
        reg = _FakeRegistry(
            deezer=_FakeDeezer(meta=RemoteArtistMeta(thumb="dz-t", image="dz-xl")),
            discogs=_FakeDiscogs(meta=RemoteArtistMeta(
                thumb="dc-t", image="dc-i", bio="A band.",
            )),
        )
        sync._fetch_artist_meta(reg, self.db, self.db.get_artist(aid))
        a = self.db.get_artist(aid)
        self.assertEqual(a["thumb"], "dz-t")
        self.assertEqual(a["image"], "dz-xl")
        self.assertEqual(a["profile"], "A band.")
        self.assertEqual(a["bio_source"], "discogs")
        self.assertIsNotNone(a["meta_synced_at"])

    def test_discogs_fills_image_gaps(self):
        aid = self._add(deezer_id=20)
        reg = _FakeRegistry(
            deezer=_FakeDeezer(meta=RemoteArtistMeta(thumb="dz-t")),  # no xl
            discogs=_FakeDiscogs(meta=RemoteArtistMeta(thumb="dc-t", image="dc-i")),
        )
        sync._fetch_artist_meta(reg, self.db, self.db.get_artist(aid))
        a = self.db.get_artist(aid)
        self.assertEqual(a["thumb"], "dz-t")   # deezer kept
        self.assertEqual(a["image"], "dc-i")   # discogs filled the gap

    def test_fresh_meta_skips_fetch_entirely(self):
        aid = self._add()
        # Stamps now, with the bio attributed to the configured (default)
        # source so no bio-source switch is pending.
        self.db.update_artist_meta(aid, profile="existing", bio_source="discogs")

        class _Boom:
            def get_artist_meta(self, _):
                raise AssertionError("must not be called while fresh")

        reg = _FakeRegistry(discogs=_Boom())
        sync._fetch_artist_meta(reg, self.db, self.db.get_artist(aid))
        self.assertEqual(self.db.get_artist(aid)["profile"], "existing")

    def test_bio_source_switch_bypasses_freshness(self):
        # The user flips SEEKR_BIO_SOURCE after a full sync: the bio must
        # re-fetch on the next sync — images stay gated, and the stamp must
        # not move (a bio-only pass re-stamping would push the image
        # refresh out forever for artists the new source has no bio for).
        aid = self._add(deezer_id=20)
        self.db.update_artist_meta(
            aid, profile="discogs bio", bio_source="discogs",
        )
        stamp = self.db.get_artist(aid)["meta_synced_at"]
        self.db.set_setting("config.SEEKR_BIO_SOURCE", "lastfm")

        class _Boom:
            def get_artist_meta(self, _):
                raise AssertionError("images must stay gated on a bio-only pass")

        lastfm = _FakeLastfm(bio="lastfm bio")
        reg = _FakeRegistry(discogs=_Boom(), deezer=_Boom(), lastfm=lastfm)
        sync._fetch_artist_meta(reg, self.db, self.db.get_artist(aid))
        a = self.db.get_artist(aid)
        self.assertEqual(a["profile"], "lastfm bio")
        self.assertEqual(a["bio_source"], "lastfm")
        self.assertEqual(a["meta_synced_at"], stamp)  # unchanged
        self.assertEqual(len(lastfm.calls), 1)

    def test_bio_off_does_not_trigger_pending_refetch(self):
        # 'off' never counts as a pending switch — fresh artists with a
        # stored bio are left entirely alone.
        aid = self._add()
        self.db.update_artist_meta(
            aid, profile="discogs bio", bio_source="discogs",
        )
        self.db.set_setting("config.SEEKR_BIO_SOURCE", "off")

        class _Boom:
            def get_artist_meta(self, _):
                raise AssertionError("must not be called while fresh")

        reg = _FakeRegistry(discogs=_Boom())
        sync._fetch_artist_meta(reg, self.db, self.db.get_artist(aid))
        self.assertEqual(self.db.get_artist(aid)["profile"], "discogs bio")

    def test_lastfm_name_lookup_strips_disambiguation(self):
        aid, _ = self.db.add_artist(
            source="discogs", source_artist_id="11", name="Dubstar (2)",
            discogs_id=11,
        )
        self.db.set_setting("config.SEEKR_BIO_SOURCE", "lastfm")
        lastfm = _FakeLastfm(bio="a bio")
        reg = _FakeRegistry(lastfm=lastfm)
        sync._fetch_artist_meta(reg, self.db, self.db.get_artist(aid))
        self.assertEqual(lastfm.calls, [{"mbid": None, "name": "Dubstar"}])

    def test_all_sources_failing_leaves_unstamped(self):
        aid = self._add()

        class _Down:
            def get_artist_meta(self, _):
                return None  # transport failure

        reg = _FakeRegistry(discogs=_Down())
        sync._fetch_artist_meta(reg, self.db, self.db.get_artist(aid))
        self.assertIsNone(self.db.get_artist(aid)["meta_synced_at"])

    def test_lastfm_bio_source_setting(self):
        aid = self._add(mb_id="mb-uuid")
        self.db.set_setting("config.SEEKR_BIO_SOURCE", "lastfm")
        reg = _FakeRegistry(
            discogs=_FakeDiscogs(meta=RemoteArtistMeta(bio="discogs bio")),
            lastfm=_FakeLastfm(bio="lastfm bio"),
        )
        sync._fetch_artist_meta(reg, self.db, self.db.get_artist(aid))
        a = self.db.get_artist(aid)
        self.assertEqual(a["profile"], "lastfm bio")
        self.assertEqual(a["bio_source"], "lastfm")

    def test_bio_off_fetches_no_bio(self):
        aid = self._add()
        self.db.set_setting("config.SEEKR_BIO_SOURCE", "off")
        reg = _FakeRegistry(
            discogs=_FakeDiscogs(meta=RemoteArtistMeta(
                thumb="t", image="i", bio="should be ignored",
            )),
        )
        sync._fetch_artist_meta(reg, self.db, self.db.get_artist(aid))
        a = self.db.get_artist(aid)
        self.assertIsNone(a["profile"])
        self.assertEqual(a["image"], "i")  # images still fetched

    def test_sync_artist_populates_meta(self):
        # End to end through sync_artist: the meta step runs as part of a
        # normal discography sync.
        aid = self._add()
        reg = _FakeRegistry(
            order=("discogs",),
            discogs=_FakeDiscogs(
                albums=[(RemoteAlbum("Alpha", 2000, "Album",
                                     source_album_id="100"), 100)],
                tracks={100: [RemoteTrack(1, 1, "Song A")]},
                meta=RemoteArtistMeta(thumb="t", image="i", bio="A band."),
            ),
        )
        report = sync.sync_artist(reg, self.db, aid)
        self.assertEqual(report.errors, [])
        a = self.db.get_artist(aid)
        self.assertEqual(a["image"], "i")
        self.assertEqual(a["profile"], "A band.")
        self.assertIsNotNone(a["synced_at"])


class _RecordingArtCache:
    def __init__(self):
        # One (url set, max_edge) entry per warm() call — the warmer makes
        # one call per size class.
        self.warmed: list = []

    def warm(self, urls, *, max_edge=None):
        self.warmed.append(({u for u in urls if u}, max_edge))
        return 0


class WarmArtForArtistTest(_SyncDBFixture):
    """_warm_art_for_artist: URL collection (artist images + album thumbs +
    CAA fallback for thumbless MB albums), the SEEKR_ART_CACHE gate, and
    the sync_artist integration."""

    def _seed(self) -> int:
        aid, _ = self.db.add_artist(
            source="discogs", source_artist_id="10", name="Warm",
            discogs_id=10, thumb="http://cdn/artist-t.jpg",
        )
        self.db.update_artist_meta(aid, image="http://cdn/artist-xl.jpg")
        self.db.upsert_albums(aid, [
            {
                "title": "Thumbed", "year": 2000,
                "thumb": "http://cdn/alb.jpg", "release_type": "Album",
                "source": "discogs", "source_priority": 0,
                "discogs_master_id": 1, "mb_release_group_id": None,
                "deezer_album_id": None,
            },
            {
                "title": "MB Only", "year": 2001, "thumb": None,
                "release_type": "Album", "source": "musicbrainz",
                "source_priority": 1, "discogs_master_id": None,
                "mb_release_group_id": "rg-uuid", "deezer_album_id": None,
            },
            {
                "title": "Bare", "year": 2002, "thumb": None,
                "release_type": "Album", "source": "discogs",
                "source_priority": 0, "discogs_master_id": 2,
                "mb_release_group_id": None, "deezer_album_id": None,
            },
        ])
        return aid

    def test_collects_artist_album_and_caa_urls(self):
        aid = self._seed()
        cache = _RecordingArtCache()
        with patch("art_cache.cache_for", return_value=cache):
            sync._warm_art_for_artist(self.db, aid)
        self.assertEqual(cache.warmed, [
            ({"http://cdn/artist-t.jpg", "http://cdn/artist-xl.jpg"},
             art_cache.ARTIST_MAX_EDGE),
            ({"http://cdn/alb.jpg",
              "https://coverartarchive.org/release-group/rg-uuid/front-250"},
             art_cache.COVER_MAX_EDGE),
        ])  # the bare album contributes nothing

    def test_disabled_setting_skips_warming_entirely(self):
        aid = self._seed()
        self.db.set_setting("config.SEEKR_ART_CACHE", "0")
        with patch("art_cache.cache_for") as cache_for:
            sync._warm_art_for_artist(self.db, aid)
        cache_for.assert_not_called()

    def test_sync_artist_warms_after_album_upserts(self):
        aid, _ = self.db.add_artist(
            source="discogs", source_artist_id="10", name="Warm",
            discogs_id=10,
        )
        cache = _RecordingArtCache()
        reg = _FakeRegistry(
            order=("discogs",),
            discogs=_FakeDiscogs(
                albums=[(RemoteAlbum("Alpha", 2000, "Album", thumb="http://cdn/a.jpg",
                                     source_album_id="100"), 100)],
                tracks={100: [RemoteTrack(1, 1, "Song A")]},
            ),
        )
        with patch("art_cache.cache_for", return_value=cache):
            report = sync.sync_artist(reg, self.db, aid)
        self.assertEqual(report.errors, [])
        # The freshly-upserted album's cover was part of the warming pass,
        # in the cover size class.
        covers, max_edge = cache.warmed[-1]
        self.assertIn("http://cdn/a.jpg", covers)
        self.assertEqual(max_edge, art_cache.COVER_MAX_EDGE)

    def test_warming_failure_does_not_block_synced_at(self):
        aid, _ = self.db.add_artist(
            source="discogs", source_artist_id="10", name="Warm",
            discogs_id=10,
        )
        reg = _FakeRegistry(
            order=("discogs",),
            discogs=_FakeDiscogs(
                albums=[(RemoteAlbum("Alpha", 2000, "Album",
                                     source_album_id="100"), 100)],
                tracks={100: [RemoteTrack(1, 1, "Song A")]},
            ),
        )
        with patch("art_cache.cache_for", side_effect=RuntimeError("disk full")):
            report = sync.sync_artist(reg, self.db, aid)
        self.assertEqual(report.errors, [])
        self.assertIsNotNone(self.db.get_artist(aid)["synced_at"])


class FetchSimilarForArtistTest(unittest.TestCase):
    def test_merges_lastfm_and_listenbrainz(self):
        reg = _FakeRegistry(
            lastfm=_FakeLastfm(similar=[{"name": "LF1", "mbid": None}]),
            listenbrainz=_FakeListenBrainz(
                similar_map={"seed-mbid": [{"name": "LB1", "mbid": "m-lb1"}]}
            ),
        )
        out = sync.fetch_similar_for_artist(
            reg, {"name": "Seed", "mb_id": "seed-mbid"}, count=10,
        )
        names = [a["name"] for a in out]
        self.assertIn("LF1", names)
        self.assertIn("LB1", names)

    def test_no_mbid_skips_listenbrainz(self):
        lb = _FakeListenBrainz(similar_map={"x": [{"name": "LB1", "mbid": "m"}]})
        reg = _FakeRegistry(
            lastfm=_FakeLastfm(similar=[{"name": "LF1", "mbid": None}]),
            listenbrainz=lb,
        )
        out = sync.fetch_similar_for_artist(
            reg, {"name": "Seed", "mb_id": None}, count=10,
        )
        self.assertEqual([a["name"] for a in out], ["LF1"])
        self.assertEqual(lb.similar_calls, [])  # never seeded without an mbid

    def test_lastfm_failure_degrades(self):
        class _Boom(_FakeLastfm):
            def similar_artists(self, *a, **k):
                raise RuntimeError("lastfm boom")

        reg = _FakeRegistry(lastfm=_Boom())
        out = sync.fetch_similar_for_artist(
            reg, {"name": "Seed", "mb_id": None}, count=10,
        )
        self.assertEqual(out, [])


class RefreshSimilarSafeTest(_SyncDBFixture):
    def _artist(self, name="Seed", mb_id="seed-mbid"):
        aid, _ = self.db.add_artist(
            source="musicbrainz", source_artist_id=mb_id or name,
            name=name, mb_id=mb_id,
        )
        return aid

    def test_stores_edges(self):
        aid = self._artist()
        reg = _FakeRegistry(
            lastfm=_FakeLastfm(similar=[{"name": "N1", "mbid": None}]),
            listenbrainz=_FakeListenBrainz(
                similar_map={"seed-mbid": [{"name": "N2", "mbid": "m2"}]}
            ),
        )
        stored = sync._refresh_similar_safe(reg, self.db, aid)
        self.assertEqual(stored, 2)
        self.assertFalse(self.db.artist_similar_stale(aid, ttl_days=30))

    def test_noop_when_disabled(self):
        aid = self._artist()
        self.db.set_setting(settings_module.db_key("SEEKR_BUILD_SIMILAR_GRAPH"), "0")
        reg = _FakeRegistry(lastfm=_FakeLastfm(similar=[{"name": "N1", "mbid": None}]))
        self.assertEqual(sync._refresh_similar_safe(reg, self.db, aid), 0)
        self.assertTrue(self.db.artist_similar_stale(aid, ttl_days=30))

    def test_noop_when_fresh(self):
        aid = self._artist()
        self.db.replace_artist_similar(aid, [{"name": "Existing", "mbid": None}])
        lf = _FakeLastfm(similar=[{"name": "New", "mbid": None}])
        reg = _FakeRegistry(lastfm=lf)
        # Fresh edges (ttl default 30) -> skip the fetch entirely.
        self.assertEqual(sync._refresh_similar_safe(reg, self.db, aid), 0)
        self.assertEqual(lf.similar_calls, [])

    def test_empty_fetch_stamps_so_next_sync_skips(self):
        # An artist the sources have nothing for is still marked as fetched,
        # so it isn't re-fetched on every subsequent sync inside the TTL.
        aid = self._artist()
        lf = _FakeLastfm(similar=[])
        reg = _FakeRegistry(lastfm=lf)
        self.assertEqual(sync._refresh_similar_safe(reg, self.db, aid), 0)
        self.assertEqual(len(lf.similar_calls), 1)
        self.assertFalse(self.db.artist_similar_stale(aid, ttl_days=30))
        sync._refresh_similar_safe(reg, self.db, aid)
        self.assertEqual(len(lf.similar_calls), 1)  # second sync: no fetch


class BackfillSimilarGraphTest(_SyncDBFixture):
    def _artist(self, name, mb_id):
        aid, _ = self.db.add_artist(
            source="musicbrainz", source_artist_id=mb_id, name=name, mb_id=mb_id,
        )
        return aid

    def test_processes_and_is_resumable(self):
        self._artist("A1", "m-a1")
        self._artist("A2", "m-a2")
        reg = _FakeRegistry(
            lastfm=_FakeLastfm(similar=[{"name": "N", "mbid": None}]),
        )
        first = sync.backfill_similar_graph(reg, self.db, batch=1)
        self.assertEqual(first["processed"], 1)
        self.assertEqual(first["remaining"], 1)
        self.assertIsNotNone(first["last_id"])
        second = sync.backfill_similar_graph(reg, self.db, batch=10)
        self.assertEqual(second["processed"], 1)
        self.assertEqual(second["remaining"], 0)
        # A third pass has nothing left to do.
        third = sync.backfill_similar_graph(reg, self.db, batch=10)
        self.assertEqual(third["processed"], 0)
        self.assertEqual(third["remaining"], 0)
        self.assertIsNone(third["last_id"])

    def test_zero_yield_artists_are_stamped_so_backfill_terminates(self):
        # Sources with nothing for these artists must not leave them "stale"
        # forever — that would make the driver loop re-fetch them endlessly.
        self._artist("A1", "m-a1")
        self._artist("A2", "m-a2")
        reg = _FakeRegistry(lastfm=_FakeLastfm(similar=[]))
        result = sync.backfill_similar_graph(reg, self.db, batch=10)
        self.assertEqual(result["processed"], 2)
        self.assertEqual(result["stored"], 0)
        self.assertEqual(result["remaining"], 0)

    def test_ttl_zero_forces_refetch_and_cursor_advances(self):
        a1 = self._artist("A1", "m-a1")
        a2 = self._artist("A2", "m-a2")
        reg = _FakeRegistry(
            lastfm=_FakeLastfm(similar=[{"name": "N", "mbid": None}]),
        )
        # Fill everything, then force a re-fetch with ttl 0: fresh edges must
        # not exempt an artist, and after_id must page past processed ids
        # (under ttl 0 everything stays "stale", so only the cursor advances).
        sync.backfill_similar_graph(reg, self.db, batch=10)
        first = sync.backfill_similar_graph(reg, self.db, batch=1, ttl_days=0)
        self.assertEqual(first["processed"], 1)
        self.assertEqual(first["last_id"], a1)
        second = sync.backfill_similar_graph(
            reg, self.db, batch=1, ttl_days=0, after_id=first["last_id"],
        )
        self.assertEqual(second["processed"], 1)
        self.assertEqual(second["last_id"], a2)
        third = sync.backfill_similar_graph(
            reg, self.db, batch=1, ttl_days=0, after_id=second["last_id"],
        )
        self.assertEqual(third["processed"], 0)  # cursor exhausted

    def test_disabled_gate_does_no_work(self):
        self._artist("A1", "m-a1")
        self.db.set_setting(settings_module.db_key("SEEKR_BUILD_SIMILAR_GRAPH"), "0")
        reg = _FakeRegistry(lastfm=_FakeLastfm(similar=[{"name": "N", "mbid": None}]))
        result = sync.backfill_similar_graph(reg, self.db, batch=10)
        self.assertEqual(result["processed"], 0)


class SyncArtistSimilarHookTest(_SyncDBFixture):
    def test_sync_populates_similar_edges(self):
        aid, _ = self.db.add_artist(
            source="discogs", source_artist_id="10", name="Test",
            discogs_id=10, mb_id="seed-mbid", monitor_mode="all",
        )
        reg = _FakeRegistry(
            order=("discogs",),
            discogs=_FakeDiscogs(
                albums=[(RemoteAlbum("Alpha", 2000, "Album",
                                     source_album_id="100"), 100)],
                tracks={100: [RemoteTrack(1, 1, "Song A")]},
            ),
            lastfm=_FakeLastfm(similar=[{"name": "Neighbour", "mbid": None}]),
        )
        sync.sync_artist(reg, self.db, aid)
        self.assertFalse(self.db.artist_similar_stale(aid, ttl_days=30))


def _mb_candidate(mb_id, name, score, *, exact=True, disambiguation=""):
    return {"mb_id": mb_id, "name": name, "score": score,
            "exact": exact, "disambiguation": disambiguation}


class MbResolutionGuardTest(_GateOffFixture):
    """The cross-reference guard: a name search must not attach a namesake's
    MBID to a row anchored elsewhere.

    This is the defect that produced 73 same-named groups with overlapping
    catalogues. resolve_artist answers an ambiguous name with the
    highest-scoring entity, so a Deezer-anchored "Culture Shock" was handed
    the punk band's MBID; the real D&B artist then could not dedup onto that
    row and landed as a second one.
    """

    PUNK = "11111111-1111-1111-1111-111111111111"
    DNB = "22222222-2222-2222-2222-222222222222"

    def _registry(self, *, candidates, rg_titles, deezer_albums):
        return _FakeRegistry(
            order=("deezer",),
            musicbrainz=_FakeMB(
                candidate_map={"Culture Shock": candidates},
                rg_titles=rg_titles,
            ),
            deezer=_FakeDeezer(albums=deezer_albums),
        )

    def _deezer_catalogue(self, *titles):
        return [
            (RemoteAlbum(t, 2000, "Album", source_album_id=str(i)), i)
            for i, t in enumerate(titles, start=1)
        ]

    def _add(self, reg, **kw):
        return sync.add_and_sync_artist(
            reg, self.db, source="deezer", source_artist_id="410770",
            name="Culture Shock", deezer_id=410770, **kw,
        )

    def _ambiguous_registry(self):
        return self._registry(
            candidates=[
                _mb_candidate(self.PUNK, "Culture Shock", 100,
                              disambiguation="ex Subhumans, UK punk band"),
                _mb_candidate(self.DNB, "Culture Shock", 90,
                              disambiguation="Drum & Bass Producer"),
            ],
            rg_titles={
                self.PUNK: {"go wild", "onward"},
                self.DNB: {"sequence", "attitude"},
            },
            deezer_albums=self._deezer_catalogue("Sequence", "Attitude"),
        )

    # -- the acceptance test --------------------------------------------

    def test_the_right_twin_is_chosen_and_the_real_artist_dedups_onto_it(self):
        # Step 1: the Deezer-anchored add must take the D&B MBID, not the
        # higher-scoring punk band's.
        reg = self._ambiguous_registry()
        result = self._add(reg)
        artist_id = result["artist_id"]
        row = self.db.get_artist(artist_id)
        self.assertEqual(row["mb_id"], self.DNB)
        self.assertEqual(row["mb_id_origin"], "overlap")

        # Step 2 — the point of the whole task. Adding the real D&B artist by
        # its own MBID must now find that row instead of creating a second
        # one. Before the guard, step 1 stored the PUNK id, this lookup
        # missed, and the library gained a duplicate.
        second = sync.add_and_sync_artist(
            reg, self.db, source="musicbrainz", source_artist_id=self.DNB,
            name="Culture Shock", mb_id=self.DNB,
        )
        self.assertEqual(second["status"], "exists")
        self.assertEqual(second["existed_by"], "cross_ref")
        self.assertEqual(second["artist_id"], artist_id)
        with self.db._ro() as conn:
            n = conn.execute("SELECT COUNT(*) AS n FROM artists").fetchone()
        self.assertEqual(n["n"], 1, "a second row means the defect is back")

    # -- refusal ---------------------------------------------------------

    def test_ambiguous_with_no_overlap_attaches_nothing_but_still_adds(self):
        reg = self._registry(
            candidates=[
                _mb_candidate(self.PUNK, "Culture Shock", 100),
                _mb_candidate(self.DNB, "Culture Shock", 90),
            ],
            rg_titles={self.PUNK: {"go wild"}, self.DNB: {"onward"}},
            deezer_albums=self._deezer_catalogue("Sequence"),
        )
        row = self.db.get_artist(self._add(reg)["artist_id"])
        # A row with no MBID is recoverable; a row with the wrong one is not.
        self.assertIsNone(row["mb_id"])
        self.assertIsNone(row["mb_id_origin"])
        self.assertEqual(row["deezer_id"], 410770)

    def test_a_tie_refuses(self):
        # Both candidates share the anchor's only title — the generic-title
        # case. Nothing is attached.
        reg = self._registry(
            candidates=[
                _mb_candidate(self.PUNK, "Culture Shock", 100),
                _mb_candidate(self.DNB, "Culture Shock", 90),
            ],
            rg_titles={self.PUNK: {"greatest hits"},
                       self.DNB: {"greatest hits"}},
            deezer_albums=self._deezer_catalogue("Greatest Hits"),
        )
        self.assertIsNone(
            self.db.get_artist(self._add(reg)["artist_id"])["mb_id"])

    def test_a_failed_anchor_probe_refuses_rather_than_raising(self):
        reg = self._ambiguous_registry()
        with patch.object(reg.deezer, "list_albums",
                          side_effect=RuntimeError("deezer boom")):
            row = self.db.get_artist(self._add(reg)["artist_id"])
        self.assertIsNone(row["mb_id"])

    def test_a_failed_candidate_probe_refuses_rather_than_raising(self):
        reg = self._ambiguous_registry()
        with patch.object(reg.musicbrainz, "release_group_titles",
                          side_effect=RuntimeError("mb boom")):
            row = self.db.get_artist(self._add(reg)["artist_id"])
        self.assertIsNone(row["mb_id"])

    def test_a_failed_search_refuses_rather_than_raising(self):
        reg = self._ambiguous_registry()
        with patch.object(reg.musicbrainz, "search_artist_candidates",
                          side_effect=RuntimeError("mb boom")):
            row = self.db.get_artist(self._add(reg)["artist_id"])
        self.assertIsNone(row["mb_id"])

    # -- unambiguous paths, unchanged ------------------------------------

    def test_one_exact_match_is_attached_and_marked_a_guess(self):
        reg = self._registry(
            candidates=[_mb_candidate(self.DNB, "Culture Shock", 90)],
            rg_titles={},
            deezer_albums=self._deezer_catalogue("Sequence"),
        )
        row = self.db.get_artist(self._add(reg)["artist_id"])
        self.assertEqual(row["mb_id"], self.DNB)
        # Unambiguous, but still resolved from a name: a guess, not a fact.
        self.assertEqual(row["mb_id_origin"], "name")

    def test_punctuation_settles_the_pair_without_probing(self):
        # Same tier as the anchor guard, and the cheaper win here: a name
        # only normalization confused needs no release-group probes at all,
        # so an ambiguous-looking add stays a one-request add.
        reg = self._registry(
            candidates=[
                _mb_candidate(self.PUNK, "Culture Shock!", 100),
                _mb_candidate(self.DNB, "Culture Shock", 90),
            ],
            rg_titles={self.PUNK: {"go wild"}, self.DNB: {"sequence"}},
            deezer_albums=self._deezer_catalogue("Sequence"),
        )
        row = self.db.get_artist(self._add(reg)["artist_id"])
        self.assertEqual(row["mb_id"], self.DNB)
        # A name search settled it, not a catalogue comparison.
        self.assertEqual(row["mb_id_origin"], artistresolve.ORIGIN_NAME)
        self.assertEqual(reg.musicbrainz.probe_calls, [])

    def test_no_exact_match_keeps_the_best_effort_pick(self):
        reg = self._registry(
            candidates=[
                _mb_candidate("aaaa", "Culture Shocked", 95, exact=False),
                _mb_candidate("bbbb", "Kulture Shock", 80, exact=False),
            ],
            rg_titles={},
            deezer_albums=self._deezer_catalogue("Sequence"),
        )
        row = self.db.get_artist(self._add(reg)["artist_id"])
        self.assertEqual(row["mb_id"], "aaaa")
        self.assertEqual(row["mb_id_origin"], "name")

    # -- the call budget --------------------------------------------------

    def test_unambiguous_add_makes_exactly_one_mb_request(self):
        # The budget the plan promises: only ambiguity pays. This regresses
        # silently — an extra request is invisible except as slowness at MB's
        # 1 req/sec floor.
        reg = self._registry(
            candidates=[_mb_candidate(self.DNB, "Culture Shock", 90)],
            rg_titles={self.DNB: {"sequence"}},
            deezer_albums=self._deezer_catalogue("Sequence"),
        )
        self._add(reg)
        self.assertEqual(len(reg.musicbrainz.search_calls), 1)
        self.assertEqual(reg.musicbrainz.probe_calls, [])

    def test_ambiguous_add_probes_each_candidate_once(self):
        reg = self._ambiguous_registry()
        self._add(reg)
        self.assertEqual(len(reg.musicbrainz.search_calls), 1)
        self.assertEqual(sorted(reg.musicbrainz.probe_calls),
                         sorted([self.PUNK, self.DNB]))

    def test_probing_is_capped(self):
        many = [_mb_candidate(f"{i}" * 8, "Culture Shock", 100 - i)
                for i in range(9)]
        reg = self._registry(
            candidates=many, rg_titles={},
            deezer_albums=self._deezer_catalogue("Sequence"),
        )
        self._add(reg)
        self.assertEqual(len(reg.musicbrainz.probe_calls),
                         sync._MB_CANDIDATE_PROBE_CAP)

    def test_anchor_probe_stops_after_one_page(self):
        # list_albums is a lazy generator, so islice must stop it pulling the
        # next page rather than draining the discography.
        pulled = []

        def counting_albums(_deezer_id):
            for i in range(sync._ANCHOR_TITLE_PROBE + 50):
                pulled.append(i)
                yield RemoteAlbum(f"Title {i}", 2000, "Album")

        reg = self._ambiguous_registry()
        with patch.object(reg.deezer, "list_albums", counting_albums):
            self._add(reg)
        self.assertEqual(len(pulled), sync._ANCHOR_TITLE_PROBE)


class OverlapVerifiedAuthorityTest(_GateOffFixture):
    """Task 6a — an MBID settled by catalogue overlap becomes authoritative.

    `authoritative_mb_id`'s only effect is to let `_resolve_distinct` refuse a
    sibling id that provably belongs to a different MB artist. On this path —
    anchored somewhere other than MusicBrainz, no MBID supplied — it was
    captured before the resolve and was therefore always None, so every guard
    was dead on precisely the path that mints duplicates. The overlap guard now
    produces an MBID there on catalogue evidence, and handing it over can only
    add refusals it can prove.
    """

    PUNK = "11111111-1111-4111-8111-111111111111"
    DNB = "22222222-2222-4222-8222-222222222222"
    DEEZER_ID = 410770

    def _seed_punk_row(self):
        """The namesake that already owns the Deezer id, with a contradicting
        MBID — the only thing that makes 'different artist' provable."""
        aid, _ = self.db.add_artist(
            source="musicbrainz", source_artist_id=self.PUNK,
            name="Culture Shock", mb_id=self.PUNK, deezer_id=self.DEEZER_ID,
            monitor_mode="all",
        )
        return aid

    def _registry(self, candidates, rg_titles):
        # Anchored on Discogs so BOTH the MB and the Deezer resolves run: an
        # anchor of deezer would skip the very _resolve_distinct call under
        # test, and an anchor of musicbrainz would skip the MB guard.
        return _FakeRegistry(
            order=("discogs",),
            discogs=_FakeDiscogs(albums=[
                (RemoteAlbum("Sequence", 2010, "Album",
                             source_album_id="m1"), 1),
            ]),
            musicbrainz=_FakeMB(
                candidate_map={"Culture Shock": candidates},
                rg_titles=rg_titles,
            ),
            deezer=_FakeDeezer(resolve_map={"Culture Shock": self.DEEZER_ID}),
        )

    def _ambiguous_registry(self):
        return self._registry(
            candidates=[
                _mb_candidate(self.PUNK, "Culture Shock", 100),
                _mb_candidate(self.DNB, "Culture Shock", 90),
            ],
            # Only the D&B catalogue overlaps the Discogs anchor's "Sequence".
            rg_titles={self.PUNK: {"go wild"}, self.DNB: {"sequence"}},
        )

    def _add(self, reg):
        return sync.add_and_sync_artist(
            reg, self.db, source="discogs", source_artist_id="999",
            name="Culture Shock", discogs_id=999,
        )

    def test_an_overlap_settled_mbid_refuses_a_contradicted_sibling_id(self):
        punk = self._seed_punk_row()
        result = self._add(self._ambiguous_registry())

        # Without the promotion the Deezer id is attached, add_artist's unique
        # cross-ref index collides with the punk row, and the D&B artist is
        # silently swallowed by it — status "exists", one row, wrong artist.
        self.assertEqual(result["status"], "ok")
        self.assertNotEqual(result["artist_id"], punk)
        row = self.db.get_artist(result["artist_id"])
        self.assertEqual(row["mb_id"], self.DNB)
        self.assertEqual(row["mb_id_origin"], artistresolve.ORIGIN_OVERLAP)
        self.assertIsNone(row["deezer_id"], "the contradicted id was attached")
        # And the punk band keeps what was always its own.
        self.assertEqual(self.db.get_artist(punk)["deezer_id"], self.DEEZER_ID)

    def test_a_merely_name_resolved_mbid_is_not_promoted(self):
        # The deliberate boundary. One exact match is still a guess, and a
        # guess is not granted authority it never had here — it keeps only the
        # authority a caller passing it in already gives it (the 2026-08-01
        # ruling). So this add behaves exactly as it did before Task 6a: the
        # Deezer id is attached and the row dedups into the punk row.
        punk = self._seed_punk_row()
        reg = self._registry(
            candidates=[_mb_candidate(self.DNB, "Culture Shock", 90)],
            rg_titles={},
        )
        result = self._add(reg)
        self.assertEqual(result["status"], "exists")
        self.assertEqual(result["artist_id"], punk)


class CrossRefOriginThreadingTest(_GateOffFixture):
    """Task 6b — `add_and_sync_artist` records where a supplied id came from.

    Before this, an id passed in as an argument was stored with a NULL origin,
    because a human-supplied MBID and one an importer name-resolved a moment
    earlier were indistinguishable at the boundary. The caller knows; it now
    says so, and 'supplied' is the default because that is what an argument
    means.
    """

    MB = "33333333-3333-4333-8333-333333333333"
    OTHER = "44444444-4444-4444-8444-444444444444"

    def _registry(self):
        return _FakeRegistry(
            order=("musicbrainz",),
            musicbrainz=_FakeMB(),
            deezer=_FakeDeezer(resolve_map={}),
            discogs=_FakeDiscogs(resolve_map={}),
        )

    def _origins(self, artist_id):
        with self.db._ro() as conn:
            row = conn.execute(
                "SELECT mb_id_origin, deezer_id_origin, discogs_id_origin "
                "FROM artists WHERE id = ?", (artist_id,),
            ).fetchone()
        return dict(row)

    def test_a_supplied_id_defaults_to_supplied(self):
        result = sync.add_and_sync_artist(
            self._registry(), self.db, source="musicbrainz",
            source_artist_id=self.MB, name="Someone", mb_id=self.MB,
            deezer_id=77,
        )
        self.assertEqual(
            self._origins(result["artist_id"]),
            {"mb_id_origin": artistresolve.ORIGIN_SUPPLIED,
             "deezer_id_origin": artistresolve.ORIGIN_SUPPLIED,
             "discogs_id_origin": None},
        )

    def test_a_caller_may_override_to_name(self):
        # What the importers do: they name-resolved the id themselves a moment
        # ago, so calling it 'supplied' would launder a guess into a fact.
        result = sync.add_and_sync_artist(
            self._registry(), self.db, source="musicbrainz",
            source_artist_id=self.MB, name="Someone", mb_id=self.MB,
            origins={"mb_id": artistresolve.ORIGIN_NAME},
        )
        self.assertEqual(self._origins(result["artist_id"])["mb_id_origin"],
                         artistresolve.ORIGIN_NAME)

    def test_a_deduped_add_backfills_the_origin_with_the_id(self):
        # The "exists" path writes cross-refs onto the row it deduped into.
        # An id landing there without its origin is exactly the untrustworthy
        # column m023 exists to prevent.
        existing, _ = self.db.add_artist(
            source="deezer", source_artist_id="77", name="Someone",
            deezer_id=77, monitor_mode="all",
        )
        result = sync.add_and_sync_artist(
            self._registry(), self.db, source="musicbrainz",
            source_artist_id=self.MB, name="Someone", mb_id=self.MB,
            deezer_id=77, origins={"mb_id": artistresolve.ORIGIN_NAME},
        )
        self.assertEqual(result["status"], "exists")
        self.assertEqual(result["artist_id"], existing)
        self.assertEqual(self.db.get_artist(existing)["mb_id"], self.MB)
        self.assertEqual(self._origins(existing)["mb_id_origin"],
                         artistresolve.ORIGIN_NAME)

    def test_a_dedup_on_add_backfills_origins_too(self):
        # The other "exists" exit: nothing the caller supplied matched, but a
        # name-resolved id collided with the unique cross-ref index during the
        # INSERT. Both ids reach the backfill and each carries its own origin —
        # the supplied MBID is a fact, the Deezer id was a guess.
        existing, _ = self.db.add_artist(
            source="deezer", source_artist_id="77", name="Someone",
            deezer_id=77, monitor_mode="all",
        )
        reg = _FakeRegistry(
            order=("musicbrainz",),
            musicbrainz=_FakeMB(),
            deezer=_FakeDeezer(resolve_map={"Someone": 77}),
            discogs=_FakeDiscogs(resolve_map={}),
        )
        result = sync.add_and_sync_artist(
            reg, self.db, source="musicbrainz", source_artist_id=self.MB,
            name="Someone", mb_id=self.MB,
        )
        self.assertEqual(result["status"], "exists")
        self.assertEqual(result["artist_id"], existing)
        origins = self._origins(existing)
        self.assertEqual(origins["mb_id_origin"],
                         artistresolve.ORIGIN_SUPPLIED)
        # Refused (the row already had 77), so its origin is left alone rather
        # than relabelled — the rule that keeps the column trustworthy.
        self.assertIsNone(origins["deezer_id_origin"])

    def test_a_bogus_origin_still_reaches_the_validation(self):
        # Caller keys are passed through rather than filtered, so db's check
        # against SQL-interpolated column names still sees them.
        with self.assertRaises(ValueError):
            sync.add_and_sync_artist(
                self._registry(), self.db, source="musicbrainz",
                source_artist_id=self.MB, name="Someone", mb_id=self.MB,
                origins={"profile": artistresolve.ORIGIN_NAME},
            )



class ImportChosenArtistTest(unittest.TestCase):
    """The operator resolving an ambiguity by hand.

    The importer refused because the NAME was ambiguous. The operator has
    now supplied an MBID, so nothing may consult that name again -- this must
    take the supplied-mbid branch and never re-run the guard that refused.
    """

    def test_it_imports_exactly_the_supplied_mbid(self):
        calls = {}

        def _fake_list(sources, db, artists, **kw):
            calls["artists"] = artists
            calls["kw"] = kw
            return {"added": 1}

        with patch.object(sync, "_import_artist_list", _fake_list):
            out = sync.import_chosen_artist(
                object(), object(), name="Justice", mb_id="dnb-uuid",
                monitor_mode="all", want_scope="popular", popular_top_n=7)
        self.assertEqual(out, {"added": 1})
        self.assertEqual(calls["artists"],
                         [{"name": "Justice", "mbid": "dnb-uuid"}])
        self.assertEqual(calls["kw"]["want_scope"], "popular")
        self.assertEqual(calls["kw"]["popular_top_n"], 7)
        self.assertEqual(calls["kw"]["monitor_mode"], "all")

    def test_the_genre_setting_is_passed_through(self):
        # The import it is reproducing may have been fetching genres; an add
        # that drops the flag lands an artist unlike its own peers.
        calls = {}

        def _fake_list(sources, db, artists, **kw):
            calls.update(kw)
            return {}

        with patch.object(sync, "_import_artist_list", _fake_list):
            sync.import_chosen_artist(
                object(), object(), name="Justice", mb_id="dnb-uuid",
                fetch_genres=True)
        self.assertIs(calls["fetch_genres"], True)

    def test_genres_are_not_fetched_unless_asked(self):
        calls = {}

        def _fake_list(sources, db, artists, **kw):
            calls.update(kw)
            return {}

        with patch.object(sync, "_import_artist_list", _fake_list):
            sync.import_chosen_artist(
                object(), object(), name="Justice", mb_id="dnb-uuid")
        self.assertIs(calls["fetch_genres"], False)

    def test_the_default_want_scope_is_none(self):
        # A one-click add must not silently want a discography the operator
        # did not ask for; the caller passes the import's own scope.
        calls = {}

        def _fake_list(sources, db, artists, **kw):
            calls.update(kw)
            return {}

        with patch.object(sync, "_import_artist_list", _fake_list):
            sync.import_chosen_artist(
                object(), object(), name="Justice", mb_id="dnb-uuid")
        self.assertEqual(calls["want_scope"], "none")



class ImportChosenArtistRealPathTest(_SyncDBFixture):
    """The claim the mocked tests above cannot make.

    The wrapper's whole point is that the guard never sees the name again.
    Patching _import_artist_list proves the mbid reaches its argument list;
    it proves nothing about which branch _do then takes. This drives the
    REAL _import_artist_list with _resolve_mb_anchor booby-trapped, so the
    name-resolution branch cannot be entered without failing the test.
    """

    def test_the_refused_name_is_never_resolved_again(self):
        anchored = {}

        def _explode(*a, **kw):
            raise AssertionError(
                "_resolve_mb_anchor was called -- _do took the "
                "name-resolution branch, so the guard can refuse the "
                "operator's own choice")

        def _fake_add(sources, db, **kw):
            anchored.update(kw)
            return {"status": "ok", "artist_id": 1}

        with patch.object(sync, "_resolve_mb_anchor", _explode),              patch.object(sync, "add_and_sync_artist", _fake_add):
            summary = sync.import_chosen_artist(
                object(), self.db, name="Culture Shock", mb_id="dnb-uuid")

        self.assertEqual(summary["added"], 1)
        self.assertEqual(summary["added_names"], ["Culture Shock"])
        # Anchored on MusicBrainz at the operator's id, under the name the
        # operator asked for -- not MusicBrainz's spelling of it.
        self.assertEqual(anchored["source"], "musicbrainz")
        self.assertEqual(anchored["source_artist_id"], "dnb-uuid")
        self.assertEqual(anchored["mb_id"], "dnb-uuid")
        self.assertEqual(anchored["name"], "Culture Shock")
        # No origins override: 'supplied' is add_and_sync_artist's default
        # and is the truth here -- a human picked this id off a list.
        self.assertNotIn("origins", anchored)


if __name__ == "__main__":
    unittest.main()


class ConcurrentDiscographyTest(_SyncDBFixture):
    """sync review 2026-10-02, finding 7: an artist's three listings are
    fetched concurrently; the upserts stay serial and in order."""

    def _artist(self):
        aid, _ = self.db.add_artist(
            source="discogs", source_artist_id="10", name="Test",
            discogs_id=10, mb_id="mb-1", deezer_id=77, monitor_mode="all")
        return aid

    def test_the_listings_are_fetched_concurrently(self):
        # Each listing waits for the other two. Fetched one after another,
        # the first would time out at the barrier and raise.
        import threading
        barrier = threading.Barrier(3, timeout=5)

        class _D(_FakeDiscogs):
            def list_albums(self, discogs_id, **kw):
                barrier.wait()
                return super().list_albums(discogs_id, **kw)

        class _M(_FakeMB):
            def list_albums(self, mb_id):
                barrier.wait()
                return super().list_albums(mb_id)

        class _Z(_FakeDeezer):
            def list_albums_with_catalog(self, deezer_id):
                barrier.wait()
                return super().list_albums_with_catalog(deezer_id)

        reg = _FakeRegistry(
            discogs=_D(albums=[(RemoteAlbum("A", 2000, "Album", source_album_id="1"), 1)]),
            musicbrainz=_M(albums=[RemoteAlbum("B", 2001, "Album", source_album_id="rg-b")]),
            deezer=_Z(albums=[(RemoteAlbum("C", 2002, "Album"), 3)]))
        report = sync.sync_artist(reg, self.db, self._artist(), fetch_tracks=False)
        self.assertEqual(report.errors, [])
        self.assertEqual(report.albums_synced, 3)

    def test_one_failed_listing_costs_only_that_source(self):
        class _Down(_FakeMB):
            def list_albums(self, mb_id):
                raise RuntimeError("mb boom")

        reg = _FakeRegistry(
            discogs=_FakeDiscogs(albums=[(RemoteAlbum("A", 2000, "Album", source_album_id="1"), 1)]),
            musicbrainz=_Down(),
            deezer=_FakeDeezer(albums=[(RemoteAlbum("C", 2002, "Album"), 3)]))
        aid = self._artist()
        report = sync.sync_artist(reg, self.db, aid, fetch_tracks=False)
        self.assertEqual(report.errors, ["musicbrainz: mb boom"])
        self.assertEqual(sorted(a["title"] for a in self.db.get_albums_for_artist(aid)),
                         ["A", "C"])
        self.assertIsNone(self.db.get_artist(aid)["synced_at"])

    def test_upserts_stay_in_source_order(self):
        seen: list[str] = []
        real = self.db.upsert_albums

        def _spy(artist_id, records, **kw):
            seen.append(records[0]["source"])
            return real(artist_id, records, **kw)

        reg = _FakeRegistry(
            discogs=_FakeDiscogs(albums=[(RemoteAlbum("A", 2000, "Album", source_album_id="1"), 1)]),
            musicbrainz=_FakeMB(albums=[RemoteAlbum("A", 2000, "Live", source_album_id="rg-a")]),
            deezer=_FakeDeezer(albums=[(RemoteAlbum("A", 2000, "Album"), 3)]))
        with patch.object(self.db, "upsert_albums", side_effect=_spy):
            sync.sync_artist(reg, self.db, self._artist(), fetch_tracks=False)
        self.assertEqual(seen, ["discogs", "musicbrainz", "deezer"])

    def test_a_single_source_artist_spawns_no_thread(self):
        aid, _ = self.db.add_artist(
            source="discogs", source_artist_id="10", name="Solo",
            discogs_id=10, monitor_mode="all")
        reg = _FakeRegistry(discogs=_FakeDiscogs(
            albums=[(RemoteAlbum("A", 2000, "Album", source_album_id="1"), 1)]))
        with patch.object(sync, "ThreadPoolExecutor") as pool:
            sync.sync_artist(reg, self.db, aid, fetch_tracks=False)
        pool.assert_not_called()

    def test_an_aliased_discogs_title_reaches_the_collector_as_known(self):
        # finding 5: the alias's type lookup bought nothing; known_types now
        # carries it so the Discogs client skips the request.
        aid, _ = self.db.add_artist(
            source="discogs", source_artist_id="10", name="Solo",
            discogs_id=10, monitor_mode="all")
        self.db.upsert_albums(aid, [{
            "title": "Atom", "year": 2010, "thumb": None, "release_type": "EP",
            "source": "musicbrainz", "source_priority": 1,
            "discogs_master_id": None, "discogs_release_id": None,
            "mb_release_group_id": "rg", "deezer_album_id": None}])
        album_id = self.db.get_albums_for_artist(aid)[0]["id"]
        with self.db._tx() as conn:
            conn.execute(
                "INSERT INTO album_aliases (artist_id, normalized_title, "
                "album_id, created_at) VALUES (?, 'atom ep', ?, '2026-01-01')",
                (aid, album_id))
        dg = _FakeDiscogs(albums=[])
        sync.sync_artist(_FakeRegistry(discogs=dg), self.db, aid, fetch_tracks=False)
        self.assertEqual(dg.known_types_calls[-1].get("atom ep"), "EP")


class MergedMidFetchTest(_SyncDBFixture):
    def test_an_album_merged_away_mid_fetch_is_not_logged_as_a_failure(self):
        aid, _ = self.db.add_artist(
            source="discogs", source_artist_id="10", name="Test",
            discogs_id=10, monitor_mode="all")
        self.db.upsert_albums(aid, [{
            "title": "Alpha", "year": 2000, "thumb": None, "release_type": "Album",
            "source": "discogs", "source_priority": 0, "discogs_master_id": 100,
            "discogs_release_id": None, "mb_release_group_id": None,
            "deezer_album_id": None}])
        album = self.db.get_albums_for_artist(aid)[0]
        db = self.db

        class _MergesWhileFetching(_FakeDiscogs):
            def fetch_tracks(self, master_id, strict=False):
                with db._tx() as conn:  # the twin's dedupe lands here
                    conn.execute("DELETE FROM albums WHERE id = ?", (album["id"],))
                return [RemoteTrack(1, 1, "Song", 200)]

        reg = _FakeRegistry(order=("discogs",), discogs=_MergesWhileFetching())
        with self.assertLogs("sync", level="INFO") as logs:
            saved = sync._fetch_one_album_tracks(
                reg, self.db, {"name": "Test"}, album, None)
        self.assertFalse(saved)
        self.assertFalse(any("track fetch failed" in m for m in logs.output))
        self.assertTrue(any("merged away" in m for m in logs.output))


class PacingSummaryTest(unittest.TestCase):
    def test_reports_the_runs_share_per_source(self):
        start = {"discogs": (100, 50.0), "musicbrainz": (10, 1.0), "deezer": (0, 0.0)}
        now = {"discogs": (300, 450.0), "musicbrainz": (10, 1.0), "deezer": (4, 2.0)}
        self.assertEqual(
            sync._pacing_summary(start, now),
            "pacing: discogs=200 req, 2.00s avg wait, deezer=4 req, 0.50s avg wait")

    def test_a_registry_without_stats_reports_nothing(self):
        self.assertEqual(sync._pacing_summary({}, sync._pacing_snapshot(object())),
                         "pacing: no requests")


class SyncTelemetryTest(_SyncDBFixture):
    """The full sync's JSONL telemetry file (sync review 2026-10-02 §7):
    what tools/sync_telemetry_report.py reads after a production run."""

    def _run(self, **kw):
        for sid, name in (("1", "Apple"), ("2", "Banana")):
            self.db.add_artist(source="discogs", source_artist_id=sid,
                               name=name, discogs_id=int(sid), monitor_mode="all")
        reg = _FakeRegistry(order=("discogs",), discogs=_FakeDiscogs(
            albums=[(RemoteAlbum("Alpha", 2000, "Album", source_album_id="100"), 100),
                    (RemoteAlbum("Beta", 2001, "Album", source_album_id="101"), 101)],
            tracks={100: [RemoteTrack(1, 1, "A", 200)],
                    101: [RemoteTrack(1, 1, "B", 200)]}))
        return sync.sync_all_artists(reg, self.db, max_workers=2, **kw)

    def _records(self):
        root = Path(self.db.path).resolve().parent / "sync-telemetry"
        files = sorted(root.glob("sync-*.jsonl"))
        self.assertEqual(len(files), 1)
        import json
        return [json.loads(line) for line in files[0].read_text("utf-8").splitlines()]

    def test_a_run_writes_start_artists_heartbeat_and_end(self):
        self._run(track_scope="missing")
        recs = self._records()
        kinds = [r["t"] for r in recs]
        self.assertEqual(kinds[0], "start")
        self.assertEqual(kinds[-1], "end")
        self.assertIn("hb", kinds)
        self.assertEqual(recs[0]["artists"], 2)
        self.assertEqual(recs[0]["params"]["track_scope"], "missing")
        artists = [r for r in recs if r["t"] == "artist"]
        self.assertEqual(sorted(a["name"] for a in artists), ["Apple", "Banana"])
        for a in artists:
            for phase in ("meta", "listings", "list_discogs", "upsert",
                          "tracks", "dedupe", "art", "similar"):
                self.assertIn(phase, a["timings"])
            # Two albums went through the shared pool, each timed.
            self.assertEqual(a["pool_tasks"], 2)
            self.assertGreaterEqual(a["pool_queued_s"], 0)
        self.assertTrue(all("at" in r for r in recs))
        self.assertEqual(recs[-1]["artists"], 2)

    def test_old_files_are_pruned(self):
        root = Path(self.db.path).resolve().parent / "sync-telemetry"
        root.mkdir()
        for n in range(25):
            (root / f"sync-20200101T0000{n:02d}Z.jsonl").write_text("")
        self._run()
        files = sorted(root.glob("sync-*.jsonl"))
        self.assertEqual(len(files), sync._TELEMETRY_KEEP)
        self.assertNotIn("sync-20200101T000000Z.jsonl", [f.name for f in files])

    def test_an_unwritable_directory_never_fails_the_sync(self):
        with patch.object(Path, "mkdir", side_effect=PermissionError("ro")), \
                self.assertLogs("sync", level="WARNING") as logs:
            reports = self._run()
        self.assertEqual(len(reports), 2)
        self.assertTrue(any("sync telemetry" in m for m in logs.output))


class TrackSourceOrderTest(_SyncDBFixture):
    """TRACK_SOURCE_PRIORITY / DURATION_SOURCE_PRIORITY: track lookups follow
    their own source orders, not SOURCE_PRIORITY's metadata order. MEASURED
    2026-10-02: a full sync was bound by Discogs in every interval, and every
    album lookup started with a Discogs request."""

    def _album(self, *, mb="rg-1", deezer=55, master=100):
        aid, _ = self.db.add_artist(
            source="discogs", source_artist_id="1", name="Radiohead",
            discogs_id=10, monitor_mode="all")
        self.db.upsert_albums(aid, [{
            "title": "OK Computer", "year": 1997, "thumb": None,
            "release_type": "Album", "source": "discogs", "source_priority": 0,
            "discogs_master_id": master, "discogs_release_id": None,
            "mb_release_group_id": mb, "deezer_album_id": deezer}])
        return self.db.get_albums_for_artist(aid)[0], self.db.get_artist(aid)

    @staticmethod
    def _calls():
        calls: list[str] = []

        class D(_FakeDiscogs):
            def fetch_tracks(self, master_id, strict=False):
                calls.append("discogs")
                return super().fetch_tracks(master_id, strict)

        class M(_FakeMB):
            def fetch_tracks(self, rg_id, strict=False):
                calls.append("musicbrainz")
                return super().fetch_tracks(rg_id, strict)

        class Z(_FakeDeezer):
            def fetch_tracks(self, album_id, strict=False):
                calls.append("deezer")
                return super().fetch_tracks(album_id, strict)

        return calls, D, M, Z

    def _set(self, name, value):
        self.db.set_setting(f"config.{name}", value)

    def test_by_default_musicbrainz_answers_and_discogs_is_never_asked(self):
        album, artist = self._album()
        calls, D, M, Z = self._calls()
        reg = _FakeRegistry(
            discogs=D(tracks={100: [RemoteTrack(1, 1, "Airbag")]}),
            musicbrainz=M(tracks={"rg-1": [RemoteTrack(1, 1, "Airbag", 284)]}),
            deezer=Z(tracks={55: [RemoteTrack(1, 1, "Airbag", 284)]}))
        tracks = sync._fetch_tracks_for_album(reg, self.db, album, artist, None)
        self.assertEqual([t.duration_s for t in tracks], [284])
        self.assertEqual(calls, ["musicbrainz"])

    def test_without_an_mb_id_discogs_answers_and_deezer_lends_durations(self):
        # The tracklist order falls through to Discogs; its durationless
        # tracklist then borrows in DURATION order, skipping MB, which was
        # already asked and had nothing.
        album, artist = self._album(mb=None)
        calls, D, M, Z = self._calls()
        reg = _FakeRegistry(
            discogs=D(tracks={100: [RemoteTrack(1, 1, "Airbag")]}),
            musicbrainz=M(),
            deezer=Z(tracks={55: [RemoteTrack(1, 1, "Airbag", 284)]}))
        tracks = sync._fetch_tracks_for_album(reg, self.db, album, artist, None)
        self.assertEqual([t.duration_s for t in tracks], [284])
        self.assertEqual(calls, ["discogs", "deezer"])

    def test_a_source_that_had_no_tracklist_is_not_asked_again_for_durations(self):
        # MB has the release group but no tracklist for it; Discogs' wins
        # without durations. Borrowing must go straight to Deezer -- asking
        # MB again would spend a request on an answer already known.
        album, artist = self._album()
        calls, D, M, Z = self._calls()
        reg = _FakeRegistry(
            discogs=D(tracks={100: [RemoteTrack(1, 1, "Airbag")]}),
            musicbrainz=M(tracks={}),
            deezer=Z(tracks={55: [RemoteTrack(1, 1, "Airbag", 284)]}))
        tracks = sync._fetch_tracks_for_album(reg, self.db, album, artist, None)
        self.assertEqual([t.duration_s for t in tracks], [284])
        self.assertEqual(calls, ["musicbrainz", "discogs", "deezer"])

    def test_durations_are_borrowed_in_their_own_order(self):
        self._set("TRACK_SOURCE_PRIORITY", "discogs,musicbrainz,deezer")
        self._set("DURATION_SOURCE_PRIORITY", "deezer,musicbrainz,discogs")
        album, artist = self._album()
        calls, D, M, Z = self._calls()
        reg = _FakeRegistry(
            discogs=D(tracks={100: [RemoteTrack(1, 1, "Airbag")]}),
            musicbrainz=M(tracks={"rg-1": [RemoteTrack(1, 1, "Airbag", 284)]}),
            deezer=Z(tracks={55: [RemoteTrack(1, 1, "Airbag", 285)]}))
        tracks = sync._fetch_tracks_for_album(reg, self.db, album, artist, None)
        self.assertEqual([t.duration_s for t in tracks], [285])  # Deezer's
        self.assertEqual(calls, ["discogs", "deezer"])

    def test_the_duration_fill_follows_the_duration_order(self):
        album, _artist = self._album()
        self.db.save_tracks(album["id"], [
            {"medium_number": 1, "position": 1, "title": "Airbag", "duration_s": None}])
        calls, D, M, Z = self._calls()
        reg = _FakeRegistry(
            discogs=D(tracks={100: [RemoteTrack(1, 1, "Airbag", 1)]}),
            musicbrainz=M(tracks={"rg-1": [RemoteTrack(1, 1, "Airbag", 284)]}),
            deezer=Z(tracks={55: [RemoteTrack(1, 1, "Airbag", 2)]}))
        self.assertEqual(sync.backfill_album_durations(reg, self.db, album), 1)
        self.assertEqual(calls, ["musicbrainz"])

    def test_a_source_source_priority_leaves_out_is_never_asked(self):
        self._set("TRACK_SOURCE_PRIORITY", "deezer,discogs")
        album, artist = self._album()
        calls, D, M, Z = self._calls()
        reg = _FakeRegistry(
            order=("discogs", "musicbrainz"),  # Deezer not enabled
            discogs=D(tracks={100: [RemoteTrack(1, 1, "Airbag", 284)]}),
            musicbrainz=M(), deezer=Z(tracks={55: [RemoteTrack(1, 1, "x", 1)]}))
        sync._fetch_tracks_for_album(reg, self.db, album, artist, None)
        self.assertNotIn("deezer", calls)
        self.assertEqual(calls, ["discogs"])

    def test_an_order_naming_no_enabled_source_falls_back(self):
        self._set("TRACK_SOURCE_PRIORITY", "deezer")
        reg = _FakeRegistry(order=("discogs", "musicbrainz"))
        self.assertEqual(sync._source_order(reg, self.db, "TRACK_SOURCE_PRIORITY"),
                         ["discogs", "musicbrainz"])

    def test_an_enabled_source_the_order_leaves_out_is_asked_last(self):
        self._set("TRACK_SOURCE_PRIORITY", "musicbrainz,discogs")
        reg = _FakeRegistry()
        self.assertEqual(sync._source_order(reg, self.db, "TRACK_SOURCE_PRIORITY"),
                         ["musicbrainz", "discogs", "deezer"])

    def test_no_tracklist_verdict_asks_sources_the_order_leaves_out(self):
        # Review 2026-10-02: a partial TRACK_SOURCE_PRIORITY made the strict
        # pass stamp tracks_checked_at ("no source has a tracklist") without
        # asking Deezer, keeping the album off the work list for
        # TRACKS_RECHECK_DAYS though Deezer had one.
        self._set("TRACK_SOURCE_PRIORITY", "musicbrainz,discogs")
        album, artist = self._album()
        calls, D, M, Z = self._calls()
        reg = _FakeRegistry(
            discogs=D(), musicbrainz=M(),
            deezer=Z(tracks={55: [RemoteTrack(1, 1, "Airbag", 284)]}))
        tracks = sync._confirm_no_tracklist(reg, self.db, album, artist, {})
        self.assertEqual([t.duration_s for t in tracks], [284])
        self.assertEqual(calls, ["musicbrainz", "discogs", "deezer"])
        self.assertIsNone(
            self.db.get_albums_for_artist(artist["id"])[0]["tracks_checked_at"])

    def test_an_edit_applies_to_the_next_album(self):
        reg = _FakeRegistry()
        self.assertEqual(sync._source_order(reg, self.db, "TRACK_SOURCE_PRIORITY"),
                         ["musicbrainz", "discogs", "deezer"])
        self._set("TRACK_SOURCE_PRIORITY", "deezer,musicbrainz,discogs")
        self.assertEqual(sync._source_order(reg, self.db, "TRACK_SOURCE_PRIORITY"),
                         ["deezer", "musicbrainz", "discogs"])
