"""
Tests for the Soularr API Flask app: log-path resolution and Seekr endpoints.

The API server is a standalone process, so these exercise it directly via the
Flask test client rather than through the soularr runtime globals.
"""
import os
import json

import pytest

from soularr import api


@pytest.fixture
def data_dir(tmp_path, monkeypatch):
    # chdir into the temp dir so the cwd fallback in _get_config_path can't pick
    # up the repo's own config.ini during tests.
    monkeypatch.chdir(tmp_path)
    return tmp_path


@pytest.fixture
def client(data_dir):
    app = api.create_app(config_dir=str(data_dir), var_dir=str(data_dir))
    return app.test_client()


@pytest.fixture
def keyed_client(data_dir):
    # An app whose mutating control endpoints require X-API-Key: "secret".
    app = api.create_app(config_dir=str(data_dir), var_dir=str(data_dir),
                         control_api_key="secret")
    return app.test_client()


@pytest.fixture
def open_client(data_dir):
    # No key, but explicitly opted into open control (trusted-network mode).
    app = api.create_app(config_dir=str(data_dir), var_dir=str(data_dir),
                         allow_open_control=True)
    return app.test_client()


# --------------------------------------------------------------------------- #
# _get_config_path
# --------------------------------------------------------------------------- #
class TestGetConfigPath:
    def test_prefers_config_dir(self, data_dir):
        cfg = data_dir / "config.ini"
        cfg.write_text("x", encoding="utf-8")
        assert api._get_config_path(str(data_dir)) == str(cfg)

    def test_returns_candidate_when_missing(self, data_dir):
        assert api._get_config_path(str(data_dir)) == str(data_dir / "config.ini")


# --------------------------------------------------------------------------- #
# _resolve_log_path  (must match soularr.utils.resolve_log_path semantics)
# --------------------------------------------------------------------------- #
class TestResolveLogPath:
    def test_default_when_no_config(self, data_dir):
        assert api._resolve_log_path(str(data_dir), str(data_dir)) == os.path.join(str(data_dir), "soularr.log")

    def test_default_when_no_logging_filename(self, data_dir):
        (data_dir / "config.ini").write_text("[Seekr]\nhost_url = http://x\n", encoding="utf-8")
        assert api._resolve_log_path(str(data_dir), str(data_dir)) == os.path.join(str(data_dir), "soularr.log")

    def test_honours_absolute_filename(self, data_dir, tmp_path):
        # Use a platform-absolute path so this holds on both POSIX and Windows.
        abs_target = str(tmp_path / "elsewhere" / "x.log")
        assert os.path.isabs(abs_target)
        (data_dir / "config.ini").write_text(f"[Logging]\nfilename = {abs_target}\n", encoding="utf-8")
        assert api._resolve_log_path(str(data_dir), str(data_dir)) == abs_target

    def test_relative_filename_resolved_against_var_dir(self, data_dir):
        (data_dir / "config.ini").write_text("[Logging]\nfilename = custom.log\n", encoding="utf-8")
        assert api._resolve_log_path(str(data_dir), str(data_dir)) == os.path.join(str(data_dir), "custom.log")

    def test_expands_env_vars_like_soularr(self, data_dir, monkeypatch):
        # soularr's EnvInterpolation expands ${VAR} in config values; the stream
        # must resolve to the same path or it tails a file that's never written.
        monkeypatch.setenv("SOULARR_TEST_LOG", "envlog.log")
        (data_dir / "config.ini").write_text("[Logging]\nfilename = ${SOULARR_TEST_LOG}\n", encoding="utf-8")
        assert api._resolve_log_path(str(data_dir), str(data_dir)) == os.path.join(str(data_dir), "envlog.log")


