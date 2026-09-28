"""Claiming work from Seekr instead of fetching the whole wanted list.

With more than one stack running, an unclaimed wanted list means every stack
downloads every album. The claim is a lease; the worker heartbeats to hold it
and FENCES ITSELF -- abandoning anything it can no longer prove it holds -- so
a partitioned stack goes idle rather than downloading something Seekr has
already handed to someone else.
"""
from unittest.mock import MagicMock

import pytest
import requests


class TestClaimRecords:
    def test_posts_worker_and_limit_and_returns_albums(self, s, monkeypatch):
        s.seekr_host_url = "http://seekr:8001/"
        s.worker_name = "stack1"
        resp = MagicMock()
        resp.raise_for_status.return_value = None
        resp.json.return_value = {"albums": [{"id": 1}, {"id": 2}],
                                  "ttl_seconds": 600}
        post = MagicMock(return_value=resp)
        monkeypatch.setattr(s.requests, "post", post)

        got = s.claim_records(5)

        assert [a["id"] for a in got] == [1, 2]
        assert post.call_args.args[0] == "http://seekr:8001/wanted/claim"
        assert post.call_args.kwargs["json"] == {"worker": "stack1", "limit": 5}

    def test_a_failure_returns_empty_by_default(self, s, monkeypatch):
        s.seekr_host_url = "http://seekr:8001"
        s.worker_name = "stack1"
        monkeypatch.setattr(s.requests, "post", MagicMock(
            side_effect=requests.exceptions.ConnectionError("down")))
        assert s.claim_records(5) == []

    def test_raise_on_error_propagates(self, s, monkeypatch):
        """The continuous-mode refresher needs an outage to be distinguishable
        from 'nothing available'. An empty list evicts its pending backlog, and
        under claiming an empty response is ALSO the normal answer when other
        workers hold everything -- so conflating the two is worse now, not
        better."""
        s.seekr_host_url = "http://seekr:8001"
        s.worker_name = "stack1"
        monkeypatch.setattr(s.requests, "post", MagicMock(
            side_effect=requests.exceptions.ConnectionError("down")))
        with pytest.raises(requests.exceptions.ConnectionError):
            s.claim_records(5, raise_on_error=True)

    def test_a_zero_limit_makes_no_request(self, s, monkeypatch):
        s.worker_name = "stack1"
        post = MagicMock()
        monkeypatch.setattr(s.requests, "post", post)
        assert s.claim_records(0) == []
        post.assert_not_called()

    def test_an_unexpected_payload_is_not_read_as_an_empty_queue(
            self, s, monkeypatch):
        """A malformed body must not read as 'no work available' -- that is a
        failure converted into a plausible value, and it would idle the stack
        silently."""
        s.seekr_host_url = "http://seekr:8001"
        s.worker_name = "stack1"
        resp = MagicMock()
        resp.raise_for_status.return_value = None
        resp.json.return_value = ["not", "a", "dict"]
        monkeypatch.setattr(s.requests, "post", MagicMock(return_value=resp))
        assert s.claim_records(5) == []
        with pytest.raises(ValueError):
            s.claim_records(5, raise_on_error=True)


