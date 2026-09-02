"""Tests for failure handling, denylist accounting and summary logging."""
import pytest


# --------------------------------------------------------------------------- #
# reset_failure_list
# --------------------------------------------------------------------------- #
class TestResetFailureList:
    def test_truncates_file(self, s, tmp_path):
        path = tmp_path / "failure_list.txt"
        path.write_text("old content")
        s.failure_file_path = str(path)
        s.reset_failure_list()
        assert path.read_text() == ""

    def test_missing_dir_logs_warning(self, s):
        s.failure_file_path = "/nonexistent_dir_xyz/failure.txt"
        # Should not raise even if the path is unwritable.
        s.reset_failure_list()


# --------------------------------------------------------------------------- #
# deduplicate_failed_grab
# --------------------------------------------------------------------------- #
class TestDeduplicate:
    def test_removes_dupes(self, s):
        failed = [
            {"id": 1, "title": "A", "artistName": "x"},
            {"id": 1, "title": "A", "artistName": "x"},
            {"id": 2, "title": "B", "artistName": "y"},
        ]
        result = s.deduplicate_failed_grab(failed)
        assert [a["id"] for a in result] == [1, 2]

    def test_no_dupes_unchanged(self, s):
        failed = [{"id": 1, "title": "A", "artistName": "x"}]
        assert s.deduplicate_failed_grab(failed) == failed


# --------------------------------------------------------------------------- #
# update_denylist_from_results
# --------------------------------------------------------------------------- #
class TestUpdateDenylistFromResults:
    def test_failures_added_successes_removed(self, s):
        # Pre-seed a denylist with a success that should be cleared.
        s.save_search_denylist(s.denylist_file_path,
                               {"5": {"failures": 2, "last_attempt": "t", "album_id": 5}})
        failed = [{"id": 9}]
        grab_list = {5: {}}
        s.update_denylist_from_results(failed, grab_list)
        dl = s.load_search_denylist(s.denylist_file_path)
        assert "9" in dl  # failure added
        assert "5" not in dl  # success removed


# --------------------------------------------------------------------------- #
# clear_search_denylist_entry
# --------------------------------------------------------------------------- #
class TestClearSearchDenylistEntry:
    def test_removes_entry_on_success(self, s):
        s.enable_search_denylist = True
        s.save_search_denylist(s.denylist_file_path,
                               {"5": {"failures": 2, "last_attempt": "t", "album_id": 5}})
        s.clear_search_denylist_entry(5)
        assert s.load_search_denylist(s.denylist_file_path) == {}

    def test_other_entries_untouched(self, s):
        s.enable_search_denylist = True
        s.save_search_denylist(s.denylist_file_path, {
            "5": {"failures": 2, "last_attempt": "t", "album_id": 5},
            "9": {"failures": 1, "last_attempt": "t", "album_id": 9},
        })
        s.clear_search_denylist_entry(5)
        assert set(s.load_search_denylist(s.denylist_file_path)) == {"9"}

    def test_clears_the_tally_even_when_the_denylist_is_disabled(self, s):
        """Was test_noop_when_denylist_disabled, which asserted the opposite.

        Since 2026-09-02 the tally is kept unconditionally because it is
        remove_wanted_on_failure's retry budget, so a success must retire it
        unconditionally too. Left as a no-op, an album that failed twice and then
        succeeded would carry those two failures into its next failure and be
        deleted with a budget of three.

        (The old test also passed for the wrong reason once the gate went: with
        no entry present nothing is written either way, which is exactly what
        test_noop_when_album_absent already covers.)
        """
        s.enable_search_denylist = False
        s.save_search_denylist(s.denylist_file_path,
                               {"5": {"failures": 2, "last_attempt": "t", "album_id": 5}})
        s.clear_search_denylist_entry(5)
        assert s.load_search_denylist(s.denylist_file_path) == {}

    def test_noop_when_album_absent(self, s):
        # No entry for the album: nothing loaded, nothing written.
        import os
        s.enable_search_denylist = True
        s.clear_search_denylist_entry(5)
        assert not os.path.exists(s.denylist_file_path)