# --------------------------------------------------------------------------- #
# /api/status  (Phase 4.3)
# --------------------------------------------------------------------------- #
class TestStatusApi:
    def test_missing_status_reports_not_exists(self, client):
        data = client.get("/api/status").get_json()
        assert data == {"exists": False}

    def test_returns_status_contents(self, client, data_dir):
        payload = {"state": "running", "admitted": 2, "transferring": 1,
                   "pending": 7, "heartbeat": 1234.5}
        (data_dir / "status.json").write_text(json.dumps(payload), encoding="utf-8")
        data = client.get("/api/status").get_json()
        assert data["exists"] is True
        assert data["state"] == "running"
        assert data["admitted"] == 2
        assert data["pending"] == 7

    def test_corrupt_status_reports_not_exists(self, client, data_dir):
        # A half-written / non-JSON file must not 500 the endpoint.
        (data_dir / "status.json").write_text("{not valid json", encoding="utf-8")
        data = client.get("/api/status").get_json()
        assert data == {"exists": False}


# --------------------------------------------------------------------------- #
# resolve_control_config
# --------------------------------------------------------------------------- #
class TestResolveControlConfig:
    def test_defaults_to_no_key_no_open(self, data_dir, monkeypatch):
        monkeypatch.delenv("SOULARR_API_KEY", raising=False)
        assert api.resolve_control_config(str(data_dir)) == (None, False)

    def test_reads_config_key_and_flag(self, data_dir, monkeypatch):
        monkeypatch.delenv("SOULARR_API_KEY", raising=False)
        (data_dir / "config.ini").write_text(
            "[API]\napi_key = topsecret\nallow_unauthenticated_control = true\n",
            encoding="utf-8",
        )
        assert api.resolve_control_config(str(data_dir)) == ("topsecret", True)

    def test_env_fallback_when_config_blank(self, data_dir, monkeypatch):
        monkeypatch.setenv("SOULARR_API_KEY", "fromenv")
        assert api.resolve_control_config(str(data_dir)) == ("fromenv", False)

    def test_config_expands_env_vars(self, data_dir, monkeypatch):
        monkeypatch.setenv("SOULARR_API_KEY", "expanded")
        (data_dir / "config.ini").write_text(
            "[API]\napi_key = ${SOULARR_API_KEY}\n", encoding="utf-8")
        assert api.resolve_control_config(str(data_dir)) == ("expanded", False)


# --------------------------------------------------------------------------- #
# mutating control endpoints (Phase 3): /api/run, /api/pause, /api/resume
# --------------------------------------------------------------------------- #
class TestControlApi:
    def _control(self, data_dir):
        from soularr import control
        return control.read_control(str(data_dir / "control.json"))

    def test_pause_with_key_writes_control(self, keyed_client, data_dir):
        resp = keyed_client.post("/api/pause", headers={"X-API-Key": "secret"})
        assert resp.status_code == 200
        body = resp.get_json()
        assert body["ok"] is True and body["command"] == "pause"
        assert self._control(data_dir)["command"] == "pause"

    def test_resume_with_key_writes_control(self, keyed_client, data_dir):
        resp = keyed_client.post("/api/resume", headers={"X-API-Key": "secret"})
        assert resp.status_code == 200
        assert self._control(data_dir)["command"] == "resume"

    def test_stop_with_key_writes_control(self, keyed_client, data_dir):
        resp = keyed_client.post("/api/stop", headers={"X-API-Key": "secret"})
        assert resp.status_code == 200
        assert resp.get_json()["command"] == "stop"
        assert self._control(data_dir)["command"] == "stop"

    def test_stop_without_key_is_rejected(self, keyed_client, data_dir):
        assert keyed_client.post("/api/stop").status_code == 401
        assert not (data_dir / "control.json").exists()

    def test_run_with_key_writes_control(self, keyed_client, data_dir):
        # No daemon/lock file in the test, so the SIGUSR1 wake is a no-op; the
        # command file is still written (the authoritative trigger).
        resp = keyed_client.post("/api/run", headers={"X-API-Key": "secret"})
        assert resp.status_code == 200
        body = resp.get_json()
        assert body["command"] == "run" and body["signalled"] is False
        assert self._control(data_dir)["command"] == "run"

    def test_missing_key_is_rejected(self, keyed_client, data_dir):
        resp = keyed_client.post("/api/pause")
        assert resp.status_code == 401
        assert not (data_dir / "control.json").exists()  # no command written

    def test_wrong_key_is_rejected(self, keyed_client, data_dir):
        resp = keyed_client.post("/api/pause", headers={"X-API-Key": "nope"})
        assert resp.status_code == 401
        assert not (data_dir / "control.json").exists()

    def test_non_ascii_key_is_rejected_not_500(self, keyed_client, data_dir):
        # A non-ASCII X-API-Key must produce a clean 401, not crash the constant-time
        # compare into a 500 (hmac.compare_digest raises TypeError on non-ASCII str).
        resp = keyed_client.post("/api/pause", headers={"X-API-Key": "sécret"})
        assert resp.status_code == 401
        assert not (data_dir / "control.json").exists()

    def test_no_key_configured_disables_mutating_endpoints(self, client, data_dir):
        # Default app (no key, no open opt-in): mutating endpoints refuse with 403 so
        # an unconfigured instance can't be triggered by anyone on the network.
        resp = client.post("/api/run")
        assert resp.status_code == 403
        assert not (data_dir / "control.json").exists()

    def test_open_control_allows_without_key(self, open_client, data_dir):
        resp = open_client.post("/api/pause")
        assert resp.status_code == 200
        assert self._control(data_dir)["command"] == "pause"

    def test_status_stays_open_without_key(self, keyed_client):
        # /api/status is never gated, even on a keyed app — no key in request.
        assert keyed_client.get("/api/status").status_code == 200


