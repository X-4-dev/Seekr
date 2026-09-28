"""Tests for the search, candidate selection and enqueue pipeline."""
import configparser
import threading
from unittest.mock import MagicMock

import pytest
import requests


def _http_error(status, retry_after=None):
    """Build a requests HTTPError carrying a response with the given status."""
    resp = MagicMock()
    resp.status_code = status
    resp.headers = {} if retry_after is None else {"Retry-After": str(retry_after)}
    return requests.exceptions.HTTPError(response=resp)


def _make_config(**search_settings):
    cfg = configparser.ConfigParser()
    cfg["Search Settings"] = {
        "album_prepend_artist": "False",
        "search_timeout": "5000",
        "maximum_peer_queue": "50",
        "minimum_peer_upload_speed": "0",
        **{k: str(v) for k, v in search_settings.items()},
    }
    return cfg


# --------------------------------------------------------------------------- #
# search_for_album
# --------------------------------------------------------------------------- #
class TestSearchForAlbum:
    def _album(self):
        return {"id": 1, "title": "Album", "artistName": "Artist"}

    def test_successful_search_populates_cache(self, s, mock_slskd):
        s.config = _make_config()
        s.allowed_filetypes = ["flac"]
        mock_slskd.searches.search_text.return_value = {"id": "sid"}
        mock_slskd.searches.state.return_value = {"state": "Completed, TimedOut"}
        mock_slskd.searches.search_responses.return_value = [{
            "username": "u",
            "uploadSpeed": 500,
            "hasFreeUploadSlot": True,
            "files": [{"filename": "remote\\dir\\song.flac"}],
        }]
        result = s.search_for_album(self._album())
        assert result is True
        assert 1 in s.search_cache
        assert s.search_cache[1]["u"]["uploadSpeed"] == 500
        assert "remote\\dir" in s.search_cache[1]["u"]["flac"]

    def test_no_results_returns_false(self, s, mock_slskd):
        s.config = _make_config()
        mock_slskd.searches.search_text.return_value = {"id": "sid"}
        mock_slskd.searches.state.return_value = {"state": "Completed, TimedOut"}
        mock_slskd.searches.search_responses.return_value = []
        assert s.search_for_album(self._album()) is False

    def test_search_text_exception_returns_false(self, s, mock_slskd):
        s.config = _make_config()
        mock_slskd.searches.search_text.side_effect = Exception("boom")
        assert s.search_for_album(self._album()) is False

    def test_search_text_retries_on_429(self, s, mock_slskd):
        # A transient slskd rate limit must be retried, not treated as a miss.
        s.config = _make_config()
        s.allowed_filetypes = ["flac"]
        mock_slskd.searches.search_text.side_effect = [
            _http_error(429),
            _http_error(429, retry_after=1),
            {"id": "sid"},
        ]
        mock_slskd.searches.state.return_value = {"state": "Completed, TimedOut"}
        mock_slskd.searches.search_responses.return_value = [{
            "username": "u", "uploadSpeed": 500, "hasFreeUploadSlot": True,
            "files": [{"filename": "remote\\dir\\song.flac"}],
        }]
        assert s.search_for_album(self._album()) is True
        assert mock_slskd.searches.search_text.call_count == 3

    def test_search_text_non_429_http_error_not_retried(self, s, mock_slskd):
        # Non-rate-limit HTTP errors are real failures — fail fast, don't retry.
        s.config = _make_config()
        mock_slskd.searches.search_text.side_effect = _http_error(500)
        assert s.search_for_album(self._album()) is False
        assert mock_slskd.searches.search_text.call_count == 1

    def test_search_text_gives_up_after_persistent_429(self, s, mock_slskd):
        # A bounded number of retries, then surface the failure (per-album fallback
        # still applies upstream) rather than retrying forever.
        s.config = _make_config()
        mock_slskd.searches.search_text.side_effect = _http_error(429)
        assert s.search_for_album(self._album()) is False
        assert mock_slskd.searches.search_text.call_count == 5

    def _success_slskd(self, mock_slskd):
        mock_slskd.searches.search_text.return_value = {"id": "sid"}
        mock_slskd.searches.state.return_value = {"state": "Completed, TimedOut"}
        mock_slskd.searches.search_responses.return_value = [{
            "username": "u", "uploadSpeed": 500, "hasFreeUploadSlot": True,
            "files": [{"filename": "remote\\dir\\song.flac"}],
        }]

    def test_search_min_interval_paces_calls(self, s, mock_slskd, monkeypatch):
        # The throttle waits out the remaining interval before creating a search.
        s.config = _make_config()
        s.allowed_filetypes = ["flac"]
        s.search_min_interval = 5.0
        s._last_search_time = 0.0
        clock = {"t": 0.0}
        sleeps = []
        monkeypatch.setattr(s.time, "monotonic", lambda: clock["t"])

        def fake_sleep(d):
            sleeps.append(d)
            clock["t"] += d
        monkeypatch.setattr(s.time, "sleep", fake_sleep)
        self._success_slskd(mock_slskd)
        assert s.search_for_album(self._album()) is True
        # First sleep is the full interval (no time has elapsed since _last_search_time).
        assert sleeps[0] == 5.0

    def test_search_min_interval_zero_disables_throttle(self, s, mock_slskd, monkeypatch):
        s.config = _make_config()
        s.allowed_filetypes = ["flac"]
        s.search_min_interval = 0.0
        sleeps = []
        monkeypatch.setattr(s.time, "sleep", lambda d: sleeps.append(d))
        self._success_slskd(mock_slskd)
        assert s.search_for_album(self._album()) is True
        # No throttle wait — only the post-create settle sleep (2s) remains.
        assert 5.0 not in sleeps

    def test_blacklist_strips_words_from_query(self, s, mock_slskd):
        s.config = _make_config()
        s.search_blacklist = ["Deluxe"]
        mock_slskd.searches.search_text.return_value = {"id": "sid"}
        mock_slskd.searches.state.return_value = {"state": "Completed, TimedOut"}
        mock_slskd.searches.search_responses.return_value = []
        album = {"id": 1, "title": "Album Deluxe", "artistName": "Artist"}
        s.search_for_album(album)
        called_query = mock_slskd.searches.search_text.call_args.kwargs["searchText"]
        assert "Deluxe" not in called_query
        assert called_query == "Album"

    def test_prepend_artist_setting(self, s, mock_slskd):
        s.config = _make_config(album_prepend_artist="True")
        mock_slskd.searches.search_text.return_value = {"id": "sid"}
        mock_slskd.searches.state.return_value = {"state": "Completed, TimedOut"}
        mock_slskd.searches.search_responses.return_value = []
        s.search_for_album(self._album())
        q = mock_slskd.searches.search_text.call_args.kwargs["searchText"]
        assert q == "Artist Album"

    def test_single_char_title_always_prepends_artist(self, s, mock_slskd):
        s.config = _make_config(album_prepend_artist="False")
        mock_slskd.searches.search_text.return_value = {"id": "sid"}
        mock_slskd.searches.state.return_value = {"state": "Completed, TimedOut"}
        mock_slskd.searches.search_responses.return_value = []
        album = {"id": 1, "title": "4", "artistName": "Artist"}
        s.search_for_album(album)
        q = mock_slskd.searches.search_text.call_args.kwargs["searchText"]
        assert q == "Artist 4"

    def test_transient_state_read_failure_keeps_polling(self, s, mock_slskd):
        s.config = _make_config()
        mock_slskd.searches.search_text.return_value = {"id": "sid"}
        # First state read raises (treated as InProgress), then completes.
        states = [Exception("not registered"), {"state": "Completed, TimedOut"}]

        def state_side_effect(*a, **k):
            val = states.pop(0)
            if isinstance(val, Exception):
                raise val
            return val

        mock_slskd.searches.state.side_effect = state_side_effect
        mock_slskd.searches.search_responses.return_value = []
        assert s.search_for_album(self._album()) is False

    def test_queued_state_defers_then_completes(self, s, mock_slskd):
        s.config = _make_config()
        mock_slskd.searches.search_text.return_value = {"id": "sid"}
        # Queued (not InProgress, not Completed) defers the deadline, then completes.
        states = [{"state": "Queued"}, {"state": "Completed, TimedOut"}]
        mock_slskd.searches.state.side_effect = lambda *a, **k: states.pop(0)
        mock_slskd.searches.search_responses.return_value = []
        assert s.search_for_album(self._album()) is False

    def test_delete_failure_after_success_swallowed(self, s, mock_slskd):
        s.config = _make_config()
        s.delete_searches = True
        s.allowed_filetypes = ["flac"]
        mock_slskd.searches.search_text.return_value = {"id": "sid"}
        mock_slskd.searches.state.return_value = {"state": "Completed, TimedOut"}
        mock_slskd.searches.search_responses.return_value = [{
            "username": "u", "files": [{"filename": "d\\song.flac"}],
        }]
        mock_slskd.searches.delete.side_effect = Exception("delete failed")
        # Delete failure must not break a successful search.
        assert s.search_for_album(self._album()) is True

    def test_responses_settle_after_completed_state(self, s, mock_slskd):
        # slskd reports Completed with responseCount=2, but the responses endpoint
        # lags: the first fetch is empty (the race), then the payload materialises.
        # _run_search must wait for it instead of treating the search as empty.
        s.config = _make_config()
        s.allowed_filetypes = ["flac"]
        mock_slskd.searches.search_text.return_value = {"id": "sid"}
        mock_slskd.searches.state.return_value = {
            "state": "Completed, ResponseLimitReached", "responseCount": 2}
        populated = [
            {"username": "u1", "uploadSpeed": 500, "hasFreeUploadSlot": True,
             "files": [{"filename": "remote\\dir\\song.flac"}]},
            {"username": "u2", "uploadSpeed": 400, "hasFreeUploadSlot": True,
             "files": [{"filename": "remote\\dir2\\song.flac"}]},
        ]
        # Empty first, then the full set on the settle re-fetch.
        mock_slskd.searches.search_responses.side_effect = [[], populated, populated]
        assert s.search_for_album(self._album()) is True
        assert set(s.search_cache[1].keys()) == {"u1", "u2"}

    def test_responses_that_have_not_started_arriving_are_waited_out(
            self, s, mock_slskd):
        """The settle loop must keep waiting while the payload is STILL empty.

        test_responses_settle_after_completed_state above covers the easy half:
        the payload arrives on the first settle poll. Reality is slower.

        MEASURED on the test stack 2026-09-02, "Daft Punk Homework": slskd goes
        terminal at t=7.3s reporting responseCount=100 while search_responses()
        returns 0, and serves 99 of them at t=8.5s. The poll lands at 1.0s, so
        `len(refreshed) <= len(search_results)` compared 0 <= 0, broke, and threw
        away nine of the loop's ten seconds. The DEPLOYED function reported a
        CONFIRMED MISS on 3 of 5 consecutive runs for an album a hundred peers
        had just offered -- and with remove_wanted_on_failure (the shipped
        default) each of those permanently deleted it from Seekr's wanted list.
        """
        s.config = _make_config()
        s.allowed_filetypes = ["flac"]
        mock_slskd.searches.search_text.return_value = {"id": "sid"}
        mock_slskd.searches.state.return_value = {
            "state": "Completed, ResponseLimitReached", "responseCount": 2}
        populated = [
            {"username": "u1", "uploadSpeed": 500, "hasFreeUploadSlot": True,
             "files": [{"filename": "remote\\dir\\song.flac"}]},
            {"username": "u2", "uploadSpeed": 400, "hasFreeUploadSlot": True,
             "files": [{"filename": "remote\\dir2\\song.flac"}]},
        ]
        # Initial fetch empty, and STILL empty on the first settle poll.
        mock_slskd.searches.search_responses.side_effect = [
            [], [], populated, populated]
        assert s.search_for_album(self._album()) is True
        assert set(s.search_cache[1].keys()) == {"u1", "u2"}

    def test_a_disrupted_search_gives_the_lease_back(self, s, mock_slskd,
                                                     monkeypatch):
        """Otherwise the album is stranded: wanted, leased and unsearchable.

        claim_records only ever returns NEWLY claimed albums, so one this worker
        already holds can never re-enter its own backlog, while the heartbeat
        renews the lease every 60s for the life of the daemon. MEASURED
        2026-09-02: album 326768 reached that state on the test stack, and
        `POST /wanted/claim` for its own holder returned [] -- Seekr will not
        hand an album back to the worker already holding it.
        """
        s.config = _make_config()
        mock_slskd.searches.search_text.return_value = {"id": "sid"}
        # Never terminal -> the harvest path raises SearchDisrupted.
        mock_slskd.searches.state.return_value = {"state": "Completed, Errored"}
        mock_slskd.searches.search_responses.return_value = []
        released = []
        monkeypatch.setattr(s.claims, "release",
                            lambda ids: released.extend(ids))
        s.claims.track([1])

        assert s.search_for_album(self._album()) is False
        assert released == [1], "a disrupted album must not stay leased"

    def test_counted_but_never_served_responses_are_not_a_miss(
            self, s, mock_slskd, monkeypatch):
        """slskd contradicting itself is not the network saying 'nobody has it'.

        If the whole settle budget passes with slskd still reporting responses it
        will not serve, the album's absence was never established -- and treating
        it as a miss deletes it from the wanted list on an answer we never got.
        """
        s.config = _make_config()
        mock_slskd.searches.search_text.return_value = {"id": "sid"}
        mock_slskd.searches.state.return_value = {
            "state": "Completed, ResponseLimitReached", "responseCount": 100}
        mock_slskd.searches.search_responses.return_value = []
        # A fake clock that advances on sleep: the unserved budget is 30s, and
        # the real clock would spin for all of it.
        now = [1_000_000.0]
        monkeypatch.setattr(s.time, "time", lambda: now[0])
        monkeypatch.setattr(s.time, "sleep", lambda secs=0: now.__setitem__(0, now[0] + secs))
        with pytest.raises(s.SearchDisrupted):
            s._run_search("Daft Punk Homework", search_timeout=15000)

    def test_empty_search_does_not_wait_for_responses(self, s, mock_slskd):
        # A genuinely empty search (no responseCount) must return promptly, not
        # spin the settle loop.
        s.config = _make_config()
        mock_slskd.searches.search_text.return_value = {"id": "sid"}
        mock_slskd.searches.state.return_value = {"state": "Completed, TimedOut"}
        mock_slskd.searches.search_responses.return_value = []
        assert s.search_for_album(self._album()) is False
        # Only the initial fetch — no settle re-fetch when nothing was expected.
        assert mock_slskd.searches.search_responses.call_count == 1

    def test_overrun_stops_search_and_harvests_partial_results(self, s, mock_slskd, monkeypatch):
        # A search that overruns the poll window (popular broad query that stays
        # InProgress) is stopped to force it terminal, then its accumulated
        # responses are harvested instead of discarded.
        s.config = _make_config()
        s.allowed_filetypes = ["flac"]
        s.delete_searches = True
        mock_slskd.searches.search_text.return_value = {"id": "sid"}
        # InProgress while polling; Completed once stop() forces it terminal.
        mock_slskd.searches.state.side_effect = (
            [{"state": "InProgress"}]
            + [{"state": "Completed, Cancelled", "responseCount": 1}] * 5
        )
        harvested = [{"username": "u", "uploadSpeed": 500, "hasFreeUploadSlot": True,
                      "files": [{"filename": "remote\\dir\\song.flac"}]}]
        mock_slskd.searches.search_responses.return_value = harvested
        times = iter([0, 0, 0])  # search_start, poll/hard deadlines low; checks high
        monkeypatch.setattr(s.time, "time", lambda: next(times, 100000))
        assert s.search_for_album(self._album()) is True
        mock_slskd.searches.stop.assert_called_once_with("sid")
        assert "u" in s.search_cache[1]

    def test_overrun_with_no_responses_returns_false_and_deletes(self, s, mock_slskd, monkeypatch):
        # Overrun + nothing gathered (e.g. stuck queued) still cleans up and fails.
        s.config = _make_config()
        s.delete_searches = True
        mock_slskd.searches.search_text.return_value = {"id": "sid"}
        mock_slskd.searches.state.side_effect = (
            [{"state": "InProgress"}] + [{"state": "Completed, Cancelled"}] * 5
        )
        mock_slskd.searches.search_responses.return_value = []
        times = iter([0, 0, 0])
        monkeypatch.setattr(s.time, "time", lambda: next(times, 100000))
        assert s.search_for_album(self._album()) is False
        mock_slskd.searches.stop.assert_called_once()
        mock_slskd.searches.delete.assert_called()


