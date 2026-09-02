"""
Tests for the slskd availability gate.

An slskd outage used to be indistinguishable from "this album has no results":
_run_search caught the connection error and returned None, search_for_album
turned that into False, and the callers fed it to handle_search_failure ->
account_failed_album -> delete_from_wanted. With the shipped defaults
(remove_wanted_on_failure=True, enable_search_denylist=False) that dropped the
album from Seekr's wanted list on the FIRST failure, so one slskd outage emptied
the whole queue. These tests pin the two guarantees:

  1. nothing is removed from the wanted list while slskd is unavailable, and
  2. every driver checks slskd is answering before it processes the queue.
"""
import configparser
from collections import deque

import pytest
import requests

import soularr


DOWN = requests.exceptions.ConnectionError("Connection refused")


def _album(album_id=7):
    return {"id": album_id, "title": "T", "artistName": "A"}


@pytest.fixture
def slskd_down(s, mock_slskd):
    """Make every availability probe fail, as a stopped slskd container does."""
    mock_slskd.application.state.side_effect = DOWN
    mock_slskd.searches.get_all.side_effect = DOWN
    s.invalidate_slskd_health()
    return mock_slskd


@pytest.fixture
def slskd_up(s, mock_slskd):
    mock_slskd.application.state.return_value = {"server": {"isConnected": True}}
    s.invalidate_slskd_health()
    return mock_slskd


# --------------------------------------------------------------------------- #
# slskd_available
# --------------------------------------------------------------------------- #
class TestSlskdAvailable:
    def test_true_when_the_probe_answers(self, s, slskd_up):
        assert s.slskd_available() is True
        assert slskd_up.application.state.called

    def test_false_when_the_probe_cannot_connect(self, s, slskd_down):
        assert s.slskd_available() is False

    def test_falls_back_to_searches_on_old_client_libraries(self, s, mock_slskd):
        # Mirrors wait_for_slskd_healthy: application.state() does not exist on
        # older slskd_api, and an AttributeError there is not an outage.
        mock_slskd.application.state.side_effect = AttributeError("no state")
        mock_slskd.searches.get_all.return_value = []
        s.invalidate_slskd_health()
        assert s.slskd_available() is True

    def test_result_is_cached_for_the_health_interval(self, s, slskd_up):
        s.slskd_health_interval = 60
        assert s.slskd_available() is True
        assert s.slskd_available() is True
        assert s.slskd_available() is True
        # One probe, not three: this is called once per failed album and once per
        # 5s poll cycle, so it must not become an HTTP call per album.
        assert slskd_up.application.state.call_count == 1

    def test_zero_interval_reprobes_every_call(self, s, slskd_up):
        s.slskd_health_interval = 0
        s.slskd_available()
        s.slskd_available()
        assert slskd_up.application.state.call_count == 2

    def test_reprobes_once_the_interval_elapses(self, s, slskd_down, monkeypatch):
        class _Clock:
            now = 1000.0

            def monotonic(self):
                return self.now

        clock = _Clock()
        monkeypatch.setattr(soularr.slskd_client, "time", clock)
        s.slskd_health_interval = 30
        assert s.slskd_available() is False
        clock.now += 10
        assert s.slskd_available() is False
        assert slskd_down.application.state.call_count == 1
        # Past the interval the outage is re-tested, so recovery is picked up.
        clock.now += 25
        slskd_down.application.state.side_effect = None
        slskd_down.application.state.return_value = {"ok": True}
        assert s.slskd_available() is True

    def test_wait_for_slskd_healthy_refreshes_the_cache(self, s, mock_slskd):
        # The daemon startup/per-cycle wait is a probe too; its answer must not be
        # contradicted a millisecond later by a stale cached value.
        s.slskd_health_interval = 600
        mock_slskd.application.state.side_effect = DOWN
        s.invalidate_slskd_health()
        assert s.slskd_available() is False
        mock_slskd.application.state.side_effect = None
        assert s.wait_for_slskd_healthy(0) is True
        assert s.slskd_available() is True


