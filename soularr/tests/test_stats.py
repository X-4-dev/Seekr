"""Tests for the optional SQLite statistics capture (soularr/stats.py)."""
import os
import sqlite3
from datetime import datetime, timedelta

import pytest

TS_FORMAT = "%Y-%m-%dT%H:%M:%S"


def _denied(*a, **k):
    """sqlite3.connect stand-in for "the DB is there but cannot be opened"."""
    raise sqlite3.OperationalError("unable to open database file")


def _backdate(path, days, album_id=None):
    """Push album rows' recorded_at (and, when album_id is None, every run's
    finished_at) into the past so wall-clock window filters and day-based
    retention treat them as old. Transfers hang off album_row_id and follow."""
    old = (datetime.now() - timedelta(days=days)).strftime(TS_FORMAT)
    conn = sqlite3.connect(path)
    if album_id is None:
        conn.execute("UPDATE albums SET recorded_at = ?", (old,))
        conn.execute("UPDATE runs SET finished_at = ?", (old,))
    else:
        conn.execute("UPDATE albums SET recorded_at = ? WHERE album_id = ?", (old, album_id))
    conn.commit()
    conn.close()


def _imported_album(album_id=10):
    """A grab_list-shaped album_data with two completed files from two peers."""
    return {
        "album_id": album_id,
        "title": "Title",
        "artist": "Artist",
        "year": "2020",
        "release_type": "Album",
        "filetype": "flac",
        "track_count": 2,
        "match_ratio": 0.95,
        "files": [
            {"filename": "a.flac", "file_dir": "d", "username": "u1", "size": 100,
             "retry": 1, "disk_no": 1,
             "status": {"state": "Completed, Succeeded", "bytesTransferred": 100, "averageSpeed": 50}},
            {"filename": "b.flac", "file_dir": "d", "username": "u2", "size": 200,
             "status": {"state": "Completed, Succeeded", "bytesTransferred": 200, "averageSpeed": 80}},
        ],
    }


def _wanted(album_id=11):
    """A Seekr wanted-record-shaped album with two tracks."""
    return {
        "id": album_id,
        "artistName": "Band",
        "title": "Album X",
        "releaseDate": "2019-05-01",
        "release_type": "EP",
        "media": [{"tracks": [{"title": "t1"}, {"title": "t2"}]}],
    }


def _query(path, sql, params=()):
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute(sql, params)]
    finally:
        conn.close()


def _recorder(s):
    s.stats_recorder = s.create_stats_recorder(s.stats_db_path)
    return s.stats_recorder


class TestCapture:
    def test_full_run_capture(self, s):
        _recorder(s)
        s.stats_start_run()
        s.stats_set_run_fields(wanted_count=5, filtered_count=4, in_flight_count=1,
                               searched_count=4, queued_count=2)
        s.stats_record_grab(_imported_album(), "imported")
        s.stats_record_wanted(_wanted(), "search_failed")
        s.stats_finish_run(exit_status="ok")
        s.stats_close()

        runs = s.stats_recent_runs(s.stats_db_path)
        assert len(runs) == 1
        run = runs[0]
        assert run["wanted_count"] == 5
        assert run["filtered_count"] == 4
        assert run["in_flight_count"] == 1
        assert run["searched_count"] == 4
        assert run["queued_count"] == 2
        assert run["imported_count"] == 1
        assert run["failed_search_count"] == 1
        assert run["bytes_downloaded"] == 300
        assert run["exit_status"] == "ok"
        assert run["duration_seconds"] is not None
        assert run["started_at"] and run["finished_at"]

    def test_album_and_transfer_aggregates(self, s):
        _recorder(s)
        s.stats_start_run()
        s.stats_record_grab(_imported_album(album_id=42), "imported")
        s.stats_finish_run()
        s.stats_close()

        albums = _query(s.stats_db_path, "SELECT * FROM albums")
        assert len(albums) == 1
        album = albums[0]
        assert album["album_id"] == 42
        assert album["outcome"] == "imported"
        assert album["file_count"] == 2
        assert album["bytes"] == 300
        assert album["peer_count"] == 2
        assert album["retries"] == 1
        assert album["filetype"] == "flac"
        assert album["track_count"] == 2
        assert album["match_ratio"] == 0.95

        transfers = _query(s.stats_db_path, "SELECT * FROM transfers ORDER BY filename")
        assert [t["username"] for t in transfers] == ["u1", "u2"]
        assert transfers[0]["bytes_transferred"] == 100
        assert transfers[0]["average_speed"] == 50
        assert transfers[0]["state"] == "Completed, Succeeded"
        assert transfers[0]["disk_no"] == 1
        # All transfers belong to the one album row.
        assert {t["album_row_id"] for t in transfers} == {album["id"]}

    def test_wanted_record_track_count(self, s):
        _recorder(s)
        s.stats_start_run()
        s.stats_record_wanted(_wanted(), "no_match")
        s.stats_finish_run()
        s.stats_close()

        album = _query(s.stats_db_path, "SELECT * FROM albums")[0]
        assert album["outcome"] == "no_match"
        assert album["track_count"] == 2
        assert album["year"] == "2019"
        assert album["release_type"] == "EP"
        assert album["file_count"] == 0

    def test_outcome_counts_derived(self, s):
        _recorder(s)
        s.stats_start_run()
        s.stats_record_grab(_imported_album(1), "imported")
        s.stats_record_grab(_imported_album(2), "download_failed")
        s.stats_record_grab(_imported_album(3), "deferred")
        s.stats_record_grab(_imported_album(6), "needs_review")
        s.stats_record_wanted(_wanted(4), "search_failed")
        s.stats_record_wanted(_wanted(5), "no_match")
        s.stats_finish_run()
        s.stats_close()

        run = s.stats_recent_runs(s.stats_db_path)[0]
        assert run["imported_count"] == 1
        assert run["failed_download_count"] == 1
        assert run["deferred_count"] == 1
        assert run["needs_review_count"] == 1
        assert run["failed_search_count"] == 1
        assert run["no_match_count"] == 1
        # bytes_downloaded only counts imported albums.
        assert run["bytes_downloaded"] == 300


    def test_duplicate_outcome_rolls_up_into_the_run(self, s):
        # An album beets refused because the library already has it is a real
        # outcome and rolls up like every other one. It used to be written to
        # albums.outcome with no runs column, which made the duplicate-divert
        # rate invisible in every run-level stat and in the UI -- the collision
        # investigation of 2026-08-27 could not measure it for that reason.
        # It must still not be counted as anything it isn't.
        _recorder(s)
        s.stats_start_run()
        s.stats_record_grab(_imported_album(1), "imported")
        s.stats_record_grab(_imported_album(2), "duplicate")
        s.stats_finish_run()
        s.stats_close()

        run = s.stats_recent_runs(s.stats_db_path)[0]
        assert run["imported_count"] == 1
        assert run["duplicate_count"] == 1
        assert run["needs_review_count"] == 0
        # Not in the review queue: it needs no review.
        assert s.stats_recent_review(s.stats_db_path) == []
        assert s.stats_totals(s.stats_db_path)["needs_review"] == 0