# --------------------------------------------------------------------------- #
# _index_responses — upload-speed filtering is slskd's job (server-side)
# --------------------------------------------------------------------------- #
class TestIndexResponsesUploadSpeedFilter:
    def _responses(self):
        return [
            {"username": "fast", "uploadSpeed": 500, "hasFreeUploadSlot": True,
             "files": [{"filename": "remote\\dir\\song.flac"}]},
            {"username": "slow", "uploadSpeed": 50, "hasFreeUploadSlot": True,
             "files": [{"filename": "remote\\dir\\song.flac"}]},
        ]

    def test_no_client_side_prune_in_per_album_mode(self, s):
        # Upload-speed filtering is left to slskd's server-side
        # minimumPeerUploadSpeed; _index_responses never prunes on speed.
        s.config = _make_config(minimum_peer_upload_speed="100")
        s.allowed_filetypes = ["flac"]
        s.per_artist_search = None
        indexed = s._index_responses(self._responses())
        assert set(indexed.keys()) == {"fast", "slow"}

    def test_no_client_side_prune_in_per_artist_mode(self, s):
        # Per-artist mode shares the same indexer and likewise does no client-side
        # speed prune, even with a non-zero threshold set.
        s.config = _make_config(minimum_peer_upload_speed="100")
        s.allowed_filetypes = ["flac"]
        s.per_artist_search = True
        indexed = s._index_responses(self._responses())
        assert set(indexed.keys()) == {"fast", "slow"}


# --------------------------------------------------------------------------- #
# _dir_name_matches_album — per-artist broad-path directory pre-filter
# --------------------------------------------------------------------------- #
class TestDirNamePrefilter:
    def test_keeps_matching_album_folder(self, s):
        assert s._dir_name_matches_album(
            r"music\Above & Beyond - Group Therapy (2011)", "Group Therapy") is True

    def test_drops_compilation_noise(self, s):
        assert s._dir_name_matches_album(
            r"music\A State Of Trance Year Mix 2021", "Group Therapy") is False

    def test_short_title_not_pruned(self, s):
        # No significant (>= 3 char) tokens -> never prune.
        assert s._dir_name_matches_album(r"music\Whatever Folder", "U 2") is True

    def test_half_of_significant_tokens_kept(self, s):
        # 2 of 3 significant tokens present -> kept (lenient threshold).
        assert s._dir_name_matches_album(
            r"music\Group Therapy Live", "Group Therapy Sessions") is True

    def test_below_half_dropped(self, s):
        # 1 of 3 significant tokens present -> dropped.
        assert s._dir_name_matches_album(
            r"music\Group Best Of", "Group Therapy Sessions") is False


# --------------------------------------------------------------------------- #
# check_for_match — pre-filter gating
# --------------------------------------------------------------------------- #
class TestCheckForMatchPrefilter:
    def _dirs(self):
        return (r"x\Group Therapy (2011)", r"x\A State Of Trance 2021")

    def test_prefilter_skips_fetch_for_name_mismatch(self, s, monkeypatch):
        s.allowed_filetypes = ["flac"]
        s.broken_user = []
        fetched = []
        monkeypatch.setattr(s, "get_or_fetch_directory",
                            lambda u, d: (fetched.append(d), ("ok", {"files": []}))[1])
        s.check_for_match([{"title": "t"}], "flac", self._dirs(), "u",
                          "Group Therapy", prefilter_dirs=True)
        # The noise compilation folder is never fetched.
        assert fetched == [r"x\Group Therapy (2011)"]

    def test_no_prefilter_fetches_all(self, s, monkeypatch):
        # Per-album path (prefilter_dirs=False): every candidate dir is fetched,
        # exactly as before.
        s.allowed_filetypes = ["flac"]
        s.broken_user = []
        fetched = []
        monkeypatch.setattr(s, "get_or_fetch_directory",
                            lambda u, d: (fetched.append(d), ("ok", {"files": []}))[1])
        s.check_for_match([{"title": "t"}], "flac", self._dirs(), "u",
                          "Group Therapy", prefilter_dirs=False)
        assert len(fetched) == 2


