"""The claim table and the broker built on it (fleet phase 1).

Claims answer exactly one question -- which worker holds this album right now.
They are NOT a retry ledger: the `wanted` flag stays the queue and DELETE
/albums/{id}/wanted stays its only exit. The tests that matter most here are the
ones pinning what claims must NEVER do (un-want an album) and the ones that can
only be established by running concurrent code, not by reading it.
"""

from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path

import migrations
from db import Database


def _album_record(title: str, year: int | None = 2000, *,
                  source: str = "discogs", source_priority: int = 0) -> dict:
    """An upsert_albums payload row with all the required keys."""
    return {
        "title": title,
        "year": year,
        "thumb": None,
        "release_type": "Album",
        "source": source,
        "source_priority": source_priority,
        "discogs_master_id": None,
        "discogs_release_id": None,
        "mb_release_group_id": None,
        "deezer_album_id": None,
    }


class _DBFixture(unittest.TestCase):
    def setUp(self):
        # ignore_cleanup_errors, as tests/test_main.py does: _connect caches one
        # connection PER THREAD and close() releases only the calling thread's,
        # so the TestClient's portal thread (and the race test's workers) leave
        # handles open and Windows refuses to unlink the file.
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db = Database(str(Path(self._tmp.name) / "test.db"))
        self.db.init()

    def tearDown(self):
        self.db.close()
        self._tmp.cleanup()

    def _artist(self, name: str, source: str = "discogs",
                source_artist_id: str | None = None) -> int:
        artist_id, _created = self.db.add_artist(
            source=source,
            source_artist_id=source_artist_id or name.lower().replace(" ", "-"),
            name=name, monitor_mode="all",
        )
        return artist_id

    def _album(self, artist_id: int, title: str, *, wanted: bool = True,
               source: str = "discogs", source_priority: int = 0) -> int:
        self.db.upsert_albums(artist_id, [
            _album_record(title, source=source, source_priority=source_priority),
        ])
        album_id = next(r["id"] for r in self.db.get_albums_for_artist(artist_id)
                        if r["title"] == title)
        if wanted:
            self.db.set_album_wanted(album_id, True)
        return album_id


class MigrationTest(_DBFixture):
    def test_the_table_and_its_indexes_exist(self):
        with self.db._ro() as conn:
            cols = {r[1] for r in conn.execute(
                "PRAGMA table_info(album_claims)").fetchall()}
            idx = {r[1] for r in conn.execute(
                "PRAGMA index_list(album_claims)").fetchall()}
        self.assertEqual(
            cols,
            {"album_id", "worker", "claimed_at", "renewed_at", "expires_at"},
        )
        self.assertIn("idx_album_claims_expiry", idx)
        self.assertIn("idx_album_claims_worker", idx)

    def test_the_migration_is_idempotent(self):
        conn = sqlite3.connect(":memory:")
        try:
            migrations.run(conn)
            migrations.run(conn)
            n = conn.execute("SELECT COUNT(*) FROM album_claims").fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(n, 0)

    def test_one_claim_per_album_is_enforced_by_the_schema(self):
        """The primary key IS the concurrency guard. If this ever becomes a
        plain column, two workers can hold one album and nothing above this
        layer would notice."""
        album_id = self._album(self._artist("Alpha"), "First")
        with self.db._tx() as conn:
            conn.execute(
                "INSERT INTO album_claims "
                "(album_id, worker, claimed_at, renewed_at, expires_at) "
                "VALUES (?, 'a', 't', 't', 't')", (album_id,))
        with self.assertRaises(sqlite3.IntegrityError):
            with self.db._tx() as conn:
                conn.execute(
                    "INSERT INTO album_claims "
                    "(album_id, worker, claimed_at, renewed_at, expires_at) "
                    "VALUES (?, 'b', 't', 't', 't')", (album_id,))

    def test_deleting_an_album_takes_its_claim_with_it(self):
        """ON DELETE CASCADE. A dedupe merge deletes album rows; a claim naming
        a row that no longer exists could never be released by its holder."""
        album_id = self._album(self._artist("Alpha"), "First")
        with self.db._tx() as conn:
            conn.execute(
                "INSERT INTO album_claims "
                "(album_id, worker, claimed_at, renewed_at, expires_at) "
                "VALUES (?, 'a', 't', 't', 't')", (album_id,))
            conn.execute("DELETE FROM albums WHERE id = ?", (album_id,))
            n = conn.execute(
                "SELECT COUNT(*) FROM album_claims").fetchone()[0]
        self.assertEqual(n, 0)


_TTL = 600


class _QueueFixture(_DBFixture):
    """Two artists, three wanted albums. Artist order is FIFO by add date
    unless a priority is set; albums follow by add date, year, title."""

    def setUp(self):
        super().setUp()
        self.a1 = self._artist("Alpha")
        self.a2 = self._artist("Beta")
        self.alpha1 = self._album(self.a1, "First")
        self.alpha2 = self._album(self.a1, "Second")
        self.beta1 = self._album(self.a2, "Third")