class TestReadApi:
    def test_totals_and_breakdowns(self, s):
        _recorder(s)
        s.stats_start_run()
        s.stats_record_grab(_imported_album(1), "imported")
        s.stats_record_wanted(_wanted(2), "search_failed")
        s.stats_finish_run()
        s.stats_close()

        totals = s.stats_totals(s.stats_db_path)
        # The lifetime "runs" count was retired with the run-centric UI.
        assert "runs" not in totals
        assert totals["imported"] == 1
        assert totals["failed"] == 1
        assert totals["bytes_downloaded"] == 300

        quality = s.stats_quality_breakdown(s.stats_db_path)
        assert quality == [{"filetype": "flac", "albums": 1, "bytes": 300}]

        peers = s.stats_top_peers(s.stats_db_path)
        assert {p["username"] for p in peers} == {"u1", "u2"}
        assert all(p["files"] == 1 for p in peers)

        failures = s.stats_recent_failures(s.stats_db_path)
        assert len(failures) == 1
        assert failures[0]["outcome"] == "search_failed"
        assert failures[0]["album_id"] == 2

    def test_top_peers_counts_only_imported_transfers(self, s):
        # A peer's "Top peers" totals must reflect delivered (imported) files only.
        # Transfer rows are also written for failed/deferred albums, so a peer that
        # appears in a download_failed album must not have those partial bytes/files
        # counted here (and a deferred-then-imported album must not be double-counted).
        peer = "shared_peer"
        imported = {
            "album_id": 1, "title": "Good", "artist": "A", "year": "2020",
            "release_type": "Album", "filetype": "flac",
            "files": [{"filename": "ok.flac", "username": peer, "size": 100,
                       "status": {"state": "Completed, Succeeded",
                                  "bytesTransferred": 100, "averageSpeed": 50}}],
        }
        failed = {
            "album_id": 2, "title": "Bad", "artist": "A", "year": "2020",
            "release_type": "Album", "filetype": "flac",
            "files": [{"filename": "partial.flac", "username": peer, "size": 999,
                       "status": {"state": "Completed, Errored",
                                  "bytesTransferred": 50, "averageSpeed": 10}}],
        }
        _recorder(s)
        s.stats_start_run()
        s.stats_record_grab(imported, "imported")
        s.stats_record_grab(failed, "download_failed")
        s.stats_finish_run()
        s.stats_close()

        peers = s.stats_top_peers(s.stats_db_path)
        assert len(peers) == 1
        row = peers[0]
        assert row["username"] == peer
        # Only the imported file/bytes count; the failed album's 50 partial bytes
        # and its file are excluded.
        assert row["files"] == 1
        assert row["bytes"] == 100

    def test_totals_failed_counts_distinct_albums_across_runs(self, s):
        # The same album failing in multiple runs (it returns to the wanted list
        # and is retried) must count once in the lifetime "Failures" total, not
        # once per attempt.
        _recorder(s)
        for _ in range(3):
            s.stats_start_run()
            s.stats_record_wanted(_wanted(99), "no_match")  # same album_id each run
            s.stats_finish_run()
        s.stats_close()

        totals = s.stats_totals(s.stats_db_path)
        assert totals["failed"] == 1  # one distinct failed album, not 3 attempts

    def test_read_api_missing_db_returns_empty(self, s, tmp_path):
        missing = str(tmp_path / "nope.db")
        assert s.stats_recent_runs(missing) == []
        assert s.stats_totals(missing) == {}
        assert s.stats_top_peers(missing) == []
        assert s.stats_quality_breakdown(missing) == []
        assert s.stats_recent_failures(missing) == []

    def test_recent_imports(self, s):
        _recorder(s)
        s.stats_start_run()
        s.stats_record_grab(_imported_album(1), "imported")
        s.stats_record_grab(_imported_album(2), "download_failed")
        s.stats_finish_run()
        s.stats_close()

        imports = s.stats_recent_imports(s.stats_db_path)
        assert len(imports) == 1
        row = imports[0]
        assert row["artist"] == "Artist"
        assert row["title"] == "Title"
        assert row["year"] == "2020"
        assert row["filetype"] == "flac"
        assert row["bytes"] == 300
        assert row["file_count"] == 2
        assert row["recorded_at"]

    def test_overview_serves_all_panels(self, s):
        _recorder(s)
        s.stats_start_run()
        s.stats_record_grab(_imported_album(1), "imported")
        s.stats_record_wanted(_wanted(2), "search_failed")
        s.stats_finish_run()
        s.stats_close()

        ov = s.stats_overview(s.stats_db_path)
        assert ov["exists"] is True
        assert ov["window"] == "7d"  # default window echoed back
        # The per-run table was retired with the run-centric UI and later wired
        # back in on request; stats_recent_runs had survived as dead code
        # throughout. See TestOverviewIncludesRuns for its behaviour.
        assert "runs" in ov
        assert ov["totals"]["imported"] == 1
        assert ov["totals"]["failed"] == 1
        assert ov["quality"] == [{"filetype": "flac", "albums": 1, "bytes": 300}]
        assert {p["username"] for p in ov["peers"]} == {"u1", "u2"}
        assert len(ov["imports"]) == 1
        assert ov["imports"][0]["artist"] == "Artist"
        assert len(ov["failures"]) == 1

    def test_totals_and_recent_runs_reflect_in_progress_run(self, s):
        # During a run (before finish_run), all live-derivable fields must be
        # readable: imported/bytes from albums, wanted/searched from the
        # immediate set_run_fields DB write, duration from julianday arithmetic.
        _recorder(s)
        s.stats_start_run()
        s.stats_set_run_fields(wanted_count=10, searched_count=8)
        s.stats_record_grab(_imported_album(1), "imported")
        s.stats_record_wanted(_wanted(2), "search_failed")
        # finish_run NOT called — simulating a still-in-progress run.

        totals = s.stats_totals(s.stats_db_path)
        assert totals["imported"] == 1
        assert totals["bytes_downloaded"] == 300
        assert totals["failed"] == 1

        runs = s.stats_recent_runs(s.stats_db_path)
        assert len(runs) == 1
        row = runs[0]
        assert row["imported_count"] == 1
        assert row["bytes_downloaded"] == 300
        assert row["wanted_count"] == 10
        assert row["searched_count"] == 8
        assert row["failed_search_count"] == 1
        assert row["no_match_count"] == 0
        assert row["failed_download_count"] == 0
        assert row["duration_seconds"] is not None and row["duration_seconds"] >= 0
        assert row["exit_status"] is None  # not yet committed

    def test_overview_missing_db_reports_not_exists(self, s, tmp_path):
        ov = s.stats_overview(str(tmp_path / "nope.db"))
        assert ov == {"exists": False, "window": "7d", "totals": {},
                      "quality": [], "peers": [], "runs": [], "imports": [],
                      "review": [], "failures": []}

    def test_overview_normalises_invalid_window_to_default(self, s, tmp_path):
        # A bogus ?window= must not error or leak through — it falls back to the
        # default, echoed both in the empty and populated payloads.
        ov = s.stats_overview(str(tmp_path / "nope.db"), window="bogus")
        assert ov["window"] == "7d"

    def test_needs_review_visibility(self, s):
        # The beets review queue must be visible everywhere: its own totals
        # counter and recent-review list (the manual `beet import` to-do queue),
        # the overview payload, and NOT in the failure rollups — the download
        # succeeded, only the autotag is pending.
        _recorder(s)
        s.stats_start_run()
        s.stats_record_grab(_imported_album(1), "imported")
        s.stats_record_grab(_imported_album(2), "needs_review")
        s.stats_finish_run()
        s.stats_close()

        totals = s.stats_totals(s.stats_db_path)
        assert totals["needs_review"] == 1
        assert totals["imported"] == 1
        assert totals["failed"] == 0

        review = s.stats_recent_review(s.stats_db_path)
        assert len(review) == 1
        assert review[0]["artist"] == "Artist"
        assert review[0]["title"] == "Title"
        assert review[0]["bytes"] == 300
        assert review[0]["recorded_at"]

        assert s.stats_recent_failures(s.stats_db_path) == []
        assert s.stats_recent_imports(s.stats_db_path)[0]["title"] == "Title"

        ov = s.stats_overview(s.stats_db_path)
        assert ov["totals"]["needs_review"] == 1
        assert len(ov["review"]) == 1
        assert ov["failures"] == []

    def test_v2_db_gains_duplicate_column(self, s):
        # A stats.db created before duplicate_count existed must be migrated in
        # place on open, exactly as the v1 -> v2 needs_review_count add was.
        conn = s.init_stats_db(s.stats_db_path)
        conn.execute("ALTER TABLE runs DROP COLUMN duplicate_count")
        conn.execute("PRAGMA user_version = 2")
        conn.commit()
        conn.close()

        _recorder(s)  # reopens via create_stats_recorder -> init_stats_db
        s.stats_start_run()
        s.stats_record_grab(_imported_album(1), "duplicate")
        s.stats_finish_run()
        s.stats_close()

        assert s.stats_recent_runs(s.stats_db_path)[0]["duplicate_count"] == 1

    def test_v1_db_gains_needs_review_column(self, s):
        # A stats.db created before needs_review_count existed must be migrated
        # in place on open, and the new outcome recorded/counted normally.
        conn = s.init_stats_db(s.stats_db_path)
        conn.execute("ALTER TABLE runs DROP COLUMN needs_review_count")
        conn.execute("PRAGMA user_version = 1")
        conn.commit()
        conn.close()

        _recorder(s)  # reopens via create_stats_recorder -> init_stats_db
        s.stats_start_run()
        s.stats_record_grab(_imported_album(1), "needs_review")
        s.stats_finish_run()
        s.stats_close()

        run = s.stats_recent_runs(s.stats_db_path)[0]
        assert run["needs_review_count"] == 1
        assert s.stats_totals(s.stats_db_path)["needs_review"] == 1

    def test_v4_db_gains_corrupt_column(self, s):
        conn = s.init_stats_db(s.stats_db_path)
        conn.execute("ALTER TABLE runs DROP COLUMN corrupt_count")
        conn.execute("PRAGMA user_version = 4")
        conn.commit()
        conn.close()

        _recorder(s)
        s.stats_start_run()
        s.stats_record_grab(_imported_album(1), "corrupt")
        s.stats_finish_run()
        s.stats_close()

        assert s.stats_recent_runs(s.stats_db_path)[0]["corrupt_count"] == 1

    def test_corrupt_counts_every_rejection_and_is_a_failed_album(self, s):
        # Each rejection is a download paid for and thrown away, so repeats of
        # one album count; the distinct-album "failed" figure counts it once.
        _recorder(s)
        s.stats_start_run()
        s.stats_record_grab(_imported_album(7), "corrupt")
        s.stats_record_grab(_imported_album(7), "corrupt")
        s.stats_finish_run()
        s.stats_close()

        totals = s.stats_totals(s.stats_db_path)
        assert totals["corrupt"] == 2
        assert totals["failed"] == 1

    def test_recent_runs_coalesces_corrupt_for_old_rows(self, s):
        _recorder(s)
        s.stats_start_run()
        s.stats_record_grab(_imported_album(1), "corrupt")
        s.stats_finish_run()
        s.stats_close()
        conn = s.init_stats_db(s.stats_db_path)
        conn.execute("UPDATE runs SET corrupt_count = NULL")
        conn.commit()
        conn.close()

        assert s.stats_recent_runs(s.stats_db_path)[0]["corrupt_count"] == 1

    def test_corrupt_rejection_is_listed_among_recent_failures(self, s):
        # Before the corrupt outcome existed a rejection recorded as
        # download_failed and was listed here; the new outcome must not
        # silently drop it from the failures list.
        _recorder(s)
        s.stats_start_run()
        s.stats_record_grab(_imported_album(3), "corrupt")
        s.stats_finish_run()
        s.stats_close()

        failures = s.stats_recent_failures(s.stats_db_path)
        assert [(f["album_id"], f["outcome"]) for f in failures] == [(3, "corrupt")]