# --------------------------------------------------------------------------- #
# _release_reservations
# --------------------------------------------------------------------------- #
class TestReleaseReservations:
    def test_decrements_load(self, s):
        s.user_load = {"u": 2}
        s._release_reservations(["u"])
        assert s.user_load["u"] == 1

    def test_floors_at_zero(self, s):
        s.user_load = {"u": 0}
        s._release_reservations(["u"])
        assert s.user_load["u"] == 0

    def test_empty_noop(self, s):
        s.user_load = {"u": 1}
        s._release_reservations([])
        assert s.user_load == {"u": 1}


class TestCollectCandidates:
    def _album(self):
        return {"id": 1, "title": "Album", "artistName": "Artist"}

    def test_collects_all_matching_peers(self, s, monkeypatch):
        monkeypatch.setattr(
            s, "check_for_match",
            lambda tracks, ft, file_dirs, username, *a, **k: (True, {"u": username}, "d"),
        )
        results = {"a": {"flac": ["d"]}, "b": {"flac": ["d"]}, "c": {"flac": ["d"]}}
        candidates = s._collect_candidates(self._album(), [{"title": "t"}], results, "flac", False)
        assert {c[0] for c in candidates} == {"a", "b", "c"}

    def test_skips_ineligible_before_check(self, s, monkeypatch):
        s.ignored_users = ["ign"]
        s.enable_download_blocklist = True
        s.download_blocklist = {"1|blk": {"album_id": 1, "username": "blk", "blocked_at": "x"}}
        checked = []
        monkeypatch.setattr(
            s, "check_for_match",
            lambda tracks, ft, file_dirs, username, *a, **k: checked.append(username) or (True, {}, "d"),
        )
        results = {
            "ign": {"flac": ["d"]},          # ignored
            "blk": {"flac": ["d"]},          # blocked for this album
            "nomp3": {"mp3": ["d"]},         # lacks the requested filetype
            "ok": {"flac": ["d"]},
        }
        candidates = s._collect_candidates(self._album(), [{"title": "t"}], results, "flac", False)
        assert [c[0] for c in candidates] == ["ok"]
        assert checked == ["ok"]  # only the eligible peer was ever fetched/matched

    def test_blocked_peer_skipped_only_at_threshold(self, s, monkeypatch):
        # With a per-peer threshold > 1, a peer below the threshold is still tried;
        # only once it reaches the threshold is it skipped during candidate selection.
        s.enable_download_blocklist = True
        s.max_peer_download_failures = 3
        monkeypatch.setattr(
            s, "check_for_match",
            lambda tracks, ft, file_dirs, username, *a, **k: (True, {}, "d"),
        )
        results = {"u": {"flac": ["d"]}}
        # 2 of 3 failures -> still eligible
        s.download_blocklist = {"1|u": {"album_id": 1, "username": "u", "failures": 2, "blocked_at": "x"}}
        assert [c[0] for c in s._collect_candidates(self._album(), [{"title": "t"}], results, "flac", False)] == ["u"]
        # 3 of 3 failures -> skipped
        s.download_blocklist = {"1|u": {"album_id": 1, "username": "u", "failures": 3, "blocked_at": "x"}}
        assert s._collect_candidates(self._album(), [{"title": "t"}], results, "flac", False) == []

    def test_parallel_matches_sequential_result(self, s, monkeypatch):
        monkeypatch.setattr(
            s, "check_for_match",
            lambda tracks, ft, file_dirs, username, *a, **k: (username != "miss", {}, "d"),
        )
        results = {u: {"flac": ["d"]} for u in ("a", "miss", "b", "c")}
        s.folder_fetch_workers = 1
        seq = {c[0] for c in s._collect_candidates(self._album(), [{"title": "t"}], results, "flac", False)}
        s.folder_fetch_workers = 4
        par = {c[0] for c in s._collect_candidates(self._album(), [{"title": "t"}], results, "flac", False)}
        assert seq == par == {"a", "b", "c"}

    def test_parallel_fetches_overlap(self, s, monkeypatch):
        # With folder_fetch_workers > 1 the per-peer checks run concurrently rather
        # than one slow peer stalling the rest.
        s.folder_fetch_workers = 3
        started = threading.Barrier(3, timeout=5)

        def slow_check(tracks, ft, file_dirs, username, *a, **k):
            # Every worker must reach the barrier for it to release — proves all
            # three checks were in flight at once.
            started.wait()
            return True, {}, "d"

        monkeypatch.setattr(s, "check_for_match", slow_check)
        results = {u: {"flac": ["d"]} for u in ("a", "b", "c")}
        candidates = s._collect_candidates(self._album(), [{"title": "t"}], results, "flac", False)
        assert {c[0] for c in candidates} == {"a", "b", "c"}


# --------------------------------------------------------------------------- #
# try_enqueue
# --------------------------------------------------------------------------- #
class TestTryEnqueue:
    def _album(self):
        return {"id": 1, "title": "Album", "artistName": "Artist"}

    def test_no_candidates_returns_false(self, s, monkeypatch):
        monkeypatch.setattr(s, "check_for_match", lambda *a, **k: (False, {}, ""))
        results = {"u": {"flac": ["dir"]}}
        ok, downloads = s.try_enqueue(self._album(), [{"title": "t"}], results, "flac")
        assert ok is False
        assert downloads is None

    def test_ignored_user_skipped(self, s, monkeypatch):
        s.ignored_users = ["u"]
        called = []
        monkeypatch.setattr(s, "check_for_match",
                            lambda *a, **k: called.append(1) or (True, {"files": []}, "d"))
        results = {"u": {"flac": ["dir"]}}
        ok, _ = s.try_enqueue(self._album(), [{"title": "t"}], results, "flac")
        assert ok is False
        assert called == []  # ignored user never reaches check_for_match

    def test_successful_enqueue(self, s, monkeypatch):
        directory = {"files": [{"filename": "song.flac"}]}
        monkeypatch.setattr(s, "check_for_match", lambda *a, **k: (True, directory, "remote\\dir"))
        monkeypatch.setattr(s, "download_filter", lambda ft, d: d)
        monkeypatch.setattr(s, "slskd_do_enqueue",
                            lambda username, files, file_dir, album_id=None: [{"filename": "x", "id": "1"}])
        results = {"u": {"flac": ["dir"], "hasFreeUploadSlot": True, "uploadSpeed": 100}}
        ok, downloads = s.try_enqueue(self._album(), [{"title": "t"}], results, "flac")
        assert ok is True
        assert s.user_load["u"] == 1

    def test_match_ratio_surfaced_to_match_info(self, s, monkeypatch):
        directory = {"files": [{"filename": "song.flac"}]}

        def fake_check(*a, match_out=None, **k):
            if match_out is not None:
                match_out["ratio"] = 0.77
            return True, directory, "remote\\dir"

        monkeypatch.setattr(s, "check_for_match", fake_check)
        monkeypatch.setattr(s, "download_filter", lambda ft, d: d)
        monkeypatch.setattr(s, "slskd_do_enqueue",
                            lambda username, files, file_dir, album_id=None: [{"filename": "x", "id": "1"}])
        results = {"u": {"flac": ["dir"], "hasFreeUploadSlot": True, "uploadSpeed": 100}}
        info = {}
        ok, _ = s.try_enqueue(self._album(), [{"title": "t"}], results, "flac", match_info=info)
        assert ok is True
        assert info["ratio"] == 0.77

    def test_reserved_users_surfaced_to_match_info(self, s, monkeypatch):
        # The user_load reservation is reported via match_info so find_download
        # can store it on the grab entry for later release (_release_album_load).
        directory = {"files": [{"filename": "song.flac"}]}
        monkeypatch.setattr(s, "check_for_match", lambda *a, **k: (True, directory, "remote\\dir"))
        monkeypatch.setattr(s, "download_filter", lambda ft, d: d)
        monkeypatch.setattr(s, "slskd_do_enqueue",
                            lambda username, files, file_dir, album_id=None: [{"filename": "x", "id": "1"}])
        results = {"u": {"flac": ["dir"], "hasFreeUploadSlot": True, "uploadSpeed": 100}}
        info = {}
        ok, _ = s.try_enqueue(self._album(), [{"title": "t"}], results, "flac", match_info=info)
        assert ok is True
        assert info["reserved_users"] == ["u"]

    def test_blocked_peer_skipped(self, s, monkeypatch):
        # Peer "u" is temporarily blocked for album 1 -> never even matched.
        s.enable_download_blocklist = True
        s.download_blocklist = {"1|u": {"album_id": 1, "username": "u", "blocked_at": "x"}}
        called = []
        monkeypatch.setattr(s, "check_for_match",
                            lambda *a, **k: called.append(1) or (True, {"files": []}, "d"))
        results = {"u": {"flac": ["dir"]}}
        ok, _ = s.try_enqueue(self._album(), [{"title": "t"}], results, "flac")
        assert ok is False
        assert called == []  # blocked peer never reaches check_for_match

    def test_block_for_other_album_does_not_skip(self, s, monkeypatch):
        # A block on a *different* album must not skip this peer for album 1.
        s.enable_download_blocklist = True
        s.download_blocklist = {"99|u": {"album_id": 99, "username": "u", "blocked_at": "x"}}
        directory = {"files": [{"filename": "song.flac"}]}
        monkeypatch.setattr(s, "check_for_match", lambda *a, **k: (True, directory, "remote\\dir"))
        monkeypatch.setattr(s, "download_filter", lambda ft, d: d)
        monkeypatch.setattr(s, "slskd_do_enqueue",
                            lambda username, files, file_dir, album_id=None: [{"filename": "x", "id": "1"}])
        results = {"u": {"flac": ["dir"], "hasFreeUploadSlot": True, "uploadSpeed": 100}}
        ok, _ = s.try_enqueue(self._album(), [{"title": "t"}], results, "flac")
        assert ok is True

    def test_failed_enqueue_releases_reservation(self, s, monkeypatch):
        directory = {"files": [{"filename": "song.flac"}]}
        monkeypatch.setattr(s, "check_for_match", lambda *a, **k: (True, directory, "remote\\dir"))
        monkeypatch.setattr(s, "download_filter", lambda ft, d: d)
        monkeypatch.setattr(s, "slskd_do_enqueue", lambda **k: None)
        results = {"u": {"flac": ["dir"]}}
        ok, _ = s.try_enqueue(self._album(), [{"title": "t"}], results, "flac")
        assert ok is False
        assert s.user_load.get("u", 0) == 0  # reservation released

    def test_least_loaded_user_selected_first(self, s, monkeypatch):
        directory = {"files": [{"filename": "song.flac"}]}
        monkeypatch.setattr(s, "check_for_match", lambda *a, **k: (True, directory, "d"))
        monkeypatch.setattr(s, "download_filter", lambda ft, d: d)
        chosen = []

        def fake_enqueue(username, files, file_dir, album_id=None):
            chosen.append(username)
            return [{"filename": "x", "id": "1"}]

        monkeypatch.setattr(s, "slskd_do_enqueue", fake_enqueue)
        s.user_load = {"busy": 5, "free": 0}
        results = {
            "busy": {"flac": ["d"]},
            "free": {"flac": ["d"]},
        }
        ok, _ = s.try_enqueue(self._album(), [{"title": "t"}], results, "flac")
        assert ok is True
        assert chosen[0] == "free"

    def test_filetype_not_in_results_skipped(self, s, monkeypatch):
        monkeypatch.setattr(s, "check_for_match", lambda *a, **k: (True, {}, "d"))
        results = {"u": {"mp3": ["d"]}}  # no flac key
        ok, _ = s.try_enqueue(self._album(), [{"title": "t"}], results, "flac")
        assert ok is False

    def test_enqueue_does_not_mutate_source_directory(self, s, monkeypatch):
        # check_for_match may hand back the folder_cache's own directory
        # object; the remote-path prefixing must happen on copies or repeat
        # enqueues from the cache would double-prefix filenames.
        directory = {"files": [{"filename": "song.flac"}]}
        monkeypatch.setattr(s, "check_for_match", lambda *a, **k: (True, directory, "remote\\dir"))
        sent = {}

        def fake_enqueue(username, files, file_dir, album_id=None):
            sent["files"] = files
            return [{"filename": files[0]["filename"], "id": "1"}]

        monkeypatch.setattr(s, "slskd_do_enqueue", fake_enqueue)
        results = {"u": {"flac": ["dir"]}}
        ok, _ = s.try_enqueue(self._album(), [{"title": "t"}], results, "flac")
        assert ok is True
        # Enqueued with the full remote path...
        assert sent["files"][0]["filename"] == "remote\\dir\\song.flac"
        # ...while the source directory object is untouched.
        assert directory["files"][0]["filename"] == "song.flac"