class TestClaimLimit:
    """`limit` is the stack's free admission-window capacity."""

    def test_it_uses_the_admission_ceiling(self, s):
        from soularr import cli, claims
        claims.reset()
        s.max_admitted_albums = 7
        s.max_transferring_albums = 0
        s.max_active_albums = 0
        s.max_albums_per_run = 0
        assert cli._claim_limit() == 7

    def test_windowing_off_falls_back_to_a_bounded_default(self, s):
        """_resolve_window returns (0, 0) when both ceilings are 0, so there is
        no ceiling to ask for. Defaulting to 0 would claim nothing and idle the
        stack for ever; unbounded is not an option either, because with two
        stacks the first would claim the entire queue."""
        from soularr import cli, claims
        claims.reset()
        s.max_admitted_albums = 0
        s.max_transferring_albums = 0
        s.max_active_albums = 0
        s.max_albums_per_run = 0
        assert cli._claim_limit() == cli.DEFAULT_CLAIM_LIMIT
        assert cli.DEFAULT_CLAIM_LIMIT > 0

    def test_it_asks_only_for_the_FREE_capacity(self, s):
        """D4: a worker asks for exactly what it can START now. Asking for the
        whole ceiling regardless of what it already holds is over-claiming --
        it takes albums it cannot begin and starves the other stack of work it
        could have begun immediately, which is the property demand-driven
        refill exists to provide."""
        from soularr import cli, claims
        claims.reset()
        s.max_admitted_albums = 10
        s.max_transferring_albums = 0
        s.max_active_albums = 0
        s.max_albums_per_run = 0
        claims.track([1, 2, 3, 4])
        assert cli._claim_limit() == 6

    def test_a_full_window_asks_for_nothing(self, s):
        from soularr import cli, claims
        claims.reset()
        s.max_admitted_albums = 3
        s.max_transferring_albums = 0
        s.max_active_albums = 0
        s.max_albums_per_run = 0
        claims.track([1, 2, 3])
        assert cli._claim_limit() == 0

    def test_an_over_full_window_never_goes_negative(self, s):
        """A negative limit would reach claim_records, whose <=0 guard turns it
        into a no-op -- but relying on that is luck, not design."""
        from soularr import cli, claims
        claims.reset()
        s.max_admitted_albums = 2
        s.max_transferring_albums = 0
        s.max_active_albums = 0
        s.max_albums_per_run = 0
        claims.track([1, 2, 3, 4, 5])
        assert cli._claim_limit() == 0

    def test_max_albums_per_run_caps_it(self, s):
        from soularr import cli, claims
        claims.reset()
        s.max_admitted_albums = 50
        s.max_transferring_albums = 0
        s.max_active_albums = 0
        s.max_albums_per_run = 3
        assert cli._claim_limit() == 3


class TestClaimLimitWhilePaused:
    """A paused stack must not take NEW leases.

    Same argument as test_it_asks_only_for_the_FREE_capacity, taken to its
    conclusion: free capacity while admission is suspended is zero, because
    nothing can be started. Claiming anyway leases albums to a stack that cannot
    begin them and starves one that could -- and unlike a full window, a pause
    does not clear itself as downloads complete. Held claims are renewed every
    60s against a 600s TTL for as long as the daemon lives, so they never lapse:
    without this guard a stack paused for days sits on a full window of the
    queue that no other stack can touch.

    It is enforced HERE because _claim_limit is the one place both claim paths
    consult -- cli.collect_wanted_records and backlog._refresh_backlog_once, the
    background refresher that made this matter.
    """

    def _window(self, s):
        s.max_admitted_albums = 10
        s.max_transferring_albums = 0
        s.max_active_albums = 0
        s.max_albums_per_run = 0

    def test_an_operator_pause_claims_nothing(self, s):
        from soularr import cli, claims
        claims.reset()
        self._window(s)
        s.pause_event.set()
        assert cli._claim_limit() == 0

    def test_a_disk_pause_claims_nothing(self, s):
        from soularr import cli, claims
        claims.reset()
        self._window(s)
        s.disk_pause_event.set()
        assert cli._claim_limit() == 0

    def test_claiming_resumes_when_the_pause_clears(self, s):
        # The guard must not be a latch: an unpaused stack asks for its free
        # capacity again, with no restart.
        from soularr import cli, claims
        claims.reset()
        self._window(s)
        s.disk_pause_event.set()
        assert cli._claim_limit() == 0
        s.disk_pause_event.clear()
        assert cli._claim_limit() == 10

    def test_max_albums_per_run_does_not_raise_the_ceiling(self, s):
        from soularr import cli, claims
        claims.reset()
        s.max_admitted_albums = 2
        s.max_transferring_albums = 0
        s.max_active_albums = 0
        s.max_albums_per_run = 99
        assert cli._claim_limit() == 2