class TestOutcomeCoverage:
    """Every outcome the code writes must have a rollup column.

    `duplicate` was written to albums.outcome for months with no entry in
    _OUTCOME_COLUMNS, so it never reached the runs summary, the /api/stats
    payload or the UI -- a whole class of import result was silently
    unmeasurable, and the 2026-08-27 collision investigation needed exactly that
    number and could not get it. The bug was not the missing mapping; it was
    that nothing could notice the mapping was missing. This is that notice.
    """

    def _outcome_literals(self):
        """Every string literal handed to the stats outcome recorders.

        Source-scanned rather than collected at runtime: an outcome written on a
        path no test exercises is exactly the one that goes dark.
        """
        import ast

        pkg = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "soularr")
        recorders = {"stats_record_grab", "stats_record_wanted"}
        found = {}
        for name in sorted(os.listdir(pkg)):
            if not name.endswith(".py"):
                continue
            path = os.path.join(pkg, name)
            with open(path, encoding="utf-8") as fh:
                tree = ast.parse(fh.read(), filename=path)
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call):
                    continue
                func = node.func
                fname = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
                if fname not in recorders:
                    continue
                # stats_record_*(album, outcome) -- outcome is the 2nd positional.
                if len(node.args) >= 2 and isinstance(node.args[1], ast.Constant) \
                        and isinstance(node.args[1].value, str):
                    found.setdefault(node.args[1].value, []).append(f"{name}:{node.lineno}")
                for kw in node.keywords:
                    if kw.arg == "outcome" and isinstance(kw.value, ast.Constant) \
                            and isinstance(kw.value.value, str):
                        found.setdefault(kw.value.value, []).append(f"{name}:{kw.value.lineno}")
        return found

    def test_the_scan_finds_the_known_outcomes(self, s):
        # Guards the guard: if the AST walk silently matched nothing, the
        # coverage test below would pass vacuously forever.
        found = self._outcome_literals()
        assert {"imported", "download_failed", "needs_review", "duplicate"} <= set(found)

    def test_every_recorded_outcome_has_a_rollup_column(self, s):
        found = self._outcome_literals()
        missing = {k: v for k, v in found.items() if k not in s.stats._OUTCOME_COLUMNS}
        assert not missing, (
            "outcome(s) written but absent from _OUTCOME_COLUMNS, so they will "
            f"never appear in a run summary or the UI: {missing}"
        )