# --------------------------------------------------------------------------- #
# try_multi_enqueue
# --------------------------------------------------------------------------- #
class TestTryMultiEnqueue:
    def _album(self):
        return {
            "id": 1, "title": "Album", "artistName": "Artist",
            "media": [
                {"mediumNumber": 1, "tracks": [{"title": "d1t1"}]},
                {"mediumNumber": 2, "tracks": [{"title": "d2t1"}]},
            ],
        }

    def test_all_disks_enqueued(self, s, monkeypatch):
        directory = {"files": [{"filename": "song.flac"}]}
        # Each disk matches its OWN remote folder, as a real multi-disc release does.
        dirs = iter(["d1", "d2"])
        monkeypatch.setattr(s, "check_for_match",
                            lambda *a, **k: (True, directory, next(dirs)))
        monkeypatch.setattr(s, "download_filter", lambda ft, d: d)
        monkeypatch.setattr(s, "slskd_do_enqueue",
                            lambda username, files, file_dir, album_id=None: [{"filename": "x", "id": "1"}])
        results = {"u": {"flac": ["d1", "d2"]}}
        ok, downloads = s.try_multi_enqueue(self._album(), results, "flac")
        assert ok is True
        # Each download tagged with disk number/count.
        assert all("disk_no" in d for d in downloads)

    def test_disk_cannot_claim_another_disks_source(self, s, monkeypatch):
        # Each disk picks its peer folder independently. When two disks resolve to the
        # SAME (user, folder) the same physical files are enqueued twice and staged as
        # "Disk 1 - x.flac" AND "Disk 2 - x.flac" -- surplus files that park the album.
        # With no alternative candidate the album must fail, not double-enqueue.
        directory = {"files": [{"filename": "song.flac"}]}
        monkeypatch.setattr(s, "check_for_match", lambda *a, **k: (True, directory, "d"))
        monkeypatch.setattr(s, "download_filter", lambda ft, d: d)
        enqueued = []
        monkeypatch.setattr(s, "slskd_do_enqueue",
                            lambda username, files, file_dir, album_id=None: enqueued.append((username, file_dir))
                            or [{"filename": "x", "id": "1"}])
        results = {"u": {"flac": ["d"]}}
        ok, _ = s.try_multi_enqueue(self._album(), results, "flac")
        assert ok is False
        assert enqueued == []

    def test_disk_falls_back_to_unclaimed_candidate(self, s, monkeypatch):
        # Disk 1 claims (u1, d); disk 2 must take the next candidate rather than
        # re-claiming it, even though u1 would otherwise sort first.
        directory = {"files": [{"filename": "song.flac"}]}

        def fake_check(tracks, ft, file_dirs, username, title, *a, **k):
            return True, directory, "d" if username == "u1" else "e"

        monkeypatch.setattr(s, "check_for_match", fake_check)
        monkeypatch.setattr(s, "download_filter", lambda ft, d: d)
        enqueued = []
        monkeypatch.setattr(s, "slskd_do_enqueue",
                            lambda username, files, file_dir, album_id=None: enqueued.append((username, file_dir))
                            or [{"filename": "x", "id": "1"}])
        results = {
            "u1": {"flac": ["d"], "hasFreeUploadSlot": True, "uploadSpeed": 999},
            "u2": {"flac": ["e"], "hasFreeUploadSlot": True, "uploadSpeed": 1},
        }
        ok, _ = s.try_multi_enqueue(self._album(), results, "flac")
        assert ok is True
        assert sorted(enqueued) == [("u1", "d"), ("u2", "e")]

    def test_match_ratio_averaged_across_disks(self, s, monkeypatch):
        directory = {"files": [{"filename": "song.flac"}]}
        # One candidate per disk, with ratios 0.8 then 0.6 -> album ratio 0.7.
        ratios = iter([0.8, 0.6])

        dirs = iter(["d1", "d2"])

        def fake_check(*a, match_out=None, **k):
            if match_out is not None:
                match_out["ratio"] = next(ratios)
            return True, directory, next(dirs)

        monkeypatch.setattr(s, "check_for_match", fake_check)
        monkeypatch.setattr(s, "download_filter", lambda ft, d: d)
        monkeypatch.setattr(s, "slskd_do_enqueue",
                            lambda username, files, file_dir, album_id=None: [{"filename": "x", "id": "1"}])
        results = {"u": {"flac": ["d1", "d2"], "hasFreeUploadSlot": True, "uploadSpeed": 100}}
        info = {}
        ok, _ = s.try_multi_enqueue(self._album(), results, "flac", match_info=info)
        assert ok is True
        assert info["ratio"] == pytest.approx(0.7)

    def test_match_ratio_weighted_by_track_count(self, s, monkeypatch):
        # Disks have unequal track counts, so the album ratio must be weighted by
        # tracks, not a flat mean: a short bonus disc shouldn't swing it equally.
        album = {
            "id": 1, "title": "Album", "artistName": "Artist",
            "media": [
                {"mediumNumber": 1, "tracks": [{"title": "a"}, {"title": "b"}]},  # 2 trk
                {"mediumNumber": 2, "tracks": [{"title": "c"}]},                  # 1 trk
            ],
        }
        directory = {"files": [{"filename": "song.flac"}]}
        ratios = iter([0.9, 0.6])  # disk1 (2 trk) -> 0.9, disk2 (1 trk) -> 0.6
        dirs = iter(["d1", "d2"])

        def fake_check(*a, match_out=None, **k):
            if match_out is not None:
                match_out["ratio"] = next(ratios)
            return True, directory, next(dirs)

        monkeypatch.setattr(s, "check_for_match", fake_check)
        monkeypatch.setattr(s, "download_filter", lambda ft, d: d)
        monkeypatch.setattr(s, "slskd_do_enqueue",
                            lambda username, files, file_dir, album_id=None: [{"filename": "x", "id": "1"}])
        results = {"u": {"flac": ["d1", "d2"], "hasFreeUploadSlot": True, "uploadSpeed": 100}}
        info = {}
        ok, _ = s.try_multi_enqueue(album, results, "flac", match_info=info)
        assert ok is True
        # (0.9*2 + 0.6*1) / 3 = 0.8, not the flat-mean 0.75.
        assert info["ratio"] == pytest.approx(0.8)

    def test_reserved_users_one_per_disk(self, s, monkeypatch):
        # One user_load reservation per disk (a peer serving both disks -- from two
        # different folders -- appears twice), mirroring the per-disk increments, so
        # release is symmetric.
        directory = {"files": [{"filename": "song.flac"}]}
        dirs = iter(["d1", "d2"])
        monkeypatch.setattr(s, "check_for_match",
                            lambda *a, **k: (True, directory, next(dirs)))
        monkeypatch.setattr(s, "download_filter", lambda ft, d: d)
        monkeypatch.setattr(s, "slskd_do_enqueue",
                            lambda username, files, file_dir, album_id=None: [{"filename": "x", "id": "1"}])
        results = {"u": {"flac": ["d1", "d2"], "hasFreeUploadSlot": True, "uploadSpeed": 100}}
        info = {}
        ok, _ = s.try_multi_enqueue(self._album(), results, "flac", match_info=info)
        assert ok is True
        assert info["reserved_users"] == ["u", "u"]
        assert s.user_load["u"] == 2

    def test_disk_without_candidate_fails(self, s, monkeypatch):
        # No candidate for any disk.
        monkeypatch.setattr(s, "check_for_match", lambda *a, **k: (False, {}, ""))
        results = {"u": {"flac": ["d"]}}
        ok, downloads = s.try_multi_enqueue(self._album(), results, "flac")
        assert ok is False
        assert downloads is None

    def test_enqueue_failure_rolls_back(self, s, monkeypatch):
        directory = {"files": [{"filename": "song.flac"}]}
        dirs = iter(["d1", "d2"])
        monkeypatch.setattr(s, "check_for_match",
                            lambda *a, **k: (True, directory, next(dirs)))
        monkeypatch.setattr(s, "download_filter", lambda ft, d: d)
        cancel_called = []
        monkeypatch.setattr(s, "cancel_and_delete", lambda files: cancel_called.append(files))

        # First disk enqueues, second fails -> rollback.
        calls = {"n": 0}

        def fake_enqueue(username, files, file_dir, album_id=None):
            calls["n"] += 1
            return [{"filename": "x", "id": "1"}] if calls["n"] == 1 else None

        monkeypatch.setattr(s, "slskd_do_enqueue", fake_enqueue)
        results = {"u": {"flac": ["d1", "d2"]}}
        ok, _ = s.try_multi_enqueue(self._album(), results, "flac")
        assert ok is False
        assert cancel_called  # rolled back the first disk's download
        assert s.user_load.get("u", 0) == 0  # reservations released

    def test_enqueue_exception_rolls_back(self, s, monkeypatch):
        directory = {"files": [{"filename": "song.flac"}]}
        monkeypatch.setattr(s, "check_for_match", lambda *a, **k: (True, directory, "d"))
        monkeypatch.setattr(s, "download_filter", lambda ft, d: d)
        cancel_called = []
        monkeypatch.setattr(s, "cancel_and_delete", lambda files: cancel_called.append(files))

        calls = {"n": 0}
        dirs = iter(["d1", "d2"])
        monkeypatch.setattr(s, "check_for_match",
                            lambda *a, **k: (True, directory, next(dirs)))

        def fake_enqueue(username, files, file_dir, album_id=None):
            calls["n"] += 1
            if calls["n"] == 1:
                return [{"filename": "x", "id": "1"}]
            raise Exception("network blip")

        monkeypatch.setattr(s, "slskd_do_enqueue", fake_enqueue)
        results = {"u": {"flac": ["d1", "d2"]}}
        ok, _ = s.try_multi_enqueue(self._album(), results, "flac")
        assert ok is False
        assert cancel_called
        assert s.user_load.get("u", 0) == 0