# --------------------------------------------------------------------------- #
# A search disrupted by an slskd RESTART
# --------------------------------------------------------------------------- #
def _search_cfg(s):
    cfg = configparser.ConfigParser()
    cfg["Search Settings"] = {
        "album_prepend_artist": "False",
        "search_timeout": "5000",
        "maximum_peer_queue": "50",
        "minimum_peer_upload_speed": "0",
    }
    s.config = cfg


def _fast_clock(s, monkeypatch, step=10.0):
    """An advancing clock so the poll/settle deadlines are actually reached."""
    now = {"t": 0.0}

    def _time():
        now["t"] += step
        return now["t"]

    monkeypatch.setattr(s.time, "time", _time)


class TestSearchDisruption:
    """
    The availability gate alone cannot cover an slskd RESTART: a search created
    just before slskd went away is lost with it, and by the time the poll window
    expires slskd answers the probe again — so the empty harvest reads as a
    genuine "no results" and the album is dropped. The search itself has to carry
    the knowledge that it was cut short.

    The rule these pin: an EMPTY result is evidence about the album only when
    nothing about the slskd interaction went wrong. A non-empty harvest is always
    usable.
    """

    def test_creation_failure_is_disrupted(self, s, slskd_up, monkeypatch):
        _search_cfg(s)
        slskd_up.searches.search_text.side_effect = DOWN
        with pytest.raises(s.SearchDisrupted):
            s._run_search("q", search_timeout=5000)

    def test_never_confirmed_terminal_with_empty_harvest_is_disrupted(
            self, s, slskd_up, monkeypatch):
        # The restart, verbatim: the search is created, slskd goes away, every
        # state read and the stop() fail, and slskd is back by the time we ask for
        # the responses — which are empty because the search died with it.
        _search_cfg(s)
        slskd_up.searches.search_text.return_value = {"id": "sid"}
        slskd_up.searches.state.side_effect = DOWN
        slskd_up.searches.stop.side_effect = DOWN
        slskd_up.searches.search_responses.return_value = []
        _fast_clock(s, monkeypatch)
        with pytest.raises(s.SearchDisrupted):
            s._run_search("q", search_timeout=5000)

    def test_response_fetch_failure_is_disrupted(self, s, slskd_up, monkeypatch):
        _search_cfg(s)
        slskd_up.searches.search_text.return_value = {"id": "sid"}
        slskd_up.searches.state.return_value = {"state": "Completed, TimedOut"}
        slskd_up.searches.search_responses.side_effect = DOWN
        with pytest.raises(s.SearchDisrupted):
            s._run_search("q", search_timeout=5000)

    def test_completed_errored_is_disrupted_not_a_miss(self, s, slskd_up):
        # Observed live: slskd reports a search that was in flight when it
        # restarted as "Completed, Errored". That satisfies the "Completed" test
        # the poll loop uses, so without discriminating the reason the empty
        # harvest reads as a genuine miss and the album is dropped. It is also
        # what an slskd not logged in to the Soulseek network returns for
        # everything.
        _search_cfg(s)
        slskd_up.searches.search_text.return_value = {"id": "sid"}
        slskd_up.searches.state.return_value = {"state": "Completed, Errored"}
        slskd_up.searches.search_responses.return_value = []
        with pytest.raises(s.SearchDisrupted):
            s._run_search("q", search_timeout=5000)

    def test_completed_errored_with_results_still_uses_them(self, s, slskd_up):
        _search_cfg(s)
        harvest = [{"username": "u", "uploadSpeed": 500, "hasFreeUploadSlot": True,
                    "files": [{"filename": "d\\song.flac"}]}]
        slskd_up.searches.search_text.return_value = {"id": "sid"}
        slskd_up.searches.state.return_value = {"state": "Completed, Errored"}
        slskd_up.searches.search_responses.return_value = harvest
        assert s._run_search("q", search_timeout=5000) == harvest

    @pytest.mark.parametrize("reason", ["TimedOut", "ResponseLimitReached",
                                        "FileLimitReached", "Cancelled"])
    def test_other_terminal_reasons_stay_genuine_misses(self, s, slskd_up, reason):
        # Only Errored is special. The rest mean the search ran to a conclusion,
        # so an empty result really is a miss and the give-up path must still work.
        _search_cfg(s)
        slskd_up.searches.search_text.return_value = {"id": "sid"}
        slskd_up.searches.state.return_value = {"state": f"Completed, {reason}"}
        slskd_up.searches.search_responses.return_value = []
        assert s._run_search("q", search_timeout=5000) is None

    def test_clean_completion_with_no_results_is_a_genuine_miss(self, s, slskd_up):
        # The control. slskd confirmed the search finished and it found nothing;
        # that IS evidence, so it stays an ordinary miss and the album can be
        # dropped. Without this the give-up path would quietly stop working.
        _search_cfg(s)
        slskd_up.searches.search_text.return_value = {"id": "sid"}
        slskd_up.searches.state.return_value = {"state": "Completed, TimedOut"}
        slskd_up.searches.search_responses.return_value = []
        assert s._run_search("q", search_timeout=5000) is None

    def test_a_state_blip_before_completion_is_not_a_disruption(self, s, slskd_up):
        # slskd sometimes hasn't registered the search on the first read. That is
        # not a restart: the search went on to complete, so an empty harvest after
        # it is still a genuine miss.
        _search_cfg(s)
        slskd_up.searches.search_text.return_value = {"id": "sid"}
        slskd_up.searches.state.side_effect = (
            [DOWN] + [{"state": "Completed, TimedOut"}] * 5
        )
        slskd_up.searches.search_responses.return_value = []
        assert s._run_search("q", search_timeout=5000) is None

    def test_a_non_empty_harvest_is_used_despite_a_blip(self, s, slskd_up):
        _search_cfg(s)
        harvest = [{"username": "u", "uploadSpeed": 500, "hasFreeUploadSlot": True,
                    "files": [{"filename": "d\\song.flac"}]}]
        slskd_up.searches.search_text.return_value = {"id": "sid"}
        slskd_up.searches.state.side_effect = (
            [DOWN] + [{"state": "Completed, TimedOut"}] * 5
        )
        slskd_up.searches.search_responses.return_value = harvest
        assert s._run_search("q", search_timeout=5000) == harvest