# --------------------------------------------------------------------------- #
# handle_search_failure
# --------------------------------------------------------------------------- #
class TestHandleSearchFailure:
    def _album(self):
        return {"id": 1, "title": "T", "artistName": "A"}

    def test_the_retry_budget_applies_without_the_denylist(self, s, monkeypatch):
        """CONTRACT CHANGE 2026-09-02. This test used to assert that one failed
        search deleted the album when enable_search_denylist was off.

        The tally that implements max_search_failures used to be kept ONLY when
        the denylist was on -- and it ships OFF -- so on default settings the
        budget was inert and a single failed search removed the album from Seekr
        for good. Neither setting said so, and they read as if they compose.
        MEASURED on the test stack: 18 of 23 searched albums un-wanted inside
        four minutes, each on its first attempt, Nirvana's Nevermind among them
        after a 6.0s search.

        enable_search_denylist still gates the only thing it ever named --
        whether a tallied album is SKIPPED on future runs (matching.filter_list).
        """
        s.enable_search_denylist = False
        s.remove_wanted_on_failure = True
        s.max_search_failures = 3
        deleted = []
        monkeypatch.setattr(s, "delete_from_wanted", lambda aid, reason=None: deleted.append(aid) or True)

        s.handle_search_failure(self._album())
        assert deleted == [], "one failed search must not delete the album"
        s.handle_search_failure(self._album())
        assert deleted == []
        s.handle_search_failure(self._album())
        assert deleted == [1], "deleted once the budget is spent"

        # Failure list still written on the way out.
        with open(s.failure_file_path) as f:
            assert "A - T" in f.read()

    def test_a_success_clears_the_budget_without_the_denylist(self, s, monkeypatch):
        """clear_search_denylist_entry used to no-op when the denylist was off.

        Now that the tally is always the budget, a success has to retire it
        always too -- otherwise an album that fails twice, succeeds, then fails
        once more is deleted on that third failure with a budget of three.
        """
        s.enable_search_denylist = False
        s.remove_wanted_on_failure = True
        s.max_search_failures = 3
        deleted = []
        monkeypatch.setattr(s, "delete_from_wanted", lambda aid, reason=None: deleted.append(aid) or True)

        s.handle_search_failure(self._album())
        s.handle_search_failure(self._album())
        s.clear_search_denylist_entry(1)
        s.handle_search_failure(self._album())

        assert deleted == [], "the success should have retired the tally"

    def test_no_removal_when_disabled(self, s, monkeypatch):
        s.enable_search_denylist = False
        s.remove_wanted_on_failure = False
        deleted = []
        monkeypatch.setattr(s, "delete_from_wanted", lambda aid, reason=None: deleted.append(aid))
        s.handle_search_failure(self._album())
        assert deleted == []

    def test_denylist_below_threshold_not_removed(self, s, monkeypatch):
        s.enable_search_denylist = True
        s.remove_wanted_on_failure = True
        s.max_search_failures = 3
        deleted = []
        monkeypatch.setattr(s, "delete_from_wanted", lambda aid, reason=None: deleted.append(aid))
        s.handle_search_failure(self._album())
        # First failure -> count 1 < 3 -> not deleted, but recorded in denylist.
        assert deleted == []
        dl = s.load_search_denylist(s.denylist_file_path)
        assert dl["1"]["failures"] == 1

    def test_denylist_at_threshold_removed(self, s, monkeypatch):
        s.enable_search_denylist = True
        s.remove_wanted_on_failure = True
        s.max_search_failures = 1
        deleted = []
        monkeypatch.setattr(s, "delete_from_wanted", lambda aid, reason=None: deleted.append(aid) or True)
        s.handle_search_failure(self._album())
        assert deleted == [1]


