"""tools/scan_dryrun.py must stay read-only, and must not lie about scale.

Two things this tool claims, both of which would be quietly wrong rather than
loudly broken if they stopped holding:

  * it writes NOTHING — it is pointed at a snapshot of a production database,
    so a stray write is the whole risk;
  * its per-folder timings mean what they say — they are derived from the
    scan's progress callback, which only aligns with folder order serially.
"""

from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import collectionscan
from db import Database
from tools import scan_dryrun


def _dump(path: Path) -> dict:
    """Every user table's full contents, as comparable values.

    A whole-database dump rather than a spot-check of the columns the scan is
    known to touch: the point is to catch a write nobody predicted, and a
    checklist only catches the ones someone thought of.
    """
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    out = {}
    try:
        tables = [r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' "
            "AND name NOT LIKE 'sqlite_%'")]
        for table in tables:
            rows = conn.execute(f"SELECT * FROM {table}").fetchall()
            out[table] = sorted(tuple(r) for r in rows)
    finally:
        conn.close()
    return out


class _Fixture(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)

        self.music = self.root / "music"
        for rel in ("Portishead/Dummy (1994)/01.mp3",
                    "Aphex Twin/Selected Ambient Works 85-92 (1992)/01.mp3",
                    "Various Artists/Some Comp (1999)/01.mp3"):
            p = self.music / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(b"\xff\xfb\x90\x00" + b"\x00" * 413)

        self.db_path = self.root / "snapshot.db"
        db = Database(str(self.db_path))
        db.init()
        aid, _ = db.add_artist(
            source="discogs", source_artist_id="1", name="Portishead")
        db.upsert_albums(aid, [{
            "title": "Dummy", "year": 1994, "thumb": None,
            "release_type": "Album", "source": "discogs", "source_priority": 0,
            "discogs_master_id": None, "mb_release_group_id": None,
            "deezer_album_id": None}])

    def _run(self, *extra):
        return scan_dryrun.main(
            ["--music-root", str(self.music), "--db", str(self.db_path),
             *extra])


class ReadOnlyTest(_Fixture):

    def test_not_one_row_changes_anywhere_in_the_database(self):
        """The claim the whole tool rests on.

        Compared as CONTENT, not as bytes. A byte digest looks like the
        stronger check and is in fact unreliable: the tool opens the database
        read-write, so SQLite may checkpoint the WAL into the main file when
        the last connection closes — rewriting the file with zero logical
        changes. Whether that happens depends on when connections are garbage
        collected, so a digest assertion passes alone and fails in a full suite
        run, which is the worst kind of test.
        """
        before = _dump(self.db_path)
        self.assertEqual(self._run(), 0)
        after = _dump(self.db_path)
        changed = {t: (before.get(t), after.get(t))
                   for t in set(before) | set(after)
                   if before.get(t) != after.get(t)}
        self.assertEqual(changed, {}, f"the dry run wrote: {changed}")

    def test_no_album_is_marked_owned(self):
        self._run()
        db = Database(str(self.db_path))
        for album in db.get_albums_for_artist(1):
            self.assertFalse(album["owned"])

    def test_no_signatures_are_recorded(self):
        """Recording them would make a LATER --incremental run skip folders
        that a dry run only looked at."""
        self._run("--incremental")
        db = Database(str(self.db_path))
        self.assertEqual(db.get_scan_signatures("default"), {})

    def test_no_placeholder_is_minted_for_the_bucket_folder(self):
        """A real scan holds `Various Artists` as a local placeholder. A dry
        run must not, because that is a write."""
        self._run()
        db = Database(str(self.db_path))
        rows = db.artists_by_normalized_name(
            collectionscan.normalize_title("Various Artists"))
        self.assertEqual(rows, [])

    def test_artist_adding_is_refused_not_merely_defaulted_off(self):
        """`Aphex Twin` is on disk and not in the snapshot. A dry run must
        never resolve it -- that spends rate-limited source calls and writes
        rows."""
        with patch.object(collectionscan, "run_scan",
                          wraps=collectionscan.run_scan) as run:
            self._run()
        self.assertFalse(run.call_args.kwargs["add_artists"])
        self.assertTrue(run.call_args.kwargs["dry_run"])

    def test_the_source_never_asks_the_scan_to_write(self):
        """A cheap belt on top of the behavioural checks above. If someone ever
        adds a flag that flips either of these, this fails and they have to
        decide deliberately that a tool named `dryrun` can write."""
        source = Path(scan_dryrun.__file__).read_text(encoding="utf-8")
        self.assertNotIn("dry_run=False", source)
        self.assertNotIn("add_artists=True", source)