class TestSearchForAlbumMarksDisruption:
    def _album(self):
        return {"id": 1, "title": "Album", "artistName": "Artist"}

    def test_marks_the_album_when_the_search_is_disrupted(self, s, slskd_up):
        _search_cfg(s)
        slskd_up.searches.search_text.side_effect = DOWN
        assert s.search_for_album(self._album()) is False
        assert s.search_was_disrupted(1) is True

    def test_clears_the_marker_on_a_genuine_miss(self, s, slskd_up):
        # A later attempt that DID produce evidence must retire the marker, or one
        # restart would make the album immortal in the wanted list.
        _search_cfg(s)
        s.note_search_disrupted(1)
        slskd_up.searches.search_text.return_value = {"id": "sid"}
        slskd_up.searches.state.return_value = {"state": "Completed, TimedOut"}
        slskd_up.searches.search_responses.return_value = []
        assert s.search_for_album(self._album()) is False
        assert s.search_was_disrupted(1) is False

    def test_clears_the_marker_on_success(self, s, slskd_up):
        _search_cfg(s)
        s.note_search_disrupted(1)
        slskd_up.searches.search_text.return_value = {"id": "sid"}
        slskd_up.searches.state.return_value = {"state": "Completed, TimedOut"}
        slskd_up.searches.search_responses.return_value = [{
            "username": "u", "uploadSpeed": 500, "hasFreeUploadSlot": True,
            "files": [{"filename": "d\\song.flac"}]}]
        assert s.search_for_album(self._album()) is True
        assert s.search_was_disrupted(1) is False