class ClaimTest(_QueueFixture):
    def test_a_claim_returns_albums_in_wanted_order(self):
        got = self.db.claim_wanted_albums("w1", limit=3, ttl_seconds=_TTL)
        self.assertEqual([a["id"] for a in got],
                         [self.alpha1, self.alpha2, self.beta1])

    def test_manual_priority_still_leads(self):
        """Claiming must not quietly reorder the queue the operator arranged."""
        self.db.reorder_wanted_artists([self.a2, self.a1])
        got = self.db.claim_wanted_albums("w1", limit=3, ttl_seconds=_TTL)
        self.assertEqual([a["id"] for a in got],
                         [self.beta1, self.alpha1, self.alpha2])

    def test_limit_is_honoured(self):
        got = self.db.claim_wanted_albums("w1", limit=2, ttl_seconds=_TTL)
        self.assertEqual(len(got), 2)

    def test_a_non_positive_limit_claims_nothing(self):
        self.assertEqual(self.db.claim_wanted_albums("w1", 0, _TTL), [])
        self.assertEqual(self.db.claim_wanted_albums("w1", -1, _TTL), [])

    def test_an_album_claimed_by_another_worker_is_not_offered(self):
        self.db.claim_wanted_albums("w1", limit=1, ttl_seconds=_TTL)
        got = self.db.claim_wanted_albums("w2", limit=3, ttl_seconds=_TTL)
        self.assertNotIn(self.alpha1, [a["id"] for a in got])

    def test_an_expired_claim_makes_the_album_claimable_again(self):
        self.db.claim_wanted_albums("w1", limit=1, ttl_seconds=-1)
        got = self.db.claim_wanted_albums("w2", limit=3, ttl_seconds=_TTL)
        self.assertIn(self.alpha1, [a["id"] for a in got])

    def test_a_blocked_artist_is_never_offered(self):
        """The blocked predicate is what keeps a frozen artist out of the
        download queue. A claim path that forgets it re-opens that door
        silently -- the album downloads and nothing says why."""
        self.db.add_artist_block(name="Alpha")
        got = self.db.claim_wanted_albums("w1", limit=5, ttl_seconds=_TTL)
        self.assertEqual([a["id"] for a in got], [self.beta1])

    def test_an_owned_album_is_never_offered(self):
        self.db.set_owned(self.alpha1, True)
        got = self.db.claim_wanted_albums("w1", limit=5, ttl_seconds=_TTL)
        self.assertNotIn(self.alpha1, [a["id"] for a in got])

    def test_claiming_does_not_change_the_wanted_flag(self):
        """D5: claims never touch `wanted`. If this fails, an album can leave
        the queue without any account ever establishing it was unobtainable."""
        self.db.claim_wanted_albums("w1", limit=3, ttl_seconds=_TTL)
        with self.db._ro() as conn:
            n = conn.execute(
                "SELECT COUNT(*) FROM albums WHERE wanted = 1").fetchone()[0]
        self.assertEqual(n, 3)

    def test_a_second_claim_by_the_same_worker_skips_what_it_holds(self):
        first = self.db.claim_wanted_albums("w1", limit=1, ttl_seconds=_TTL)
        second = self.db.claim_wanted_albums("w1", limit=3, ttl_seconds=_TTL)
        self.assertNotIn(first[0]["id"], [a["id"] for a in second])


class ClaimExcludeTest(_QueueFixture):
    """A worker can name albums it will not work right now.

    MEASURED on the test stack 2026-09-23: a stack whose albums had all been
    refused this cycle claimed the same five every poll, could not work them,
    held the leases until its heartbeat dropped them (~3 min), and claimed them
    straight back -- hiding them from every other stack for most of each
    cycle and crowding out work it COULD have done. Excluding them at the
    source ends the churn and leaves them to the rest of the fleet.
    """

    def test_excluded_albums_are_not_offered(self):
        got = self.db.claim_wanted_albums("w1", limit=3, ttl_seconds=_TTL,
                                          exclude=[self.alpha1])
        self.assertEqual([a["id"] for a in got], [self.alpha2, self.beta1])

    def test_the_limit_is_filled_from_beyond_the_excluded(self):
        got = self.db.claim_wanted_albums("w1", limit=1, ttl_seconds=_TTL,
                                          exclude=[self.alpha1, self.alpha2])
        self.assertEqual([a["id"] for a in got], [self.beta1])

    def test_excluded_albums_are_not_leased(self):
        self.db.claim_wanted_albums("w1", limit=3, ttl_seconds=_TTL,
                                    exclude=[self.alpha1])
        got = self.db.claim_wanted_albums("w2", limit=3, ttl_seconds=_TTL)
        self.assertEqual([a["id"] for a in got], [self.alpha1])

    def test_an_empty_exclude_is_the_ordinary_claim(self):
        got = self.db.claim_wanted_albums("w1", limit=3, ttl_seconds=_TTL, exclude=[])
        self.assertEqual([a["id"] for a in got],
                         [self.alpha1, self.alpha2, self.beta1])


