"""A tracklist fetch stamps durations_checked_at when every source answered,
and a new source id on an album clears that stamp (m050).

Before 2026-10-03 only the duration backfill wrote the stamp. A tracklist that
a sync fetched and no source could complete stayed eligible for the backfill
and for fill_durations, so the next durations run asked every source again
for an answer they had just given. The stamp now follows the backfill's rule:
written only when no source was down, never as a verdict on an outage.

Writing it at fetch time made the opposite mistake possible: an album that
gains a source id after it was stamped (an artist newly linked to
MusicBrainz, say) names a source that was never asked. m050's trigger clears
the stamp whenever an album gets an id it did not have.
"""
from __future__ import annotations

import unittest

import sync
from sources import RemoteAlbum, RemoteTrack, SourceUnavailable
from tests.test_sync import (
    _FakeDeezer, _FakeDiscogs, _FakeMB, _FakeRegistry, _SyncDBFixture,
)

_NO_DURATIONS = [RemoteTrack(1, 1, "Airbag"), RemoteTrack(1, 2, "Lucky")]
_WITH_DURATIONS = [RemoteTrack(1, 1, "Airbag", 284), RemoteTrack(1, 2, "Lucky", 259)]


class _DownMB(_FakeMB):
    def fetch_tracks(self, rg_id, strict=False):
        raise SourceUnavailable("musicbrainz: 503")


class _NoTracksMB(_FakeMB):
    def fetch_tracks(self, rg_id, strict=False):
        return None


class _DownDeezer(_FakeDeezer):
    def fetch_tracks(self, deezer_album_id, strict=False):
        raise SourceUnavailable("deezer: 403")


class _Fixture(_SyncDBFixture):
    def _album(self, *, deezer_id=None, artist_deezer_id=None):
        aid, _ = self.db.add_artist(
            source="discogs", source_artist_id="10", name="Radiohead",
            discogs_id=10, deezer_id=artist_deezer_id, monitor_mode="all")
        self.db.upsert_albums(aid, [{
            "title": "OK Computer", "year": 1997, "release_type": "Album",
            "source": "discogs", "source_priority": 0,
            "discogs_master_id": 100, "discogs_release_id": None,
            "mb_release_group_id": "rg-1", "deezer_album_id": deezer_id,
        }])
        album = self.db.get_albums_for_artist(aid)[0]
        return self.db.get_artist(aid), album

    def _fetch(self, reg, artist, album, deezer_catalog=None):
        return sync._fetch_tracks_for_album(reg, self.db, album, artist,
                                            deezer_catalog)

    def _stamp(self, album_id):
        with self.db._ro() as conn:
            return conn.execute(
                "SELECT durations_checked_at FROM albums WHERE id = ?",
                (album_id,)).fetchone()[0]