class TestDisruptedAlbumSurvivesARestart:
    @pytest.fixture
    def deletes(self, s, monkeypatch):
        seen = []
        monkeypatch.setattr(s, "delete_from_wanted",
                            lambda aid, reason=None: seen.append(aid) or True)
        return seen

    def test_account_failed_album_keeps_it_although_slskd_is_up(
            self, s, slskd_up, deletes):
        s.remove_wanted_on_failure = True
        s.enable_search_denylist = False
        s.note_search_disrupted(7)
        s.account_failed_album(_album())
        assert deletes == []

    def test_handle_search_failure_records_nothing(self, s, slskd_up, deletes, monkeypatch):
        recorded = []
        monkeypatch.setattr(s, "stats_record_wanted", lambda a, o: recorded.append(o))
        s.note_search_disrupted(7)
        s.handle_search_failure(_album())
        assert recorded == []
        assert deletes == []

    def test_end_of_run_purge_skips_only_the_disrupted_album(
            self, s, slskd_up, deletes):
        # The disrupted album still reaches the end-of-run purge via failed_search,
        # so the choke point has to filter it — while genuine misses alongside it
        # are still dropped.
        s.enable_search_denylist = False
        s.note_search_disrupted(2)
        s.purge_failed_from_wanted([_album(1), _album(2), _album(3)])
        assert deletes == [1, 3]

    def test_restart_mid_search_leaves_the_album_wanted(
            self, s, slskd_up, monkeypatch, deletes):
        # End to end through the real search path: slskd is answering the health
        # probe throughout (it restarted, it is back), but the album's search died
        # with the old process. It must not be counted as a miss.
        _search_cfg(s)
        s.remove_wanted_on_failure = True
        s.enable_search_denylist = False
        s.search_workers = 1
        s.per_artist_search = False
        monkeypatch.setattr(s, "stats_record_wanted", lambda *a, **k: None)
        slskd_up.searches.search_text.return_value = {"id": "sid"}
        slskd_up.searches.state.side_effect = DOWN
        slskd_up.searches.stop.side_effect = DOWN
        slskd_up.searches.search_responses.return_value = []
        _fast_clock(s, monkeypatch)
        albums = [{"id": 1, "title": "T", "artistName": "A"}]
        _grab, failed_search, failed_grab = s.search_and_queue(albums)
        s.purge_failed_from_wanted(failed_search + failed_grab)
        assert deletes == []
        assert s.slskd_available() is True  # slskd really is up


# --------------------------------------------------------------------------- #
# Nothing leaves the wanted list during an outage
# --------------------------------------------------------------------------- #
class TestNoRemovalWhileSlskdIsDown:
    @pytest.fixture
    def deletes(self, s, monkeypatch):
        seen = []

        def _delete(album_id, reason=None):
            seen.append(album_id)
            return True

        monkeypatch.setattr(s, "delete_from_wanted", _delete)
        return seen

    def test_account_failed_album_keeps_the_album(self, s, slskd_down, deletes):
        s.remove_wanted_on_failure = True
        s.enable_search_denylist = False
        s.account_failed_album(_album())
        assert deletes == []

    def test_account_failed_album_still_deletes_when_slskd_is_up(self, s, slskd_up, deletes):
        # Regression guard: the gate must not change behaviour on a healthy slskd.
        s.remove_wanted_on_failure = True
        s.enable_search_denylist = False
        # The retry budget applies with the denylist off since 2026-09-02, and it
        # is not what this test is about — spend it in one failure so the assertion
        # stays "a healthy slskd still drops the album".
        s.max_search_failures = 1
        s.account_failed_album(_album())
        assert deletes == [7]

    def test_no_denylist_strike_accrues(self, s, slskd_down, deletes):
        # An outage that burned strikes would drop the album the moment slskd came
        # back, which is the same bug one cycle later.
        s.enable_search_denylist = True
        s.max_search_failures = 3
        s.account_failed_album(_album())
        assert s.load_search_denylist(s.denylist_file_path) == {}

    def test_handle_search_failure_records_no_outcome(self, s, slskd_down, deletes, monkeypatch):
        recorded = []
        monkeypatch.setattr(s, "stats_record_wanted", lambda a, o: recorded.append(o))
        s.handle_search_failure(_album())
        assert recorded == []
        assert deletes == []

    def test_handle_search_failure_records_normally_when_up(self, s, slskd_up, deletes, monkeypatch):
        recorded = []
        monkeypatch.setattr(s, "stats_record_wanted", lambda a, o: recorded.append(o))
        s.remove_wanted_on_failure = False
        s.handle_search_failure(_album())
        assert recorded == ["search_failed"]

    def test_purge_failed_from_wanted_keeps_everything(self, s, slskd_down, deletes):
        s.enable_search_denylist = False
        assert s.purge_failed_from_wanted([_album(1), _album(2)]) == []
        assert deletes == []

    def test_purge_exhausted_download_albums_keeps_everything(self, s, slskd_down, deletes, monkeypatch):
        s.max_download_failures = 1
        monkeypatch.setattr(s, "count_blocked_peers", lambda *a, **k: 99)
        assert s.purge_exhausted_download_albums([_album(1)]) == []
        assert deletes == []

    def test_failure_list_is_not_written(self, s, slskd_down, deletes):
        s.enable_search_denylist = False
        s.reset_failure_list()
        s.purge_failed_from_wanted([_album(1)])
        with open(s.failure_file_path) as f:
            assert f.read() == ""


