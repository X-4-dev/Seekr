"""
Tests for the Seekr-integration Phase 2 daemon control file (control.py):
write/read round-trip, corrupt-file tolerance, and the edge-triggered
apply_control command application onto pause_event / wake_event.
"""
import os
import json


class TestWriteReadControl:
    def test_round_trip(self, s):
        assert s.write_control(s.control_file_path, "pause", nonce=7) is True
        data = s.read_control(s.control_file_path)
        assert data == {"command": "pause", "nonce": 7}

    def test_default_nonce_is_populated(self, s):
        s.write_control(s.control_file_path, "run")
        data = s.read_control(s.control_file_path)
        assert data["command"] == "run"
        assert isinstance(data["nonce"], int)  # default time_ns() stamp

    def test_falsy_path_is_noop(self, s):
        assert s.write_control(None, "run") is False

    def test_atomic_write_leaves_no_tmp(self, s):
        s.write_control(s.control_file_path, "pause", nonce=1)
        d = os.path.dirname(s.control_file_path)
        assert not [f for f in os.listdir(d) if f.endswith(".tmp")]

    def test_read_missing_returns_none(self, s):
        assert s.read_control(s.control_file_path) is None

    def test_read_corrupt_returns_none(self, s):
        with open(s.control_file_path, "w") as f:
            f.write("{ this is not json")
        assert s.read_control(s.control_file_path) is None

    def test_read_non_dict_returns_none(self, s):
        with open(s.control_file_path, "w") as f:
            json.dump([1, 2, 3], f)
        assert s.read_control(s.control_file_path) is None

    def test_read_without_command_returns_none(self, s):
        with open(s.control_file_path, "w") as f:
            json.dump({"nonce": 1}, f)
        assert s.read_control(s.control_file_path) is None

    def test_read_without_nonce_returns_none(self, s):
        # A nonce is mandatory: apply_control is edge-triggered on it, and a nonce-less
        # payload would otherwise hit the ambiguous None==None compare on a fresh
        # daemon. write_control always stamps one, so a missing nonce is malformed.
        with open(s.control_file_path, "w") as f:
            json.dump({"command": "pause"}, f)
        assert s.read_control(s.control_file_path) is None

    def test_apply_ignores_nonce_less_command(self, s):
        # End-to-end: a hand-written nonce-less command is consistently a no-op, never
        # the apply-once-then-never behaviour the raw None==None compare would give.
        with open(s.control_file_path, "w") as f:
            json.dump({"command": "pause"}, f)
        assert s.apply_control(s.control_file_path) is None
        assert not s.pause_event.is_set()


class TestApplyControl:
    def test_pause_sets_pause_event(self, s):
        s.write_control(s.control_file_path, "pause", nonce=1)
        assert s.apply_control(s.control_file_path) == "pause"
        assert s.pause_event.is_set()

    def test_resume_clears_pause_event(self, s):
        s.pause_event.set()
        s.write_control(s.control_file_path, "resume", nonce=2)
        assert s.apply_control(s.control_file_path) == "resume"
        assert not s.pause_event.is_set()

    def test_run_sets_wake_event(self, s):
        s.write_control(s.control_file_path, "run", nonce=3)
        assert s.apply_control(s.control_file_path) == "run"
        assert s.wake_event.is_set()

    def test_unknown_command_consumes_nonce_without_acting(self, s):
        s.write_control(s.control_file_path, "explode", nonce=4)
        assert s.apply_control(s.control_file_path) is None
        assert not s.pause_event.is_set() and not s.wake_event.is_set()
        # Nonce consumed: a later re-read of the same file is a no-op too.
        assert s._last_control_nonce == 4

    def test_missing_file_is_noop(self, s):
        assert s.apply_control(s.control_file_path) is None

    def test_corrupt_file_is_noop(self, s):
        with open(s.control_file_path, "w") as f:
            f.write("garbage{")
        assert s.apply_control(s.control_file_path) is None
        assert not s.pause_event.is_set()

    def test_same_nonce_applied_only_once(self, s):
        # Edge-triggered: a command lingering in the file with an unchanged nonce is
        # applied once, not on every poll (critical so a stale "run" doesn't
        # re-collapse every sleep).
        s.write_control(s.control_file_path, "pause", nonce=9)
        assert s.apply_control(s.control_file_path) == "pause"
        # Operator manually clears pause; re-applying the SAME file must not re-pause.
        s.pause_event.clear()
        assert s.apply_control(s.control_file_path) is None
        assert not s.pause_event.is_set()

    def test_new_nonce_reapplies(self, s):
        s.write_control(s.control_file_path, "pause", nonce=10)
        s.apply_control(s.control_file_path)
        s.pause_event.clear()
        # A fresh command (new nonce) is a new edge and is applied again.
        s.write_control(s.control_file_path, "pause", nonce=11)
        assert s.apply_control(s.control_file_path) == "pause"
        assert s.pause_event.is_set()

    def test_defaults_to_global_control_path(self, s):
        # apply_control() with no arg uses soularr.control_file_path.
        s.write_control(s.control_file_path, "run", nonce=12)
        assert s.apply_control() == "run"
        assert s.wake_event.is_set()


class TestImportCommand:
    def test_apply_import_queues_a_force_import(self, s):
        s.write_control(s.control_file_path, "import", nonce=42)
        assert s.apply_control(s.control_file_path) == "import"
        assert s.tasks.snapshot()["state"] == s.tasks.QUEUED

    def test_apply_import_carries_the_nonce_through(self, s):
        # The nonce is the request's identity: completion is recorded against it
        # so the same command is not replayed after a restart.
        s.write_control(s.control_file_path, "import", nonce=42)
        s.apply_control(s.control_file_path)
        assert s.tasks._nonce == 42

    def test_apply_import_wakes_the_daemon(self, s):
        # A discrete-mode daemon parked in _interruptible_sleep must service the
        # request promptly rather than at the end of the poll interval.
        s.write_control(s.control_file_path, "import", nonce=42)
        s.apply_control(s.control_file_path)
        assert s.wake_event.is_set() is True

    def test_replayed_import_after_completion_does_not_queue(self, s):
        # run_daemon resets _last_control_nonce on start, so the SAME command is
        # re-applied; a finished pass must not run again.
        s.tasks.record_completed(42)
        s.write_control(s.control_file_path, "import", nonce=42)
        assert s.apply_control(s.control_file_path) == "import"
        assert s.tasks.snapshot()["state"] == s.tasks.IDLE

    def test_import_is_edge_triggered_like_every_other_command(self, s):
        s.write_control(s.control_file_path, "import", nonce=42)
        assert s.apply_control(s.control_file_path) == "import"
        # Same nonce, second poll: already applied.
        assert s.apply_control(s.control_file_path) is None
