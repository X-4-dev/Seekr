"""Database.thin_artists — the whole of the Fill discographies feature.

The page is a thin shell over this query, so every rule the feature has is
asserted here: what counts as "thin", what is excluded and why, and that the
count agrees with the list it is supposed to be counting.
"""

from __future__ import annotations

import contextlib
import tempfile
import unittest
from pathlib import Path

from db import Database


def _album_record(title: str, year: int | None = 2000) -> dict:
    """An upsert_albums payload row with all the required keys."""
    return {
        "title": title,
        "year": year,
        "thumb": None,
        "release_type": "Album",
        "source": "discogs",
        "source_priority": 0,
        "discogs_master_id": None,
        "discogs_release_id": None,
        "mb_release_group_id": None,
        "deezer_album_id": None,
    }


class _ThinFixture(unittest.TestCase):
    def setUp(self):
        # ignore_cleanup_errors: _connect caches one connection per THREAD and
        # close() releases only the calling thread's, so Windows can refuse to
        # unlink the file. Same reasoning as tests/test_album_claims.py.
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db = Database(str(Path(self._tmp.name) / "test.db"))
        self.db.init()

    def tearDown(self):
        self.db.close()
        self._tmp.cleanup()

    def _artist(self, name: str, *, monitor_mode: str = "all",
                source: str = "discogs") -> int:
        artist_id, _created = self.db.add_artist(
            source=source,
            source_artist_id=name.lower().replace(" ", "-"),
            name=name,
            monitor_mode=monitor_mode,
        )
        return artist_id

    def _albums(self, artist_id: int, titles: list[str]) -> list[int]:
        self.db.upsert_albums(artist_id, [_album_record(t) for t in titles])
        rows = {r["title"]: r["id"]
                for r in self.db.get_albums_for_artist(artist_id)}
        return [rows[t] for t in titles]

    def _own(self, album_id: int) -> None:
        self.db.set_owned(album_id, True)

    def _ids(self, **kw) -> set:
        return {r["id"] for r in self.db.thin_artists(**kw)}


class ThresholdTest(_ThinFixture):
    def test_an_artist_owning_exactly_max_owned_qualifies(self):
        aid = self._artist("One Owned")
        owned, _missing = self._albums(aid, ["Kept", "Missing"])
        self._own(owned)
        self.assertIn(aid, self._ids(max_owned=1))

    def test_an_artist_owning_more_than_max_owned_is_excluded(self):
        aid = self._artist("Two Owned")
        a, b, _c = self._albums(aid, ["One", "Two", "Three"])
        self._own(a)
        self._own(b)
        self.assertNotIn(aid, self._ids(max_owned=1))
        self.assertIn(aid, self._ids(max_owned=2))

    def test_an_artist_owning_nothing_is_excluded(self):
        """owned_count = 0 is /ui/empty-artists' "shells" bucket. The two
        pages must stay disjoint or they offer the same artist twice."""
        aid = self._artist("Shell")
        self._albums(aid, ["Never Owned"])
        self.assertNotIn(aid, self._ids(max_owned=1))
        self.assertNotIn(aid, self._ids(max_owned=10))


class ExclusionTest(_ThinFixture):
    def test_an_artist_with_nothing_left_to_want_is_excluded(self):
        """Owns its whole known discography — there is no work to offer."""
        aid = self._artist("Complete")
        (only,) = self._albums(aid, ["The Only One"])
        self._own(only)
        self.assertNotIn(aid, self._ids(max_owned=1))

    def test_a_local_placeholder_is_excluded(self):
        """source='local' rows (m033) hold owned albums from a bucket folder
        and are never resolved or synced, so they have nothing wantable."""
        aid = self._artist("Local Only", source="local")
        (only,) = self._albums(aid, ["On Disk"])
        self._own(only)
        self.assertNotIn(aid, self._ids(max_owned=1))

    def test_a_monitor_none_artist_is_excluded(self):
        """The operator narrowed this artist deliberately; their unowned rows
        carry monitored = 0 and set_wanted_for_artist would skip them, so
        offering the artist here would report work that never happens."""
        aid = self._artist("Unmonitored", monitor_mode="none")
        owned, _missing = self._albums(aid, ["Kept", "Missing"])
        self._own(owned)
        self.assertNotIn(aid, self._ids(max_owned=1))

    def test_a_blocked_artist_is_excluded(self):
        aid = self._artist("Various Artists")
        owned, _missing = self._albums(aid, ["Kept", "Missing"])
        self._own(owned)
        # "Various Artists" is in the m032 seed blocklist.
        self.assertNotIn(aid, self._ids(max_owned=1))


