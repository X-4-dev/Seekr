"""The operator-controlled artist blocklist (m032).

Covers the three doors the list replaced — the importers' pre-pool refusal,
the collection scan's bucket-folder skip, and the by-MusicBrainz-id skip —
plus the two things that silently break a list shared between a server and a
standalone CLI: the two sides folding names differently, and the CLI having
nothing to fall back on when the server is unreachable.
"""

from __future__ import annotations

import importlib.util
import sqlite3
import tempfile
import unittest
from importlib.machinery import SourceFileLoader
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
import sys

import migrations
import sync
from db import Database
from matching import normalize_title

_REPO_ROOT = Path(__file__).resolve().parent.parent


def _load_seekr_cli():
    """Load the `seekr` script as a module (it has no .py extension)."""
    cached = sys.modules.get("_seekr_cli_under_test")
    if cached is not None:
        return cached
    loader = SourceFileLoader("_seekr_cli_under_test", str(_REPO_ROOT / "seekr"))
    spec = importlib.util.spec_from_loader("_seekr_cli_under_test", loader)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["_seekr_cli_under_test"] = mod
    loader.exec_module(mod)
    return mod


class _DBFixture(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db = Database(str(Path(self._tmp.name) / "test.db"))
        self.db.init()

    def tearDown(self):
        self.db.close()
        self._tmp.cleanup()


# ---------------------------------------------------------------------------
# The table and its seed
# ---------------------------------------------------------------------------


class SeedTest(_DBFixture):
    def test_the_seed_carries_every_name_the_three_constants_held(self):
        """Nothing that was blocked before the list existed may be unblocked
        by the move to it. The three constants are gone from the code, so this
        is the only place their contents are still asserted."""
        keys, mb_ids = self.db.blocked_artist_keys()
        for name in ("Various Artists", "Various", "VA", "V.A.",
                     "Various Artist", "Verschiedene", "Compilation",
                     "Compilations", "#Compilations", "Non-Album",
                     "Verschillende artiesten"):
            with self.subTest(name=name):
                self.assertIn(normalize_title(name), keys)
        self.assertIn("89ad4ac3-39f7-470e-963a-56509c546377", mb_ids)

    def test_folding_collapses_the_spelling_variants_into_one_row(self):
        """"V.A." and "VA" are the same block, and "#Compilations" and
        "Compilations" are too. Two rows would mean an operator unblocking one
        finds the name still blocked with no visible reason why."""
        rows = self.db.artist_blocks()
        keys = [r["match_key"] for r in rows if r["match_key"]]
        self.assertEqual(len(keys), len(set(keys)), "duplicate match keys")
        self.assertEqual(len(rows), 10, [r["name"] for r in rows])

    def test_the_migration_is_idempotent(self):
        conn = sqlite3.connect(":memory:")
        try:
            migrations.run(conn)
            migrations.run(conn)
            n = conn.execute("SELECT COUNT(*) FROM artist_blocks").fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(n, 10)


class CrudTest(_DBFixture):
    def test_add_and_remove(self):
        block_id = self.db.add_artist_block(name="Nickelback", note="no")
        keys, _ = self.db.blocked_artist_keys()
        self.assertIn("nickelback", keys)
        self.db.remove_artist_block(block_id)
        keys, _ = self.db.blocked_artist_keys()
        self.assertNotIn("nickelback", keys)

    def test_blocking_the_same_name_twice_is_one_row(self):
        """Not an error — the operator asking for a name to be blocked twice
        still wants it blocked. What they must not get is a second row that a
        later unblock only half removes."""
        first = self.db.add_artist_block(name="Nickelback")
        second = self.db.add_artist_block(name="  nickelback  ")
        self.assertEqual(first, second)
        self.db.remove_artist_block(first)
        keys, _ = self.db.blocked_artist_keys()
        self.assertNotIn("nickelback", keys)

    def test_an_id_only_block_is_allowed(self):
        self.db.add_artist_block(mb_id="AAAAAAAA-BBBB-CCCC-DDDD-EEEEEEEEEEEE")
        _, mb_ids = self.db.blocked_artist_keys()
        self.assertIn("aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee", mb_ids,
                      "ids are stored folded to lowercase")

    def test_adding_an_id_to_an_already_blocked_name_fills_the_row_in(self):
        """The defect a plain INSERT OR IGNORE hides: the unique index
        swallows the whole statement over the half that collided, and the
        operator leaves the page believing they blocked an id that nothing
        ever checks."""
        first = self.db.add_artist_block(name="Nickelback")
        again = self.db.add_artist_block(
            name="Nickelback", mb_id="AAAAAAAA-BBBB-CCCC-DDDD-EEEEEEEEEEEE")
        self.assertEqual(first, again, "a second row would be wrong too")
        keys, mb_ids = self.db.blocked_artist_keys()
        self.assertIn("nickelback", keys)
        self.assertIn("aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee", mb_ids)

    def test_a_later_add_does_not_overwrite_an_existing_value(self):
        """Blanks are filled; a value already there is the operator's earlier
        decision."""
        block_id = self.db.add_artist_block(name="Nickelback", note="first")
        self.db.add_artist_block(name="Nickelback", note="second")
        row = next(b for b in self.db.artist_blocks() if b["id"] == block_id)
        self.assertEqual(row["note"], "first")

    def test_a_name_and_id_already_blocked_on_separate_rows_are_left_alone(self):
        """Both things are already blocked. Merging the rows would silently
        retire one the operator can see on the page."""
        by_name = self.db.add_artist_block(name="Nickelback")
        by_id = self.db.add_artist_block(
            mb_id="AAAAAAAA-BBBB-CCCC-DDDD-EEEEEEEEEEEE")
        before = len(self.db.artist_blocks())
        self.db.add_artist_block(
            name="Nickelback", mb_id="AAAAAAAA-BBBB-CCCC-DDDD-EEEEEEEEEEEE")
        self.assertEqual(len(self.db.artist_blocks()), before)
        ids = {b["id"] for b in self.db.artist_blocks()}
        self.assertLessEqual({by_name, by_id}, ids)

    def test_a_block_with_neither_name_nor_id_is_refused(self):
        with self.assertRaises(ValueError):
            self.db.add_artist_block(name="   ", mb_id="")


class InLibraryCountTest(_DBFixture):
    def _artist(self, name, mb_id=None):
        return self.db.add_artist(
            source="musicbrainz", source_artist_id=mb_id or name,
            name=name, mb_id=mb_id,
        )

    def test_counts_matching_library_artists_without_touching_them(self):
        self._artist("Various Artists")
        self._artist("various artists")
        self._artist("Someone Else")
        rows = {r["name"]: r for r in self.db.artist_blocks()}
        self.assertEqual(rows["Various Artists"]["in_library"], 2)
        self.assertEqual(rows["Non-Album"]["in_library"], 0)
        # A block gates future adds only: nothing was deleted or hidden.
        self.assertEqual(len(self.db.get_artists()), 3)

    def test_an_id_block_counts_by_id(self):
        self._artist("Compilations", mb_id="89ad4ac3-39f7-470e-963a-56509c546377")
        rows = {r["name"]: r for r in self.db.artist_blocks()}
        self.assertEqual(rows["Various Artists (MusicBrainz)"]["in_library"], 1)

    def test_the_counts_are_indexed_lookups_not_table_scans(self):
        """`artists` carries ~31 MiB of bio text on the production database,
        so a per-page-view query that scans it is a multi-second page (m021's
        lesson). Asserted against the SHIPPED SQL strings, because an index
        that stops being used regresses silently — the slow plan still returns
        the right numbers."""
        with self.db._ro() as conn:
            plans = []
            for sql, params in (
                ("SELECT normalized_name, COUNT(*) FROM artists"
                 " WHERE normalized_name IN (?,?) GROUP BY normalized_name",
                 ["a", "b"]),
                ("SELECT mb_id, COUNT(*) FROM artists"
                 " WHERE mb_id IS NOT NULL AND mb_id IN (?) GROUP BY mb_id",
                 ["x"]),
            ):
                plans.append(" ".join(
                    r["detail"] for r in
                    conn.execute("EXPLAIN QUERY PLAN " + sql, params)
                ))
        self.assertIn("idx_artists_normalized_name", plans[0])
        self.assertNotIn("SCAN artists", plans[0])
        self.assertIn("idx_artists_mb_id", plans[1])
        self.assertNotIn("SCAN artists", plans[1])


# ---------------------------------------------------------------------------
# Door one: the importers' pre-pool refusal
# ---------------------------------------------------------------------------


class _GateDb:
    """Just enough db for `_import_artist_list`'s gate and want path."""

    def __init__(self, blocks):
        self._blocks = blocks
        self.held: list[str] = []

    def blocked_artist_keys(self):
        return self._blocks

    def add_local_artist(self, name):
        """A refused entry is now HELD as a placeholder rather than dropped,
        so the gate's own stub has to answer this too. Records the name and
        hands back a stable id per name, like the real idempotent writer."""
        self.held.append(name)
        return (900 + self.held.index(name), True)

    def get_setting(self, key):
        return None

    def artist_needs_track_sync(self, artist_id):
        return False

    def set_monitor_mode(self, artist_id, monitor_mode):
        return True

    def set_wanted_for_artist(self, artist_id, wanted):
        return None


class ImportGateTest(unittest.TestCase):
    def _run(self, entries, blocks):
        added = []

        def _fake_add(sources, db, **kw):
            added.append(kw["name"])
            return {"status": "ok", "existed_by": None, "artist_id": 1,
                    "albums_synced": 0, "tracks_fetched": 0}

        with patch.object(sync, "add_and_sync_artist", side_effect=_fake_add):
            summary = sync._import_artist_list(
                SimpleNamespace(), _GateDb(blocks), entries,
                seed_key="seed", seed_value="s", max_workers=1,
            )
        return added, summary

    def test_an_operator_added_name_is_refused(self):
        added, summary = self._run(
            [{"name": "Nickelback", "mbid": "u1"}, {"name": "Real", "mbid": "u2"}],
            (frozenset({"nickelback"}), frozenset()),
        )
        self.assertEqual(added, ["Real"])
        self.assertEqual(summary["blocked"], 1)
        self.assertEqual(summary["blocked_names"], ["Nickelback"])
        # requested still counts it, so the buckets account for every entry.
        self.assertEqual(summary["requested"], 2)

    def test_an_operator_added_name_is_matched_after_folding(self):
        """The operator typed one spelling; the door supplies another. Both
        sides fold through normalize_title, so accents, case and punctuation
        cannot be the difference between blocked and imported."""
        for supplied in ("NICKELBACK", "  nickelback ", "Nickelback"):
            with self.subTest(supplied=supplied):
                added, summary = self._run(
                    [{"name": supplied, "mbid": "u1"}],
                    (frozenset({"nickelback"}), frozenset()),
                )
                self.assertEqual(added, [])
                self.assertEqual(summary["blocked"], 1)

    def test_an_operator_added_mb_id_is_refused_whatever_the_name(self):
        """The id door exists for a credit whose NAME varies — a translated
        compilation label, say. Blocking by id catches it under any spelling."""
        added, summary = self._run(
            [{"name": "Sammelsurium", "mbid": "89ad4ac3-1111-2222-3333-444444444444"}],
            (frozenset(), frozenset({"89ad4ac3-1111-2222-3333-444444444444"})),
        )
        self.assertEqual(added, [])
        self.assertEqual(summary["blocked"], 1)

    def test_an_empty_blocklist_admits_everything(self):
        """An operator who deleted every row meant it. Nothing re-imposes a
        floor — including on 'Various Artists', which is exactly the entry
        the page warns about before it lets them delete it."""
        added, summary = self._run(
            [{"name": "Various Artists", "mbid": "u1"}],
            (frozenset(), frozenset()),
        )
        self.assertEqual(added, ["Various Artists"])
        self.assertEqual(summary["blocked"], 0)

    def test_a_name_merely_containing_a_blocked_one_is_admitted(self):
        """Whole-name match after folding, never a substring: refusing these
        would silently drop real artists."""
        for name in ("Various Cruelties", "Various Production", "VA VA VOOM"):
            with self.subTest(name=name):
                added, summary = self._run(
                    [{"name": name, "mbid": "u1"}],
                    (frozenset({"various", "va"}), frozenset()),
                )
                self.assertEqual(added, [name])
                self.assertEqual(summary["blocked"], 0)

    def test_the_list_is_read_once_not_per_entry(self):
        """An edit landing mid-import must not leave one worker refusing a
        name another already admitted. Reading once is what guarantees that,
        so the count is the assertion."""
        db = _GateDb((frozenset(), frozenset()))
        calls = []
        original = db.blocked_artist_keys

        def _counted():
            calls.append(1)
            return original()

        db.blocked_artist_keys = _counted
        with patch.object(sync, "add_and_sync_artist") as add_mock:
            add_mock.return_value = {
                "status": "ok", "existed_by": None, "artist_id": 1,
                "albums_synced": 0, "tracks_fetched": 0}
            sync._import_artist_list(
                SimpleNamespace(), db,
                [{"name": f"A{i}", "mbid": f"u{i}"} for i in range(5)],
                seed_key="seed", seed_value="s", max_workers=1,
            )
        self.assertEqual(len(calls), 1)


# ---------------------------------------------------------------------------
# Door two: the standalone CLI's collection scan
# ---------------------------------------------------------------------------


class CliBlocklistTest(unittest.TestCase):
    def setUp(self):
        self.cli = _load_seekr_cli()
        self._saved = (self.cli._blocked_name_keys, self.cli._blocked_mb_ids)

    def tearDown(self):
        self.cli._blocked_name_keys, self.cli._blocked_mb_ids = self._saved

    def test_the_cli_and_the_server_fold_names_identically(self):
        """The load-bearing invariant of a list shared across the two.

        The CLI cannot import the server's modules, so it hand-copies
        normalize_title. If the copies drift, a name blocked on the page is
        silently not blocked by the scan — no error, no warning, just a bucket
        folder binding to a real artist row again.
        """
        corpus = [
            "Various Artists", "V.A.", "#Compilations", "Non-Album",
            "Café Tacuba", "Ágætis byrjun", "Alpha & Omega", "R.E.M.",
            "Verschillende artiesten", "4_00 AM", "  Spaced  Out  ",
            "AC/DC", "Sigur Rós", "Nickelback",
        ]
        for name in corpus:
            with self.subTest(name=name):
                self.assertEqual(
                    self.cli.normalize_title(name), normalize_title(name))

    def test_the_fetched_list_replaces_the_builtins(self):
        rows = [{"name": "Nickelback", "match_key": "nickelback", "mb_id": ""}]
        with patch.object(self.cli, "client") as client:
            client.return_value.get.return_value = rows
            msg = self.cli.load_artist_blocks()
        self.assertIn("1 name(s)", msg)
        self.assertTrue(self.cli._is_skippable_collection_dir("Nickelback"))
        self.assertFalse(
            self.cli._is_skippable_collection_dir("Various Artists"),
            "the server's list is authoritative — the built-ins are a "
            "fallback, not a floor added underneath it",
        )

    def test_an_unreachable_server_falls_back_to_the_builtins(self):
        """A scan that can reach the filesystem but not the API must still
        skip bucket folders. Falling back to nothing would let a
        'Compilations' folder latch onto a real row — the exact failure the
        skip exists to prevent, arriving on the day the API is down."""
        with patch.object(self.cli, "client") as client:
            client.return_value.get.side_effect = OSError("connection refused")
            msg = self.cli.load_artist_blocks()
        self.assertIn("could not reach the server", msg)
        for name in ("Various Artists", "Compilations", "Non-Album", "V.A."):
            with self.subTest(name=name):
                self.assertTrue(self.cli._is_skippable_collection_dir(name))

    def test_an_http_failure_falls_back_too(self):
        failed = self.cli._RequestFailed(status_code=500, detail="boom")
        with patch.object(self.cli, "client") as client:
            client.return_value.get.return_value = failed
            msg = self.cli.load_artist_blocks()
        self.assertIn("could not reach the server", msg)
        self.assertTrue(self.cli._is_skippable_collection_dir("Compilations"))

    def test_an_empty_list_from_the_server_is_honoured(self):
        """Distinct from an unreachable one: an operator who deleted every row
        meant it, and quietly restoring the built-ins would make the page lie
        about what is blocked."""
        with patch.object(self.cli, "client") as client:
            client.return_value.get.return_value = []
            self.cli.load_artist_blocks()
        self.assertFalse(
            self.cli._is_skippable_collection_dir("Various Artists"))

    def test_the_builtin_names_survive_the_move(self):
        """Every folder name the retired _SKIP_ARTIST_NAMES constant held is
        still skipped when the fallback is in force."""
        for name in ("Various Artists", "Various", "VA", "#Compilations",
                     "Compilations", "Compilation", "Non-Album",
                     "Verschillende artiesten"):
            with self.subTest(name=name):
                self.assertTrue(self.cli._is_skippable_collection_dir(name))

    def test_the_builtins_match_what_the_migration_seeds(self):
        """The fallback and the seed are two hand-written lists of the same
        thing. They are allowed to be written twice — the CLI cannot import
        the migration — but not to disagree."""
        conn = sqlite3.connect(":memory:")
        try:
            migrations.run(conn)
            seeded_keys = {r[0] for r in conn.execute(
                "SELECT match_key FROM artist_blocks WHERE match_key != ''")}
            seeded_ids = {r[0] for r in conn.execute(
                "SELECT mb_id FROM artist_blocks WHERE mb_id != ''")}
        finally:
            conn.close()
        self.assertEqual(set(self.cli._SKIP_ARTIST_NAMES), seeded_keys)
        self.assertEqual(set(self.cli._VA_MB_UUIDS), seeded_ids)

# ---------------------------------------------------------------------------
# The derived blocked state (B1)
# ---------------------------------------------------------------------------


class BlockedPredicateTest(_DBFixture):
    def _artist(self, name, *, source="discogs", sid="1", mb_id=None):
        aid, _ = self.db.add_artist(
            source=source, source_artist_id=sid, name=name, mb_id=mb_id,
        )
        return aid

    def test_a_name_on_the_list_reads_as_blocked(self):
        aid = self._artist("Various Artists")
        self.assertTrue(self.db.is_artist_blocked(aid))
        self.assertTrue(self.db.get_artist(aid)["blocked"])

    def test_folding_applies_both_ways(self):
        # "V.A." folds to "va", which the seed holds.
        aid = self._artist("V.A.")
        self.assertTrue(self.db.is_artist_blocked(aid))

    def test_an_ordinary_artist_is_not_blocked(self):
        aid = self._artist("Portishead")
        self.assertFalse(self.db.is_artist_blocked(aid))
        self.assertFalse(self.db.get_artist(aid)["blocked"])

    def test_the_mb_id_half_blocks_on_its_own(self):
        aid = self._artist(
            "Translated Credit", source="musicbrainz",
            sid="89ad4ac3-39f7-470e-963a-56509c546377",
            mb_id="89ad4ac3-39f7-470e-963a-56509c546377",
        )
        self.assertTrue(self.db.is_artist_blocked(aid))

    def test_an_empty_normalized_name_does_not_match_an_id_only_row(self):
        """The '' marker trap: artist_blocks rows that block by id carry
        match_key = '', and artists.normalized_name defaults to ''. Without
        the != '' guards every nameless artist would read as blocked."""
        with self.db._tx() as conn:
            conn.execute(
                "INSERT INTO artists (source, source_artist_id, name,"
                " added_at, normalized_name) VALUES ('discogs', '77', '',"
                " 'now', '')"
            )
            aid = conn.execute("SELECT id FROM artists WHERE"
                               " source_artist_id = '77'").fetchone()["id"]
        self.assertFalse(self.db.is_artist_blocked(aid))

    def test_deleting_the_block_unblocks_immediately(self):
        aid = self._artist("Various Artists")
        block = [b for b in self.db.artist_blocks()
                 if b["match_key"] == normalize_title("Various Artists")][0]
        self.db.remove_artist_block(block["id"])
        self.assertFalse(self.db.is_artist_blocked(aid))

    def test_the_predicate_seeks_both_block_indexes(self):
        """m021's lesson: assert the plan on the real SQL string, because a
        partial index falling out of use regresses silently."""
        from db import _blocked_predicate
        sql = ("SELECT ar.id FROM artists ar WHERE %s"
               % _blocked_predicate("ar"))
        with self.db._ro() as conn:
            plan = " | ".join(r[3] for r in
                              conn.execute("EXPLAIN QUERY PLAN " + sql))
        self.assertIn("idx_artist_blocks_match_key", plan)
        self.assertIn("idx_artist_blocks_mb_id", plan)
        self.assertNotIn("SCAN b", plan)


class BlockedListingTest(_DBFixture):
    def setUp(self):
        super().setUp()
        self.blocked, _ = self.db.add_artist(
            source="local", source_artist_id="various artists",
            name="Various Artists", monitor_mode="none",
        )
        self.normal, _ = self.db.add_artist(
            source="discogs", source_artist_id="2", name="Portishead",
        )

    def test_the_library_list_still_shows_a_blocked_artist(self):
        names = [a["name"] for a in
                 self.db.get_artists(with_genres=False, with_blocked=True)]
        self.assertIn("Various Artists", names)

    def test_with_blocked_marks_the_row(self):
        rows = {a["name"]: a for a in
                self.db.get_artists(with_genres=False, with_blocked=True)}
        self.assertTrue(rows["Various Artists"]["blocked"])
        self.assertFalse(rows["Portishead"]["blocked"])

    def test_exclude_blocked_drops_it(self):
        names = [a["name"] for a in self.db.get_artists(
            with_genres=False, exclude_blocked=True)]
        self.assertEqual(names, ["Portishead"])

    def test_exclude_blocked_composes_with_slim_and_columns(self):
        rows = self.db.get_artists(
            with_genres=False, exclude_blocked=True,
            columns=("id", "name", "synced_at"))
        self.assertEqual([r["name"] for r in rows], ["Portishead"])

    def test_empty_artists_ignores_blocked_rows(self):
        """A placeholder with no albums yet is not a shell to sweep: a
        re-sync can never fill it, and the sweep would hand it to the very
        source lookups the block exists to prevent."""
        buckets = self.db.empty_artists()
        flat = [r["name"] for b in buckets.values() for r in b]
        self.assertNotIn("Various Artists", flat)
        self.assertIn("Portishead", flat)

    def test_similar_backfill_skips_blocked_rows(self):
        ids = [a["id"] for a in
               self.db.artists_needing_similar(ttl_days=0, limit=50)]
        self.assertNotIn(self.blocked, ids)
        self.assertIn(self.normal, ids)
        self.assertEqual(self.db.count_artists_needing_similar(0), 1)


class BlockedWantedTest(_DBFixture):
    def setUp(self):
        super().setUp()
        self.aid, _ = self.db.add_artist(
            source="discogs", source_artist_id="9", name="Portishead")
        self.db.upsert_albums(self.aid, [{
            "title": "Dummy", "year": 1994, "thumb": None,
            "release_type": "Album", "source": "discogs",
            "source_priority": 0, "discogs_master_id": 1,
            "mb_release_group_id": None, "deezer_album_id": None,
        }])
        self.album = self.db.get_albums_for_artist(self.aid)[0]["id"]

    def _block_the_artist(self):
        self.db.add_artist_block(name="Portishead", mb_id="", note="")

    def test_wanted_albums_disappear_from_the_queue_when_blocked(self):
        self.db.set_wanted_for_artist(self.aid, True)
        self.assertEqual(len(self.db.get_all_wanted_missing()), 1)
        self._block_the_artist()
        self.assertEqual(self.db.get_all_wanted_missing(), [])
        self.assertEqual(self.db.get_wanted_artists(), [])

    def test_unblocking_restores_them_untouched(self):
        self.db.set_wanted_for_artist(self.aid, True)
        self._block_the_artist()
        block = [b for b in self.db.artist_blocks()
                 if b["match_key"] == normalize_title("Portishead")][0]
        self.db.remove_artist_block(block["id"])
        self.assertEqual(len(self.db.get_all_wanted_missing()), 1)

    def test_wanting_a_blocked_artist_is_a_no_op(self):
        self._block_the_artist()
        self.db.set_wanted_for_artist(self.aid, True)
        self.db.set_album_wanted(self.album, True)
        self.db.set_albums_wanted_bulk([self.album], True)
        with self.db._ro() as conn:
            self.assertEqual(conn.execute(
                "SELECT wanted FROM albums WHERE id = ?",
                (self.album,)).fetchone()["wanted"], 0)

    def test_clearing_wanted_still_works_while_blocked(self):
        """Un-wanting must never be refused: it is the repair action."""
        self.db.set_wanted_for_artist(self.aid, True)
        self._block_the_artist()
        self.db.set_album_wanted(self.album, False)
        with self.db._ro() as conn:
            self.assertEqual(conn.execute(
                "SELECT wanted FROM albums WHERE id = ?",
                (self.album,)).fetchone()["wanted"], 0)

    def test_owned_only_hides_the_unowned_discography(self):
        self.assertEqual(len(self.db.get_albums_for_artist(self.aid)), 1)
        self.assertEqual(
            self.db.get_albums_for_artist(self.aid, owned_only=True), [])


# ---------------------------------------------------------------------------
# Local placeholder rows (A1)
# ---------------------------------------------------------------------------


class LocalArtistWriterTest(_DBFixture):
    def test_creates_a_local_row_with_no_identity(self):
        aid, created = self.db.add_local_artist("Various Artists")
        self.assertTrue(created)
        row = self.db.get_artist(aid)
        self.assertEqual(row["source"], "local")
        self.assertEqual(row["source_artist_id"],
                         normalize_title("Various Artists"))
        self.assertEqual(row["monitor_mode"], "none")
        self.assertIsNone(row["mb_id"])
        self.assertIsNone(row["discogs_id"])
        self.assertIsNone(row["deezer_id"])
        self.assertIsNone(row["synced_at"])
        self.assertTrue(row["blocked"])

    def test_is_idempotent_across_display_variants(self):
        first, created_a = self.db.add_local_artist("Various Artists")
        second, created_b = self.db.add_local_artist("various  artists")
        self.assertEqual(first, second)
        self.assertTrue(created_a)
        self.assertFalse(created_b)

    def test_refuses_a_name_that_folds_to_nothing(self):
        with self.assertRaises(ValueError):
            self.db.add_local_artist("   ")

    def test_albums_land_owned_unmonitored_and_unwanted(self):
        aid, _ = self.db.add_local_artist("Various Artists")
        out = self.db.upsert_local_albums(aid, [
            {"title": "Now 42", "year": 2001,
             "path": "Various Artists/Now 42 (2001)",
             "release_type": "Compilation"},
        ])
        self.assertEqual(len(out), 1)
        self.assertTrue(out[0]["created"])
        album = self.db.get_albums_for_artist(aid)[0]
        self.assertEqual(album["owned"], 1)
        self.assertEqual(album["monitored"], 0)
        self.assertEqual(album["wanted"], 0)
        self.assertEqual(album["source"], "local")
        self.assertEqual(album["release_type"], "Compilation")
        self.assertEqual(album["path"], "Various Artists/Now 42 (2001)")

    def test_a_rescan_updates_rather_than_duplicates(self):
        aid, _ = self.db.add_local_artist("Various Artists")
        self.db.upsert_local_albums(aid, [
            {"title": "Now 42", "year": None, "path": "old/path",
             "release_type": "Album"}])
        out = self.db.upsert_local_albums(aid, [
            {"title": "Now  42", "year": 2001, "path": "new/path",
             "release_type": "Compilation"}])
        self.assertFalse(out[0]["created"])
        albums = self.db.get_albums_for_artist(aid)
        self.assertEqual(len(albums), 1)
        self.assertEqual(albums[0]["year"], 2001)
        self.assertEqual(albums[0]["path"], "new/path")

    def test_writes_no_provenance(self):
        """Provenance records which source PROVED an id. A local album has
        no id and no source; a row here would be a claim about nothing."""
        aid, _ = self.db.add_local_artist("Various Artists")
        self.db.upsert_local_albums(aid, [
            {"title": "Now 42", "year": 2001, "path": "p",
             "release_type": "Album"}])
        album_id = self.db.get_albums_for_artist(aid)[0]["id"]
        self.assertEqual(self.db.get_album_provenance(album_id), [])

    def test_an_unknown_release_type_falls_back_to_album(self):
        aid, _ = self.db.add_local_artist("Various Artists")
        self.db.upsert_local_albums(aid, [
            {"title": "X", "year": None, "path": None,
             "release_type": "Bootleg"}])
        self.assertEqual(
            self.db.get_albums_for_artist(aid)[0]["release_type"], "Album")


# ---------------------------------------------------------------------------
# Nothing blocked ever reaches a source
# ---------------------------------------------------------------------------


def _exploding_sources():
    """A registry whose every source raises. The guards' proof is that
    nothing here is ever called."""
    def boom(*_a, **_k):
        raise AssertionError("a blocked artist reached a source")

    return SimpleNamespace(
        discogs=SimpleNamespace(fetch_artist_releases=boom,
                                search_artists=boom, build_catalog=boom),
        musicbrainz=SimpleNamespace(fetch_artist_release_groups=boom,
                                    search_artists=boom),
        deezer=SimpleNamespace(fetch_artist_albums=boom,
                               search_artists=boom, build_catalog=boom),
        lastfm=SimpleNamespace(top_tracks=boom),
        priority=["discogs", "musicbrainz", "deezer"],
    )


class BlockedSyncGuardTest(_DBFixture):
    def test_sync_artist_returns_empty_and_calls_nothing(self):
        aid, _ = self.db.add_artist(
            source="musicbrainz",
            source_artist_id="89ad4ac3-39f7-470e-963a-56509c546377",
            name="Various Artists",
            mb_id="89ad4ac3-39f7-470e-963a-56509c546377",
        )
        report = sync.sync_artist(_exploding_sources(), self.db, aid)
        self.assertEqual(report.albums_synced, 0)
        self.assertEqual(report.errors, [])
        self.assertIsNone(self.db.get_artist(aid)["synced_at"])

    def test_sync_all_never_dispatches_a_blocked_artist(self):
        self.db.add_local_artist("Various Artists")
        reports = sync.sync_all_artists(_exploding_sources(), self.db)
        self.assertEqual(reports, [])

    def test_track_fetch_and_popularity_are_skipped(self):
        aid, _ = self.db.add_local_artist("Various Artists")
        self.assertEqual(
            sync.fetch_tracks_only_for_artist(
                _exploding_sources(), self.db, aid), 0)
        stats = sync.want_popular_for_artist(
            _exploding_sources(), self.db, aid)
        self.assertEqual(stats["top_tracks_found"], 0)
        self.assertEqual(stats["albums_marked"], 0)

    def test_add_and_sync_holds_a_blocked_name_as_a_placeholder(self):
        result = sync.add_and_sync_artist(
            _exploding_sources(), self.db,
            source="discogs", source_artist_id="123",
            name="Various Artists",
        )
        self.assertEqual(result["status"], "blocked")
        held = self.db.get_artist(result["artist_id"])
        self.assertEqual(held["source"], "local")
        self.assertTrue(held["blocked"])

    def test_add_and_sync_holds_a_blocked_mb_id_under_any_name(self):
        result = sync.add_and_sync_artist(
            _exploding_sources(), self.db,
            source="musicbrainz",
            source_artist_id="89ad4ac3-39f7-470e-963a-56509c546377",
            name="Verschillende Artiesten",
            mb_id="89ad4ac3-39f7-470e-963a-56509c546377",
        )
        self.assertEqual(result["status"], "blocked")

    def test_an_ordinary_name_is_untouched_by_the_gate(self):
        """The gate must not swallow real adds. Portishead is not blocked, so
        the add proceeds down the normal path (and lands a discogs-anchored
        row, empty because the fake sources answer nothing) -- never a
        placeholder."""
        result = sync.add_and_sync_artist(
            _exploding_sources(), self.db,
            source="discogs", source_artist_id="1", name="Portishead",
        )
        self.assertNotEqual(result["status"], "blocked")
        rows = self.db.get_artists(with_genres=False)
        self.assertEqual([r["source"] for r in rows], ["discogs"])


class BlockedImportTest(_DBFixture):
    def test_a_blocked_entry_is_held_as_a_placeholder(self):
        summary = sync._import_artist_list(
            _exploding_sources(), self.db,
            [{"name": "Various Artists", "mbid": ""}],
            seed_key="tag", seed_value="test", want_scope="none",
        )
        self.assertEqual(summary["blocked"], 1)
        self.assertEqual(summary["blocked_names"], ["Various Artists"])
        self.assertEqual(len(summary["blocked_artist_ids"]), 1)
        held = self.db.get_artist(summary["blocked_artist_ids"][0])
        self.assertEqual(held["source"], "local")
        self.assertTrue(held["blocked"])

    def test_holding_is_idempotent_across_imports(self):
        for _ in range(2):
            sync._import_artist_list(
                _exploding_sources(), self.db,
                [{"name": "Various Artists", "mbid": ""}],
                seed_key="tag", seed_value="test", want_scope="none",
            )
        self.assertEqual(len(self.db.get_artists(with_genres=False)), 1)


if __name__ == "__main__":
    unittest.main()
