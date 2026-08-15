"""Every importer panel reports progress.

The counter exists because a slow import and a wedged one look identical from
the UI. That only holds if EVERY importer forwards the callback — one that
silently drops it leaves its panel with the old static "Importing…" text and
no way to tell the two apart, which is the whole defect.

So this asserts forwarding at the seam that matters: the call each importer
makes into the shared `_import_artist_list`. A signature check would pass for
an importer that accepts `progress` and then drops it on the floor.
"""

from __future__ import annotations

import unittest
from types import SimpleNamespace
from unittest.mock import patch

import sync


class _FakeLastfm:
    def top_artists_for_tag(self, tag, count, offset=0):
        return []

    def similar_artists(self, name, count, offset=0):
        return []


class _FakeListenBrainz:
    def top_artists_sitewide(self, range_, count, offset=0):
        return []

    def top_release_groups_sitewide(self, range_, count, offset=0):
        return []

    def fresh_releases(self, days, sort=None, past=True, future=False):
        return []

    def similar_artists(self, mbid, count, offset=0):
        return []


class _FakePlaylist:
    name = "Playlist"
    total = 0
    truncated = False
    tracks: list = []


class _FakeSpotify:
    def fetch_playlist(self, pid):
        return _FakePlaylist()


class _FakeDb:
    def get_artists(self, cross_ref=False, with_genres=True):
        return []

    def get_setting(self, key):
        return None


def _sources() -> SimpleNamespace:
    return SimpleNamespace(
        lastfm=_FakeLastfm(),
        listenbrainz=_FakeListenBrainz(),
        spotify=_FakeSpotify(),
    )


class ImporterProgressForwardingTest(unittest.TestCase):
    """One case per panel in web.py's importer set."""

    def _forwarded(self, call) -> object:
        """Run `call(sources, db, progress)` with the shared importer stubbed,
        and return the `progress` it was handed."""
        sentinel = object()
        with patch.object(sync, "_import_artist_list") as shared:
            call(_sources(), _FakeDb(), sentinel)
        self.assertTrue(
            shared.called,
            "importer never reached _import_artist_list — the stub is wrong, "
            "so this test proves nothing about forwarding",
        )
        return shared.call_args.kwargs.get("progress")

    def _assert_forwards(self, call):
        sentinel_got = self._forwarded(call)
        self.assertIsNotNone(
            sentinel_got, "importer dropped the progress callback",
        )

    def test_lastfm_tag_forwards_progress(self):
        self._assert_forwards(lambda s, db, p: sync.import_lastfm_tag(
            s, db, "shoegaze", 5, progress=p,
        ))

    def test_lastfm_similar_forwards_progress(self):
        self._assert_forwards(lambda s, db, p: sync.import_lastfm_similar(
            s, db, "Radiohead", 5, progress=p, include_listenbrainz=False,
        ))

    def test_listenbrainz_chart_forwards_progress(self):
        self._assert_forwards(lambda s, db, p: sync.import_listenbrainz_chart(
            s, db, 5, progress=p,
        ))

    def test_listenbrainz_fresh_forwards_progress(self):
        # Reaches _import_artist_list through _import_release_feed, so this
        # also pins the intermediate hop.
        self._assert_forwards(lambda s, db, p: sync.import_listenbrainz_fresh(
            s, db, progress=p,
        ))

    def test_listenbrainz_releases_chart_forwards_progress(self):
        self._assert_forwards(
            lambda s, db, p: sync.import_listenbrainz_releases_chart(
                s, db, 5, progress=p,
            )
        )

    def test_listenbrainz_library_forwards_progress(self):
        self._assert_forwards(
            lambda s, db, p: sync.import_listenbrainz_similar_from_library(
                s, db, progress=p,
            )
        )

    def test_spotify_playlist_forwards_progress(self):
        self._assert_forwards(lambda s, db, p: sync.import_spotify_playlist(
            s, db, "37i9dQZF1DXcBWIGoYBM5M", progress=p,
        ))

    def test_chosen_artist_forwards_progress(self):
        # The one-click add is a one-artist import. It gets the plumbing so
        # _ImportPanel can pass the callback uniformly; its template declines
        # to render "1 of 1".
        self._assert_forwards(lambda s, db, p: sync.import_chosen_artist(
            s, db, name="Boards of Canada", mb_id="uuid-1", progress=p,
        ))


if __name__ == "__main__":
    unittest.main()
