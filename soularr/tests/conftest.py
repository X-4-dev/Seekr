"""
Shared pytest fixtures for the Soularr test suite.

soularr.py is a flat module that keeps most of its configuration in module-level
globals which its functions read directly. To test those functions in isolation
we (a) import the module once, (b) reset every mutable global to a known default
before each test, and (c) patch out the network client and time.sleep so nothing
ever touches a real slskd/Seekr instance or actually waits.
"""
import ipaddress
import sys
import os
import socket
import threading
from unittest.mock import MagicMock

import pytest
import requests

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import soularr  # noqa: E402


# ---------------------------------------------------------------------------
# No test may open a connection off this machine, or resolve a name that
# would lead to one.
#
# The defaults below point seekr_host_url at http://seekr:8001, and on a box
# joined to the tailnet "seekr" RESOLVES -- to the real Seekr. 58 tests that
# reached an unpatched Seekr call (delete_from_wanted, get_records, ...) were
# sending real requests to it, keyless DELETE /albums/{id}/wanted among them,
# and passing whatever came back. Nothing was red: every one of those calls
# swallows a transport failure by design.
#
# Loopback stays open for tests that stand up a local server. Anything else
# raises here, naming the test. AssertionError on purpose: it is not a
# requests.RequestException, so the code under test cannot mistake it for an
# outage and carry on. Set SOULARR_TESTS_ALLOW_NETWORK=1 to lift this.
# ---------------------------------------------------------------------------
_ALLOW_NETWORK = os.environ.get("SOULARR_TESTS_ALLOW_NETWORK") == "1"
_real_socket_connect = socket.socket.connect
_real_socket_connect_ex = socket.socket.connect_ex
_real_getaddrinfo = socket.getaddrinfo
_current_test = {"id": "<collection>"}


def _is_local_host(host) -> bool:
    if isinstance(host, bytes):
        host = host.decode("ascii", "replace")
    if host in (None, "", "localhost"):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _refuse(what):
    raise AssertionError(
        f"{_current_test['id']} tried to reach {what!r}. Tests must not touch "
        f"the network: patch the call, or point the host at a local server. "
        f"Set SOULARR_TESTS_ALLOW_NETWORK=1 if a test genuinely needs it."
    )


def _guarded_connect(self, address):
    if (not _ALLOW_NETWORK and isinstance(address, tuple)
            and not _is_local_host(address[0])):
        _refuse(address)
    return _real_socket_connect(self, address)


def _guarded_connect_ex(self, address):
    # connect_ex reports failure as an errno rather than raising, so without
    # this it would be a silent way around the guard above.
    if (not _ALLOW_NETWORK and isinstance(address, tuple)
            and not _is_local_host(address[0])):
        _refuse(address)
    return _real_socket_connect_ex(self, address)


def _guarded_getaddrinfo(host, *args, **kwargs):
    # A name lookup is where "seekr" turns into a live address, so refuse it
    # there -- before any connect, and before a slow DNS timeout off-tailnet.
    if not _ALLOW_NETWORK and not _is_local_host(host):
        _refuse(host)
    return _real_getaddrinfo(host, *args, **kwargs)


socket.socket.connect = _guarded_connect
socket.socket.connect_ex = _guarded_connect_ex
socket.getaddrinfo = _guarded_getaddrinfo


@pytest.hookimpl(tryfirst=True)
def pytest_runtest_protocol(item, nextitem):
    _current_test["id"] = item.nodeid
    return None


def _offline_verb(real):
    """requests.<verb> as the suite's default: Seekr (or anything else off
    this machine) is unreachable, instantly.

    That is what these calls met all along wherever "seekr" does not resolve
    -- CI, or off the tailnet -- and the Seekr client treats it as an outage by
    design. Loopback URLs still go through for tests with a local server; a
    test that wants Seekr to answer patches <module>.requests.<verb> itself,
    which replaces this.
    """
    def offline(url, *args, **kwargs):
        host = requests.utils.urlparse(str(url)).hostname
        if _ALLOW_NETWORK or _is_local_host(host):
            return real(url, *args, **kwargs)
        raise requests.exceptions.ConnectionError(
            f"{url} is offline in the test suite (tests/conftest.py)")
    return offline


