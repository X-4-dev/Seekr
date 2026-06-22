"""
Tests for Phase 4.3 daemon status reporting: the best-effort atomic write_status,
the daemon-gated update_status, and version resolution.
"""
import json
import os


# --------------------------------------------------------------------------- #
# write_status
# --------------------------------------------------------------------------- #
class TestWriteStatus:
    def test_writes_valid_json_with_timestamp(self, s, tmp_path):
        path = str(tmp_path / "status.json")
        assert s.write_status(path, {"state": "running", "admitted": 3}) is True
        data = json.loads((tmp_path / "status.json").read_text(encoding="utf-8"))
        assert data["state"] == "running"
        assert data["admitted"] == 3
        assert "updated_at" in data   # always stamped

    def test_leaves_no_temp_file(self, s, tmp_path):
        s.write_status(str(tmp_path / "status.json"), {"state": "idle"})
        leftover = [p.name for p in tmp_path.iterdir() if p.suffix == ".tmp"]
        assert leftover == []

    def test_swallows_unwritable_path(self, s, tmp_path):
        # A path inside a non-existent directory can't be written; write_status must
        # return False rather than raise (status is observational, never fatal).
        bad = str(tmp_path / "no_such_dir" / "status.json")
        assert s.write_status(bad, {"state": "running"}) is False

    def test_falsy_path_is_noop(self, s):
        assert s.write_status(None, {"state": "running"}) is False

    def test_does_not_mutate_caller_dict(self, s, tmp_path):
        payload = {"state": "running"}
        s.write_status(str(tmp_path / "status.json"), payload)
        assert payload == {"state": "running"}   # updated_at added to a copy only


# --------------------------------------------------------------------------- #
# update_status  (daemon-gated)
# --------------------------------------------------------------------------- #
class TestUpdateStatus:
    def test_noop_when_not_enabled(self, s, tmp_path):
        # Default: _status_enabled is False (run-once / test suite) -> no file.
        s._status_enabled = False
        s.status_file_path = str(tmp_path / "status.json")
        s.update_status(state="running")
        assert not (tmp_path / "status.json").exists()

    def test_noop_when_no_path(self, s):
        s._status_enabled = True
        s.status_file_path = None
        # Must not raise even though there's nowhere to write.
        s.update_status(state="running")

    def test_writes_and_merges_when_enabled(self, s, tmp_path):
        s._status_enabled = True
        s.status_file_path = str(tmp_path / "status.json")
        s._status = {}
        s.update_status(state="running", admitted=2)
        s.update_status(transferring=1)   # merge, keep prior fields
        data = json.loads((tmp_path / "status.json").read_text(encoding="utf-8"))
        assert data["state"] == "running"
        assert data["admitted"] == 2
        assert data["transferring"] == 1
        assert "heartbeat" in data   # refreshed every update


# --------------------------------------------------------------------------- #
# _resolve_version
# --------------------------------------------------------------------------- #
class TestResolveVersion:
    def test_prefers_env_var(self, s, monkeypatch):
        monkeypatch.setenv("SOULARR_VERSION", "1.2.3")
        assert s._resolve_version() == "1.2.3"

    def test_returns_string_without_env(self, s, monkeypatch):
        # No env override: falls back to a git sha or "unknown" — either way a
        # non-empty string, never an exception.
        monkeypatch.delenv("SOULARR_VERSION", raising=False)
        v = s._resolve_version()
        assert isinstance(v, str) and v