class TestRunLifecycle:
    def test_start_run_is_idempotent(self, s):
        # Startup recovery opens the run before the cycle's own start_run; the
        # second call must join the open run, not create a second row.
        rec = _recorder(s)
        s.stats_start_run()
        first = rec._run_id
        s.stats_start_run()
        assert rec._run_id == first
        s.stats_record_grab(_imported_album(1), "imported")
        s.stats_finish_run()
        s.stats_close()

        runs = s.stats_recent_runs(s.stats_db_path)
        assert len(runs) == 1
        assert runs[0]["imported_count"] == 1

    def test_orphaned_run_closed_as_aborted_on_next_start(self, s):
        # A hard-killed process (no finish_run) must not leave a row that reads
        # as "running" forever with an ever-growing live duration; the next
        # start_run closes it out as aborted with an unknown (NULL) duration.
        rec = _recorder(s)
        s.stats_start_run()
        s.stats_record_grab(_imported_album(1), "imported")
        rec.close()  # simulate hard kill: connection dropped, run never finished
        s.stats_recorder = None

        _recorder(s)
        s.stats_start_run()
        s.stats_finish_run()
        s.stats_close()

        runs = s.stats_recent_runs(s.stats_db_path)  # newest first
        assert len(runs) == 2
        orphan = runs[1]
        assert orphan["exit_status"] == "aborted"
        assert orphan["finished_at"] is not None
        assert orphan["duration_seconds"] is None
        # The albums it recorded remain attributed to it.
        assert orphan["imported_count"] == 1  # via the live-albums fallback

    def test_in_progress_run_still_shows_live_duration(self, s):
        # The NULL-duration guard must not break the genuine in-progress case.
        _recorder(s)
        s.stats_start_run()
        runs = s.stats_recent_runs(s.stats_db_path)
        assert runs[0]["finished_at"] is None
        assert runs[0]["duration_seconds"] is not None
        assert runs[0]["duration_seconds"] >= 0


