"""Tests for the optional SQLite statistics capture (soularr/stats.py)."""
import os
import sqlite3

import pytest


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


class TestReadApi:
    def test_totals_and_breakdowns(self, s):
        _recorder(s)
        s.stats_start_run()
        s.stats_record_grab(_imported_album(1), "imported")
        s.stats_record_wanted(_wanted(2), "search_failed")
        s.stats_finish_run()
        s.stats_close()

        totals = s.stats_totals(s.stats_db_path)
        assert totals["runs"] == 1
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
        assert totals["runs"] == 3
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
        assert ov["totals"]["imported"] == 1
        assert ov["totals"]["failed"] == 1
        assert len(ov["runs"]) == 1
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
        assert ov == {"exists": False, "totals": {}, "runs": [],
                      "quality": [], "peers": [], "imports": [], "review": [],
                      "failures": []}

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