# --------------------------------------------------------------------------- #
# The drivers check availability before processing the queue
# --------------------------------------------------------------------------- #
class TestWindowedDriverGate:
    def _albums(self, n):
        return [{"id": i, "title": f"T{i}", "artistName": "A"} for i in range(n)]

    def test_does_not_admit_while_slskd_is_down(self, s, slskd_down, monkeypatch):
        s.max_active_albums = 2
        albums = self._albums(3)
        refills = []
        monkeypatch.setattr(s, "_refill", lambda batch, *a, **k: refills.append(
            [x["id"] for x in batch]) or 0)
        monkeypatch.setattr(s, "_poll_cycle", lambda *a, **k: (False, set(), {}))
        monkeypatch.setattr(s, "_apply_not_started_grace", lambda *a, **k: None)
        monkeypatch.setattr(s, "save_grab_list", lambda p, g: None)

        admitted = s.monitor_downloads_windowed(
            {}, deque(albums), [], [], set(), {a["id"]: a for a in albums}
        )
        assert refills == []
        assert admitted == 0

    def test_leaves_the_backlog_pending_and_exits(self, s, slskd_down, monkeypatch):
        # A discrete cycle must not spin forever on a backlog it is not allowed to
        # admit; it exits and the albums stay pending (and wanted in Seekr) for the
        # next cycle. A Backlog is passed rather than a deque because the driver
        # WRAPS a deque in a fresh Backlog — asserting on the caller's deque would
        # pass no matter what the driver did.
        s.max_active_albums = 2
        albums = self._albums(3)
        backlog = s.Backlog(albums)
        monkeypatch.setattr(s, "_refill", lambda *a, **k: 0)
        monkeypatch.setattr(s, "_poll_cycle", lambda *a, **k: (False, set(), {}))
        monkeypatch.setattr(s, "_apply_not_started_grace", lambda *a, **k: None)
        monkeypatch.setattr(s, "save_grab_list", lambda p, g: None)
        s.monitor_downloads_windowed(
            {}, backlog, [], [], set(), {a["id"]: a for a in albums}
        )
        assert len(backlog) == 3
        assert backlog.snapshot_ids() == {0, 1, 2}

    def test_status_reports_slskd_down(self, s, slskd_down, monkeypatch):
        # Seekr's downloader panel renders this field verbatim as "slskd up"/"slskd
        # down". A continuous stream never returns to run_daemon's loop, so if the
        # driver doesn't republish it the startup's True stands for the life of the
        # process and the panel claims slskd is up throughout an outage.
        s.max_active_albums = 2
        s._status_enabled = True
        albums = self._albums(2)
        published = []
        monkeypatch.setattr(s, "update_status", lambda **k: published.append(k))
        monkeypatch.setattr(s, "apply_control", lambda *a, **k: None)
        monkeypatch.setattr(s, "_refill", lambda *a, **k: 0)
        monkeypatch.setattr(s, "_poll_cycle", lambda *a, **k: (False, set(), {}))
        monkeypatch.setattr(s, "_apply_not_started_grace", lambda *a, **k: None)
        monkeypatch.setattr(s, "save_grab_list", lambda p, g: None)
        s.monitor_downloads_windowed(
            {}, s.Backlog(albums), [], [], set(), {a["id"]: a for a in albums}
        )
        healthy = [p["slskd_healthy"] for p in published if "slskd_healthy" in p]
        assert healthy and all(h is False for h in healthy)

    def test_status_reports_slskd_up(self, s, slskd_up, monkeypatch):
        s.max_active_albums = 2
        s._status_enabled = True
        published = []
        monkeypatch.setattr(s, "update_status", lambda **k: published.append(k))
        monkeypatch.setattr(s, "apply_control", lambda *a, **k: None)
        monkeypatch.setattr(s, "_refill", lambda *a, **k: 0)
        monkeypatch.setattr(s, "_poll_cycle", lambda *a, **k: (False, set(), {}))
        monkeypatch.setattr(s, "_apply_not_started_grace", lambda *a, **k: None)
        monkeypatch.setattr(s, "save_grab_list", lambda p, g: None)
        s.monitor_downloads_windowed({}, s.Backlog([]), [], [], set(), {})
        healthy = [p["slskd_healthy"] for p in published if "slskd_healthy" in p]
        assert healthy and all(h is True for h in healthy)

    def test_admits_normally_when_slskd_is_up(self, s, slskd_up, monkeypatch):
        s.max_active_albums = 2
        albums = self._albums(2)
        refills = []

        def fake_refill(batch, grab_list, *a, **k):
            refills.append([x["id"] for x in batch])
            return len(batch)

        monkeypatch.setattr(s, "_refill", fake_refill)
        monkeypatch.setattr(s, "_poll_cycle", lambda *a, **k: (False, set(), {}))
        monkeypatch.setattr(s, "_apply_not_started_grace", lambda *a, **k: None)
        monkeypatch.setattr(s, "save_grab_list", lambda p, g: None)
        admitted = s.monitor_downloads_windowed(
            {}, deque(albums), [], [], set(), {a["id"]: a for a in albums}
        )
        assert refills == [[0, 1]]
        assert admitted == 2