class FetchStampTest(_Fixture):
    def test_every_source_answered_stamps(self):
        # MusicBrainz answered "no tracklist", Discogs won without durations,
        # Deezer has no id to ask: the sources have given their answer.
        artist, album = self._album()
        reg = _FakeRegistry(musicbrainz=_NoTracksMB(),
                            discogs=_FakeDiscogs(tracks={100: _NO_DURATIONS}))
        self.assertIsNotNone(self._fetch(reg, artist, album))
        self.assertIsNotNone(self._stamp(album["id"]))

    def test_a_source_down_during_the_fetch_does_not_stamp(self):
        # MusicBrainz down is NOT "MusicBrainz has none": it was never asked
        # as a donor either, so its durations must still be sought.
        artist, album = self._album()
        reg = _FakeRegistry(musicbrainz=_DownMB(),
                            discogs=_FakeDiscogs(tracks={100: _NO_DURATIONS}))
        tracks = self._fetch(reg, artist, album)
        self.assertEqual([t.title for t in tracks], ["Airbag", "Lucky"])
        self.assertIsNone(self._stamp(album["id"]))

    def test_a_donor_down_does_not_stamp(self):
        artist, album = self._album(deezer_id=55)
        reg = _FakeRegistry(musicbrainz=_NoTracksMB(), deezer=_DownDeezer(),
                            discogs=_FakeDiscogs(tracks={100: _NO_DURATIONS}))
        self._fetch(reg, artist, album)
        self.assertIsNone(self._stamp(album["id"]))

    def test_deezer_never_consulted_does_not_stamp(self):
        # The artist is on Deezer but the album has no Deezer id, and there
        # is no catalog to resolve one by title: Deezer was not asked.
        artist, album = self._album(artist_deezer_id=77)
        reg = _FakeRegistry(musicbrainz=_NoTracksMB(),
                            discogs=_FakeDiscogs(tracks={100: _NO_DURATIONS}))
        self._fetch(reg, artist, album)
        self.assertIsNone(self._stamp(album["id"]))

    def test_deezer_ahead_of_the_winner_never_consulted_does_not_stamp(self):
        # Deezer first in TRACK_SOURCE_PRIORITY: with no id and no catalog it
        # is "asked" for the tracklist without a request, which drops it from
        # the donors. It still was never consulted.
        artist, album = self._album(artist_deezer_id=77)
        self.db.set_setting("config.TRACK_SOURCE_PRIORITY",
                            "deezer,musicbrainz,discogs")
        reg = _FakeRegistry(musicbrainz=_NoTracksMB(),
                            discogs=_FakeDiscogs(tracks={100: _NO_DURATIONS}))
        self.assertIsNotNone(self._fetch(reg, artist, album))
        self.assertIsNone(self._stamp(album["id"]))

    def test_durations_borrowed_still_come_back(self):
        artist, album = self._album()
        reg = _FakeRegistry(
            musicbrainz=_FakeMB(tracks={"rg-1": _WITH_DURATIONS}),
            discogs=_FakeDiscogs(tracks={100: _NO_DURATIONS}))
        tracks = self._fetch(reg, artist, album)
        self.assertEqual([t.duration_s for t in tracks], [284, 259])


class NewSourceIdClearsStampTest(_Fixture):
    """m050: an id the album did not have names a source never asked."""

    def _stamped(self):
        artist, album = self._album()
        self.db.mark_durations_checked(album["id"])
        self.db.mark_tracks_checked(album["id"])
        return album["id"]

    def _stamps(self, album_id):
        with self.db._ro() as conn:
            return tuple(conn.execute(
                "SELECT durations_checked_at, tracks_checked_at FROM albums "
                "WHERE id = ?", (album_id,)).fetchone())

    def test_a_new_id_clears_both_stamps(self):
        album_id = self._stamped()
        self.db.update_album_source_id(album_id, "deezer_album_id", 55)
        self.assertEqual(self._stamps(album_id), (None, None))

    def test_a_changed_id_clears_them(self):
        album_id = self._stamped()
        self.db.update_album_source_id(album_id, "mb_release_group_id", "rg-2")
        self.assertEqual(self._stamps(album_id), (None, None))

    def test_rewriting_the_same_id_keeps_them(self):
        # db.upsert_albums re-writes every id on every sync; that alone must
        # not unpark anything.
        album_id = self._stamped()
        self.db.update_album_source_id(album_id, "mb_release_group_id", "rg-1")
        self.assertNotIn(None, self._stamps(album_id))

    def test_clearing_an_id_keeps_them(self):
        album_id = self._stamped()
        self.db.update_album_source_id(album_id, "deezer_album_id", None)
        self.assertNotIn(None, self._stamps(album_id))

    def test_the_sync_upsert_path_is_covered(self):
        album_id = self._stamped()
        album = self.db.get_album(album_id)
        self.db.upsert_albums(album["artist_id"], [{
            "title": "OK Computer", "year": 1997, "release_type": "Album",
            "source": "deezer", "source_priority": 2,
            "discogs_master_id": None, "discogs_release_id": None,
            "mb_release_group_id": None, "deezer_album_id": 99,
        }])
        self.assertEqual(self.db.get_album(album_id)["deezer_album_id"], 99)
        self.assertEqual(self._stamps(album_id), (None, None))


if __name__ == "__main__":
    unittest.main()