class ClaimPayloadContractTest(_QueueFixture):
    """A claimed album must be the SAME SHAPE as one from GET /wanted.

    It is the same payload reaching the same consumer. Soularr's matcher reads
    album["media"] to score candidates, so a claim response built from
    _album_summary (which is deliberately "minus tracks") raises KeyError in
    the matcher -- and the admit worker catches that as a crash, which accounts
    the album as a miss and UN-WANTS it. A missing key here silently deletes
    albums from the queue.

    MEASURED, not hypothetical: the first live run of the fleet stack filled
    the log with `KeyError: 'media'` from _match_album and removed the albums
    it was supposed to download.
    """

    def _seed_tracks(self, album_id: int) -> None:
        self.db.save_tracks(album_id, [
            {"medium_number": 1, "position": 1, "title": "One"},
            {"medium_number": 1, "position": 2, "title": "Two"},
        ])

    def test_a_claimed_album_has_the_same_keys_as_a_wanted_one(self):
        for album_id in (self.alpha1, self.alpha2, self.beta1):
            self._seed_tracks(album_id)
        wanted = {a["id"]: a for a in self.db.get_all_wanted_missing()}
        claimed = self.db.claim_wanted_albums("w1", limit=3, ttl_seconds=_TTL)
        self.assertTrue(claimed)
        for album in claimed:
            self.assertEqual(
                sorted(album.keys()),
                sorted(wanted[album["id"]].keys()),
                "claim payload drifted from the /wanted payload",
            )

    def test_a_claimed_album_carries_track_durations(self):
        # Soularr's duration gate reads durationSeconds (matching.
        # _durations_disagree). NULL must arrive as None -- "unknown" -- never 0,
        # and the key must be present either way so both payloads keep one shape.
        self.db.save_tracks(self.alpha1, [
            {"medium_number": 1, "position": 1, "title": "One", "duration_s": 241},
            {"medium_number": 1, "position": 2, "title": "Two"},
        ])
        for album in (self.db.claim_wanted_albums("w1", limit=1, ttl_seconds=_TTL)[0],
                      next(a for a in self.db.get_all_wanted_missing()
                           if a["id"] == self.alpha1)):
            durations = [t["durationSeconds"] for m in album["media"] for t in m["tracks"]]
            self.assertEqual(durations, [241, None])

    def test_a_claimed_album_carries_its_track_listing(self):
        self._seed_tracks(self.alpha1)
        claimed = self.db.claim_wanted_albums("w1", limit=1, ttl_seconds=_TTL)
        album = claimed[0]
        self.assertIn("media", album)
        titles = [t["title"] for m in album["media"] for t in m["tracks"]]
        self.assertEqual(titles, ["One", "Two"])

    def test_an_album_with_no_tracks_still_carries_the_key(self):
        """Absent tracks must mean an empty listing, never a missing key --
        the consumer indexes it unconditionally."""
        claimed = self.db.claim_wanted_albums("w1", limit=1, ttl_seconds=_TTL)
        self.assertIn("media", claimed[0])

    def test_the_RESUME_payload_matches_too(self):
        """The resume path is a second producer of the same payload, reaching
        the same matcher. It has to be pinned separately: a contract test that
        only covers one producer passes while the other degrades, which is
        exactly how the original defect reached a live run."""
        for album_id in (self.alpha1, self.alpha2):
            self._seed_tracks(album_id)
        wanted = {a["id"]: a for a in self.db.get_all_wanted_missing()}
        granted = self.db.claim_specific_albums(
            "w1", [self.alpha1, self.alpha2], ttl_seconds=_TTL)
        self.assertTrue(granted)
        for album in granted:
            self.assertIn("media", album)          # absolutely, not by comparison
            self.assertEqual(
                sorted(album.keys()),
                sorted(wanted[album["id"]].keys()),
                "resume-claim payload drifted from the /wanted payload",
            )


class ExpiryStorageTest(_QueueFixture):
    """expires_at is an INTEGER epoch, not one of the schema's TEXT ISO stamps.

    It is the only column in album_claims that is COMPARED rather than
    displayed. Lexicographic comparison of ISO strings works only while both
    sides come out of the identical formatter -- a space separator, seconds
    precision or a naive datetime on either side silently misorders every
    lease, making them all immortal or all already dead. No test could catch
    that, because both sides would be equally wrong. An integer removes the
    failure mode instead of guarding it.
    """

    def test_expires_at_is_declared_and_stored_as_an_integer(self):
        self.db.claim_wanted_albums("w1", limit=1, ttl_seconds=_TTL)
        with self.db._ro() as conn:
            value = conn.execute(
                "SELECT expires_at FROM album_claims").fetchone()[0]
            declared = [r[2] for r in conn.execute(
                "PRAGMA table_info(album_claims)").fetchall()
                if r[1] == "expires_at"][0]
        self.assertIsInstance(value, int)
        self.assertEqual(declared, "INTEGER")

    def test_the_human_readable_columns_stay_iso_text(self):
        """claimed_at/renewed_at are read by a person debugging a fleet and are
        never compared, so they keep the schema's usual TEXT ISO form."""
        self.db.claim_wanted_albums("w1", limit=1, ttl_seconds=_TTL)
        with self.db._ro() as conn:
            claimed, renewed = conn.execute(
                "SELECT claimed_at, renewed_at FROM album_claims").fetchone()
        for value in (claimed, renewed):
            self.assertIsInstance(value, str)
            self.assertIn("T", value)
            self.assertTrue(value[:4].isdigit(), value)

    def test_the_expiry_sits_ttl_seconds_ahead_of_now(self):
        import db as db_module
        before = db_module._epoch_now()
        self.db.claim_wanted_albums("w1", limit=1, ttl_seconds=_TTL)
        with self.db._ro() as conn:
            expires = conn.execute(
                "SELECT expires_at FROM album_claims").fetchone()[0]
        self.assertGreaterEqual(expires, before + _TTL)
        self.assertLessEqual(expires, db_module._epoch_now() + _TTL)

    def test_a_live_claim_is_never_stolen_by_a_re_claim(self):
        """The ON CONFLICT guard compares the existing expiry against NOW.
        Comparing it against the INCOMING expiry instead would weigh the old
        lease against a newer one -- later almost by definition -- and so hand
        a live claim to a second worker, silently."""
        self.db.claim_wanted_albums("w1", limit=1, ttl_seconds=_TTL)
        with self.db._tx() as conn:
            conn.execute(
                "INSERT INTO album_claims "
                "(album_id, worker, claimed_at, renewed_at, expires_at) "
                "VALUES (?, 'w2', 't', 't', ?) "
                "ON CONFLICT(album_id) DO UPDATE SET worker = excluded.worker "
                "WHERE album_claims.expires_at <= ?",
                (self.alpha1, 9999999999, 0),
            )
            owner = conn.execute(
                "SELECT worker FROM album_claims WHERE album_id = ?",
                (self.alpha1,)).fetchone()[0]
        self.assertEqual(owner, "w1")