@pytest.fixture(autouse=True)
def offline_requests(monkeypatch):
    for verb in ("get", "post", "put", "patch", "delete", "head"):
        monkeypatch.setattr(requests, verb, _offline_verb(getattr(requests, verb)))


# Sensible default values applied to soularr's config globals before each test.
# Individual tests override whatever they care about via the `s` fixture object.
_DEFAULT_GLOBALS = {
    "slskd_api_key": "test-key",
    "slskd_download_dir": "/downloads",
    # Unset by default, exactly as the shipped config leaves it: the incomplete
    # dir is slskd's own volume and Soularr only sees it where the operator has
    # mounted it in.
    "slskd_incomplete_dir": None,
    # Must be reset per test for the same reason as beets_staging_dir below: a
    # leaked path from one test file points every later one at a deleted tmp dir.
    "parked_imports_file_path": None,
    "processed_dir": None,
    # Optional beets import backend. Default off so the existing suite exercises the
    # legacy music_tag import path byte-for-byte; the beets tests set these explicitly.
    "use_beets": False,
    "needs_review_dir": None,
    # Optional divert for albums beets refuses as already-in-library. None = fall
    # back to needs_review_dir, which is what an install without the key does.
    "duplicates_dir": None,
    # Production default: an already-in-the-library album is deleted, not filed.
    # The suite matches production here rather than pinning the old behaviour —
    # the tests that exercise the divert turn it off explicitly, and a suite-only
    # default would hide every defect in the path that actually ships.
    "delete_duplicates": True,
    # Discarding is off in the suite so every existing test sees the parking
    # behaviour byte-for-byte; the discard tests set these explicitly.
    "discard_weak_matches": False,
    "discard_dir": None,
    "delete_discards": False,
    "discard_max_distance": 0.85,
    "discard_track_count": True,
    "discard_no_candidates": False,
    "discard_dry_run": False,
    "discard_retention_days": 14,
    "discard_path_check": False,
    "discard_path_check_dry_run": True,
    "discard_path_min_similarity": 0.8,
    # Audio validation is OFF in the suite (production default is log): the
    # existing tests stage text files named .flac, which mutagen would call
    # corrupt, and they must see the pre-validation behaviour byte-for-byte.
    # The validation tests set these explicitly.
    "validate_audio": "off",
    "validate_audio_workers": 1,
    "validate_audio_timeout": 120,
    "beets_config_dir": "/data/beets",
    # Must be reset per test for the same reason as musicbrainz_host below: a
    # leaked staging root makes the run-time overlay appear in tests that assert
    # no `-c` is passed. Its absence here already made `pytest tests/test_review.py
    # tests/test_beets_import.py` (any order but alphabetical) fail on a test that
    # passes alone.
    "beets_staging_dir": None,
    # Must be reset per test: a leaked host makes the run-time overlay appear in
    # tests that assert no `-c` is passed.
    "musicbrainz_host": "",
    "musicbrainz_ratelimit": 4,
    # Staging-guard quarantine. Empty in the suite = log-only, so existing tests see
    # the pre-guard behaviour byte-for-byte; guard tests set it explicitly.
    "dupe_quarantine_dir": "",
    "slskd_host_url": "http://slskd:5030",
    "seekr_host_url": "http://seekr:8001",
    # Phase 1 outbound auth. Default None = no X-API-Key header, matching the
    # original no-auth behaviour; tests that exercise auth set it explicitly.
    "seekr_api_key": None,
    "delete_searches": True,
    "stalled_speed_threshold": 100,
    "stalled_speed_polls": 12,
    "vanished_transfer_polls": 6,
    "slskd_url_base": "/",
    # Availability-probe cache window. Long enough that a test making many failure
    # calls probes once, short enough to stay a real cache; the availability tests
    # drive it explicitly.
    "slskd_health_interval": 15,
    "ignored_users": [],
    "download_filtering": False,
    "use_extension_whitelist": False,
    "extensions_whitelist": ["txt", "jpg"],
    "minimum_match_ratio": 0.5,
    "track_duration_tolerance": 10,
    "max_albums_per_run": 0,
    # Phase 1 windowed-download settings. Default off (max_active_albums 0) so the
    # existing suite exercises the original batch path byte-for-byte.
    "max_active_albums": 0,
    "not_started_grace_polls": 60,
    "queued_grace_polls": 60,
    # Wait-for-the-bytes gate (monitor._album_bytes_landed). 0 = off, so the tests
    # that drive a poll cycle to completion with no real files on disk keep working
    # unchanged; the gate's own tests (test_download_settle.py) set it explicitly
    # and put real files under a tmp_path download dir.
    "files_settle_grace": 0,
    # 0 for the same reason as files_settle_grace above: every pre-existing test
    # that cancels drives a MagicMock slskd, so a live settle wait would poll a
    # mock that never leaves the mid-enqueue window. The wait's own tests set it.
    "cancel_settle_grace": 0,
    # The untracked-transfer sweep: off, so no monitor-loop test meets a sweep it did
    # not ask for (it would read the MagicMock slskd's downloads). Its own tests
    # (test_untracked_transfers.py) drive it directly and set these.
    "untracked_sweep_interval": 0,
    "untracked_transfer_grace": 120,
    "residue_action": "quarantine",
    "max_admit_retries": 2,
    # Disk-headroom admission gate. 0 = off, so the existing suite never measures
    # a disk and never sees a disk pause; the gate's own tests set them explicitly.
    "disk_headroom_gb": 0,
    "disk_resume_gb": 0,
    # Phase 4.1 transferring-target + admit ceiling. Both 0 (= fall back to the
    # Phase 1 max_active_albums mapping) so the existing suite is unaffected.
    "max_transferring_albums": 0,
    "max_admitted_albums": 0,
    # Phase 4.4 pooled enqueue. Default 1 = inline (no pool), so the existing
    # windowed suite exercises the synchronous _refill path byte-for-byte.
    "enqueue_workers": 1,
    "remove_wanted_on_failure": True,
    "enable_search_denylist": False,
    "max_search_failures": 3,
    "denylist_decay_hours": 0,
    "enable_download_blocklist": False,
    "download_block_decay_hours": 0,
    "max_download_failures": 0,
    # Threshold of 1 = block on the first failure, matching the pre-threshold
    # behaviour most blocklist tests assert. Tests exercising the new per-peer
    # threshold override this explicitly.
    "max_peer_download_failures": 1,
    # Per-file retry cap + back-off base. Defaults mirror production (5 retries,
    # 30s base) so failed-file recovery tests that don't override them exercise
    # the original behaviour. Tests with custom clocks rely on these being set.
    "max_file_retries": 5,
    "file_retry_base_delay": 30,
    "search_workers": 1,
    "search_min_interval": 0.0,
    # Tests default to no fetch retries (keeps call-count assertions simple) and a
    # threshold of 1 (one fetch failure marks the peer broken, matching the
    # pre-resilience behaviour most fetch tests assert). Tests exercising the new
    # retry/threshold behaviour override these explicitly.
    "folder_fetch_retries": 0,
    "broken_user_threshold": 1,
    # Tests default to sequential candidate gathering; the directory-fetch
    # semaphore is left None (nullcontext) since tests don't build it. Tests
    # exercising parallel gathering override folder_fetch_workers explicitly.
    "folder_fetch_workers": 1,
    "max_concurrent_fetches": 8,
    # Phase 4.5 folder-cache TTL. 24h matches the prior inline fallback, so the
    # read-time expiry only fires for entries older than a day — never in the
    # suite's short runs (Invariant A).
    "folder_cache_ttl_hours": 24,
    # [Chat] captcha responder - off in the suite so no existing test can send.
    "enable_chat_captcha": False,
    "chat_poll_interval": 60,
    "chat_reply_cooldown_hours": 24,
    "chat_clear_bans_on_verify": True,
    "chat_extra_cues": (),
    "max_user_rejections": 3,
    "rejection_decay_hours": 168,
    # Auto-ban decay mirrors production (30 days), so bans recorded during a test
    # are still in force when it asserts on them.
    "rejection_ban_decay_hours": 720,
    "max_user_corruptions": 3,
    "corruption_decay_hours": 168,
    "corruption_ban_decay_hours": 720,
    "allowed_filetypes": ["flac", "mp3"],
    "search_blacklist": [],
    "title_blacklist": [],
    "slskd_version_supported": True,
    "per_artist_search": None,
    "enable_stats": False,
    "stats_retention_runs": 0,
    "stats_retention_days": 0,
    "stats_recorder": None,
    # Daemon (Phase 3) defaults.
    "daemon_poll_interval": 300,
    "slskd_startup_timeout": 300,
    "cache_flush_interval": 900,
    # Storage reaper. OFF in the suite (interval 0) so no existing test can
    # delete anything; its own tests set the interval explicitly. The min age
    # mirrors production so a test that forgets to set it still gets a real
    # retention window rather than "delete everything".
    "reap_interval": 0,
    "offload_enabled": False,
    "offload_mode": "pn",
    "offload_sftp_host": None,
    "offload_sftp_port": 22,
    "offload_sftp_user": None,
    "offload_sftp_key_file": None,
    "offload_known_hosts_file": None,
    "offload_host_key_fingerprint": None,
    "offload_path": None,
    "offload_margin_gb": 10.0,
    "offload_max_gb_per_pass": 25.0,
    "offload_remote_min_free_gb": 50.0,
    "offload_retry_interval": 600,
    "reap_min_age": 86400,
    "shutdown_drain_seconds": 60,
    # Phase 4.2 continuous-refresh interval. Default 1800 mirrors production, but
    # the refresher only runs in daemon continuous mode, so it's inert in the suite.
    "wanted_refresh_interval": 1800,
    "claim_poll_interval": 30,
    # Phase 4.3 status reporting is off unless the daemon turns it on, so the
    # suite never emits status files.
    "_status_enabled": False,
    # Force-import drain budget. The suite drives it explicitly where it matters.
    "force_import_drain_timeout": 900,
    # --- Globals tests mutate that had no reset ------------------------------
    #
    # Each of these is assigned by at least one test and was restored by nothing,
    # so its value leaked forward into every test that ran afterwards in the same
    # process. That is invisible in a normal `pytest tests/` run (which happens to
    # order the files favourably) and shows up only when files are named
    # explicitly in another order -- which is exactly how it wasted time once
    # already: a beets test that passes alone failed after test_review.py had run.
    #
    # Values are the module's own defaults, so a test that does not touch them
    # sees what soularr/__init__.py defines.
    "config": None,
    "slskd_timeout": None,
    "folder_cache_max_folders": 5000,
    # The per-artist ("broad") search path. A leaked value here silently changes
    # which albums a later test's search admits.
    "broad_search_concurrency": None,
    "artist_search_min_albums": None,
    "artist_search_response_limit": None,
    "artist_search_file_limit": None,
    "artist_search_timeout": None,
    "artist_search_min_response_file_count": None,
}


