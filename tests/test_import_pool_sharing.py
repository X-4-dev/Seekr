"""The importer runs one shared album pool, not one per artist.

`sync_all_artists` has always done this: a single album-fetch pool created
outside the artist pool, so total track-fetch concurrency is bounded globally
and the proxy's lanes stay saturated. The import path did not. Every artist
went through `add_and_sync_artist` -> `sync_artist` with no `album_executor`,
so `_fetch_tracks_for_artist` built a **fresh short-lived pool per artist** —
roughly one pool of up to PROXY_IP_COUNT threads for the initial sync, and
another for the want path's track fetch.

That is pure churn: ~13,000 thread creations for a 1,000-artist import that
needs 13 threads at a time. It also made the per-thread SQLite connection
leak (fixed in a72f0b2) scale with the size of the import rather than with
concurrency, which is what turned it into a crash.

These assert at the seam rather than counting threads: a thread census is
timing-dependent and would pass for an importer that creates a pool and
happens to be measured between two of them. What must hold is that every
artist is handed the *same* executor, and that it is not None.

One site is deliberately left out. The Spotify importer's tracks mode reaches
`_want_albums_containing_tracks` through `per_artist_hook`, whose contract is
`(artist, result)` — the hook is a closure in `import_spotify_playlist` and
cannot see the pool `_import_artist_list` owns. It still builds its own, and
only when `artist_needs_track_sync` is true, which the initial sync has
usually just made false. Widening the hook contract for that is a bigger
change than the churn it removes.
"""

from __future__ import annotations

import unittest
from types import SimpleNamespace
from unittest.mock import patch

import sync


class _ImportDb:
    """Just enough db for `_import_artist_list`'s add + want path."""

    def __init__(self, *, needs_tracks: bool = False):
        self._needs_tracks = needs_tracks

    def artists_by_normalized_name(self, normalized_name):
        # Nothing held under the name, so the importer's namesake
        # check for a feed-supplied MBID has nothing to clash with.
        return []

    def blocked_artist_keys(self):
        return (frozenset(), frozenset())

    def get_setting(self, key):
        return None

    def artist_needs_track_sync(self, artist_id):
        return self._needs_tracks

    def set_monitor_mode(self, artist_id, monitor_mode):
        return True

    def set_wanted_for_artist(self, artist_id, wanted):
        return None


def _entries(n: int) -> list[dict]:
    return [{"name": f"Artist {i}", "mbid": f"mbid-{i}"} for i in range(n)]


class ImportSharesOneAlbumPoolTest(unittest.TestCase):
    ARTISTS = 6

    def _run(self, db, **kw):
        """Run an import, returning the album_executor each seam was given."""
        add_saw: list = []
        fetch_saw: list = []

        def _fake_add(sources, db_, **kwargs):
            add_saw.append(kwargs.get("album_executor"))
            return {"status": "ok", "existed_by": None, "artist_id": 1,
                    "albums_synced": 0, "tracks_fetched": 0}

        def _fake_fetch(sources, db_, artist_id, **kwargs):
            fetch_saw.append(kwargs.get("album_executor"))
            return 0

        with patch.object(sync, "add_and_sync_artist", side_effect=_fake_add), \
                patch.object(sync, "fetch_tracks_only_for_artist",
                             side_effect=_fake_fetch):
            sync._import_artist_list(
                SimpleNamespace(), db, _entries(self.ARTISTS),
                seed_key="tag", seed_value="shoegaze", max_workers=2, **kw,
            )
        return add_saw, fetch_saw

    def test_every_artist_is_added_through_one_shared_album_pool(self):
        add_saw, _ = self._run(_ImportDb())

        self.assertEqual(len(add_saw), self.ARTISTS)
        self.assertNotIn(
            None, add_saw,
            "add_and_sync_artist was called without an album_executor, so "
            "sync_artist builds a fresh pool for this artist",
        )
        self.assertEqual(
            len({id(ex) for ex in add_saw}), 1,
            "the artists did not share one album pool",
        )

    def test_the_want_path_reuses_that_same_pool(self):
        """The second per-artist pool: _want_all_unowned fetches tracks for an
        artist whose listings are missing, and did so on its own executor."""
        add_saw, fetch_saw = self._run(_ImportDb(needs_tracks=True))

        self.assertEqual(len(fetch_saw), self.ARTISTS)
        self.assertNotIn(
            None, fetch_saw,
            "the want path's track fetch built its own pool",
        )
        self.assertEqual(
            len({id(ex) for ex in add_saw + fetch_saw}), 1,
            "the want path used a different pool from the add path",
        )


if __name__ == "__main__":
    unittest.main()