class TestWorkerName:
    def test_it_defaults_to_the_hostname(self, s, tmp_path, monkeypatch):
        """A blank name is rejected by Seekr and a SHARED name is worse than a
        wrong one -- two stacks called the same thing renew and release each
        other's claims."""
        import socket

        from soularr import config_loader

        monkeypatch.setattr(socket, "gethostname", lambda: "box-7")
        cfg = config_loader.configparser.ConfigParser()
        cfg.read_dict({"Seekr": {"host_url": "http://seekr:8001"}})
        assert config_loader._resolve_worker_name(cfg) == "box-7"

    def test_an_explicit_name_wins(self, s):
        from soularr import config_loader
        cfg = config_loader.configparser.ConfigParser()
        cfg.read_dict({"Seekr": {"host_url": "http://x",
                                 "worker_name": "  stack2  "}})
        assert config_loader._resolve_worker_name(cfg) == "stack2"


class TestHeartbeatFencing:
    def test_renewing_everything_abandons_nothing(self, s, monkeypatch):
        from soularr import claims
        claims.reset()
        claims.track([1, 2, 3])
        monkeypatch.setattr(s, "renew_claims_remote", MagicMock(return_value=[]))
        assert claims.heartbeat_once() == set()
        assert claims.held() == {1, 2, 3}

    def test_a_lost_id_is_abandoned_and_dropped(self, s, monkeypatch):
        """The fence. Seekr says this worker no longer holds album 2, so the
        worker must stop working on it -- NOT keep downloading something
        another stack may already have been given."""
        from soularr import claims
        claims.reset()
        claims.track([1, 2, 3])
        monkeypatch.setattr(s, "renew_claims_remote", MagicMock(return_value=[2]))
        assert claims.heartbeat_once() == {2}
        assert claims.held() == {1, 3}
        assert s.is_abandoned(2) is True
        assert s.is_abandoned(1) is False

    def test_an_unreachable_seekr_abandons_everything_after_the_budget(
            self, s, monkeypatch):
        """Fail CLOSED. A partitioned worker must go idle, not rogue: Seekr
        will reassign these albums once the lease expires, and a worker still
        downloading them is the double-download this design exists to
        prevent."""
        from soularr import claims
        claims.reset()
        claims.track([1, 2])
        monkeypatch.setattr(s, "renew_claims_remote", MagicMock(
            side_effect=requests.exceptions.ConnectionError("down")))
        for _ in range(claims.MAX_RENEW_FAILURES - 1):
            assert claims.heartbeat_once() == set()
            assert claims.held() == {1, 2}
        assert claims.heartbeat_once() == {1, 2}
        assert claims.held() == set()

    def test_a_recovered_connection_clears_the_failure_budget(
            self, s, monkeypatch):
        from soularr import claims
        claims.reset()
        claims.track([1])
        monkeypatch.setattr(s, "renew_claims_remote", MagicMock(
            side_effect=requests.exceptions.ConnectionError("down")))
        claims.heartbeat_once()
        monkeypatch.setattr(s, "renew_claims_remote", MagicMock(return_value=[]))
        claims.heartbeat_once()
        assert claims._consecutive_failures == 0

    def test_untrack_removes_without_abandoning(self, s):
        from soularr import claims
        claims.reset()
        claims.track([1, 2])
        claims.untrack([1])
        assert claims.held() == {2}
        assert s.is_abandoned(1) is False

    def test_holding_nothing_makes_no_request(self, s, monkeypatch):
        from soularr import claims
        claims.reset()
        renew = MagicMock()
        monkeypatch.setattr(s, "renew_claims_remote", renew)
        assert claims.heartbeat_once() == set()
        renew.assert_not_called()

    def test_the_renew_budget_is_bounded_well_under_the_lease(self):
        """MAX_RENEW_FAILURES x RENEW_INTERVAL must stay comfortably below
        Seekr's 600s TTL, or Seekr reassigns an album while this worker is
        still downloading it -- which is precisely the bind self-fencing
        exists to escape."""
        from soularr import claims
        assert claims.MAX_RENEW_FAILURES * claims.RENEW_INTERVAL_SECONDS < 600

    def test_re_tracking_an_abandoned_album_clears_the_mark(self, s, monkeypatch):
        """A later cycle may legitimately re-claim an album this worker
        abandoned. If the abandoned mark stuck, the stack would refuse to
        download an album Seekr has just handed it."""
        from soularr import claims
        claims.reset()
        claims.track([1])
        monkeypatch.setattr(s, "renew_claims_remote", MagicMock(return_value=[1]))
        claims.heartbeat_once()
        assert s.is_abandoned(1) is True
        claims.track([1])
        assert s.is_abandoned(1) is False