class TestSafety:
    def test_noop_when_disabled(self, s):
        # No recorder set: every capture call must be a harmless no-op and must
        # not create the DB file.
        assert s.stats_recorder is None
        s.stats_start_run()
        s.stats_set_run_fields(wanted_count=3)
        s.stats_record_wanted(_wanted(), "search_failed")
        s.stats_record_grab(_imported_album(), "imported")
        s.stats_finish_run()
        s.stats_close()
        assert not os.path.exists(s.stats_db_path)

    def test_errors_are_swallowed(self, s):
        rec = _recorder(s)
        # Close the underlying connection out from under the recorder; subsequent
        # capture calls hit a closed DB but must never raise into the run.
        rec.close()
        s.stats_start_run()
        s.stats_set_run_fields(queued_count=1)
        s.stats_record_wanted(_wanted(), "search_failed")
        s.stats_record_grab(_imported_album(), "imported")
        s.stats_finish_run()
        s.stats_close()

    def test_malformed_files_do_not_raise(self, s):
        # A best-effort capture must swallow bad payloads (non-dict file, status
        # as a string, huge int size) rather than crash the import worker thread.
        _recorder(s)
        s.stats_start_run()
        bad = {
            "album_id": 7, "title": "T", "artist": "A", "year": "2020",
            "release_type": "Album", "filetype": "flac",
            "files": [
                {"username": "u", "size": 10 ** 40,
                 "status": "Completed, Errored"},  # status is a str, not a dict
            ],
        }
        # Must not raise.
        s.stats_record_grab(bad, "imported")
        s.stats_finish_run()
        s.stats_close()

    def test_retention_prunes_old_runs(self, s):
        s.stats_retention_runs = 2
        _recorder(s)
        for i in range(4):
            s.stats_start_run()
            s.stats_record_wanted(_wanted(i), "search_failed")
            s.stats_finish_run()
        s.stats_close()

        runs = s.stats_recent_runs(s.stats_db_path)
        assert len(runs) == 2
        # Albums of pruned runs are cascaded away.
        albums = _query(s.stats_db_path, "SELECT COUNT(*) AS n FROM albums")
        assert albums[0]["n"] == 2
        kept_run_ids = {r["id"] for r in runs}
        album_run_ids = {a["run_id"] for a in _query(s.stats_db_path, "SELECT run_id FROM albums")}
        assert album_run_ids <= kept_run_ids