# --------------------------------------------------------------------------- #
# /api/stats and /stream auth gating
# --------------------------------------------------------------------------- #
class TestReadKeyGating:
    """
    /api/stats and /stream require X-API-Key when a key is configured.
    /api/status is always open. No key configured = open for all read endpoints.
    """

    def test_stats_open_when_no_key_configured(self, client):
        assert client.get("/api/stats").status_code == 200

    def test_stats_requires_key_when_configured(self, keyed_client):
        assert keyed_client.get("/api/stats").status_code == 401

    def test_stats_wrong_key_rejected(self, keyed_client):
        resp = keyed_client.get("/api/stats", headers={"X-API-Key": "nope"})
        assert resp.status_code == 401

    def test_stats_correct_key_allowed(self, keyed_client):
        resp = keyed_client.get("/api/stats", headers={"X-API-Key": "secret"})
        assert resp.status_code == 200

    def test_stream_requires_key_when_configured(self, keyed_client):
        assert keyed_client.get("/stream").status_code == 401

    def test_stream_correct_key_allowed(self, keyed_client, data_dir):
        # Provide a minimal log file so the SSE generator doesn't block.
        (data_dir / "soularr.log").write_text("line1\n", encoding="utf-8")
        resp = keyed_client.get("/stream", headers={"X-API-Key": "secret"})
        assert resp.status_code == 200

    def test_status_always_open_on_keyed_app(self, keyed_client):
        # /api/status carries no sensitive data and is always unauthenticated.
        assert keyed_client.get("/api/status").status_code == 200


# --------------------------------------------------------------------------- #
# _tail_offset
# --------------------------------------------------------------------------- #
class TestTailOffset:
    def test_empty_file_returns_zero(self, tmp_path):
        log = tmp_path / "test.log"
        log.write_bytes(b"")
        with open(str(log), "rb") as f:
            assert api._tail_offset(f, 5) == 0

    def test_fewer_lines_than_n_returns_start(self, tmp_path):
        log = tmp_path / "test.log"
        log.write_bytes(b"line1\nline2\nline3\n")
        with open(str(log), "rb") as f:
            assert api._tail_offset(f, 10) == 0

    def test_exactly_n_lines_returns_start(self, tmp_path):
        log = tmp_path / "test.log"
        log.write_bytes(b"line1\nline2\nline3\n")
        with open(str(log), "rb") as f:
            assert api._tail_offset(f, 3) == 0

    def test_last_n_lines_offset(self, tmp_path):
        log = tmp_path / "test.log"
        lines = [f"line{i}" for i in range(20)]
        log.write_bytes(("\n".join(lines) + "\n").encode())
        with open(str(log), "rb") as f:
            offset = api._tail_offset(f, 5)
        with open(str(log), "rb") as f:
            f.seek(offset)
            content = f.read().decode()
        assert content == "line15\nline16\nline17\nline18\nline19\n"