class TestReleaseOnExit:
    def test_a_finished_album_stops_being_held(self, s, monkeypatch):
        from soularr import claims
        claims.reset()
        claims.track([1, 2])
        monkeypatch.setattr(s, "release_claims_remote", MagicMock(return_value=True))
        claims.release([1])
        assert claims.held() == {2}

    def test_shutdown_releases_everything(self, s, monkeypatch):
        """Otherwise the fleet waits out the full lease before this stack's work
        can move -- at two stacks that is ten minutes of halved capacity, for a
        stop that was orderly."""
        from soularr import claims
        claims.reset()
        claims.track([1, 2, 3])
        release = MagicMock(return_value=True)
        monkeypatch.setattr(s, "release_claims_remote", release)
        claims.release_all()
        assert claims.held() == set()
        assert sorted(release.call_args.args[0]) == [1, 2, 3]

    def test_a_failed_release_still_drops_the_local_hold(self, s, monkeypatch):
        """The reaper is the backstop. Holding on locally after a failed release
        would keep renewing an album this worker has finished."""
        from soularr import claims
        claims.reset()
        claims.track([1])
        monkeypatch.setattr(s, "release_claims_remote", MagicMock(return_value=False))
        claims.release([1])
        assert claims.held() == set()

    def test_releasing_nothing_makes_no_request(self, s, monkeypatch):
        from soularr import claims
        claims.reset()
        release = MagicMock()
        monkeypatch.setattr(s, "release_claims_remote", release)
        claims.release([])
        claims.release_all()
        release.assert_not_called()

    def test_a_completed_import_releases_its_claim(self, s, monkeypatch):
        """The wiring, not just the helper. An album whose lifecycle ended must
        stop being held even when the wanted-list DELETE failed -- otherwise no
        other stack can pick up an album that is still wanted."""
        from soularr import claims, importer
        claims.reset()
        claims.track([42])
        monkeypatch.setattr(s, "release_claims_remote", MagicMock(return_value=True))
        monkeypatch.setattr(s, "delete_from_wanted", MagicMock(return_value=False))
        monkeypatch.setattr(s, "record_failed_wanted_delete", MagicMock())
        importer._drop_from_wanted(
            {"album_id": 42, "artist": "A", "title": "T"}, "imported")
        assert claims.held() == set()