class TestWindowing:
    def test_all_window_has_no_cutoff(self, s):
        assert s.stats._window_cutoff("all") is None
        assert s.stats._window_cutoff("24h") < datetime.now().strftime(TS_FORMAT)
        # Unknown windows fall back to the default rather than erroring.
        assert s.stats._window_cutoff("bogus") == s.stats._window_cutoff(s.DEFAULT_WINDOW)

    def test_totals_scoped_to_window(self, s):
        _recorder(s)
        s.stats_start_run()
        s.stats_record_grab(_imported_album(1), "imported")   # stays recent
        s.stats_record_grab(_imported_album(2), "imported")   # backdated below
        s.stats_finish_run()
        s.stats_close()
        _backdate(s.stats_db_path, days=40, album_id=2)

        cut7 = s.stats._window_cutoff("7d")
        assert s.stats_totals(s.stats_db_path, cutoff=cut7)["imported"] == 1
        assert s.stats_totals(s.stats_db_path, cutoff=cut7)["bytes_downloaded"] == 300
        # No cutoff ("all") keeps both.
        assert s.stats_totals(s.stats_db_path, cutoff=None)["imported"] == 2
        assert s.stats_totals(s.stats_db_path, cutoff=None)["bytes_downloaded"] == 600

    def test_distinct_failed_within_window(self, s):
        # A failed album retried inside the window still counts once.
        _recorder(s)
        s.stats_start_run()
        s.stats_record_wanted(_wanted(5), "search_failed")
        s.stats_record_wanted(_wanted(5), "no_match")   # same album, retried
        s.stats_finish_run()
        s.stats_close()
        assert s.stats_totals(s.stats_db_path, cutoff=s.stats._window_cutoff("24h"))["failed"] == 1

    def test_overview_window_filters_quality_and_peers(self, s):
        _recorder(s)
        s.stats_start_run()
        s.stats_record_grab(_imported_album(1), "imported")
        s.stats_record_grab(_imported_album(2), "imported")
        s.stats_finish_run()
        s.stats_close()
        _backdate(s.stats_db_path, days=40, album_id=2)

        recent = s.stats_overview(s.stats_db_path, window="7d")
        assert recent["window"] == "7d"
        assert recent["quality"] == [{"filetype": "flac", "albums": 1, "bytes": 300}]
        # Peers come from the in-window album only (2 files: u1, u2).
        assert sum(p["files"] for p in recent["peers"]) == 2

        lifetime = s.stats_overview(s.stats_db_path, window="all")
        assert lifetime["quality"][0]["albums"] == 2
        assert sum(p["files"] for p in lifetime["peers"]) == 4

    def test_empty_window_zeroes_totals(self, s):
        # Everything older than the window → all counts read zero, no error.
        _recorder(s)
        s.stats_start_run()
        s.stats_record_grab(_imported_album(1), "imported")
        s.stats_finish_run()
        s.stats_close()
        _backdate(s.stats_db_path, days=40)

        totals = s.stats_totals(s.stats_db_path, cutoff=s.stats._window_cutoff("24h"))
        assert totals["imported"] == 0
        assert totals["bytes_downloaded"] == 0
        assert totals["failed"] == 0


class TestTimeRetention:
    def test_prune_by_days_deletes_old_rows_at_finish(self, s):
        s.stats_retention_days = 30
        _recorder(s)
        s.stats_start_run()
        s.stats_record_grab(_imported_album(1), "imported")
        s.stats_finish_run()
        _backdate(s.stats_db_path, days=40)   # age out run 1 + its album

        # A later finished run applies day-retention, cascading the old rows.
        s.stats_start_run()
        s.stats_record_grab(_imported_album(2), "imported")
        s.stats_finish_run()
        s.stats_close()

        assert {a["album_id"] for a in _query(s.stats_db_path, "SELECT album_id FROM albums")} == {2}
        # Album 2 has two files; album 1's transfers were cascaded away.
        assert _query(s.stats_db_path, "SELECT COUNT(*) AS n FROM transfers")[0]["n"] == 2
        # The emptied, backdated run row is pruned; the recent run remains.
        assert len(_query(s.stats_db_path, "SELECT id FROM runs")) == 1

    def test_prune_method_bounds_open_session(self, s):
        # Continuous mode: one long OPEN run. The maintenance-tick prune() must
        # drop aged-out albums without waiting for finish_run, while preserving
        # the open run row itself.
        s.stats_retention_days = 30
        rec = _recorder(s)
        s.stats_start_run()
        s.stats_record_grab(_imported_album(1), "imported")
        _backdate(s.stats_db_path, days=40, album_id=1)   # run stays open
        s.stats_record_grab(_imported_album(2), "imported")   # recent

        s.stats_prune()

        assert {a["album_id"] for a in _query(s.stats_db_path, "SELECT album_id FROM albums")} == {2}
        assert rec._run_id is not None
        runs = _query(s.stats_db_path, "SELECT finished_at FROM runs")
        assert len(runs) == 1 and runs[0]["finished_at"] is None

    def test_prune_noop_without_retention(self, s):
        # No caps configured: prune() must not touch anything.
        _recorder(s)
        s.stats_start_run()
        s.stats_record_grab(_imported_album(1), "imported")
        _backdate(s.stats_db_path, days=999, album_id=1)
        s.stats_prune()
        assert _query(s.stats_db_path, "SELECT COUNT(*) AS n FROM albums")[0]["n"] == 1


# --------------------------------------------------------------------------- #
# WAL verification
#
# PRAGMA journal_mode reports failure by VALUE, never by exception -- it returns
# the mode actually in effect. This module's whole cross-process design rests on
# WAL, so a silently rejected WAL (network mounts cannot do it) means a writing
# run blocks the API's reads and the stats page reads as empty exactly while a run
# is active. Nothing else in the system would ever say why.
# --------------------------------------------------------------------------- #
class _NoWalConnection:
    """A real connection that refuses WAL the way an unsupporting filesystem does:
    by quietly reporting a different mode rather than raising."""

    def __init__(self, real):
        object.__setattr__(self, "_real", real)

    def execute(self, sql, *args):
        if "journal_mode=WAL" in sql:
            return self._real.execute("PRAGMA journal_mode=DELETE")
        return self._real.execute(sql, *args)

    def __getattr__(self, name):
        return getattr(self._real, name)

    def __setattr__(self, name, value):
        # Writes must reach the real connection too -- _read_rows sets
        # row_factory on whatever it is handed, and a wrapper that absorbed it
        # would make the fake fail in a way the real thing never does.
        setattr(self._real, name, value)