# --------------------------------------------------------------------------- #
# purge_failed_from_wanted
# --------------------------------------------------------------------------- #
class TestPurgeFailedFromWanted:
    def test_no_denylist_deletes_all(self, s, monkeypatch):
        s.enable_search_denylist = False
        deleted = []
        monkeypatch.setattr(s, "delete_from_wanted", lambda aid, reason=None: deleted.append(aid) or True)
        failed = [{"id": 1, "title": "T1", "artistName": "A"},
                  {"id": 2, "title": "T2", "artistName": "B"}]
        s.purge_failed_from_wanted(failed)
        assert sorted(deleted) == [1, 2]
        with open(s.failure_file_path) as f:
            content = f.read()
        assert "A - T1" in content and "B - T2" in content

    def test_denylist_only_deletes_exhausted(self, s, monkeypatch):
        s.enable_search_denylist = True
        s.max_search_failures = 3
        s.save_search_denylist(s.denylist_file_path,
                               {"1": {"failures": 3, "album_id": 1},
                                "2": {"failures": 1, "album_id": 2}})
        deleted = []
        monkeypatch.setattr(s, "delete_from_wanted", lambda aid, reason=None: deleted.append(aid) or True)
        failed = [{"id": 1, "title": "T1", "artistName": "A"},
                  {"id": 2, "title": "T2", "artistName": "B"}]
        s.purge_failed_from_wanted(failed)
        assert deleted == [1]

    def test_nothing_to_delete(self, s, monkeypatch):
        s.enable_search_denylist = True
        s.max_search_failures = 3
        s.save_search_denylist(s.denylist_file_path, {})
        called = []
        monkeypatch.setattr(s, "delete_from_wanted", lambda aid, reason=None: called.append(aid))
        assert s.purge_failed_from_wanted([{"id": 1, "title": "T", "artistName": "A"}]) == []
        assert called == []

    def test_returns_deleted_albums(self, s, monkeypatch):
        # The continuous-mode resolver needs to know which albums actually left
        # Seekr's wanted list, so the purge returns them.
        s.enable_search_denylist = False
        monkeypatch.setattr(s, "delete_from_wanted", lambda aid, reason=None: aid == 1)
        failed = [{"id": 1, "title": "T1", "artistName": "A"},
                  {"id": 2, "title": "T2", "artistName": "B"}]
        deleted = s.purge_failed_from_wanted(failed)
        assert [a["id"] for a in deleted] == [1]   # id 2's DELETE failed