class TestImportFence:
    """The mid-flight half of the fence.

    filter_list stops an abandoned album being SEARCHED. This stops one that was
    already downloading from being IMPORTED -- the irreversible act, and the only
    point at which two stacks publishing the same album becomes visible
    downstream. Per the pn-pipeline lesson: ask at the moment of the irreversible
    act, not once upstream, because a check at a phase boundary does not bind a
    phase that re-runs.
    """

    def _album(self):
        return {"album_id": 42, "artist": "A", "title": "T", "year": "2000",
                "release_type": "Album", "files": []}

    def test_an_abandoned_album_is_not_imported(self, s, monkeypatch):
        from soularr import claims, importer
        claims.reset()
        claims.track([42])
        monkeypatch.setattr(s, "renew_claims_remote", MagicMock(return_value=[42]))
        claims.heartbeat_once()
        assert s.is_abandoned(42) is True

        move = MagicMock()
        monkeypatch.setattr(s, "move_files_to_import_folder", move)
        failed = []
        importer.process_completed_album(self._album(), failed)
        move.assert_not_called()

    def test_the_skip_is_not_a_failure(self, s, monkeypatch):
        """Nothing was learned about whether the album is obtainable, only that
        this stack lost contact. Recording it as a download failure would feed
        the denylist and could un-want the album on no evidence."""
        from soularr import claims, importer
        claims.reset()
        claims.track([42])
        monkeypatch.setattr(s, "renew_claims_remote", MagicMock(return_value=[42]))
        claims.heartbeat_once()

        monkeypatch.setattr(s, "move_files_to_import_folder", MagicMock())
        record = MagicMock()
        monkeypatch.setattr(s, "stats_record_grab", record)
        delete = MagicMock(return_value=True)
        monkeypatch.setattr(s, "delete_from_wanted", delete)
        failed = []
        importer.process_completed_album(self._album(), failed)
        assert failed == [], "an abandoned album must not enter failed_grab"
        delete.assert_not_called()
        for call in record.call_args_list:
            assert call.args[1] != "download_failed"

    def test_a_held_album_still_imports(self, s, monkeypatch):
        """The fence must not block the normal path."""
        from soularr import claims, importer
        claims.reset()
        claims.track([42])
        monkeypatch.setattr(s, "renew_claims_remote", MagicMock(return_value=[]))
        claims.heartbeat_once()

        move = MagicMock(return_value=([], False))
        monkeypatch.setattr(s, "move_files_to_import_folder", move)
        monkeypatch.setattr(s, "stats_record_grab", MagicMock())
        importer.process_completed_album(self._album(), [])
        move.assert_called_once()


class TestAdmissionFence:
    """The third fence seam.

    filter_list stops an abandoned album being SEARCHED at cycle start, and
    process_completed_album stops one being IMPORTED. Between them sits the
    windowed driver, which admits albums to slskd from a backlog assembled
    EARLIER -- so an album that cleared filter_list and was then abandoned
    would still be searched, matched and enqueued. That is not a correctness
    hole (the import is fenced) but it spends bandwidth and a peer slot on work
    this stack has already given up.
    """

    def _abandon(self, s, monkeypatch, album_id):
        from soularr import claims
        claims.reset()
        claims.track([album_id])
        monkeypatch.setattr(s, "renew_claims_remote",
                            MagicMock(return_value=[album_id]))
        claims.heartbeat_once()
        assert s.is_abandoned(album_id) is True

    def test_an_abandoned_album_is_never_searched_or_enqueued(
            self, s, monkeypatch):
        from soularr import search
        self._abandon(s, monkeypatch, 42)
        album = {"id": 42, "title": "T", "artistName": "A"}
        search_for = MagicMock(return_value=True)
        enqueue = MagicMock(return_value=True)
        monkeypatch.setattr(s, "search_for_album", search_for)
        monkeypatch.setattr(s, "enqueue_plan", enqueue)

        outcome, got = search._admit_one(album, {}, [], {})

        assert outcome == "abandoned"
        assert got is album
        search_for.assert_not_called()
        enqueue.assert_not_called()

    def test_the_abandoned_outcome_is_accounted_as_nothing(self, s):
        """It must NOT fall through to the else-branch, which treats an unknown
        outcome as a worker crash and accounts it as a miss -- that would feed
        the denylist and could un-want the album on no evidence."""
        from soularr import search
        failed_grab, failed_search, no_match_ids = [], [], set()
        album = {"id": 42, "title": "T", "artistName": "A"}
        account = MagicMock()
        import unittest.mock as _m
        with _m.patch.object(s, "account_failed_album", account):
            queued = search._record_admit_outcome(
                "abandoned", album, failed_grab, failed_search, no_match_ids)
        assert queued == 0
        assert failed_grab == []
        assert failed_search == []
        assert no_match_ids == set()
        account.assert_not_called()

    def test_a_held_album_is_still_admitted(self, s, monkeypatch):
        from soularr import claims, search
        claims.reset()
        claims.track([42])
        album = {"id": 42, "title": "T", "artistName": "A"}
        monkeypatch.setattr(s, "search_for_album", MagicMock(return_value=True))
        monkeypatch.setattr(s, "_match_album", MagicMock(return_value={"x": 1}))
        monkeypatch.setattr(s, "enqueue_plan", MagicMock(return_value=True))
        outcome, _ = search._admit_one(album, {}, [], {})
        assert outcome == "queued"