# --------------------------------------------------------------------------- #
# _tail_log generator (direct, bypasses HTTP layer to avoid streaming deadlock)
# --------------------------------------------------------------------------- #
class _TailDone(Exception):
    pass


def _raise_tail_done(_n):
    raise _TailDone()


class TestTailLog:
    def test_tail_replays_last_n_lines(self, tmp_path, monkeypatch):
        log = tmp_path / "soularr.log"
        lines = [f"line{i}" for i in range(20)]
        log.write_bytes(("\n".join(lines) + "\n").encode())
        monkeypatch.setattr(api.time, "sleep", _raise_tail_done)

        gen = api._tail_log(str(log), tail=5)
        collected = [next(gen) for _ in range(5)]
        gen.close()

        assert collected == [f"data: line{i}\n\n" for i in range(15, 20)]

    def test_tail_larger_than_file_returns_all(self, tmp_path, monkeypatch):
        log = tmp_path / "soularr.log"
        log.write_bytes(b"line1\nline2\nline3\n")
        monkeypatch.setattr(api.time, "sleep", _raise_tail_done)

        gen = api._tail_log(str(log), tail=5)
        collected = []
        try:
            for line in gen:
                collected.append(line)
        except _TailDone:
            pass

        assert collected == ["data: line1\n\n", "data: line2\n\n", "data: line3\n\n"]

    def test_no_tail_replays_all_lines(self, tmp_path, monkeypatch):
        log = tmp_path / "soularr.log"
        lines = [f"line{i}" for i in range(5)]
        log.write_bytes(("\n".join(lines) + "\n").encode())
        monkeypatch.setattr(api.time, "sleep", _raise_tail_done)

        gen = api._tail_log(str(log), tail=None)
        collected = []
        try:
            for line in gen:
                collected.append(line)
        except _TailDone:
            pass

        assert len(collected) == 5
        assert collected[0] == "data: line0\n\n"
        assert collected[-1] == "data: line4\n\n"

    def test_a_quiet_log_sends_a_keepalive(self, tmp_path, monkeypatch):
        # With no keepalive a quiet log wrote nothing for hours, so a closed
        # client was noticed only on the next log line -- here and in the
        # Seekr thread proxying the stream.
        log = tmp_path / "soularr.log"
        log.write_bytes(b"line1\n")
        clock = iter(range(0, 10_000, 10))  # 10 s per reading
        monkeypatch.setattr(api.time, "monotonic", lambda: next(clock))
        # Bounded: a generator with no keepalive would otherwise poll forever
        # here and hang the suite rather than fail it.
        polls = []

        def _sleep(_n):
            polls.append(_n)
            if len(polls) > 5:
                raise _TailDone()

        monkeypatch.setattr(api.time, "sleep", _sleep)

        gen = api._tail_log(str(log), tail=None)
        assert next(gen) == "data: line1\n\n"
        assert next(gen) == ": keepalive\n\n"
        gen.close()


# --------------------------------------------------------------------------- #
# _open_log  (must not crash when the file is momentarily absent)
# --------------------------------------------------------------------------- #
class TestOpenLog:
    def test_waits_for_file_to_reappear_instead_of_crashing(self, tmp_path, monkeypatch):
        # External rotation can delete the active log file before the writer
        # recreates it. _open_log must wait for it to come back, not raise
        # FileNotFoundError (which would kill the live /stream generator).
        log = tmp_path / "soularr.log"  # does not exist yet

        def _create_on_sleep(_seconds):
            # Simulate the writer recreating the file during the retry wait.
            log.write_bytes(b"reopened\n")

        monkeypatch.setattr(api.time, "sleep", _create_on_sleep)

        f, inode = api._open_log(str(log))
        try:
            assert f.read() == b"reopened\n"
        finally:
            f.close()


