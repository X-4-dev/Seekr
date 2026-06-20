"""
Tests for the Soularr WebUI Flask app: config read/write and log-path resolution.

The WebUI is a standalone process, so these exercise it directly via the Flask
test client rather than through the soularr runtime globals.
"""
import os
import json

import pytest

from soularr import webui


@pytest.fixture
def data_dir(tmp_path, monkeypatch):
    # chdir into the temp dir so the cwd fallback in _get_config_path can't pick
    # up the repo's own config.ini during tests.
    monkeypatch.chdir(tmp_path)
    return tmp_path


@pytest.fixture
def client(data_dir):
    app = webui.create_app(config_dir=str(data_dir), var_dir=str(data_dir))
    return app.test_client()


# --------------------------------------------------------------------------- #
# _get_config_path
# --------------------------------------------------------------------------- #
class TestGetConfigPath:
    def test_prefers_config_dir(self, data_dir):
        cfg = data_dir / "config.ini"
        cfg.write_text("x", encoding="utf-8")
        assert webui._get_config_path(str(data_dir)) == str(cfg)

    def test_returns_candidate_when_missing(self, data_dir):
        assert webui._get_config_path(str(data_dir)) == str(data_dir / "config.ini")


# --------------------------------------------------------------------------- #
# _resolve_log_path  (must match soularr.utils.resolve_log_path semantics)
# --------------------------------------------------------------------------- #
class TestResolveLogPath:
    def test_default_when_no_config(self, data_dir):
        assert webui._resolve_log_path(str(data_dir), str(data_dir)) == os.path.join(str(data_dir), "soularr.log")

    def test_default_when_no_logging_filename(self, data_dir):
        (data_dir / "config.ini").write_text("[Seekr]\nhost_url = http://x\n", encoding="utf-8")
        assert webui._resolve_log_path(str(data_dir), str(data_dir)) == os.path.join(str(data_dir), "soularr.log")

    def test_honours_absolute_filename(self, data_dir, tmp_path):
        # Use a platform-absolute path so this holds on both POSIX and Windows.
        abs_target = str(tmp_path / "elsewhere" / "x.log")
        assert os.path.isabs(abs_target)
        (data_dir / "config.ini").write_text(f"[Logging]\nfilename = {abs_target}\n", encoding="utf-8")
        assert webui._resolve_log_path(str(data_dir), str(data_dir)) == abs_target

    def test_relative_filename_resolved_against_var_dir(self, data_dir):
        (data_dir / "config.ini").write_text("[Logging]\nfilename = custom.log\n", encoding="utf-8")
        assert webui._resolve_log_path(str(data_dir), str(data_dir)) == os.path.join(str(data_dir), "custom.log")

    def test_expands_env_vars_like_soularr(self, data_dir, monkeypatch):
        # soularr's EnvInterpolation expands ${VAR} in config values; the viewer
        # must resolve to the same path or it tails a file that's never written.
        monkeypatch.setenv("SOULARR_TEST_LOG", "envlog.log")
        (data_dir / "config.ini").write_text("[Logging]\nfilename = ${SOULARR_TEST_LOG}\n", encoding="utf-8")
        assert webui._resolve_log_path(str(data_dir), str(data_dir)) == os.path.join(str(data_dir), "envlog.log")


# --------------------------------------------------------------------------- #
# /api/config
# --------------------------------------------------------------------------- #
class TestConfigApi:
    def test_get_missing_config(self, client):
        data = client.get("/api/config").get_json()
        assert data["exists"] is False
        assert data["content"] == ""

    def test_get_existing_config(self, client, data_dir):
        (data_dir / "config.ini").write_text("[Seekr]\nhost_url = http://x\n", encoding="utf-8")
        data = client.get("/api/config").get_json()
        assert data["exists"] is True
        assert "host_url" in data["content"]

    def test_post_writes_config(self, client, data_dir):
        body = "[Seekr]\nhost_url = http://y\n"
        resp = client.post("/api/config", json={"content": body})
        assert resp.get_json()["ok"] is True
        assert (data_dir / "config.ini").read_text(encoding="utf-8") == body

    def test_post_round_trips(self, client):
        body = "[Search Settings]\nsearch_workers = 3\n"
        client.post("/api/config", json={"content": body})
        assert client.get("/api/config").get_json()["content"] == body

    def test_post_rejects_missing_content(self, client):
        resp = client.post("/api/config", json={})
        assert resp.status_code == 400
        assert resp.get_json()["ok"] is False

    def test_post_leaves_no_temp_files(self, client, data_dir):
        client.post("/api/config", json={"content": "[Seekr]\n"})
        leftover = [p.name for p in data_dir.iterdir() if p.suffix == ".tmp"]
        assert leftover == []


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
# /
# --------------------------------------------------------------------------- #
class TestIndex:
    def test_renders(self, client):
        resp = client.get("/")
        assert resp.status_code == 200
        assert b"Soularr" in resp.data
