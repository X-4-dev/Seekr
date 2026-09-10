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

    def test_per_folder_timings_are_suppressed_when_concurrent(self):
        """They are derived from a progress callback that only aligns with
        folder order serially. Printing them at --workers 4 would be numbers
        that are quietly wrong."""
        out = self.root / "r.json"
        self._run("--workers", "4", "--out", str(out))
        import json
        report = json.loads(out.read_text(encoding="utf-8"))
        self.assertEqual(report["slowest_folders"], [])


class ReachabilityTest(_Fixture):
    """How many albums would reach a tier that costs an upstream call.

    This used to be a SECOND single-threaded walk of the whole collection,
    behind --count-xref-reachable. Measured on the production collection it
    took ~89 minutes to produce two integers -- four times longer than the
    23.5-minute scan it was annotating -- because it could not use --workers
    and re-read every folder the scan had just read.

    The scan already walks every folder and already knows which tiers missed,
    so it counts these itself, for free and EXACTLY. The old walk could only
    produce an upper bound: it counted albums CARRYING an id rather than albums
    that would actually fall through to the tier, and was wrong in both
    directions as a result.
    """

    def test_the_counts_are_reported_without_a_flag(self):
        """Free, so there is nothing to opt into."""
        out = self.root / "r.json"
        self._run("--out", str(out))
        import json
        report = json.loads(out.read_text(encoding="utf-8"))
        self.assertIn("xref_reachable", report)
        self.assertIn("tag_id_reachable", report)

    def test_an_album_the_cheap_tiers_bound_does_not_reach_the_bridge(self):
        """The exactness the old estimate could not manage: `Dummy` matches by
        title, so it never falls through to a tier needing a lookup."""
        out = self.root / "r.json"
        self._run("--out", str(out))
        import json
        report = json.loads(out.read_text(encoding="utf-8"))
        self.assertEqual(report["tiers"].get("title"), 1)
        self.assertEqual(report["xref_reachable"], 0)

    def test_there_is_no_second_walk_left_to_be_slow(self):
        """The tool must not regrow a pass over the collection to produce a
        number the scan already has."""
        source = Path(scan_dryrun.__file__).read_text(encoding="utf-8")
        self.assertNotIn("_upstream_reachable", source)
        self.assertNotIn("count-xref-reachable", source)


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
