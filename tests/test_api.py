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