# --------------------------------------------------------------------------- #
# find_download
# --------------------------------------------------------------------------- #
class TestFindDownload:
    def _album(self, media=None):
        return {
            "id": 1, "title": "Album", "artistName": "Artist",
            "releaseDate": "2020-01-01",
            "media": media or [{"mediumNumber": 1, "tracks": [{"title": "t1"}]}],
        }

    def test_single_album_success(self, s, monkeypatch):
        s.allowed_filetypes = ["flac"]
        s.search_cache = {1: {"u": {"flac": ["d"]}}}
        monkeypatch.setattr(s, "try_enqueue",
                            lambda *a, **k: (True, [{"filename": "x"}]))
        grab = {}
        assert s.find_download(self._album(), grab) is True
        assert grab[1]["title"] == "Album"
        assert grab[1]["year"] == "2020"

    def test_records_track_count_and_match_ratio(self, s, monkeypatch):
        s.allowed_filetypes = ["flac"]
        s.search_cache = {1: {"u": {"flac": ["d"]}}}

        def fake_enqueue(album, all_tracks, results, ft, prefilter=False, match_info=None):
            if match_info is not None:
                match_info["ratio"] = 0.91
            return True, [{"f": 1}]

        monkeypatch.setattr(s, "try_enqueue", fake_enqueue)
        media = [
            {"mediumNumber": 1, "tracks": [{"title": "t1"}, {"title": "t2"}]},
            {"mediumNumber": 2, "tracks": [{"title": "t3"}]},
        ]
        grab = {}
        assert s.find_download(self._album(media), grab) is True
        assert grab[1]["track_count"] == 3
        assert grab[1]["match_ratio"] == 0.91

    def test_match_ratio_none_when_unavailable(self, s, monkeypatch):
        # try_enqueue that doesn't populate match_info leaves match_ratio None.
        s.allowed_filetypes = ["flac"]
        s.search_cache = {1: {"u": {"flac": ["d"]}}}
        monkeypatch.setattr(s, "try_enqueue", lambda *a, **k: (True, [{"f": 1}]))
        grab = {}
        s.find_download(self._album(), grab)
        assert grab[1]["track_count"] == 1
        assert grab[1]["match_ratio"] is None

    def test_grab_entry_carries_reserved_users(self, s, monkeypatch):
        # The batch grab entry stores the enqueue-time reservation so
        # _release_album_load can decrement user_load when the album leaves the
        # grab list (a long-lived daemon on the batch path leaks load otherwise).
        s.allowed_filetypes = ["flac"]
        s.search_cache = {1: {"u": {"flac": ["d"]}}}

        def fake_enqueue(album, all_tracks, results, ft, prefilter=False, match_info=None):
            if match_info is not None:
                match_info["reserved_users"] = ["u"]
            return True, [{"f": 1}]

        monkeypatch.setattr(s, "try_enqueue", fake_enqueue)
        grab = {}
        assert s.find_download(self._album(), grab) is True
        assert grab[1]["reserved_users"] == ["u"]

    def _album_outcomes(self, s):
        import sqlite3
        conn = sqlite3.connect(s.stats_db_path)
        try:
            return [r[0] for r in conn.execute("SELECT outcome FROM albums")]
        finally:
            conn.close()

    def test_no_match_recorded_once_by_default(self, s, monkeypatch):
        s.allowed_filetypes = ["flac"]
        s.search_cache = {1: {"u": {"flac": ["d"]}}}
        monkeypatch.setattr(s, "try_enqueue", lambda *a, **k: (False, None))
        monkeypatch.setattr(s, "account_failed_album", lambda album: None)
        s.stats_recorder = s.create_stats_recorder(s.stats_db_path)
        s.stats_start_run()
        assert s.find_download(self._album(), {}) is False
        s.stats_finish_run()
        s.stats_close()
        assert self._album_outcomes(s) == ["no_match"]

    def test_no_match_accounts_failure_immediately(self, s, monkeypatch):
        # A no-match must be accounted to the search denylist right here in the
        # search worker (restart-safe), not deferred to end-of-cycle. Verifies
        # account_failed_album is invoked for the missed album.
        s.allowed_filetypes = ["flac"]
        s.search_cache = {1: {"u": {"flac": ["d"]}}}
        monkeypatch.setattr(s, "try_enqueue", lambda *a, **k: (False, None))
        accounted = []
        monkeypatch.setattr(s, "account_failed_album", lambda album: accounted.append(album["id"]))
        assert s.find_download(self._album(), {}) is False
        assert accounted == [1]

    def test_no_match_suppressed_on_broad_pass(self, s, monkeypatch):
        # The per-artist broad pass passes record_outcome=False: a broad miss must
        # not emit a no_match row (the per-album fallback records the real outcome),
        # otherwise the album is double-counted.
        s.allowed_filetypes = ["flac"]
        monkeypatch.setattr(s, "try_enqueue", lambda *a, **k: (False, None))
        s.stats_recorder = s.create_stats_recorder(s.stats_db_path)
        s.stats_start_run()
        shared_results = {"u": {"flac": ["d"]}}
        assert s.find_download(self._album(), {}, shared_results, record_outcome=False) is False
        s.stats_finish_run()
        s.stats_close()
        assert self._album_outcomes(s) == []

    def test_no_match_on_broad_pass_does_not_account(self, s, monkeypatch):
        # The broad pass (record_outcome=False) must not account the miss either —
        # the per-album fallback records the real outcome, so accounting here would
        # double-count and prematurely denylist an album still about to be searched.
        s.allowed_filetypes = ["flac"]
        monkeypatch.setattr(s, "try_enqueue", lambda *a, **k: (False, None))
        accounted = []
        monkeypatch.setattr(s, "account_failed_album", lambda album: accounted.append(album["id"]))
        shared_results = {"u": {"flac": ["d"]}}
        assert s.find_download(self._album(), {}, shared_results, record_outcome=False) is False
        assert accounted == []

    def test_falls_back_to_multi_for_multi_disk(self, s, monkeypatch):
        s.allowed_filetypes = ["flac"]
        s.search_cache = {1: {"u": {"flac": ["d"]}}}
        media = [
            {"mediumNumber": 1, "tracks": [{"title": "a"}]},
            {"mediumNumber": 2, "tracks": [{"title": "b"}]},
        ]
        monkeypatch.setattr(s, "try_enqueue", lambda *a, **k: (False, None))
        multi_called = []
        monkeypatch.setattr(s, "try_multi_enqueue",
                            lambda *a, **k: multi_called.append(1) or (True, [{"f": 1}]))
        grab = {}
        assert s.find_download(self._album(media), grab) is True
        assert multi_called

    def test_no_match_returns_false(self, s, monkeypatch):
        s.allowed_filetypes = ["flac"]
        s.search_cache = {1: {"u": {"flac": ["d"]}}}
        monkeypatch.setattr(s, "try_enqueue", lambda *a, **k: (False, None))
        monkeypatch.setattr(s, "account_failed_album", lambda album: None)
        assert s.find_download(self._album(), {}) is False

    def test_missing_releasedate_yields_empty_year(self, s, monkeypatch):
        s.allowed_filetypes = ["flac"]
        s.search_cache = {1: {"u": {"flac": ["d"]}}}
        monkeypatch.setattr(s, "try_enqueue", lambda *a, **k: (True, [{"f": 1}]))
        album = self._album()
        del album["releaseDate"]
        grab = {}
        s.find_download(album, grab)
        assert grab[1]["year"] == ""

    def test_null_releasedate_yields_empty_year(self, s, monkeypatch):
        s.allowed_filetypes = ["flac"]
        s.search_cache = {1: {"u": {"flac": ["d"]}}}
        monkeypatch.setattr(s, "try_enqueue", lambda *a, **k: (True, [{"f": 1}]))
        album = self._album()
        album["releaseDate"] = None
        grab = {}
        s.find_download(album, grab)
        assert grab[1]["year"] == ""