class QueryPlanTest(_QueueFixture):
    """The claim query must stay indexed.

    Asserted against db.CLAIM_SELECT_SQL -- the string the code actually
    executes -- rather than a copy, because a copy rots silently. Index
    regressions here are invisible by nature: the query goes on returning
    correct rows, just slowly, and it runs on every window refill of every
    stack in the fleet.
    """

    def _plan(self) -> str:
        import db as db_module
        with self.db._ro() as conn:
            rows = conn.execute(
                "EXPLAIN QUERY PLAN " + db_module.CLAIM_SELECT_SQL,
                (0, "w", 0, 5),
            ).fetchall()
        return " | ".join(
            " ".join(str(c) for c in tuple(r)) for r in rows)

    def test_nothing_is_full_scanned(self):
        plan = self._plan()
        for alias in ("SCAN al", "SCAN ar", "SCAN a2", "SCAN ar2", "SCAN c"):
            self.assertNotIn(alias, plan, f"{alias} in plan: {plan}")

    def test_the_wanted_index_drives_the_query(self):
        self.assertIn("idx_albums_wanted", self._plan())

    def test_the_collision_guard_is_indexed_on_the_artist_name(self):
        """The guard joins claims -> albums -> artists on normalized_name. If
        it stops using idx_artists_normalized_name it degrades into an
        artist-table scan per candidate album."""
        self.assertIn("idx_artists_normalized_name", self._plan())

    def test_the_exclude_variant_keeps_the_same_indexes(self):
        """The exclude form is a separate string (the pinned one above is left
        untouched); it must not lose what the base query relies on."""
        import db as db_module
        with self.db._ro() as conn:
            rows = conn.execute(
                "EXPLAIN QUERY PLAN " + db_module._claim_select_sql(exclude_count=3),
                (0, "w", 0, 1, 2, 3, 5),
            ).fetchall()
        plan = " | ".join(" ".join(str(c) for c in tuple(r)) for r in rows)
        for alias in ("SCAN al", "SCAN ar", "SCAN a2", "SCAN ar2", "SCAN c"):
            self.assertNotIn(alias, plan, f"{alias} in plan: {plan}")
        self.assertIn("idx_albums_wanted", plan)

    def _resume_plan(self, n=3) -> str:
        """The RESUME query's plan, from the real string too.

        A second query needs its own pin: it has a different shape (an IN list,
        no LIMIT) and it runs on every resumed import, so it can regress
        independently of the one above and would do so just as invisibly.
        """
        import db as db_module
        with self.db._ro() as conn:
            rows = conn.execute(
                "EXPLAIN QUERY PLAN " + db_module._claim_select_sql(n),
                (0, "w", "w", 0, *range(1, n + 1)),
            ).fetchall()
        return " | ".join(" ".join(str(c) for c in tuple(r)) for r in rows)

    def test_the_resume_query_is_not_full_scanned(self):
        plan = self._resume_plan()
        for alias in ("SCAN al", "SCAN ar", "SCAN a2", "SCAN ar2", "SCAN c"):
            self.assertNotIn(alias, plan, f"{alias} in resume plan: {plan}")

    def test_the_resume_query_reaches_albums_by_primary_key(self):
        """It is asked for specific ids, so it must SEARCH albums by rowid --
        not walk the wanted index and filter. The whole point of the by-id form
        is that it touches a handful of rows."""
        plan = self._resume_plan()
        self.assertTrue(
            "al USING INTEGER PRIMARY KEY" in plan or "SEARCH al" in plan,
            f"resume plan does not reach albums by id: {plan}")

    def test_the_resume_query_still_uses_the_collision_guard_index(self):
        self.assertIn("idx_artists_normalized_name", self._resume_plan())


class ClaimRaceTest(_QueueFixture):
    def test_two_workers_claiming_at_once_never_both_get_one_album(self):
        """MUST be driven concurrently against a real file-backed SQLite DB.
        The single-threaded version of this test passes against an
        implementation that selects and inserts in two transactions, which is
        exactly the bug it is supposed to catch."""
        import threading

        results: list[list[int]] = []
        errors: list[BaseException] = []
        barrier = threading.Barrier(2)

        def claim(worker: str):
            try:
                barrier.wait(timeout=5)
                got = self.db.claim_wanted_albums(worker, limit=3,
                                                  ttl_seconds=_TTL)
                results.append([a["id"] for a in got])
            except BaseException as exc:      # noqa: BLE001
                errors.append(exc)
            finally:
                # _connect caches one connection PER THREAD and close() only
                # releases the calling thread's, so without this the worker
                # threads leave handles open and Windows refuses to unlink the
                # temp DB in tearDown.
                self.db.close()

        threads = [threading.Thread(target=claim, args=(w,))
                   for w in ("w1", "w2")]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10)

        self.assertEqual(errors, [])
        flat = [i for r in results for i in r]
        self.assertEqual(sorted(flat), sorted(set(flat)),
                         f"an album was claimed twice: {results}")
        with self.db._ro() as conn:
            n = conn.execute("SELECT COUNT(*) FROM album_claims").fetchone()[0]
        self.assertEqual(n, len(flat))


