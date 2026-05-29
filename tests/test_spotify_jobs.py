"""Tests for spotify_jobs.py — the in-process job registry and the
run_job background-worker body.

The registry is module-global single-process state (the Dockerfile pins
uvicorn to one worker), so each test clears it in setUp. run_job is tested
with run_spotify_import patched out, since the import itself is exercised
in test_import_spotify.py."""

from __future__ import annotations

import unittest
from types import SimpleNamespace
from unittest.mock import patch

import spotify_jobs
from sources.spotify import SpotifyError


class _RegistryFixture(unittest.TestCase):
    def setUp(self):
        spotify_jobs._jobs.clear()

    def tearDown(self):
        spotify_jobs._jobs.clear()


class NewJobTest(_RegistryFixture):
    def test_new_job_seeds_queued_record(self):
        jid = spotify_jobs.new_job("pl123", dry_run=False, workers=2)
        snap = spotify_jobs.snapshot(jid)
        self.assertEqual(snap["status"], "queued")
        self.assertEqual(snap["playlist_id"], "pl123")
        self.assertEqual(snap["workers"], 2)
        self.assertEqual(snap["progress"], {"done": 0, "total": 0})
        self.assertIsNone(snap["result"])
        self.assertIsNotNone(snap["started_at"])

    def test_ids_are_unique(self):
        ids = {spotify_jobs.new_job("p", False, 1) for _ in range(20)}
        self.assertEqual(len(ids), 20)

    def test_eviction_caps_at_max(self):
        for _ in range(spotify_jobs._MAX_JOBS + 5):
            spotify_jobs.new_job("p", False, 1)
        self.assertEqual(len(spotify_jobs._jobs), spotify_jobs._MAX_JOBS)


class SnapshotAndListTest(_RegistryFixture):
    def test_snapshot_unknown_is_none(self):
        self.assertIsNone(spotify_jobs.snapshot("nope"))

    def test_snapshot_copies_progress(self):
        jid = spotify_jobs.new_job("p", False, 1)
        snap = spotify_jobs.snapshot(jid)
        snap["progress"]["done"] = 99  # mutate the copy
        self.assertEqual(spotify_jobs.snapshot(jid)["progress"]["done"], 0)

    def test_update_job_unknown_is_noop(self):
        spotify_jobs.update_job("nope", status="running")  # must not raise

    def test_update_job_mutates(self):
        jid = spotify_jobs.new_job("p", False, 1)
        spotify_jobs.update_job(jid, status="running")
        self.assertEqual(spotify_jobs.snapshot(jid)["status"], "running")

    def test_list_jobs_is_most_recent_first(self):
        a = spotify_jobs.new_job("a", False, 1)
        b = spotify_jobs.new_job("b", False, 1)
        listed = [j["job_id"] for j in spotify_jobs.list_jobs()]
        self.assertEqual(listed, [b, a])

    def test_list_jobs_shape(self):
        jid = spotify_jobs.new_job("a", False, 1)
        entry = spotify_jobs.list_jobs()[0]
        self.assertEqual(
            set(entry),
            {"job_id", "status", "playlist_id", "started_at",
             "finished_at", "progress"},
        )
        self.assertEqual(entry["job_id"], jid)


class RunJobTest(_RegistryFixture):
    def _job(self):
        return spotify_jobs.new_job("pl", dry_run=False, workers=2)

    def test_success_records_result_and_ok(self):
        jid = self._job()
        fake_result = SimpleNamespace(to_dict=lambda: {"artists_seen": 3})
        with patch.object(
            spotify_jobs, "run_spotify_import", return_value=fake_result,
        ):
            spotify_jobs.run_job(
                jid, db=SimpleNamespace(), sources=SimpleNamespace(),
                client_id="id", client_secret="secret",
                playlist_id="pl", dry_run=False, workers=2,
            )
        snap = spotify_jobs.snapshot(jid)
        self.assertEqual(snap["status"], "ok")
        self.assertEqual(snap["result"], {"artists_seen": 3})
        self.assertIsNotNone(snap["finished_at"])

    def test_spotify_error_records_error_status(self):
        jid = self._job()
        with patch.object(
            spotify_jobs, "run_spotify_import",
            side_effect=SpotifyError("bad token"),
        ):
            spotify_jobs.run_job(
                jid, db=SimpleNamespace(), sources=SimpleNamespace(),
                client_id="id", client_secret="secret",
                playlist_id="pl", dry_run=False, workers=2,
            )
        snap = spotify_jobs.snapshot(jid)
        self.assertEqual(snap["status"], "error")
        self.assertEqual(snap["error"], "bad token")

    def test_generic_exception_records_internal_error(self):
        jid = self._job()
        with patch.object(
            spotify_jobs, "run_spotify_import",
            side_effect=RuntimeError("boom"),
        ):
            spotify_jobs.run_job(
                jid, db=SimpleNamespace(), sources=SimpleNamespace(),
                client_id="id", client_secret="secret",
                playlist_id="pl", dry_run=False, workers=2,
            )
        snap = spotify_jobs.snapshot(jid)
        self.assertEqual(snap["status"], "error")
        self.assertIn("internal error", snap["error"])

    def test_refresh_token_persisted_via_callback(self):
        jid = self._job()
        saved = {}

        class FakeDB:
            def set_setting(self, k, v):
                saved[k] = v

        captured = {}

        def fake_import(**kwargs):
            captured["on_token_refresh"] = kwargs.get("on_token_refresh")
            captured["refresh"] = kwargs.get("spotify_refresh_token")
            return SimpleNamespace(to_dict=lambda: {})

        with patch.object(spotify_jobs, "run_spotify_import", side_effect=fake_import):
            spotify_jobs.run_job(
                jid, db=FakeDB(), sources=SimpleNamespace(),
                client_id="id", client_secret="secret",
                playlist_id="pl", dry_run=False, workers=2,
                refresh_token="rt-original",
            )
        # The callback wired in by run_job persists a rotated token.
        self.assertEqual(captured["refresh"], "rt-original")
        captured["on_token_refresh"]("rt-new")
        self.assertEqual(saved[spotify_jobs.REFRESH_TOKEN_KEY], "rt-new")


if __name__ == "__main__":
    unittest.main()
