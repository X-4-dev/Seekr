"""
Tests for soularr/tasks.py — the exclusive maintenance-task state machine
behind force import: request/single-flight, the drain predicate, discovery of
untracked album folders, the per-folder import, and the service() lifecycle.
"""
import os
import json


class TestRequestForceImport:
    def test_request_moves_idle_to_queued(self, s):
        assert s.tasks.snapshot()["state"] == s.tasks.IDLE
        assert s.tasks.request_force_import(nonce=1) is True
        assert s.tasks.snapshot()["state"] == s.tasks.QUEUED

    def test_request_imposes_the_pause(self, s):
        assert s.pause_event.is_set() is False
        s.tasks.request_force_import(nonce=1)
        assert s.pause_event.is_set() is True

    def test_request_records_whether_pause_was_already_set(self, s):
        s.pause_event.set()
        s.tasks.request_force_import(nonce=1)
        # The operator paused first, so the force import did not impose it and
        # must not clear it on completion.
        assert s.tasks._pause_was_set is True

    def test_second_request_while_queued_is_refused(self, s):
        assert s.tasks.request_force_import(nonce=1) is True
        assert s.tasks.request_force_import(nonce=2) is False
        # ...and the first request's identity is untouched.
        assert s.tasks._nonce == 1

    def test_request_stamps_the_drain_deadline(self, s):
        s.force_import_drain_timeout = 900
        s.tasks.request_force_import(nonce=1)
        snap = s.tasks.snapshot()
        assert snap["drain_deadline_at"] - snap["requested_at"] == 900

    def test_snapshot_when_idle_reports_null_timestamps(self, s):
        snap = s.tasks.snapshot()
        assert snap["state"] == s.tasks.IDLE
        assert snap["requested_at"] is None
        assert snap["started_at"] is None
        assert snap["drain_deadline_at"] is None
        assert snap["last_result"] is None
        assert snap["imported"] == 0