class CollisionGuardTest(_DBFixture):
    """Two artist rows for ONE real artist, each with an album of the same
    title. Different artist_id, same name -- so both publish to the same
    `Artist/Album` directory, on two different hosts that cannot see each
    other. This is the shape 73 overlapping groups were measured in.

    Building this fixture as two albums under ONE artist row is impossible
    (albums carry UNIQUE(artist_id, normalized_title)) and such a test would
    pass while guarding nothing.
    """

    def setUp(self):
        super().setUp()
        self.dup_a = self._artist(
            "Alex M.O.R.P.H.", source="musicbrainz", source_artist_id="dup-1")
        self.dup_b = self._artist(
            "Alex M.O.R.P.H.", source="discogs", source_artist_id="dup-2")
        self.album_a = self._album(self.dup_a, "Phoenix Flying",
                                   source="musicbrainz")
        self.album_b = self._album(self.dup_b, "Phoenix Flying",
                                   source="discogs", source_priority=1)

    def test_the_fixture_really_is_two_rows_naming_one_directory(self):
        """Guards the guard. If add_artist ever starts folding these into one
        row, every test below would pass for the wrong reason."""
        self.assertNotEqual(self.dup_a, self.dup_b)
        with self.db._ro() as conn:
            names = conn.execute(
                "SELECT DISTINCT normalized_name FROM artists "
                "WHERE id IN (?, ?)", (self.dup_a, self.dup_b)).fetchall()
            titles = conn.execute(
                "SELECT DISTINCT normalized_title FROM albums "
                "WHERE id IN (?, ?)", (self.album_a, self.album_b)).fetchall()
        self.assertEqual(len(names), 1, "the two artist rows fold differently")
        self.assertEqual(len(titles), 1, "the two albums fold differently")

    def test_two_workers_never_hold_colliding_albums_at_once(self):
        first = self.db.claim_wanted_albums("w1", limit=1, ttl_seconds=_TTL)
        self.assertEqual(len(first), 1)
        second = self.db.claim_wanted_albums("w2", limit=5, ttl_seconds=_TTL)
        self.assertEqual([a["id"] for a in second], [],
                         "the colliding album was handed to a second worker")

    def test_one_worker_may_hold_both(self):
        """Its own atomic publish (beets P1) already handles two releases in
        one process. Refusing this would make a single stack worse than it is
        today for no gain."""
        got = self.db.claim_wanted_albums("w1", limit=5, ttl_seconds=_TTL)
        self.assertEqual(len(got), 2)

    def test_the_guard_lapses_with_the_claim(self):
        self.db.claim_wanted_albums("w1", limit=1, ttl_seconds=-1)
        got = self.db.claim_wanted_albums("w2", limit=5, ttl_seconds=_TTL)
        self.assertEqual(len(got), 2)

    def test_a_different_title_under_the_same_name_is_unaffected(self):
        """The guard must not quarantine an artist wholesale -- only the
        albums that actually name the same directory."""
        other = self._album(self.dup_b, "Something Else", source="discogs")
        self.db.claim_wanted_albums("w1", limit=1, ttl_seconds=_TTL)
        got = self.db.claim_wanted_albums("w2", limit=5, ttl_seconds=_TTL)
        self.assertEqual([a["id"] for a in got], [other])


class RenewReleaseTest(_QueueFixture):
    def test_renew_extends_and_reports_nothing_lost(self):
        got = self.db.claim_wanted_albums("w1", limit=2, ttl_seconds=_TTL)
        ids = [a["id"] for a in got]
        self.assertEqual(self.db.renew_claims("w1", ids, _TTL), [])

    def test_renew_reports_ids_this_worker_does_not_hold(self):
        """This return value IS the fence. A worker learns it was reassigned
        only from here, so an implementation that returns [] on every call
        silently disables self-fencing across the whole fleet."""
        got = self.db.claim_wanted_albums("w1", limit=1, ttl_seconds=_TTL)
        mine = got[0]["id"]
        lost = self.db.renew_claims("w1", [mine, self.beta1], _TTL)
        self.assertEqual(lost, [self.beta1])

    def test_renew_does_not_steal_another_workers_claim(self):
        self.db.claim_wanted_albums("w1", limit=1, ttl_seconds=_TTL)
        lost = self.db.renew_claims("w2", [self.alpha1], _TTL)
        self.assertEqual(lost, [self.alpha1])
        with self.db._ro() as conn:
            owner = conn.execute(
                "SELECT worker FROM album_claims WHERE album_id = ?",
                (self.alpha1,)).fetchone()[0]
        self.assertEqual(owner, "w1")

    def test_renew_actually_pushes_the_expiry_out(self):
        """A renew that reports success without moving expires_at leaves every
        lease dying on its original schedule, which reads as a healthy worker
        losing its albums for no reason.

        The two TTLs differ on purpose: the gap between the expiries has to come
        from the TTL, never from the clock. Claiming and renewing on the same
        _TTL would land both expiries in the same whole second, so a CORRECT
        renew would fail this assertion. The tempting dodge -- claim on a short
        TTL so the renew visibly overtakes it -- is what made this test flaky:
        _epoch_now() truncates to whole seconds, so ttl_seconds=1 buys only
        whatever fraction of the current second is left. A claim landing at
        x.999 was genuinely expired 2ms later, renew_claims rightly refused it,
        and the expiry never moved. Keep both TTLs long and unequal.
        """
        self.db.claim_wanted_albums("w1", limit=1, ttl_seconds=_TTL)
        with self.db._ro() as conn:
            before = conn.execute(
                "SELECT expires_at FROM album_claims WHERE album_id = ?",
                (self.alpha1,)).fetchone()[0]
        self.assertEqual(
            self.db.renew_claims("w1", [self.alpha1], _TTL * 2), [])
        with self.db._ro() as conn:
            after = conn.execute(
                "SELECT expires_at FROM album_claims WHERE album_id = ?",
                (self.alpha1,)).fetchone()[0]
        self.assertGreater(after, before)

    def test_an_expired_claim_cannot_be_renewed(self):
        """Once the lease lapses the album may already be someone else's. A
        renew that resurrects it would hand it to two workers at once."""
        self.db.claim_wanted_albums("w1", limit=1, ttl_seconds=-1)
        self.assertEqual(self.db.renew_claims("w1", [self.alpha1], _TTL),
                         [self.alpha1])

    def test_release_is_idempotent_and_never_un_wants(self):
        got = self.db.claim_wanted_albums("w1", limit=1, ttl_seconds=_TTL)
        ids = [a["id"] for a in got]
        self.assertEqual(self.db.release_claims("w1", ids), 1)
        self.assertEqual(self.db.release_claims("w1", ids), 0)
        with self.db._ro() as conn:
            wanted = conn.execute(
                "SELECT wanted FROM albums WHERE id = ?", (ids[0],)
            ).fetchone()[0]
        self.assertEqual(wanted, 1)

    def test_release_does_not_drop_another_workers_claim(self):
        self.db.claim_wanted_albums("w1", limit=1, ttl_seconds=_TTL)
        self.assertEqual(self.db.release_claims("w2", [self.alpha1]), 0)

    def test_empty_id_lists_are_no_ops(self):
        self.assertEqual(self.db.renew_claims("w1", [], _TTL), [])
        self.assertEqual(self.db.release_claims("w1", []), 0)