# --------------------------------------------------------------------------- #
# The reported bug, end to end
# --------------------------------------------------------------------------- #
class TestOutageDoesNotEmptyTheQueue:
    """
    Drives the real search path (search_and_queue -> search_for_album ->
    _run_search -> handle_search_failure) against an slskd that refuses every
    connection. This is the reported failure verbatim: _run_search turns the
    connection error into None, search_for_album turns that into False, and the
    caller reads it as "this album has no results". With the shipped defaults
    that removed each album from Seekr's wanted list on the FIRST failure, so one
    outage emptied the queue.
    """

    @pytest.fixture
    def _search_config(self, s):
        cfg = configparser.ConfigParser()
        cfg["Search Settings"] = {
            "album_prepend_artist": "False",
            "search_timeout": "5000",
            "maximum_peer_queue": "50",
            "minimum_peer_upload_speed": "0",
        }
        s.config = cfg

    @pytest.fixture
    def _wanted(self, s, monkeypatch):
        s.remove_wanted_on_failure = True
        s.enable_search_denylist = False
        s.search_workers = 1
        s.per_artist_search = False
        monkeypatch.setattr(s, "stats_record_wanted", lambda *a, **k: None)
        deleted = []
        monkeypatch.setattr(s, "delete_from_wanted",
                            lambda aid, reason=None: deleted.append(aid) or True)
        return deleted

    def _albums(self, n=5):
        return [{"id": i, "title": f"T{i}", "artistName": "A"} for i in range(n)]

    def test_sequential_search_leaves_every_album_wanted(
            self, s, slskd_down, _search_config, _wanted):
        slskd_down.searches.search_text.side_effect = DOWN
        albums = self._albums()
        grab_list, failed_search, failed_grab = s.search_and_queue(albums)
        assert grab_list == {}
        assert _wanted == []

    def test_parallel_search_leaves_every_album_wanted(
            self, s, slskd_down, _search_config, _wanted):
        s.search_workers = 4
        slskd_down.searches.search_text.side_effect = DOWN
        albums = self._albums()
        s.search_and_queue(albums)
        assert _wanted == []

    def test_end_of_run_purge_leaves_every_album_wanted(
            self, s, slskd_down, _search_config, _wanted):
        # report_final_results is the other half: the albums search_and_queue put
        # in failed_search/failed_grab are purged at the end of the cycle.
        slskd_down.searches.search_text.side_effect = DOWN
        albums = self._albums()
        _grab, failed_search, failed_grab = s.search_and_queue(albums)
        s.purge_failed_from_wanted(failed_search + failed_grab)
        assert _wanted == []

    def test_albums_are_dropped_normally_when_slskd_is_up(
            self, s, slskd_up, _search_config, _wanted):
        # The control: an empty result set from a HEALTHY slskd is a genuine miss
        # and still drops the album, so the gate has not simply disabled the
        # give-up path.
        slskd_up.searches.search_text.return_value = {"id": "sid"}
        slskd_up.searches.state.return_value = {"state": "Completed", "responseCount": 0}
        slskd_up.searches.search_responses.return_value = []
        # One strike is the whole budget here: the retry budget now applies with
        # the denylist off, and this test is the give-up control, not a budget test.
        s.max_search_failures = 1
        albums = self._albums(2)
        s.search_and_queue(albums)
        assert _wanted == [0, 1]