class ExcludeWantedTest(_ThinFixture):
    def test_exclude_wanted_drops_an_artist_that_already_has_one(self):
        wanted_artist = self._artist("Already Queued")
        owned, missing = self._albums(wanted_artist, ["Kept", "Missing"])
        self._own(owned)
        self.db.set_album_wanted(missing, True)

        plain = self._artist("Not Queued")
        owned2, _m2 = self._albums(plain, ["Kept", "Missing"])
        self._own(owned2)

        both = self._ids(max_owned=1)
        self.assertEqual({wanted_artist, plain}, both)

        filtered = self._ids(max_owned=1, exclude_wanted=True)
        self.assertEqual({plain}, filtered)


class GenreTest(_ThinFixture):
    def _thin_with_genre(self, name: str, genre: str) -> int:
        aid = self._artist(name)
        owned, _missing = self._albums(aid, [f"{name} Kept", f"{name} Missing"])
        self._own(owned)
        self.db.set_album_genres(owned, [genre])
        return aid

    def test_the_genre_filter_narrows_to_that_genre(self):
        jazz = self._thin_with_genre("Jazz Act", "Jazz")
        rock = self._thin_with_genre("Rock Act", "Rock")
        jazz_id = next(g["id"] for g in self.db.get_all_genres()
                       if g["name"] == "Jazz")
        got = self._ids(max_owned=1, genre_id=jazz_id)
        self.assertEqual({jazz}, got)
        self.assertNotIn(rock, got)

    def test_the_genre_filter_rebuilds_a_stale_materialized_table(self):
        """THE regression test, and it took two attempts to write one that
        actually discriminates.

        artist_genres is materialized. A reader that skips
        _ensure_artist_genres gets an EMPTY set rather than an error, so the
        filter silently looks like it matched nothing.

        The obvious test — re-open the Database and filter — does NOT catch
        it: set_album_genres refreshes the affected artist's pairs as it
        writes, so the table on disk is already correct, and get_all_genres()
        calls _ensure_artist_genres() itself, warming it before the filter
        even runs. Both were measured; both pass with the bug present.

        So put the table into the state that actually needs the rebuild — the
        one every settings write creates via _invalidate_settings_caches —
        and resolve the genre id straight from `genres` so nothing warms it
        on the way past. Measured: [] without the call, [artist] with it.
        """
        jazz = self._thin_with_genre("Jazz Act", "Jazz")
        with self.db._ro() as conn:
            jazz_id = conn.execute(
                "SELECT id FROM genres WHERE name = 'Jazz'").fetchone()[0]
        with self.db._tx() as conn:
            conn.execute("DELETE FROM artist_genres")
        self.db._artist_genres_built = -1
        self.db._artist_genres_gen += 1

        got = self.db.thin_artists(max_owned=1, genre_id=jazz_id)
        self.assertEqual([jazz], [r["id"] for r in got])


class BatchTest(_ThinFixture):
    def _make(self, n: int) -> None:
        for i in range(n):
            aid = self._artist(f"Artist {i:02d}")
            owned, _missing = self._albums(aid, [f"Kept {i}", f"Missing {i}"])
            self._own(owned)

    def test_shuffle_with_a_limit_returns_that_many_qualifying_rows(self):
        """The limit is applied AFTER the HAVING, so a random batch is drawn
        from the artists that qualify — not from a random slice that is then
        filtered down to two."""
        self._make(10)
        rows = self.db.thin_artists(max_owned=1, shuffle=True, limit=4)
        self.assertEqual(4, len(rows))
        for row in rows:
            self.assertEqual(1, row["owned_count"])
            self.assertGreaterEqual(row["wantable_count"], 1)

    def test_a_limit_larger_than_the_set_returns_the_whole_set(self):
        self._make(3)
        self.assertEqual(3, len(self.db.thin_artists(max_owned=1, limit=99)))

    def test_rows_carry_the_tallies_the_preview_renders(self):
        aid = self._artist("Counted")
        owned, missing_a, missing_b = self._albums(
            aid, ["Kept", "Gap A", "Gap B"])
        self._own(owned)
        self.db.set_album_wanted(missing_a, True)
        (row,) = self.db.thin_artists(max_owned=1)
        self.assertEqual(aid, row["id"])
        self.assertEqual("Counted", row["name"])
        self.assertEqual(3, row["release_count"])
        self.assertEqual(1, row["owned_count"])
        self.assertEqual(2, row["wantable_count"])
        self.assertEqual(1, row["wanted_count"])