class ReaperTest(_QueueFixture):
    def test_expired_claims_are_removed(self):
        self.db.claim_wanted_albums("w1", limit=2, ttl_seconds=-1)
        self.assertEqual(self.db.expire_claims(), 2)

    def test_live_claims_survive(self):
        self.db.claim_wanted_albums("w1", limit=2, ttl_seconds=_TTL)
        self.assertEqual(self.db.expire_claims(), 0)

    def test_the_reaper_never_un_wants_an_album(self):
        """Design D5, and the single most important invariant in phase 1. The
        reaper by definition never hears from the worker, so it cannot know
        whether an album was unobtainable -- it only knows a stack went quiet.
        Un-wanting here would lose albums on no evidence."""
        got = self.db.claim_wanted_albums("w1", limit=2, ttl_seconds=-1)
        self.db.expire_claims()
        with self.db._ro() as conn:
            rows = conn.execute(
                "SELECT wanted FROM albums WHERE id IN (?, ?)",
                (got[0]["id"], got[1]["id"]),
            ).fetchall()
        self.assertEqual([r[0] for r in rows], [1, 1])

    def test_an_expired_album_returns_to_the_front_of_the_queue(self):
        self.db.claim_wanted_albums("w1", limit=1, ttl_seconds=-1)
        self.db.expire_claims()
        got = self.db.claim_wanted_albums("w2", limit=1, ttl_seconds=_TTL)
        self.assertEqual(got[0]["id"], self.alpha1)


try:
    from starlette.testclient import TestClient
    _HAS_TESTCLIENT = True
except ImportError:                                   # pragma: no cover
    _HAS_TESTCLIENT = False