# --------------------------------------------------------------------------- #
# /stream ?tail= validation (HTTP layer)
# --------------------------------------------------------------------------- #
class TestStreamTailValidation:
    def test_tail_zero_rejected(self, client):
        resp = client.get("/stream?tail=0")
        assert resp.status_code == 400

    def test_tail_negative_rejected(self, client):
        resp = client.get("/stream?tail=-1")
        assert resp.status_code == 400

    def test_tail_non_integer_rejected(self, client):
        resp = client.get("/stream?tail=abc")
        assert resp.status_code == 400

    def test_tail_valid_returns_200(self, client, data_dir):
        (data_dir / "soularr.log").write_bytes(b"line1\n")
        resp = client.get("/stream?tail=5")
        assert resp.status_code == 200

    def test_no_tail_returns_200(self, client, data_dir):
        (data_dir / "soularr.log").write_bytes(b"line1\n")
        resp = client.get("/stream")
        assert resp.status_code == 200


# --------------------------------------------------------------------------- #
# _signal_daemon
# --------------------------------------------------------------------------- #
class TestSignalDaemon:
    def test_no_lock_file_returns_false(self, data_dir):
        assert api._signal_daemon(str(data_dir)) is False

    @pytest.mark.skipif(not hasattr(__import__("signal"), "SIGUSR1"),
                        reason="SIGUSR1 is POSIX-only")
    def test_sends_signal_to_recorded_pid(self, data_dir, monkeypatch):
        import signal as _signal
        (data_dir / ".soularr.lock").write_text("4242", encoding="utf-8")
        # The recorded pid must verify as a soularr process before we signal it;
        # 4242 isn't a real process here, so stub the identity check.
        monkeypatch.setattr(api, "_pid_is_soularr", lambda pid: True)
        sent = {}
        monkeypatch.setattr(os, "kill", lambda pid, sig: sent.update(pid=pid, sig=sig))
        assert api._signal_daemon(str(data_dir)) is True
        assert sent == {"pid": 4242, "sig": _signal.SIGUSR1}

    @pytest.mark.skipif(not hasattr(__import__("signal"), "SIGUSR1"),
                        reason="SIGUSR1 is POSIX-only")
    def test_never_signals_own_pid(self, data_dir):
        # A stale lock file carrying the API server's own pid must not self-signal.
        (data_dir / ".soularr.lock").write_text(str(os.getpid()), encoding="utf-8")
        assert api._signal_daemon(str(data_dir)) is False

    @pytest.mark.skipif(not hasattr(__import__("signal"), "SIGUSR1"),
                        reason="SIGUSR1 is POSIX-only")
    def test_never_signals_non_soularr_pid(self, data_dir, monkeypatch):
        # A stale/recycled pid that is NOT a soularr process must not be signalled —
        # SIGUSR1 would terminate an unrelated bystander. The control file is the
        # authoritative trigger, so skipping the signal is safe.
        (data_dir / ".soularr.lock").write_text("4242", encoding="utf-8")
        monkeypatch.setattr(api, "_pid_is_soularr", lambda pid: False)
        killed = []
        monkeypatch.setattr(os, "kill", lambda pid, sig: killed.append(pid))
        assert api._signal_daemon(str(data_dir)) is False
        assert killed == []  # never reached os.kill


# --------------------------------------------------------------------------- #
# /api/stats live review queue (review_dir)
# --------------------------------------------------------------------------- #
class TestStatsWindow:
    def test_window_param_echoed(self, client):
        assert client.get("/api/stats?window=30d").get_json()["window"] == "30d"

    def test_absent_window_defaults(self, client):
        assert client.get("/api/stats").get_json()["window"] == "7d"

    def test_invalid_window_falls_back_to_default(self, client):
        assert client.get("/api/stats?window=nope").get_json()["window"] == "7d"