class CountTest(_ThinFixture):
    """thin_artists_with_total — the preview's single query.

    The preview needs two things about one filter set: how many artists
    match, and a sample of them. Asking twice meant two full grouped scans
    of `albums` per render (~1.17s measured at 1.2M albums), and left the
    two numbers free to disagree if the predicates ever drifted.

    COUNT(*) OVER () is evaluated after GROUP BY/HAVING and before
    LIMIT, so one query yields the whole match count alongside the capped
    sample — and agreement between them stops being a convention the two
    methods have to keep and becomes a property of the query.
    """

    def _make_thin(self, n: int) -> None:
        for i in range(n):
            aid = self._artist(f"Thin {i:02d}")
            owned, _missing = self._albums(aid, [f"Kept {i}", f"Missing {i}"])
            self._own(owned)

    def test_the_total_is_the_whole_match_set_not_the_page(self):
        """THE point of the fusion. A limited sample must still report how
        many artists the sweep would actually touch — an operator reading
        the list length as the run size starts something far larger than
        they meant to."""
        self._make_thin(9)
        rows, total = self.db.thin_artists_with_total(max_owned=1, limit=4)
        self.assertEqual(4, len(rows))
        self.assertEqual(9, total)

    def test_the_total_survives_a_shuffled_batch(self):
        self._make_thin(9)
        rows, total = self.db.thin_artists_with_total(
            max_owned=1, limit=3, shuffle=True)
        self.assertEqual(3, len(rows))
        self.assertEqual(9, total)

    def test_it_agrees_with_the_unlimited_list(self):
        """The invariant the old separate count existed to protect."""
        self._make_thin(5)
        fat = self._artist("Fat")
        a, b, _c = self._albums(fat, ["One", "Two", "Three"])
        self._own(a)
        self._own(b)

        for kwargs in ({"max_owned": 1}, {"max_owned": 2},
                       {"max_owned": 1, "exclude_wanted": True}):
            with self.subTest(**kwargs):
                rows, total = self.db.thin_artists_with_total(**kwargs)
                self.assertEqual(len(rows), total)
                self.assertEqual(len(self.db.thin_artists(**kwargs)), total)

    def test_an_empty_match_set_reports_zero(self):
        """No rows means no row to carry the window count, so the total has
        to come from somewhere else — and 0 is the honest answer, not None."""
        rows, total = self.db.thin_artists_with_total(max_owned=1)
        self.assertEqual([], rows)
        self.assertEqual(0, total)

    def test_the_rows_do_not_leak_the_window_column(self):
        """`total` is a property of the query, not of an artist. Leaving it
        on each row would invite a template to render it per artist."""
        self._make_thin(2)
        rows, _total = self.db.thin_artists_with_total(max_owned=1)
        self.assertNotIn("total", rows[0])
        self.assertEqual(
            {"id", "name", "release_count", "owned_count",
             "wantable_count", "wanted_count"},
            set(rows[0]),
        )

    def test_it_rebuilds_a_stale_materialized_table(self):
        """Same trap as thin_artists: artist_genres starts stale in every
        process, and a reader that skips _ensure_artist_genres gets an
        empty set rather than an error."""
        aid = self._artist("Jazz Act")
        owned, _missing = self._albums(aid, ["Kept", "Missing"])
        self._own(owned)
        self.db.set_album_genres(owned, ["Jazz"])
        with self.db._ro() as conn:
            jazz_id = conn.execute(
                "SELECT id FROM genres WHERE name = 'Jazz'").fetchone()[0]
        with self.db._tx() as conn:
            conn.execute("DELETE FROM artist_genres")
        self.db._artist_genres_built = -1
        self.db._artist_genres_gen += 1

        rows, total = self.db.thin_artists_with_total(
            max_owned=1, genre_id=jazz_id)
        self.assertEqual(1, total)
        self.assertEqual([aid], [r["id"] for r in rows])

    def test_one_query_does_the_work(self):
        """The whole reason this method exists. Counting the statements
        keeps a well-meaning refactor from quietly reintroducing the second
        scan behind the same signature."""
        self._make_thin(3)
        seen = []
        real = self.db._ro

        @contextlib.contextmanager
        def _spy():
            # sqlite3.Connection.execute is read-only, so trace the
            # connection rather than wrapping the method.
            with real() as conn:
                conn.set_trace_callback(seen.append)
                try:
                    yield conn
                finally:
                    conn.set_trace_callback(None)

        self.db._ro = _spy
        try:
            rows, total = self.db.thin_artists_with_total(
                max_owned=1, limit=2)
        finally:
            self.db._ro = real
        self.assertEqual(2, len(rows))
        self.assertEqual(3, total)
        selects = [q for q in seen if q.lstrip().upper().startswith("SELECT")]
        self.assertEqual(1, len(selects),
                         f"expected one SELECT, got {len(selects)}: {selects}")