class TestDaemonCycleGate:
    @pytest.fixture
    def _deps(self, s, monkeypatch):
        monkeypatch.setattr(s, "_install_signal_handlers", lambda: None)
        monkeypatch.setattr(s, "reset_failure_list", lambda: None)
        monkeypatch.setattr(s, "reconcile_in_flight", lambda loaded: {})
        monkeypatch.setattr(s, "load_grab_list", lambda p: {})
        monkeypatch.setattr(s, "report_final_results", lambda c: None)
        monkeypatch.setattr(s, "stats_start_run", lambda: None)
        monkeypatch.setattr(s, "stats_finish_run", lambda exit_status="ok": None)
        monkeypatch.setattr(s, "save_folder_cache", lambda *a, **k: None)
        monkeypatch.setattr(s, "trim_memory", lambda: None)
        monkeypatch.setattr(s, "update_status", lambda **k: None)
        monkeypatch.setattr(s, "_resolve_version", lambda: "test")
        monkeypatch.setattr(s, "maybe_reload_config", lambda: False)
        s.shutdown_event.clear()

    def test_cycle_is_skipped_entirely_when_slskd_never_returns(self, s, monkeypatch, _deps):
        # Not one wanted record is fetched, so nothing can be searched, failed or
        # purged while slskd is down.
        healthy = iter([True, False])
        monkeypatch.setattr(s, "wait_for_slskd_healthy",
                            lambda t: next(healthy, False))
        fetched = []
        monkeypatch.setattr(s, "collect_wanted_records",
                            lambda: fetched.append(1) or [{"id": 1}])
        monkeypatch.setattr(s, "run_grab_cycle", lambda w, i: 0)

        def fake_sleep(sec, ev):
            s.shutdown_event.set()

        monkeypatch.setattr(s, "_interruptible_sleep", fake_sleep)
        s.run_daemon()
        assert fetched == []

    def test_cycle_runs_once_slskd_is_healthy(self, s, monkeypatch, _deps):
        monkeypatch.setattr(s, "wait_for_slskd_healthy", lambda t: True)
        fetched = []
        monkeypatch.setattr(s, "collect_wanted_records",
                            lambda: fetched.append(1) or [{"id": 1}])

        def fake_cycle(wanted, in_flight):
            s.shutdown_event.set()
            return 0

        monkeypatch.setattr(s, "run_grab_cycle", fake_cycle)
        monkeypatch.setattr(s, "_interruptible_sleep", lambda sec, ev: None)
        s.run_daemon()
        assert fetched == [1]