class TestWalVerification:
    def test_wal_success_is_silent(self, s, tmp_path, caplog):
        with caplog.at_level("WARNING"):
            conn = s.init_stats_db(str(tmp_path / "ok.db"))
        conn.close()
        assert "WAL" not in caplog.text

    def test_a_silently_rejected_wal_warns_with_the_consequence(
            self, s, tmp_path, caplog, monkeypatch):
        real_connect = s.stats.sqlite3.connect
        monkeypatch.setattr(
            s.stats.sqlite3, "connect",
            lambda *a, **k: _NoWalConnection(real_connect(*a, **k)),
        )
        with caplog.at_level("WARNING"):
            conn = s.init_stats_db(str(tmp_path / "nowal.db"))
        conn.close()
        assert "could not enable WAL" in caplog.text
        # The consequence, not just the fact -- this is the only place it is said.
        assert "empty while a run is active" in caplog.text

    def test_the_db_still_works_without_wal(self, s, tmp_path, monkeypatch):
        # Warning only: statistics are still recorded, just without concurrent
        # reads. Refusing to record would be a worse trade than a degraded page.
        real_connect = s.stats.sqlite3.connect
        monkeypatch.setattr(
            s.stats.sqlite3, "connect",
            lambda *a, **k: _NoWalConnection(real_connect(*a, **k)),
        )
        path = str(tmp_path / "nowal.db")
        rec = s.create_stats_recorder(path)
        assert rec is not None
        rec.start_run()
        rec.record_album(outcome="imported", album_id=1, artist="A", title="T")
        rec.finish_run()
        rec.close()
        assert s.stats_totals(path)["imported"] == 1


# --------------------------------------------------------------------------- #
# Swallowed-failure visibility
#
# Every capture point swallows so a broken stats DB can never cost a download.
# Swallowing at debug forever made a DB that breaks AFTER startup invisible:
# create_stats_recorder warns only at open time, and production does not show
# debug, so the stats page would just stop advancing with nothing saying why.
# --------------------------------------------------------------------------- #
class TestStatsFailureVisibility:
    def _broken_recorder(self, s, monkeypatch):
        class Broken:
            def __getattr__(self, name):
                def boom(*a, **k):
                    raise sqlite3.OperationalError("disk I/O error")
                return boom
        monkeypatch.setattr(s, "stats_recorder", Broken())

    def test_the_first_failure_is_visible_at_warning(self, s, monkeypatch, caplog):
        self._broken_recorder(s, monkeypatch)
        with caplog.at_level("WARNING"):
            s.stats_start_run()
        assert "start_run failed" in caplog.text
        # Says what it does and does not mean, so nobody chases a download bug.
        assert "Downloads are unaffected" in caplog.text

    def test_later_failures_of_the_same_kind_drop_to_debug(self, s, monkeypatch, caplog):
        self._broken_recorder(s, monkeypatch)
        with caplog.at_level("WARNING"):
            for _ in range(5):
                s.stats_start_run()
        assert caplog.text.count("start_run failed") == 1

    def test_each_entry_point_reports_once(self, s, monkeypatch, caplog):
        # A run that fails to record albums but succeeds elsewhere should still
        # surface the album failure, so the tally is per entry point.
        self._broken_recorder(s, monkeypatch)
        with caplog.at_level("WARNING"):
            s.stats_start_run()
            s.stats_start_run()
            s.stats_record_grab({"artist": "A", "title": "T"}, "imported", album_id=1)
        assert caplog.text.count("start_run failed") == 1
        assert caplog.text.count("record_grab failed") == 1

    def test_a_failure_never_propagates_to_the_caller(self, s, monkeypatch):
        # The contract that matters most: no stats failure may abort a run.
        self._broken_recorder(s, monkeypatch)
        s.stats_start_run()
        s.stats_set_run_fields(wanted_count=1)
        s.stats_record_wanted({"id": 1}, "no_match")
        s.stats_record_grab({"artist": "A", "title": "T"}, "imported", album_id=1)
        s.stats_prune()
        s.stats_finish_run()
        s.stats_close()


class TestOverviewIncludesRuns:
    """Per-cycle history is the one thing the stats page could not show:
    stats_recent_runs existed, fully commented, with live-value fallbacks for the
    in-progress run — and no caller."""

    def test_overview_carries_the_runs_panel(self, s):
        _recorder(s)
        s.stats_start_run()
        s.stats_record_grab(_imported_album(1), "imported")
        s.stats_finish_run(exit_status="ok")
        s.stats_close()

        ov = s.stats_overview(s.stats_db_path)
        assert ov["exists"] is True
        assert len(ov["runs"]) == 1
        run = ov["runs"][0]
        assert run["imported_count"] == 1
        assert run["bytes_downloaded"] == 300
        assert run["exit_status"] == "ok"

    def test_the_empty_payload_has_the_same_shape(self, s, tmp_path):
        # A caller iterating payload["runs"] must not KeyError just because the
        # DB is missing — every other section is present-but-empty here.
        ov = s.stats_overview(str(tmp_path / "nope.db"))
        assert ov["exists"] is False
        assert ov["runs"] == []
        assert set(ov) == {"exists", "window", "totals", "quality", "peers",
                           "runs", "imports", "review", "failures"}

    def test_runs_are_not_windowed(self, s):
        # Runs stay "recent N" like imports/review/failures: they are inherently
        # time-ordered, and the list carries the in-progress run, which any
        # window filter would have to special-case.
        _recorder(s)
        s.stats_start_run()
        s.stats_record_grab(_imported_album(1), "imported")
        s.stats_finish_run()
        s.stats_close()
        _backdate(s.stats_db_path, days=90)
        ov = s.stats_overview(s.stats_db_path, window="24h")
        assert ov["totals"]["imported"] == 0     # windowed away
        assert len(ov["runs"]) == 1              # still listed

    def test_runs_limit_is_honoured(self, s):
        _recorder(s)
        for _ in range(4):
            s.stats_start_run()
            s.stats_finish_run()
        s.stats_close()
        assert len(s.stats_overview(s.stats_db_path, runs_limit=2)["runs"]) == 2