# --------------------------------------------------------------------------- #
# search_and_queue
# --------------------------------------------------------------------------- #
class TestSearchAndQueue:
    def _album(self, aid):
        return {"id": aid, "title": f"T{aid}", "artistName": "A"}

    def test_sequential_success(self, s, monkeypatch):
        s.search_workers = 1
        monkeypatch.setattr(s, "search_for_album", lambda a: True)
        monkeypatch.setattr(s, "find_download",
                            lambda a, grab: grab.update({a["id"]: {"x": 1}}) or True)
        grab, failed_search, failed_grab = s.search_and_queue([self._album(1)])
        assert 1 in grab
        assert failed_search == []
        assert failed_grab == []

    def test_sequential_search_failure(self, s, monkeypatch):
        s.search_workers = 1
        monkeypatch.setattr(s, "search_for_album", lambda a: False)
        monkeypatch.setattr(s, "handle_search_failure", lambda a: None)
        grab, failed_search, failed_grab = s.search_and_queue([self._album(1)])
        assert len(failed_search) == 1

    def test_sequential_grab_failure(self, s, monkeypatch):
        s.search_workers = 1
        monkeypatch.setattr(s, "search_for_album", lambda a: True)
        monkeypatch.setattr(s, "find_download", lambda a, grab: False)
        grab, failed_search, failed_grab = s.search_and_queue([self._album(1)])
        assert len(failed_grab) == 1

    def test_parallel_path(self, s, monkeypatch):
        s.search_workers = 3
        monkeypatch.setattr(s, "search_for_album", lambda a: a["id"] != 2)
        monkeypatch.setattr(s, "handle_search_failure", lambda a: None)
        monkeypatch.setattr(s, "find_download",
                            lambda a, grab: grab.update({a["id"]: {"x": 1}}) or True)
        albums = [self._album(1), self._album(2), self._album(3)]
        grab, failed_search, failed_grab = s.search_and_queue(albums)
        assert set(grab.keys()) == {1, 3}
        assert [a["id"] for a in failed_search] == [2]

    def test_parallel_worker_crash_recorded_as_failed_grab(self, s, monkeypatch):
        s.search_workers = 2

        def boom(a):
            raise RuntimeError("crash")

        monkeypatch.setattr(s, "search_for_album", boom)
        grab, failed_search, failed_grab = s.search_and_queue([self._album(1)])
        assert len(failed_grab) == 1


# --------------------------------------------------------------------------- #
# search_and_queue — per-artist (hybrid) mode
# --------------------------------------------------------------------------- #
class TestSearchAndQueuePerArtist:
    def _album(self, aid, artist="A"):
        return {"id": aid, "title": f"T{aid}", "artistName": artist}

    @pytest.fixture(autouse=True)
    def _enable_per_artist(self, s):
        # The per-artist globals aren't in conftest defaults; set sane values.
        s.per_artist_search = True
        s.artist_search_min_albums = 3
        s.artist_search_response_limit = 250
        s.artist_search_file_limit = 50000
        s.artist_search_timeout = 60000
        s.artist_search_min_response_file_count = 1
        s.broad_search_concurrency = 2
        yield
        s.per_artist_search = None

    def test_eligible_artist_runs_one_broad_search(self, s, monkeypatch):
        s.search_workers = 1
        artist_calls = []
        monkeypatch.setattr(s, "search_for_artist",
                            lambda name: artist_calls.append(name) or {"u": {"flac": ["d"]}})
        # Every album matches against the shared broad result set.
        monkeypatch.setattr(s, "find_download",
                            lambda a, grab, results=None, record_outcome=True: grab.update({a["id"]: {"x": 1}}) or True)
        per_album = []
        monkeypatch.setattr(s, "search_for_album", lambda a: per_album.append(a["id"]) or True)
        albums = [self._album(1), self._album(2), self._album(3)]
        grab, fs, fg = s.search_and_queue(albums)
        assert artist_calls == ["A"]          # exactly one broad search
        assert per_album == []                # no per-album searches on broad hits
        assert set(grab.keys()) == {1, 2, 3}
        assert fs == [] and fg == []

    def test_small_group_skips_broad_and_uses_per_album(self, s, monkeypatch):
        s.search_workers = 1
        artist_calls = []
        monkeypatch.setattr(s, "search_for_artist", lambda name: artist_calls.append(name) or None)
        monkeypatch.setattr(s, "search_for_album", lambda a: True)
        monkeypatch.setattr(s, "find_download",
                            lambda a, grab, results=None, record_outcome=True: grab.update({a["id"]: {"x": 1}}) or True)
        # Only 2 albums for artist B -> below the default min of 3.
        albums = [self._album(1, "B"), self._album(2, "B")]
        grab, fs, fg = s.search_and_queue(albums)
        assert artist_calls == []             # no broad search for a small group
        assert set(grab.keys()) == {1, 2}

    def test_broad_miss_falls_back_to_per_album(self, s, monkeypatch):
        s.search_workers = 1
        shared = {"u": {"flac": ["d"]}}
        monkeypatch.setattr(s, "search_for_artist", lambda name: shared)
        # Album 1 matches in the broad set; 2 and 3 miss the broad set.
        def fake_find(a, grab, results=None, record_outcome=True):
            if results is shared and a["id"] == 1:
                grab[a["id"]] = {"x": 1}
                return True
            return False
        monkeypatch.setattr(s, "find_download", fake_find)
        per_album = []
        monkeypatch.setattr(s, "search_for_album", lambda a: per_album.append(a["id"]) or False)
        monkeypatch.setattr(s, "handle_search_failure", lambda a: None)
        albums = [self._album(1), self._album(2), self._album(3)]
        grab, fs, fg = s.search_and_queue(albums)
        assert set(grab.keys()) == {1}
        # Only the broad misses fell back to a per-album search.
        assert sorted(per_album) == [2, 3]
        assert sorted(a["id"] for a in fs) == [2, 3]

    def test_capture_summary_logged(self, s, monkeypatch, caplog):
        # Albums 1-3 hit the broad set; album 4 misses but per-album recovers it.
        s.search_workers = 1
        shared = {"u": {"flac": ["d"]}}
        monkeypatch.setattr(s, "search_for_artist", lambda name: shared)

        def fake_find(a, grab, results=None, record_outcome=True):
            if a["id"] in (1, 2, 3) and results is shared:
                grab[a["id"]] = {"x": 1}
                return True
            if a["id"] == 4 and results is None:  # per-album fallback finds it
                grab[a["id"]] = {"x": 1}
                return True
            return False
        monkeypatch.setattr(s, "find_download", fake_find)
        monkeypatch.setattr(s, "search_for_album", lambda a: True)
        monkeypatch.setattr(s, "handle_search_failure", lambda a: None)
        albums = [self._album(i) for i in (1, 2, 3, 4)]
        with caplog.at_level("INFO"):
            s.search_and_queue(albums)
        text = caplog.text
        # 3 of 4 broad-eligible albums matched the single broad search.
        assert "3/4 broad-eligible album(s) matched the broad search (75.0%)" in text
        assert "1 fell back to per-album (1 then found, 0 not found)" in text
        # 1 broad + 1 per-album = 2 searches vs 4 albums => 2 saved.
        assert "saved 2 search(es)" in text

    def test_no_capture_summary_when_no_broad_eligible(self, s, monkeypatch, caplog):
        # All artists below the broad threshold -> no capture summary at all.
        s.search_workers = 1
        monkeypatch.setattr(s, "search_for_artist", lambda name: None)
        monkeypatch.setattr(s, "search_for_album", lambda a: True)
        monkeypatch.setattr(s, "find_download",
                            lambda a, grab, results=None, record_outcome=True: grab.update({a["id"]: {"x": 1}}) or True)
        with caplog.at_level("INFO"):
            s.search_and_queue([self._album(1, "B"), self._album(2, "B")])
        assert "Per-artist capture" not in caplog.text

    def test_broad_search_crash_treated_as_miss_sequential(self, s, monkeypatch):
        s.search_workers = 1

        def boom(name):
            raise RuntimeError("broad crash")

        monkeypatch.setattr(s, "search_for_artist", boom)
        per_album = []
        monkeypatch.setattr(s, "search_for_album",
                            lambda a: per_album.append(a["id"]) or True)
        monkeypatch.setattr(s, "find_download",
                            lambda a, grab, results=None, record_outcome=True: grab.update({a["id"]: {"x": 1}}) or True)
        albums = [self._album(1), self._album(2), self._album(3)]
        # Must not raise; all albums fall back to per-album.
        grab, fs, fg = s.search_and_queue(albums)
        assert sorted(per_album) == [1, 2, 3]
        assert set(grab.keys()) == {1, 2, 3}

    def test_parallel_per_artist_mixed_groups(self, s, monkeypatch):
        s.search_workers = 4
        shared = {"u": {"flac": ["d"]}}
        monkeypatch.setattr(s, "search_for_artist",
                            lambda name: shared if name == "A" else None)
        def fake_find(a, grab, results=None, record_outcome=True):
            # Broad hit only for album 1 of artist A.
            if results is shared and a["id"] == 1:
                grab[a["id"]] = {"x": 1}
                return True
            return False
        monkeypatch.setattr(s, "find_download", fake_find)
        # Per-album fallback succeeds for everything else.
        monkeypatch.setattr(s, "search_for_album", lambda a: True)
        def fallback_find(a, grab, results=None):
            grab[a["id"]] = {"x": 1}
            return True
        # find_download is shared; distinguish broad vs per-album by `results`.
        def find_router(a, grab, results=None, record_outcome=True):
            if results is None:
                return fallback_find(a, grab)
            return fake_find(a, grab, results)
        monkeypatch.setattr(s, "find_download", find_router)
        monkeypatch.setattr(s, "handle_search_failure", lambda a: None)
        albums = [
            self._album(1, "A"), self._album(2, "A"), self._album(3, "A"),  # broad eligible
            self._album(4, "B"), self._album(5, "B"),                       # direct
        ]
        grab, fs, fg = s.search_and_queue(albums)
        assert set(grab.keys()) == {1, 2, 3, 4, 5}
        assert fs == [] and fg == []

    def test_broad_concurrency_clamped_to_search_workers(self, s, monkeypatch):
        # broad_search_concurrency must never run more concurrent broad searches
        # than search_workers, otherwise the documented memory bound (one wave of
        # raw payloads, sized by the worker budget) is exceeded.
        import threading
        s.search_workers = 2
        s.broad_search_concurrency = 8  # intentionally larger than search_workers
        s.artist_search_min_albums = 2

        in_flight = 0
        peak = 0
        lock = threading.Lock()
        hold = threading.Event()  # released once peak has been observed

        def fake_search_for_artist(name):
            nonlocal in_flight, peak
            with lock:
                in_flight += 1
                peak = max(peak, in_flight)
            # Block so concurrent broad searches in the same wave actually overlap
            # (time.sleep is a no-op under conftest). Released after a short wait so
            # the test never hangs; the wait is long enough for a full wave to
            # accumulate in_flight.
            hold.wait(timeout=0.2)
            with lock:
                in_flight -= 1
            return None  # treat as miss; albums fall back

        monkeypatch.setattr(s, "search_for_artist", fake_search_for_artist)
        monkeypatch.setattr(s, "search_for_album", lambda a: True)
        monkeypatch.setattr(s, "find_download",
                            lambda a, grab, results=None, record_outcome=True: grab.update({a["id"]: {"x": 1}}) or True)
        monkeypatch.setattr(s, "handle_search_failure", lambda a: None)
        # Four broad-eligible artists, each with 2 albums.
        albums = []
        aid = 0
        for artist in ("A", "B", "C", "D"):
            for _ in range(2):
                aid += 1
                albums.append(self._album(aid, artist))
        grab, fs, fg = s.search_and_queue(albums)
        assert peak <= 2  # never exceeded the search_workers budget
        assert len(grab) == 8