@unittest.skipUnless(_HAS_TESTCLIENT, "httpx/TestClient not installed")
class ClaimApiTest(_QueueFixture):
    def setUp(self):
        super().setUp()
        import main
        self._main = main
        self._saved_db = main.db
        main.db = self.db
        self.client = TestClient(main.app)

    def tearDown(self):
        self._main.db = self._saved_db
        super().tearDown()

    def test_claim_returns_albums_and_the_ttl(self):
        r = self.client.post("/wanted/claim",
                             json={"worker": "w1", "limit": 2})
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertEqual(len(body["albums"]), 2)
        self.assertGreater(body["ttl_seconds"], 0)

    def test_claim_honours_exclude(self):
        r = self.client.post("/wanted/claim",
                             json={"worker": "w1", "limit": 3, "exclude": [self.alpha1]})
        self.assertEqual(r.status_code, 200)
        self.assertNotIn(self.alpha1, [a["id"] for a in r.json()["albums"]])

    def test_claim_without_exclude_still_works(self):
        """Older workers never send the field."""
        r = self.client.post("/wanted/claim", json={"worker": "w1", "limit": 3})
        self.assertEqual(len(r.json()["albums"]), 3)

    def test_claim_bounds_the_exclude_list(self):
        r = self.client.post("/wanted/claim",
                             json={"worker": "w1", "limit": 1, "exclude": list(range(5001))})
        self.assertEqual(r.status_code, 422)

    def test_claim_rejects_a_blank_worker(self):
        """An unnamed worker would share one identity with every other unnamed
        worker, so its claims could be renewed and released by a different
        stack."""
        r = self.client.post("/wanted/claim", json={"worker": "", "limit": 1})
        self.assertEqual(r.status_code, 422)

    def test_claim_rejects_a_non_positive_limit(self):
        r = self.client.post("/wanted/claim", json={"worker": "w", "limit": 0})
        self.assertEqual(r.status_code, 422)

    def test_renew_reports_lost_ids(self):
        self.client.post("/wanted/claim", json={"worker": "w1", "limit": 1})
        r = self.client.post(
            "/wanted/claim/renew",
            json={"worker": "w1", "album_ids": [self.alpha1, self.beta1]})
        self.assertEqual(r.json()["lost"], [self.beta1])

    def test_release_reports_a_count(self):
        self.client.post("/wanted/claim", json={"worker": "w1", "limit": 1})
        r = self.client.post(
            "/wanted/claim/release",
            json={"worker": "w1", "album_ids": [self.alpha1]})
        self.assertEqual(r.json()["released"], 1)

    def test_adopt_resumes_the_given_ids_and_releases_the_rest(self):
        """F-12: a restarted stack's leftover leases (albums it will not
        resume) are released, so the fleet can claim them now, not at the TTL."""
        self.client.post("/wanted/claim", json={"worker": "w1", "limit": 2})
        r = self.client.post(
            "/wanted/claim/adopt",
            json={"worker": "w1", "album_ids": [self.alpha1]})
        self.assertEqual(r.status_code, 200)
        self.assertEqual([a["id"] for a in r.json()["albums"]], [self.alpha1])
        self.assertEqual(self.db.claim_counts_by_worker(), {"w1": 1})

    def test_adopt_accepts_an_empty_list(self):
        """"I resume nothing" -- a crash or deleted journal's leftovers go."""
        self.client.post("/wanted/claim", json={"worker": "w1", "limit": 2})
        r = self.client.post("/wanted/claim/adopt",
                             json={"worker": "w1", "album_ids": []})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["albums"], [])
        self.assertEqual(self.db.claim_counts_by_worker(), {})

    def test_adopt_never_touches_another_workers_claims(self):
        self.client.post("/wanted/claim", json={"worker": "w2", "limit": 2})
        self.client.post("/wanted/claim/adopt",
                         json={"worker": "w1", "album_ids": []})
        self.assertEqual(self.db.claim_counts_by_worker(), {"w2": 2})

    def test_get_wanted_still_returns_claimed_albums(self):
        """/wanted is the operator's and the UI's view of the queue. Filtering
        claimed albums out of it would be a silent contract break for
        everything else that reads it."""
        self.client.post("/wanted/claim", json={"worker": "w1", "limit": 3})
        self.assertEqual(len(self.client.get("/wanted").json()), 3)

    def test_renew_follows_a_dedupe_merge(self):
        """A worker holds an album id for the whole download. If a merge
        collapses that row mid-flight, an unresolved id reads as 'you no longer
        hold this' and fences the worker off work it is doing correctly."""
        self.client.post("/wanted/claim", json={"worker": "w1", "limit": 1})
        with self.db._tx() as conn:
            conn.execute(
                "INSERT INTO album_merges "
                "(old_album_id, survivor_album_id, merged_at) "
                "VALUES (?, ?, 't')", (9999, self.alpha1))
        r = self.client.post("/wanted/claim/renew",
                             json={"worker": "w1", "album_ids": [9999]})
        self.assertEqual(r.json()["lost"], [])


class ReaperLoopTest(_QueueFixture):
    def test_the_reaper_body_reaps(self):
        import main
        saved, main.db = main.db, self.db
        try:
            self.db.claim_wanted_albums("w1", limit=1, ttl_seconds=-1)
            self.assertEqual(main._reap_claims_once(), 1)
        finally:
            main.db = saved

    def test_the_reaper_body_survives_a_db_error(self):
        """A reaper that raises inside its thread dies silently and stops
        reaping for the life of the process -- every claim then becomes
        permanent and the fleet quietly loses the ability to reassign
        anything. It must log and continue instead."""
        import main

        class Boom:
            def expire_claims(self):
                raise sqlite3.OperationalError("database is locked")

        saved, main.db = main.db, Boom()
        try:
            self.assertEqual(main._reap_claims_once(), 0)
        finally:
            main.db = saved

    def test_the_loop_stops_promptly_when_signalled(self):
        """Event.wait doubles as the sleep and the shutdown signal, so a
        stopping process must not have to wait out a full interval."""
        import threading

        import main

        saved, main.db = main.db, self.db
        main._claim_reaper_stop.clear()
        thread = threading.Thread(target=main._claim_reaper_loop, daemon=True)
        try:
            thread.start()
            main._claim_reaper_stop.set()
            thread.join(timeout=5)
            self.assertFalse(thread.is_alive(),
                             "the reaper loop ignored the stop event")
        finally:
            main._claim_reaper_stop.set()
            main.db = saved