@pytest.fixture(autouse=True)
def reset_state(monkeypatch, tmp_path):
    """
    Reset all mutable soularr globals before every test and point file-path
    globals at a per-test temp directory. Also stubs time.sleep to a no-op so
    polling loops run instantly.
    """
    for name, value in _DEFAULT_GLOBALS.items():
        # Use copies for mutable containers so tests can't leak into each other.
        monkeypatch.setattr(soularr, name, list(value) if isinstance(value, list) else value)

    # A healthy stand-in slskd for every test. The availability gate (see
    # slskd_client.slskd_available) probes the client before admitting albums or
    # accounting a failure, so without a client here every test would run against
    # the unconfigured proxy and read as "slskd is down". Tests that want an outage
    # install their own failing mock and call invalidate_slskd_health().
    monkeypatch.setattr(soularr, "slskd", MagicMock())
    soularr.invalidate_slskd_health()
    # Module-level set, so a disrupted-search marker would otherwise leak into
    # every later test and silently stop albums being dropped.
    soularr.clear_all_search_disruptions()

    # Runtime caches.
    monkeypatch.setattr(soularr, "search_cache", {})
    monkeypatch.setattr(soularr, "folder_cache", {})
    monkeypatch.setattr(soularr, "folder_cache_dirty", False)
    monkeypatch.setattr(soularr, "failed_folders", set())
    monkeypatch.setattr(soularr, "inflight_fetches", {})
    monkeypatch.setattr(soularr, "broken_user", [])
    monkeypatch.setattr(soularr, "user_fetch_failures", {})
    monkeypatch.setattr(soularr, "user_load", {})
    monkeypatch.setattr(soularr, "folder_claims", {})
    # untracked.py's module state: the registered grab_list, in-flight enqueue keys,
    # first-seen times. A leak would make one test's transfers "tracked" in another.
    soularr.reset_untracked_state()
    monkeypatch.setattr(soularr, "user_rejections", {})
    monkeypatch.setattr(soularr, "user_corruptions", {})
    monkeypatch.setattr(soularr, "user_corruptions_lock", threading.Lock())
    monkeypatch.setattr(soularr, "download_blocklist", {})
    monkeypatch.setattr(soularr, "_last_search_time", 0.0)
    # Phase 4.4: a fresh grab_list_lock per test so a pooled-enqueue test that holds
    # it can never leak a held lock (or a deadlock) into a later test.
    monkeypatch.setattr(soularr, "grab_list_lock", threading.Lock())
    # Album ids a live import thread owns. A module-level set like the caches
    # above, so an abandoned thread's id would otherwise leak into every later
    # test and make the force import skip that album forever.
    monkeypatch.setattr(soularr, "_import_owned", set())
    monkeypatch.setattr(soularr, "_import_success_count", 0)
    # Phase 4.3 live status payload — fresh per test so accumulated fields can't leak.
    monkeypatch.setattr(soularr, "_status", {})

    # File paths -> temp dir.
    monkeypatch.setattr(soularr, "lock_file_path", str(tmp_path / ".soularr.lock"))
    monkeypatch.setattr(soularr, "config_file_path", str(tmp_path / "config.ini"))
    monkeypatch.setattr(soularr, "log_file_path", str(tmp_path / "soularr.log"))
    monkeypatch.setattr(soularr, "failure_file_path", str(tmp_path / "failure_list.txt"))
    monkeypatch.setattr(soularr, "denylist_file_path", str(tmp_path / "search_denylist.json"))
    monkeypatch.setattr(soularr, "download_blocklist_path", str(tmp_path / "download_blocklist.json"))
    monkeypatch.setattr(soularr, "rejected_users_path", str(tmp_path / "rejected_users.txt"))
    monkeypatch.setattr(soularr, "rejections_path", str(tmp_path / "rejections.json"))
    monkeypatch.setattr(soularr, "corrupt_users_path", str(tmp_path / "corrupt_users.txt"))
    monkeypatch.setattr(soularr, "corruptions_path", str(tmp_path / "corruptions.json"))
    monkeypatch.setattr(soularr, "chat_captcha_path", str(tmp_path / "chat_captcha.json"))
    monkeypatch.setattr(soularr, "folder_cache_path", str(tmp_path / "folder_cache.json"))
    monkeypatch.setattr(soularr, "grab_list_file_path", str(tmp_path / "grab_list.json"))
    monkeypatch.setattr(soularr, "stats_db_path", str(tmp_path / "stats.db"))
    monkeypatch.setattr(soularr, "status_file_path", str(tmp_path / "status.json"))
    monkeypatch.setattr(soularr, "control_file_path", str(tmp_path / "control.json"))
    monkeypatch.setattr(soularr, "disk_pause_file_path", str(tmp_path / "disk_pause.json"))
    monkeypatch.setattr(soularr, "rclone_log_path", str(tmp_path / "rclone-offload.log"))
    monkeypatch.setattr(soularr, "force_import_file_path", str(tmp_path / "force_import.json"))

    # The shutdown signal is a persistent module-level Event; clear it so a daemon
    # test that sets it can't leak a "shutting down" state into later tests.
    soularr.shutdown_event.clear()
    # Seekr Phase 2 control primitives are persistent module-level Events + a nonce;
    # reset them so a test that pauses / wakes / applies a command can't leak that
    # state into later tests.
    soularr.pause_event.clear()
    soularr.wake_event.clear()
    # The disk-headroom gate's pause is a persistent module-level Event too, and it
    # caches its last free-space measurement — reset both, or one test's full disk
    # silently suspends admission (and reports a stale disk_free_gb) in every test
    # that runs after it.
    soularr.disk_pause_event.clear()
    soularr.stop_event.clear()
    soularr.diskguard.reset()
    # The offloader keeps a worker thread, a status dict and latches at module
    # level; a pass started by one test must not report into the next.
    soularr.offload.reset()
    soularr.rclone_offload.reset()
    # Seekr's acknowledgement of the overflow box gates offloading; one test's
    # ack must not let a later test's offloader through.
    soularr.registration._state["overflow_ack"] = False
    soularr.registration._state["mode_ack"] = ""
    # The refresher's "paused, not reading the wanted list" notice is latched per
    # pause, so a test that pauses would otherwise leave it armed and silence the
    # line in every later test that pauses.
    soularr.backlog._paused_skip_logged[0] = False
    monkeypatch.setattr(soularr, "_last_control_nonce", None)
    # tasks.py keeps the force-import state machine in module globals, so a test
    # that queues a pass would otherwise leave every later test "already queued"
    # and silently refusing new requests.
    soularr.tasks.reset()
    # The reaper's interval gate is module state too: without this the first
    # test to run a pass leaves _last_reap_at set, and every later test's
    # service() call silently declines because a pass "just ran".
    soularr.reaper.reset()

    # Paths whose load failed unreadably, so saves to them are refused. A
    # module-level set like the caches above, so reset it too — otherwise a test
    # that marks a path leaks a refusal into every later test using that path.
    monkeypatch.setattr(soularr.persistence, "_unread_paths", set())

    # Stats entry points that have already logged a failure at warning. Also a
    # module-level set, so reset it or the first test to trip one silences the
    # warning for every test after it.
    monkeypatch.setattr(soularr.stats, "_warned_failures", set())
    # Read-path outage flag. Reset too, or a test that trips a read failure
    # suppresses the first-failure warning for every test after it.
    monkeypatch.setattr(soularr.stats, "_read_failing", False)

    # Never actually sleep.
    monkeypatch.setattr(soularr.time, "sleep", lambda *a, **k: None)

    # Single-instance lock is now an OS advisory lock held via a module-level fd
    # (soularr.utils._lock_fd). Clear it before and after each test so a test that
    # acquires the lock can never leak a held fd (or a "still locked" state) into
    # the next test.
    soularr.utils._lock_fd = None

    # Held/abandoned claims are module-global in soularr.claims. Clear them
    # before every test or one test's claims silently change another's
    # behaviour: _claim_limit subtracts held claims from the admission ceiling,
    # and is_abandoned gates the search, admission and import fences -- so a
    # leaked claim makes an unrelated test claim fewer albums, or skip an album
    # entirely, for no reason visible in that test.
    soularr.claims.reset()

    # The rest of the claim machinery's cross-test globals, for exactly the
    # reason above -- each of these makes an unrelated test behave differently
    # with nothing in that test to explain it:
    #   - the empty-claim backoff makes the next test's claim a silent no-op;
    #   - a set claim_wake makes a driver test look like it signalled when it
    #     did not, which is the assertion two of these tests turn on;
    #   - a leaked activity source closes over a DEAD test's grab_list, so the
    #     heartbeat releases claims the current test is holding on purpose.
    # (claims.reset() clears the activity source; the other two live in
    # soularr.backlog.)
    soularr.reset_claim_backoff()
    soularr.claim_wake_event.clear()

    # Remembered album names are module-global too. Clear them, or a name learned
    # in one test appears in another test's log assertions -- and, worse, a test
    # that means to exercise the unknown-id fallback silently gets a name.
    soularr.forget_album_names()

    yield

    if soularr.utils._lock_fd is not None:
        soularr.release_lock_file()


@pytest.fixture
def s():
    """Convenience handle to the soularr module under test."""
    return soularr


@pytest.fixture
def mock_slskd(monkeypatch):
    """Replace the global slskd proxy with a MagicMock and return it."""
    m = MagicMock()
    monkeypatch.setattr(soularr, "slskd", m)
    return m