class ReportTest(_Fixture):

    def test_it_reports_the_tier_that_matched(self):
        out = self.root / "r.json"
        self._run("--out", str(out))
        import json
        report = json.loads(out.read_text(encoding="utf-8"))
        self.assertEqual(report["tiers"].get("title"), 1)
        self.assertEqual(report["artist_dirs"], 3)

    def test_it_reports_wall_clock_and_a_per_folder_rate(self):
        """The number this tool exists to produce."""
        out = self.root / "r.json"
        self._run("--out", str(out))
        import json
        report = json.loads(out.read_text(encoding="utf-8"))
        self.assertIsNotNone(report["elapsed_seconds"])
        self.assertIsNotNone(report["seconds_per_artist_dir"])

    def test_it_names_the_slowest_folders(self):
        """One mega-catalogue artist can dominate a run; an aggregate rate
        hides that."""
        out = self.root / "r.json"
        self._run("--out", str(out))
        import json
        report = json.loads(out.read_text(encoding="utf-8"))
        self.assertTrue(report["slowest_folders"])
        self.assertIn("reldir", report["slowest_folders"][0])

    def test_limit_scopes_the_walk(self):
        out = self.root / "r.json"
        self._run("--limit", "1", "--out", str(out))
        import json
        self.assertEqual(
            json.loads(out.read_text(encoding="utf-8"))["artist_dirs"], 1)

    def test_the_xref_estimate_is_opt_in(self):
        out = self.root / "r.json"
        self._run("--out", str(out))
        import json
        report = json.loads(out.read_text(encoding="utf-8"))
        self.assertNotIn("xref_reachable_estimate", report)
        self._run("--count-xref-reachable", "--out", str(out))
        report = json.loads(out.read_text(encoding="utf-8"))
        self.assertIn("xref_reachable_estimate", report)
        # Both tiers that cost an upstream call, not just the bridge: a dry run
        # exercises neither, and the album-id tier is the one that pays per
        # ALBUM rather than per release group.
        self.assertIn("tag_id_reachable_estimate", report)

    def test_per_folder_timings_are_suppressed_when_concurrent(self):
        """They are derived from a progress callback that only aligns with
        folder order serially. Printing them at --workers 4 would be numbers
        that are quietly wrong."""
        out = self.root / "r.json"
        self._run("--workers", "4", "--out", str(out))
        import json
        report = json.loads(out.read_text(encoding="utf-8"))
        self.assertEqual(report["slowest_folders"], [])


class ReachabilityCountTest(_Fixture):
    """The optional second walk must be cheap, and must not gate the result.

    Both halves of this shipped broken and were caught only by an operator
    watching a production run appear to hang. The count walked every folder
    WITH the track signal -- the ~87% cost the main pass had just stopped
    paying -- single-threaded, and it ran BEFORE any of the report was printed
    or saved. On 24,916 folders that is a ten-hour silence in front of a
    measurement that had already finished.
    """

    def test_the_second_walk_does_not_read_the_track_signal(self):
        """It reads mb_release_group_ids and tag_album_ids and nothing else.
        Leaving the flag to default made the cheap pass expensive again."""
        import storage
        asked = []
        backend = storage.LocalStorage(self.music)
        real = backend.inventory

        def _spy(reldir, *, with_track_signal=True):
            asked.append(with_track_signal)
            return real(reldir, with_track_signal=with_track_signal)

        backend.inventory = _spy
        db = Database(str(self.db_path))
        scan_dryrun._upstream_reachable(
            db, backend, backend.list_artist_dirs())
        self.assertTrue(asked, "the walk read nothing")
        self.assertNotIn(True, asked,
                         "the reachability walk asked for the track signal")

    def test_the_report_is_saved_before_the_count_runs(self):
        """An optional extra must never cost you the result you came for."""
        out = self.root / "r.json"
        real = scan_dryrun._upstream_reachable

        def _interrupted(*a, **kw):
            raise KeyboardInterrupt("operator gave up on the silent phase")

        with patch.object(scan_dryrun, "_upstream_reachable", _interrupted):
            with self.assertRaises(KeyboardInterrupt):
                self._run("--count-xref-reachable", "--out", str(out))
        self.assertTrue(out.exists(),
                        "the completed scan's report was lost with the count")
        import json
        report = json.loads(out.read_text(encoding="utf-8"))
        self.assertEqual(report["artist_dirs"], 3)
        self.assertIn("tiers", report)
        self.assertIs(real, scan_dryrun._upstream_reachable)

    def test_the_estimates_are_added_to_the_saved_report(self):
        out = self.root / "r.json"
        self._run("--count-xref-reachable", "--out", str(out))
        import json
        report = json.loads(out.read_text(encoding="utf-8"))
        self.assertIn("xref_reachable_estimate", report)
        self.assertIn("tag_id_reachable_estimate", report)


class FailureTest(_Fixture):

    def test_a_missing_music_root_is_rejected(self):
        with self.assertRaises(SystemExit) as ctx:
            scan_dryrun.main(["--music-root", str(self.root / "nope"),
                              "--db", str(self.db_path)])
        self.assertNotEqual(ctx.exception.code, 0)

    def test_a_missing_database_is_rejected(self):
        with self.assertRaises(SystemExit) as ctx:
            scan_dryrun.main(["--music-root", str(self.music),
                              "--db", str(self.root / "nope.db")])
        self.assertNotEqual(ctx.exception.code, 0)

    def test_an_empty_collection_exits_non_zero(self):
        """A mis-pointed --music-root must not pass for a fast clean run."""
        empty = self.root / "empty"
        empty.mkdir()
        code = scan_dryrun.main(
            ["--music-root", str(empty), "--db", str(self.db_path)])
        self.assertEqual(code, 2)


if __name__ == "__main__":
    unittest.main()