class TestStatsReviewDir:
    def test_unconfigured_when_no_config(self, client):
        payload = client.get("/api/stats").get_json()
        assert payload["review_dir"] == {"configured": False, "albums": [],
                                         "total": 0}

    def test_reflects_folder_contents_live(self, data_dir, client):
        # config.ini is re-read per request, so writing it after app creation is
        # fine (matches _resolve_log_path's behaviour).
        review = data_dir / "review"
        album = review / "Artist - Album (2020)"
        album.mkdir(parents=True)
        (album / "01.flac").write_text("audio")
        (data_dir / "config.ini").write_text(
            f"[Import]\nneeds_review_dir = {review}\n"
        )

        payload = client.get("/api/stats").get_json()
        rd = payload["review_dir"]
        assert rd["configured"] is True
        assert [a["folder"] for a in rd["albums"]] == ["Artist - Album (2020)"]
        assert rd["albums"][0]["audio_files"] == 1

        # Operator imports the album (folder removed) -> the LIVE queue clears
        # on the next poll, unlike the stats-history review list.
        import shutil
        shutil.rmtree(album)
        payload = client.get("/api/stats").get_json()
        assert payload["review_dir"] == {"configured": True, "albums": [],
                                         "total": 0}


class TestStatsLimit:
    """?limit= sets the depth of the recent imports/review/failures lists and of
    the live review-dir listing, so the Import activity page can page through
    more than the 25 rows the panel used to render."""

    def _review_dir_with(self, data_dir, count):
        review = data_dir / "review"
        review.mkdir(parents=True, exist_ok=True)
        for i in range(count):
            album = review / f"Artist {i} - Album"
            album.mkdir()
            (album / "01.flac").write_text("audio")
        (data_dir / "config.ini").write_text(
            f"[Import]\nneeds_review_dir = {review}\n"
        )

    def test_limit_caps_the_live_review_listing(self, data_dir, client):
        self._review_dir_with(data_dir, 5)
        rd = client.get("/api/stats?limit=2").get_json()["review_dir"]
        assert len(rd["albums"]) == 2

    def test_total_reports_the_whole_queue_past_the_limit(self, data_dir, client):
        # The Downloader panel's "Needs review" counter reads this; a count taken
        # from the truncated list would stick at the limit.
        self._review_dir_with(data_dir, 5)
        rd = client.get("/api/stats?limit=2").get_json()["review_dir"]
        assert rd["total"] == 5

    def test_absent_limit_serves_the_default_depth(self, data_dir, client):
        self._review_dir_with(data_dir, 30)
        rd = client.get("/api/stats").get_json()["review_dir"]
        assert len(rd["albums"]) == 25
        assert rd["total"] == 30

    def test_limit_is_clamped_to_the_ceiling(self, data_dir, client):
        from soularr import stats
        self._review_dir_with(data_dir, 30)
        rd = client.get(
            f"/api/stats?limit={stats.RECENT_LIMIT_MAX + 1000}").get_json()["review_dir"]
        assert len(rd["albums"]) == 30   # everything there is, not everything asked for

    def test_junk_limit_does_not_fail_the_fetch(self, data_dir, client):
        self._review_dir_with(data_dir, 30)
        resp = client.get("/api/stats?limit=lots")
        assert resp.status_code == 200
        assert len(resp.get_json()["review_dir"]["albums"]) == 25


class TestImportEndpoint:
    def test_import_writes_the_control_command(self, keyed_client, data_dir):
        resp = keyed_client.post("/api/import", headers={"X-API-Key": "secret"})
        assert resp.status_code == 200
        assert resp.get_json()["command"] == "import"
        with open(os.path.join(str(data_dir), "control.json")) as f:
            assert json.load(f)["command"] == "import"

    def test_import_requires_the_api_key(self, keyed_client):
        assert keyed_client.post("/api/import").status_code == 401

    def test_import_is_refused_when_no_key_is_configured(self, client):
        # Same gate as run/pause/resume: an unconfigured instance on a shared
        # network must not be triggerable by anyone.
        assert client.post("/api/import").status_code == 403

    def test_import_is_allowed_in_open_control_mode(self, open_client):
        assert open_client.post("/api/import").status_code == 200