# --------------------------------------------------------------------------- #
# _match_album — the match half of the Phase 1 match/enqueue split
# --------------------------------------------------------------------------- #
class TestMatchAlbum:
    def _album(self, media=None):
        return {
            "id": 1, "title": "Album", "artistName": "Artist",
            "releaseDate": "2020-01-01",
            "media": media or [{"mediumNumber": 1, "tracks": [{"title": "t1"}]}],
        }

    def test_returns_plan_and_enriches_candidates_without_enqueue(self, s, mock_slskd, monkeypatch):
        s.allowed_filetypes = ["flac"]
        s.search_cache = {1: {"u": {"flac": ["d"], "uploadSpeed": 200, "hasFreeUploadSlot": True}}}
        monkeypatch.setattr(s, "_collect_candidates",
                            lambda album, tracks, results, ft, pf: [("u", {"files": []}, "d", 0.9)])
        plan = s._match_album(self._album())
        assert plan is not None
        assert plan["album_id"] == 1 and plan["track_count"] == 1
        ft_plan = plan["filetypes"][0]
        assert ft_plan["filetype"] == "flac"
        # Candidate enriched with uploadSpeed / hasFreeUploadSlot from results.
        cand = ft_plan["single"][0]
        assert cand[0] == "u" and cand[4] == 200 and cand[5] is True
        # Matching must not enqueue anything.
        mock_slskd.transfers.enqueue.assert_not_called()

    def test_none_when_no_candidates_accounts_miss(self, s, monkeypatch):
        s.allowed_filetypes = ["flac"]
        s.search_cache = {1: {}}
        monkeypatch.setattr(s, "_collect_candidates", lambda *a, **k: [])
        accounted = []
        monkeypatch.setattr(s, "account_failed_album", lambda album: accounted.append(album["id"]))
        assert s._match_album(self._album()) is None
        assert accounted == [1]

    def test_broad_pass_does_not_account(self, s, monkeypatch):
        # record_outcome=False (broad per-artist pass): a miss must not account.
        s.allowed_filetypes = ["flac"]
        monkeypatch.setattr(s, "_collect_candidates", lambda *a, **k: [])
        accounted = []
        monkeypatch.setattr(s, "account_failed_album", lambda album: accounted.append(1))
        shared = {"u": {"flac": ["d"]}}
        assert s._match_album(self._album(), shared, record_outcome=False) is None
        assert accounted == []

    def test_multi_disk_requires_candidate_for_every_disk(self, s, monkeypatch):
        s.allowed_filetypes = ["flac"]
        media = [
            {"mediumNumber": 1, "tracks": [{"title": "a"}]},
            {"mediumNumber": 2, "tracks": [{"title": "b"}]},
        ]
        s.search_cache = {1: {"u": {"flac": ["d"], "uploadSpeed": 0, "hasFreeUploadSlot": False}}}
        monkeypatch.setattr(s, "account_failed_album", lambda album: None)

        def collect(album, tracks, results, ft, pf):
            # Single (all tracks) and disk 2 find nothing; only disk 1 matches.
            if tracks == media[0]["tracks"]:
                return [("u", {"files": []}, "d", None)]
            return []

        monkeypatch.setattr(s, "_collect_candidates", collect)
        # Disk 2 has no candidate -> multi unusable, single empty -> no plan.
        assert s._match_album(self._album(media)) is None

    def test_multi_disk_plan_built_when_all_disks_match(self, s, monkeypatch):
        s.allowed_filetypes = ["flac"]
        media = [
            {"mediumNumber": 1, "tracks": [{"title": "a"}]},
            {"mediumNumber": 2, "tracks": [{"title": "b"}]},
        ]
        s.search_cache = {1: {"u": {"flac": ["d"], "uploadSpeed": 50, "hasFreeUploadSlot": False}}}

        def collect(album, tracks, results, ft, pf):
            if tracks == media[0]["tracks"] or tracks == media[1]["tracks"]:
                return [("u", {"files": []}, "d", None)]
            return []  # the flattened single path finds nothing

        monkeypatch.setattr(s, "_collect_candidates", collect)
        plan = s._match_album(self._album(media))
        assert plan is not None
        disks = plan["filetypes"][0]["multi"]
        assert [d["disk_no"] for d in disks] == [1, 2]
        assert all(d["disk_count"] == 2 for d in disks)


# --------------------------------------------------------------------------- #
# enqueue_plan — the enqueue half of the Phase 1 match/enqueue split
# --------------------------------------------------------------------------- #
class TestEnqueuePlan:
    def _plan(self, single=None, multi=None, filetypes=None):
        album = {"id": 1, "title": "Album", "artistName": "Artist", "releaseDate": "2020-01-01"}
        if filetypes is None:
            filetypes = [{"filetype": "flac", "single": single or [], "multi": multi}]
        return {"album": album, "album_id": 1, "track_count": 1, "filetypes": filetypes}

    def test_success_builds_grab_entry_with_reserved_users(self, s, monkeypatch):
        monkeypatch.setattr(s, "download_filter", lambda ft, d: d)
        monkeypatch.setattr(s, "slskd_do_enqueue",
                            lambda username, files, file_dir, album_id=None: [{"filename": "x", "id": "1"}])
        cand = ("u", {"files": [{"filename": "song.flac"}]}, "remote\\dir", 0.9, 100, True)
        grab, failed = {}, []
        assert s.enqueue_plan(self._plan(single=[cand]), grab, failed) is True
        e = grab[1]
        assert e["filetype"] == "flac" and e["year"] == "2020"
        assert e["reserved_users"] == ["u"] and e["match_ratio"] == 0.9
        assert e["track_count"] == 1 and e["admit_retries"] == 0
        assert e["album"]["id"] == 1
        assert s.user_load["u"] == 1
        assert failed == []

    def test_a_failed_journal_save_does_not_undo_the_admit(self, s, monkeypatch):
        """By the time the journal is written the album IS admitted: slskd holds
        live transfers and the entry is in grab_list. A raise out of that save
        used to propagate to _admit_one, which read it as a worker crash --
        and _record_admit_outcome accounts a crash as a miss, so the album was
        un-wanted and denylisted while it downloaded (Young Dolph - Bulletproof,
        downloader3, 2026-09-24). Its import was then refused for want of a claim
        and only the reaper's salvage pass ever imported it."""
        monkeypatch.setattr(s, "download_filter", lambda ft, d: d)
        monkeypatch.setattr(s, "slskd_do_enqueue",
                            lambda username, files, file_dir, album_id=None: [{"filename": "x", "id": "1"}])
        accounted = []
        monkeypatch.setattr(s, "account_failed_album", lambda album: accounted.append(album["id"]))

        def save_fails(path, grab_list):
            raise RuntimeError("dictionary changed size during iteration")
        monkeypatch.setattr(s, "save_grab_list_locked", save_fails)
        cand = ("u", {"files": [{"filename": "song.flac"}]}, "remote\\dir", 0.9, 100, True)
        grab, failed = {}, []
        assert s.enqueue_plan(self._plan(single=[cand]), grab, failed) is True
        assert 1 in grab, "the admitted album stays in flight"
        assert failed == [] and accounted == []

    def test_builds_full_remote_path_without_mutating_source(self, s, monkeypatch):
        monkeypatch.setattr(s, "download_filter", lambda ft, d: d)
        sent = {}

        def fake_enqueue(username, files, file_dir, album_id=None):
            sent["files"] = files
            return [{"filename": files[0]["filename"], "id": "1"}]

        monkeypatch.setattr(s, "slskd_do_enqueue", fake_enqueue)
        directory = {"files": [{"filename": "song.flac"}]}
        cand = ("u", directory, "remote\\dir", None, 0, False)
        assert s.enqueue_plan(self._plan(single=[cand]), {}, []) is True
        assert sent["files"][0]["filename"] == "remote\\dir\\song.flac"
        assert directory["files"][0]["filename"] == "song.flac"  # untouched

    def test_total_failure_accounts_and_appends(self, s, monkeypatch):
        monkeypatch.setattr(s, "download_filter", lambda ft, d: d)
        monkeypatch.setattr(s, "slskd_do_enqueue", lambda **k: None)
        accounted = []
        monkeypatch.setattr(s, "account_failed_album", lambda album: accounted.append(album["id"]))
        cand = ("u", {"files": [{"filename": "s.flac"}]}, "remote\\dir", None, 0, False)
        grab, failed = {}, []
        assert s.enqueue_plan(self._plan(single=[cand]), grab, failed) is False
        assert accounted == [1]
        assert [a["id"] for a in failed] == [1]
        assert s.user_load.get("u", 0) == 0  # reservation released

    def test_total_failure_suppressed_when_record_no_match_false(self, s, monkeypatch):
        monkeypatch.setattr(s, "download_filter", lambda ft, d: d)
        monkeypatch.setattr(s, "slskd_do_enqueue", lambda **k: None)
        accounted = []
        monkeypatch.setattr(s, "account_failed_album", lambda album: accounted.append(1))
        cand = ("u", {"files": [{"filename": "s.flac"}]}, "d", None, 0, False)
        failed = []
        assert s.enqueue_plan(self._plan(single=[cand]), {}, failed, record_no_match=False) is False
        assert accounted == []          # not accounted...
        assert [a["id"] for a in failed] == [1]  # ...but still appended to failed_grab

    def test_falls_back_across_candidates(self, s, monkeypatch):
        monkeypatch.setattr(s, "download_filter", lambda ft, d: d)

        def enq(username, files, file_dir, album_id=None):
            return None if username == "bad" else [{"filename": "x", "id": "1"}]

        monkeypatch.setattr(s, "slskd_do_enqueue", enq)
        bad = ("bad", {"files": [{"filename": "a.flac"}]}, "d", None, 0, False)
        good = ("good", {"files": [{"filename": "a.flac"}]}, "d", None, 0, False)
        grab = {}
        assert s.enqueue_plan(self._plan(single=[bad, good]), grab, []) is True
        assert grab[1]["reserved_users"] == ["good"]
        assert s.user_load.get("bad", 0) == 0  # failed candidate released

    def test_falls_back_across_filetypes(self, s, monkeypatch):
        monkeypatch.setattr(s, "download_filter", lambda ft, d: d)

        def enq(username, files, file_dir, album_id=None):
            return None if username == "flacuser" else [{"filename": "x", "id": "1"}]

        monkeypatch.setattr(s, "slskd_do_enqueue", enq)
        flac_c = ("flacuser", {"files": [{"filename": "a.flac"}]}, "d", None, 0, False)
        mp3_c = ("mp3user", {"files": [{"filename": "a.mp3"}]}, "d", None, 0, False)
        filetypes = [
            {"filetype": "flac", "single": [flac_c], "multi": None},
            {"filetype": "mp3", "single": [mp3_c], "multi": None},
        ]
        grab = {}
        assert s.enqueue_plan(self._plan(filetypes=filetypes), grab, []) is True
        assert grab[1]["filetype"] == "mp3"

    def _disk(self, no, tracks):
        # Same peer for both disks, but each disk in its OWN remote folder: two disks
        # sharing one (peer, folder) would enqueue the same files twice.
        return {"disk_no": no, "disk_count": 2, "tracks": tracks,
                "candidates": [("u", {"files": [{"filename": "s.flac"}]}, f"d{no}", 0.8, 0, False)]}

    def test_multi_disk_success_records_all_reservations(self, s, monkeypatch):
        monkeypatch.setattr(s, "download_filter", lambda ft, d: d)
        monkeypatch.setattr(s, "slskd_do_enqueue",
                            lambda username, files, file_dir, album_id=None: [{"filename": "x", "id": "1"}])
        multi = [self._disk(1, [{"t": 1}]), self._disk(2, [{"t": 2}])]
        filetypes = [{"filetype": "flac", "single": [], "multi": multi}]
        grab = {}
        assert s.enqueue_plan(self._plan(filetypes=filetypes), grab, []) is True
        # Both disks reserved the same peer -> multiplicity preserved.
        assert grab[1]["reserved_users"] == ["u", "u"]
        assert all("disk_no" in f for f in grab[1]["files"])
        assert s.user_load["u"] == 2

    def test_multi_disk_partial_failure_rolls_back(self, s, monkeypatch):
        monkeypatch.setattr(s, "download_filter", lambda ft, d: d)
        cancelled = []
        monkeypatch.setattr(s, "cancel_and_delete", lambda files: cancelled.append(files))
        calls = {"n": 0}

        def enq(username, files, file_dir, album_id=None):
            calls["n"] += 1
            return [{"filename": "x", "id": "1"}] if calls["n"] == 1 else None

        monkeypatch.setattr(s, "slskd_do_enqueue", enq)
        multi = [self._disk(1, [{"t": 1}]), self._disk(2, [{"t": 2}])]
        filetypes = [{"filetype": "flac", "single": [], "multi": multi}]
        grab = {}
        assert s.enqueue_plan(self._plan(filetypes=filetypes), grab, []) is False
        assert cancelled                       # rolled back disk 1's download
        assert s.user_load.get("u", 0) == 0    # both reservations released
        assert 1 not in grab