@unittest.skipUnless(_HAS_TESTCLIENT, "httpx/TestClient not installed")
class ReaperWiringTest(_QueueFixture):
    """Drives the REAL app lifespan, not just the loop body.

    A unit-tested loop says nothing about whether anything ever calls it. This
    project has already paid for that lesson once: a scheduled task that had
    never run for weeks, with a fully green suite, because nothing exercised
    the invocation path production actually uses.
    """

    def setUp(self):
        super().setUp()
        import threading
        from unittest.mock import MagicMock, patch

        import main
        self._main = main
        self._threading = threading
        self._saved = {
            "db": main.db,
            "state_db": getattr(main.app.state, "db", None),
            "api_key": main.SEEKR_API_KEY,
            "sources": getattr(main, "sources", None),
            "interval": main.CLAIM_REAP_INTERVAL_SECONDS,
        }
        main.db = self.db
        main.app.state.db = self.db
        main.SEEKR_API_KEY = "test-key"
        # Wake the loop immediately instead of waiting out the real minute.
        main.CLAIM_REAP_INTERVAL_SECONDS = 0.05
        self._patcher = patch.object(
            main, "build_sources_from_env", return_value=MagicMock())
        self._patcher.start()

    def tearDown(self):
        self._patcher.stop()
        main = self._main
        main.CLAIM_REAP_INTERVAL_SECONDS = self._saved["interval"]
        main.db = self._saved["db"]
        main.app.state.db = self._saved["state_db"]
        main.SEEKR_API_KEY = self._saved["api_key"]
        if self._saved["sources"] is not None:
            main.sources = self._saved["sources"]
        super().tearDown()

    def test_the_lifespan_starts_the_reaper_and_it_actually_reaps(self):
        import time

        main = self._main
        self.db.claim_wanted_albums("w1", limit=2, ttl_seconds=-1)
        client = TestClient(main.app)
        client.__enter__()
        try:
            names = {t.name for t in self._threading.enumerate()}
            self.assertIn("claim-reaper", names,
                          "the lifespan did not start the reaper thread")
            deadline = time.time() + 5
            while time.time() < deadline:
                with self.db._ro() as conn:
                    n = conn.execute(
                        "SELECT COUNT(*) FROM album_claims").fetchone()[0]
                if n == 0:
                    break
                time.sleep(0.05)
            self.assertEqual(n, 0, "the running reaper never expired the claims")
        finally:
            client.__exit__(None, None, None)

    def test_leaving_the_lifespan_stops_the_reaper(self):
        main = self._main
        client = TestClient(main.app)
        client.__enter__()
        client.__exit__(None, None, None)
        self.assertTrue(main._claim_reaper_stop.is_set())


class ResumeClaimTest(_DBFixture):
    """Claiming SPECIFIC albums back, for a stack resuming a download it already made.

    A stack that restarts finishes the albums already in its staging tree, but a
    clean stop released those leases -- so by the time it imports, another stack
    may hold them. The import is the irreversible act; it must ask for the lease
    back rather than assume it, and skip the album if it cannot have it.

    MEASURED 2026-09-01: stack 1 imported album 340686 eight seconds after stack 2
    claimed it, so stack 2 went on to re-download an album stack 1 had just filed.
    """

    def setUp(self):
        super().setUp()
        self.artist = self._artist("Resume Artist")
        self.a1 = self._album(self.artist, "Resume One")
        self.a2 = self._album(self.artist, "Resume Two")

    def test_grants_albums_nobody_holds(self):
        got = self.db.claim_specific_albums("stack1", [self.a1, self.a2])
        self.assertEqual({r["id"] for r in got}, {self.a1, self.a2})

    def test_refuses_an_album_another_worker_holds(self):
        self.db.claim_specific_albums("stack2", [self.a1])
        got = self.db.claim_specific_albums("stack1", [self.a1, self.a2])
        # a1 belongs to stack2 now; a2 is free.
        self.assertEqual({r["id"] for r in got}, {self.a2})

    def test_regrants_an_album_this_worker_already_holds(self):
        """Idempotent: a resume that runs twice, or an album still held from
        before the restart, must not be refused."""
        self.db.claim_specific_albums("stack1", [self.a1])
        got = self.db.claim_specific_albums("stack1", [self.a1])
        self.assertEqual({r["id"] for r in got}, {self.a1})

    def test_refuses_an_album_that_is_no_longer_wanted(self):
        """Another stack already delivered it. Importing our copy would file a
        duplicate, which is the whole thing this is preventing."""
        self.db.set_album_wanted(self.a1, False)
        got = self.db.claim_specific_albums("stack1", [self.a1, self.a2])
        self.assertEqual({r["id"] for r in got}, {self.a2})

    def test_never_writes_the_albums_table(self):
        """A claim is a lease, not a state change (design D5)."""
        before = self.db.get_albums_for_artist(self.artist)
        self.db.claim_specific_albums("stack1", [self.a1, self.a2])
        after = self.db.get_albums_for_artist(self.artist)
        self.assertEqual([dict(r) for r in before], [dict(r) for r in after])

    def test_the_payload_carries_media(self):
        """The claim-payload contract. A missing `media` raises KeyError in
        Soularr's matcher, _admit_one catches it as a crash, and the crash path
        accounts the album as a miss -- which UN-WANTS it. Asserted absolutely,
        not by comparison: a test comparing two payloads passes when BOTH degrade.
        """
        got = self.db.claim_specific_albums("stack1", [self.a1])
        self.assertEqual(len(got), 1)
        self.assertIn("media", got[0])

    def test_an_empty_request_is_a_no_op(self):
        self.assertEqual(self.db.claim_specific_albums("stack1", []), [])

    def test_honours_the_cross_stack_collision_guard(self):
        """Two duplicate artist rows, one album title: the resume path must not
        hand a stack the twin of an album another stack holds, or the gather gets
        the cross-stack collision the guard exists to prevent."""
        dup_a = self._artist("Twin Name", source="musicbrainz",
                             source_artist_id="twin-a")
        dup_b = self._artist("Twin Name", source="discogs",
                             source_artist_id="twin-b")
        t1 = self._album(dup_a, "Twin Album", source="musicbrainz")
        t2 = self._album(dup_b, "Twin Album")
        self.db.claim_specific_albums("stack2", [t1])
        got = self.db.claim_specific_albums("stack1", [t2])
        self.assertEqual(got, [])