# --------------------------------------------------------------------------- #
# purge_exhausted_download_albums (album-level give-up backstop)
# --------------------------------------------------------------------------- #
class TestPurgeExhaustedDownloadAlbums:
    def _blocks(self, *pairs):
        return {f"{aid}|{u}": {"album_id": aid, "username": u, "blocked_at": "x"}
                for aid, u in pairs}

    def test_disabled_when_threshold_zero(self, s, monkeypatch):
        s.max_download_failures = 0
        s.download_blocklist = self._blocks((1, "a"), (1, "b"), (1, "c"))
        called = []
        monkeypatch.setattr(s, "delete_from_wanted", lambda aid, reason=None: called.append(aid) or True)
        s.purge_exhausted_download_albums([{"id": 1, "title": "T", "artistName": "A"}])
        assert called == []

    def test_below_threshold_not_removed(self, s, monkeypatch):
        s.max_download_failures = 3
        s.download_blocklist = self._blocks((1, "a"), (1, "b"))  # only 2 distinct peers
        called = []
        monkeypatch.setattr(s, "delete_from_wanted", lambda aid, reason=None: called.append(aid) or True)
        s.purge_exhausted_download_albums([{"id": 1, "title": "T", "artistName": "A"}])
        assert called == []

    def test_at_threshold_removed_and_recorded(self, s, monkeypatch):
        s.max_download_failures = 3
        s.download_blocklist = self._blocks((1, "a"), (1, "b"), (1, "c"))
        called = []
        monkeypatch.setattr(s, "delete_from_wanted", lambda aid, reason=None: called.append(aid) or True)
        s.purge_exhausted_download_albums([{"id": 1, "title": "T1", "artistName": "A"}])
        assert called == [1]
        with open(s.failure_file_path) as f:
            assert "A - T1" in f.read()

    def test_single_repeated_peer_never_gives_up(self, s, monkeypatch):
        # One peer blocked for album 1 — even at a low threshold the distinct-peer
        # count stays 1, so the album is never permanently dropped (decay handles it).
        s.max_download_failures = 2
        s.download_blocklist = self._blocks((1, "a"))
        called = []
        monkeypatch.setattr(s, "delete_from_wanted", lambda aid, reason=None: called.append(aid) or True)
        s.purge_exhausted_download_albums([{"id": 1, "title": "T", "artistName": "A"}])
        assert called == []

    def test_only_exhausted_album_removed(self, s, monkeypatch):
        s.max_download_failures = 2
        s.download_blocklist = self._blocks((1, "a"), (1, "b"), (2, "a"))  # album 1 exhausted, 2 not
        called = []
        monkeypatch.setattr(s, "delete_from_wanted", lambda aid, reason=None: called.append(aid) or True)
        s.purge_exhausted_download_albums([
            {"id": 1, "title": "T1", "artistName": "A"},
            {"id": 2, "title": "T2", "artistName": "B"},
        ])
        assert called == [1]

    def test_returns_deleted_albums(self, s, monkeypatch):
        # The continuous-mode resolver relies on the returned list to keep a
        # failed-DELETE album excluded (and retried) instead of re-queued.
        s.max_download_failures = 2
        s.download_blocklist = self._blocks((1, "a"), (1, "b"))
        monkeypatch.setattr(s, "delete_from_wanted", lambda aid, reason=None: True)
        deleted = s.purge_exhausted_download_albums([{"id": 1, "title": "T1", "artistName": "A"}])
        assert [a["id"] for a in deleted] == [1]

    def test_returns_empty_when_disabled_or_below(self, s, monkeypatch):
        monkeypatch.setattr(s, "delete_from_wanted", lambda aid, reason=None: True)
        s.max_download_failures = 0
        assert s.purge_exhausted_download_albums([{"id": 1, "title": "T", "artistName": "A"}]) == []
        s.max_download_failures = 3
        s.download_blocklist = self._blocks((1, "a"))
        assert s.purge_exhausted_download_albums([{"id": 1, "title": "T", "artistName": "A"}]) == []


# --------------------------------------------------------------------------- #
# logging helpers (smoke tests — just confirm no crash)
# --------------------------------------------------------------------------- #
class TestLoggingHelpers:
    def test_log_grab_summary(self, s):
        grab = {1: {"title": "T", "artist": "A"}}
        failed = [{"title": "F", "artistName": "B"}]
        s.log_grab_summary(grab, failed)

    def test_log_failures(self, s):
        s.log_failures(
            [{"title": "S", "artistName": "A"}],
            [{"title": "D", "artistName": "B"}],
        )


# --------------------------------------------------------------------------- #
# grab_most_wanted (orchestration)
# --------------------------------------------------------------------------- #
class TestGrabMostWanted:
    def test_returns_failure_count(self, s, monkeypatch):
        s.enable_search_denylist = False
        s.remove_wanted_on_failure = False
        monkeypatch.setattr(s, "search_and_queue",
                            lambda albums: ({1: {"title": "T", "artist": "A"}},
                                            [{"id": 2, "title": "S", "artistName": "x"}],
                                            [{"id": 3, "title": "G", "artistName": "y"}]))
        monkeypatch.setattr(s, "monitor_downloads", lambda g, f: None)
        count = s.grab_most_wanted([{"id": 1}])
        # 1 failed_search + 1 failed_grab
        assert count == 2