# --------------------------------------------------------------------------- #
# _refill — just-in-time window refill
# --------------------------------------------------------------------------- #
class TestRefill:
    def _album(self, aid):
        return {"id": aid, "title": f"T{aid}", "artistName": "A"}

    def test_admits_and_drops_search_cache(self, s, monkeypatch):
        s.search_workers = 1
        s.search_cache = {1: {"x": 1}}
        monkeypatch.setattr(s, "search_for_album", lambda a: True)
        monkeypatch.setattr(s, "_match_album",
                            lambda a: {"album": a, "album_id": a["id"], "filetypes": [], "track_count": 0})
        monkeypatch.setattr(s, "enqueue_plan",
                            lambda plan, grab, failed: grab.update({plan["album_id"]: {"x": 1}}) or True)
        grab = {}
        assert s._refill([self._album(1)], grab, [], [], set()) == 1
        assert 1 in grab
        assert 1 not in s.search_cache  # dropped once matched

    def test_search_failure_recorded_separately(self, s, monkeypatch):
        s.search_workers = 1
        monkeypatch.setattr(s, "search_for_album", lambda a: False)
        handled = []
        monkeypatch.setattr(s, "handle_search_failure", lambda a: handled.append(a["id"]))
        fg, fs, nm = [], [], set()
        assert s._refill([self._album(1)], {}, fg, fs, nm) == 0
        assert handled == [1]
        assert [a["id"] for a in fs] == [1]
        assert fg == []  # a search failure is not a download failure
        # ...but it is excluded from re-claim until the next refresh (F-10).
        assert nm == {1}

    def test_no_match_added_to_no_match_ids(self, s, monkeypatch):
        s.search_workers = 1
        monkeypatch.setattr(s, "search_for_album", lambda a: True)
        monkeypatch.setattr(s, "_match_album", lambda a: None)  # accounts internally
        fg, nm = [], set()
        assert s._refill([self._album(1)], {}, fg, [], nm) == 0
        assert nm == {1}
        assert [a["id"] for a in fg] == [1]

    def test_download_fail_added_to_no_match_ids(self, s, monkeypatch):
        s.search_workers = 1
        monkeypatch.setattr(s, "search_for_album", lambda a: True)
        monkeypatch.setattr(s, "_match_album",
                            lambda a: {"album": a, "album_id": a["id"], "filetypes": [], "track_count": 0})

        def enq(plan, grab, failed):
            failed.append(plan["album"])  # enqueue_plan appends on total failure
            return False

        monkeypatch.setattr(s, "enqueue_plan", enq)
        fg, nm = [], set()
        assert s._refill([self._album(1)], {}, fg, [], nm) == 0
        assert nm == {1}
        assert [a["id"] for a in fg] == [1]

    def test_worker_crash_accounted(self, s, monkeypatch):
        s.search_workers = 1

        def boom(a):
            raise RuntimeError("crash")

        monkeypatch.setattr(s, "search_for_album", boom)
        accounted = []
        monkeypatch.setattr(s, "account_failed_album", lambda a: accounted.append(a["id"]))
        fg, nm = [], set()
        assert s._refill([self._album(1)], {}, fg, [], nm) == 0
        assert accounted == [1]
        assert nm == {1}
        assert [a["id"] for a in fg] == [1]

    def test_admit_retries_threaded_into_plan(self, s, monkeypatch):
        s.search_workers = 1
        monkeypatch.setattr(s, "search_for_album", lambda a: True)
        monkeypatch.setattr(s, "_match_album",
                            lambda a: {"album": a, "album_id": a["id"], "filetypes": [], "track_count": 0})
        seen = {}

        def enq(plan, grab, failed):
            seen["retries"] = plan["admit_retries"]
            return True

        monkeypatch.setattr(s, "enqueue_plan", enq)
        s._refill([self._album(1)], {}, [], [], set(), {1: 2})
        assert seen["retries"] == 2


class TestSearchBlacklistWholeWords:
    """F-05 (config drive 2026-09-28): search_blacklist stripped substrings
    inside words, e.g. `EP` turned "Depeche Mode" into "Deche Mode"."""

    @pytest.mark.parametrize("raw, words, expected", [
        ("Def Leppard Pyromania EP", ["EP"], "Def Leppard Pyromania"),
        ("Depeche Mode Violator", ["EP"], "Depeche Mode Violator"),
        ("Oliver Tree Ugly Is Beautiful (Live)", ["Live"], "Oliver Tree Ugly Is Beautiful ()"),
        ("Album Deluxe Edition", ["deluxe", "EDITION"], "Album"),
        ("Vol. 2", ["Vol"], ". 2"),
        # An entry whose EDGE is punctuation already ends a word there: it still
        # matches against a letter, as the old substring match did.
        ("Abbey Road(Remastered)", ["(Remastered)"], "Abbey Road"),
        ("Greatest Hits Vol.2", ["Vol."], "Greatest Hits 2"),
        ("Album [FLAC]", ["[flac]"], "Album"),
        # ...and its word-character edge is still a whole-word edge.
        ("Album (Remastered)", ["(Remaster"], "Album (Remastered)"),
    ])
    def test_whole_words_only(self, s, raw, words, expected):
        s.search_blacklist = words
        assert s._build_search_query(raw) == expected

    def test_the_per_artist_query_is_never_stripped(self, s, monkeypatch):
        """The per-artist search is the artist name alone: stripping `Live`
        from the artist "Live" left an empty query and no search at all."""
        s.search_blacklist = ["Live"]
        queries = []
        monkeypatch.setattr(s, "_run_search",
                            lambda query, **kw: queries.append(query) or None)
        s.search_for_artist("  Live ")
        assert queries == ["Live"]

    def test_the_prepended_artist_is_never_stripped(self, s, mock_slskd):
        s.config = _make_config(album_prepend_artist="True")
        s.search_blacklist = ["Live"]
        mock_slskd.searches.search_text.return_value = {"id": "sid"}
        mock_slskd.searches.state.return_value = {"state": "Completed, TimedOut"}
        mock_slskd.searches.search_responses.return_value = []
        s.search_for_album({"id": 1, "title": "Throwing Copper Live", "artistName": "Live"})
        called = mock_slskd.searches.search_text.call_args.kwargs["searchText"]
        assert called == "Live Throwing Copper"