class TestReadFailureIsReportedOncePerOutage:
    """One /api/stats request runs six panel queries, so a DB the reader cannot
    open used to log a warning per query per request — 84 lines in one observed
    window, none of which said what to conclude. Report the outage, not each
    symptom of it."""

    def test_a_persistent_outage_warns_once(self, s, tmp_path, monkeypatch, caplog):
        db = tmp_path / "s.db"
        db.write_text("")  # exists, so the path branch tries to open it
        monkeypatch.setattr(s.stats.sqlite3, "connect", _denied)
        with caplog.at_level("WARNING"):
            for _ in range(6):          # one request's worth of panel queries
                assert s.stats_recent_imports(str(db)) == []
        assert caplog.text.count("cannot read the statistics DB") == 1

    def test_recovery_is_announced_and_re_arms_the_warning(self, s, tmp_path, monkeypatch, caplog):
        _recorder(s)
        s.stats_start_run()
        s.stats_record_grab(_imported_album(1), "imported")
        s.stats_finish_run()
        s.stats_close()
        path = s.stats_db_path

        # Restore `connect` by name, NOT monkeypatch.undo(): undo() reverts every
        # patch the fixture has applied, including conftest's autouse global
        # resets, which quietly unpicks the whole test environment.
        real_connect = s.stats.sqlite3.connect
        with caplog.at_level("INFO"):
            monkeypatch.setattr(s.stats.sqlite3, "connect", _denied)
            for _ in range(3):
                s.stats_recent_imports(path)
            monkeypatch.setattr(s.stats.sqlite3, "connect", real_connect)
            assert len(s.stats_recent_imports(path)) == 1        # recovered
            assert "readable again" in caplog.text
            caplog.clear()
            # A LATER outage must warn again rather than stay silent because an
            # earlier one already did — this path lives in a long-lived process.
            monkeypatch.setattr(s.stats.sqlite3, "connect", _denied)
            s.stats_recent_imports(path)
        assert caplog.text.count("cannot read the statistics DB") == 1

    def test_an_absent_db_is_neither_a_failure_nor_a_recovery(self, s, tmp_path, caplog):
        # "No DB" is a definite answer. It must not raise an outage, nor clear one.
        s.stats._read_failing = True
        with caplog.at_level("INFO"):
            assert s.stats_recent_imports(str(tmp_path / "nope.db")) == []
        assert caplog.text == ""
        assert s.stats._read_failing is True

    def test_the_overview_open_failure_uses_the_same_rule(self, s, tmp_path, monkeypatch, caplog):
        db = tmp_path / "s.db"
        db.write_text("")
        monkeypatch.setattr(s.stats.sqlite3, "connect", _denied)
        with caplog.at_level("WARNING"):
            for _ in range(4):
                assert s.stats_overview(str(db))["exists"] is False
        assert caplog.text.count("cannot read the statistics DB") == 1


class TestOverviewRecentLimit:
    """The Import activity page pages through these lists 25 rows at a time, so
    it asks for a deeper slice than the 25 the panel used to render. One `limit`
    covers imports/review/failures together: they are three views of the same
    recent-history depth, and a caller wanting 250 of one wants 250 of all."""

    def _fill(self, s, outcome, count):
        _recorder(s)
        s.stats_start_run()
        for i in range(count):
            s.stats_record_grab(_imported_album(i + 1), outcome)
        s.stats_finish_run()
        s.stats_close()

    def test_limit_deepens_every_recent_list(self, s):
        self._fill(s, "imported", 30)
        assert len(s.stats_overview(s.stats_db_path, limit=30)["imports"]) == 30

    def test_default_limit_is_unchanged(self, s):
        # An old caller (or an old Seekr against a new Soularr) must keep
        # getting exactly the 25 it always did.
        self._fill(s, "imported", 30)
        assert len(s.stats_overview(s.stats_db_path)["imports"]) == 25

    def test_limit_covers_review_and_failures_too(self, s):
        self._fill(s, "needs_review", 30)
        ov = s.stats_overview(s.stats_db_path, limit=30)
        assert len(ov["review"]) == 30
        self._fill(s, "download_failed", 30)
        assert len(s.stats_overview(s.stats_db_path, limit=30)["failures"]) == 30

    def test_limit_is_clamped_to_the_ceiling(self, s):
        # The ceiling is what stops a hand-typed ?limit=100000 turning one poll
        # into a whole-history dump on every stack, every 60s.
        self._fill(s, "imported", 30)
        ov = s.stats_overview(s.stats_db_path, limit=s.RECENT_LIMIT_MAX + 500)
        assert len(ov["imports"]) == min(30, s.RECENT_LIMIT_MAX)

    def test_junk_limit_falls_back_to_the_default(self, s):
        self._fill(s, "imported", 30)
        for junk in (None, 0, -5, "many"):
            ov = s.stats_overview(s.stats_db_path, limit=junk)
            assert len(ov["imports"]) == 25, junk