class TestCleanStopKeepsResumableClaims:
    """F-12 (config drive 2026-09-28): a clean restart released the claims of the
    albums whose transfers it left in slskd to resume. Another stack claimed
    them within seconds and downloaded them again, and the restarted stack
    refused to import its own finished copy."""

    def test_kept_ids_are_not_released(self, s, monkeypatch):
        from soularr import claims
        claims.reset()
        claims.track([1, 2, 3])
        release = MagicMock(return_value=True)
        monkeypatch.setattr(s, "release_claims_remote", release)
        claims.release_all(keep={2, 3})
        assert sorted(release.call_args.args[0]) == [1]
        assert claims.held() == set()

    def test_all_kept_makes_no_request(self, s, monkeypatch):
        from soularr import claims
        claims.reset()
        claims.track([2])
        release = MagicMock()
        monkeypatch.setattr(s, "release_claims_remote", release)
        claims.release_all(keep={2})
        release.assert_not_called()

    def test_resumable_ids_are_the_persisted_grab_list(self, s, monkeypatch, tmp_path):
        from soularr import cli
        path = tmp_path / "grab_list.json"
        path.write_text('{"7": {"album_id": 7}, "9": {"album_id": 9}}', encoding="utf-8")
        monkeypatch.setattr(s, "grab_list_file_path", str(path))
        monkeypatch.setattr(s, "remember_grab_list", lambda loaded: None)
        assert cli._resumable_album_ids() == {7, 9}

    def test_an_unreadable_grab_list_keeps_every_claim(self, s, monkeypatch, tmp_path):
        from soularr import claims, cli
        claims.reset()
        claims.track([4, 5])
        path = tmp_path / "grab_list.json"
        path.write_text("{not json", encoding="utf-8")
        monkeypatch.setattr(s, "grab_list_file_path", str(path))
        assert cli._resumable_album_ids() == {4, 5}
        claims.reset()