class StaleWantedFlagTest(_ThinFixture):
    """`wanted` survives being owned, so counting it raw is wrong.

    set_owned deliberately preserves albums.wanted (so un-owning restores
    the intent), and every queue query in db.py therefore reads
    `wanted = 1 AND monitored = 1 AND owned = 0`. A bare SUM(al.wanted)
    counts flags that no longer put anything on the queue.
    """

    def _artist_with_stale_flag(self) -> int:
        aid = self._artist("Stale Flag")
        kept, _gap = self._albums(aid, ["Kept", "Gap"])
        # Want it, then own it — the order that leaves the flag behind.
        self.db.set_album_wanted(kept, True)
        self._own(kept)
        return aid

    def test_a_wanted_flag_on_an_owned_album_is_not_counted(self):
        aid = self._artist_with_stale_flag()
        (row,) = self.db.thin_artists(max_owned=1)
        self.assertEqual(aid, row["id"])
        self.assertEqual(
            0, row["wanted_count"],
            "an owned album's leftover wanted flag queues nothing, so the "
            "'Already wanted' column must not report it",
        )

    def test_exclude_wanted_keeps_an_artist_whose_queue_is_empty(self):
        """THE bug this class exists for. The checkbox reads 'Skip artists
        with albums already wanted' — meaning already on the queue. An
        artist whose only flag sits on an owned album has an empty queue,
        and is exactly the artist this page is for."""
        aid = self._artist_with_stale_flag()
        self.assertIn(aid, self._ids(max_owned=1, exclude_wanted=True))

    def test_a_genuinely_queued_album_still_counts(self):
        """The guard must not swing the other way and count nothing."""
        aid = self._artist("Really Queued")
        kept, gap = self._albums(aid, ["Kept", "Gap"])
        self._own(kept)
        self.db.set_album_wanted(gap, True)
        (row,) = self.db.thin_artists(max_owned=1)
        self.assertEqual(1, row["wanted_count"])
        self.assertNotIn(aid, self._ids(max_owned=1, exclude_wanted=True))

    def test_an_unmonitored_wanted_album_is_not_counted_either(self):
        """monitored = 0 is the other half of the queue predicate: the
        downloader never sees the row, so it is not "already wanted".

        Two gaps, so the artist still has something wantable and stays in
        the result set -- otherwise wantable_count > 0 would drop it and
        there would be no row to assert on.
        """
        aid = self._artist("Partly Monitored")
        kept, gap_a, _gap_b = self._albums(aid, ["Kept", "Gap A", "Gap B"])
        self._own(kept)
        self.db.set_album_wanted(gap_a, True)
        with self.db._tx() as conn:
            conn.execute("UPDATE albums SET monitored = 0 WHERE id = ?",
                         (gap_a,))
        (row,) = self.db.thin_artists(max_owned=1)
        self.assertEqual(1, row["wantable_count"])
        self.assertEqual(0, row["wanted_count"])


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