class TestRestartTakesResumedLeasesBack:
    """F-12's other half: a kept lease is useless unless the restarted stack
    renews it. Untracked, it lapsed at the TTL and another stack downloaded the
    album again -- F-12, ten minutes later."""

    def test_first_call_adopts_and_tracks_what_was_granted(self, s, monkeypatch):
        from soularr import claims
        claims.reset()
        adopt = MagicMock(return_value=[{"id": 7}])
        monkeypatch.setattr(s, "adopt_claims_remote", adopt)
        claims.adopt_resumed([7, 8])
        assert adopt.call_args.args[0] == [7, 8]
        # Held means the heartbeat renews it.
        assert claims.held() == {7}
        # 8 was refused; may_import asks again at import time.
        assert claims._pending_resume == set()

    def test_resuming_nothing_still_adopts(self, s, monkeypatch):
        """An empty adopt is what releases a crash's or a deleted journal's
        leftover leases."""
        from soularr import claims
        claims.reset()
        adopt = MagicMock(return_value=[])
        monkeypatch.setattr(s, "adopt_claims_remote", adopt)
        claims.adopt_resumed([])
        adopt.assert_called_once_with([])

    def test_later_calls_only_resume(self, s, monkeypatch):
        """The release-the-rest half is safe only before this process has
        claimed anything; the batch daemon reconciles every cycle."""
        from soularr import claims
        claims.reset()
        monkeypatch.setattr(s, "adopt_claims_remote", MagicMock(return_value=[]))
        claims.adopt_resumed([])
        claims.track([1])
        adopt = MagicMock()
        resume = MagicMock(return_value=[{"id": 5}])
        monkeypatch.setattr(s, "adopt_claims_remote", adopt)
        monkeypatch.setattr(s, "resume_claims_remote", resume)
        claims.adopt_resumed([1, 5])
        adopt.assert_not_called()
        # 1 is already held: not asked again.
        assert resume.call_args.args[0] == [5]
        assert claims.held() == {1, 5}

    def test_an_outage_is_retried_by_the_heartbeat(self, s, monkeypatch):
        from soularr import claims
        claims.reset()
        monkeypatch.setattr(s, "adopt_claims_remote", MagicMock(
            side_effect=requests.exceptions.ConnectionError("down")))
        claims.adopt_resumed([7])
        assert claims.held() == set()
        monkeypatch.setattr(s, "resume_claims_remote",
                            MagicMock(return_value=[{"id": 7}]))
        renew = MagicMock(return_value=[])
        monkeypatch.setattr(s, "renew_claims_remote", renew)
        claims.heartbeat_once()
        assert claims.held() == {7}
        assert set(renew.call_args.args[0]) == {7}

    def test_a_finished_album_is_not_reclaimed_by_the_retry(self, s, monkeypatch):
        from soularr import claims
        claims.reset()
        monkeypatch.setattr(s, "adopt_claims_remote", MagicMock(
            side_effect=requests.exceptions.ConnectionError("down")))
        claims.adopt_resumed([7])
        claims.release_if_held([7])
        resume = MagicMock()
        monkeypatch.setattr(s, "resume_claims_remote", resume)
        claims.heartbeat_once()
        resume.assert_not_called()


class TestAdoptClaimsRemote:
    def _resp(self, status, body=None):
        resp = MagicMock()
        resp.status_code = status
        resp.json.return_value = body
        if status >= 400:
            resp.raise_for_status.side_effect = requests.exceptions.HTTPError(str(status))
        return resp

    def test_posts_even_an_empty_list(self, s, monkeypatch):
        s.seekr_host_url = "http://seekr:8001"
        s.worker_name = "stack1"
        post = MagicMock(return_value=self._resp(200, {"albums": []}))
        monkeypatch.setattr(s.requests, "post", post)
        assert s.adopt_claims_remote([]) == []
        assert post.call_args.args[0] == "http://seekr:8001/wanted/claim/adopt"
        assert post.call_args.kwargs["json"] == {"worker": "stack1", "album_ids": []}

    def test_an_older_seekr_falls_back_to_resume(self, s, monkeypatch):
        s.seekr_host_url = "http://seekr:8001"
        s.worker_name = "stack1"
        monkeypatch.setattr(s.requests, "post",
                            MagicMock(return_value=self._resp(404)))
        resume = MagicMock(return_value=[{"id": 7}])
        monkeypatch.setattr(s, "resume_claims_remote", resume)
        assert s.adopt_claims_remote([7]) == [{"id": 7}]
        resume.assert_called_once_with([7])

    def test_a_server_error_raises(self, s, monkeypatch):
        s.seekr_host_url = "http://seekr:8001"
        s.worker_name = "stack1"
        monkeypatch.setattr(s.requests, "post",
                            MagicMock(return_value=self._resp(500)))
        with pytest.raises(requests.exceptions.HTTPError):
            s.adopt_claims_remote([7])
