"""GET /api/queue — the per-album live queue snapshot Seekr renders.

The endpoint is a pure file read, matching /api/status: the daemon owns the
file, the API server only serves it. That keeps the HTTP layer decoupled from
daemon internals and means an absent file is a normal state, not an error.
"""

import json
import os
import tempfile
import unittest

from soularr.api import create_app
from soularr import status as status_mod


class QueueEndpointTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        app = create_app(config_dir=self.tmp.name, var_dir=self.tmp.name)
        app.config["TESTING"] = True
        self.client = app.test_client()

    def tearDown(self):
        self.tmp.cleanup()

    def _write(self, payload):
        with open(os.path.join(self.tmp.name, "queue.json"), "w") as f:
            json.dump(payload, f)

    def test_absent_file_reports_exists_false(self):
        resp = self.client.get("/api/queue")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json(), {"exists": False})

    def test_serves_the_snapshot(self):
        self._write({"albums": [{"album_id": 7, "artist": "Radiohead",
                                 "title": "Kid A", "state": "downloading",
                                 "files": 10, "bytes_done": 5,
                                 "bytes_total": 100}]})
        body = self.client.get("/api/queue").get_json()
        self.assertTrue(body["exists"])
        self.assertEqual(body["albums"][0]["album_id"], 7)
        self.assertEqual(body["albums"][0]["state"], "downloading")

    def test_corrupt_file_reads_as_absent(self):
        with open(os.path.join(self.tmp.name, "queue.json"), "w") as f:
            f.write("{not json")
        self.assertEqual(self.client.get("/api/queue").get_json(),
                         {"exists": False})

    def test_open_when_no_key_is_configured(self):
        # No key configured means no secret to enforce, so an operator who never
        # set one keeps the behaviour they had.
        self.assertEqual(self.client.get("/api/queue").status_code, 200)


class QueueEndpointAuthTest(unittest.TestCase):
    """/api/queue is gated like /api/stats, not open like /api/status.

    It carries artist and album titles, not just the ids Seekr handed over — the
    same class of data /api/stats is gated to protect. An operator who sets a
    key has asked for the read-only endpoints to be closed, and leaking what
    they are downloading would quietly defeat that.
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        app = create_app(config_dir=self.tmp.name, var_dir=self.tmp.name,
                         control_api_key="secret")
        app.config["TESTING"] = True
        self.client = app.test_client()
        with open(os.path.join(self.tmp.name, "queue.json"), "w") as f:
            json.dump({"albums": [{"album_id": 7, "artist": "Radiohead",
                                   "title": "Kid A"}]}, f)

    def tearDown(self):
        self.tmp.cleanup()

    def test_no_key_is_refused(self):
        resp = self.client.get("/api/queue")
        self.assertEqual(resp.status_code, 401)

    def test_wrong_key_is_refused(self):
        resp = self.client.get("/api/queue", headers={"X-API-Key": "nope"})
        self.assertEqual(resp.status_code, 401)

    def test_refusal_does_not_leak_the_titles(self):
        body = self.client.get("/api/queue").get_data(as_text=True)
        self.assertNotIn("Radiohead", body)
        self.assertNotIn("Kid A", body)

    def test_correct_key_is_served(self):
        resp = self.client.get("/api/queue", headers={"X-API-Key": "secret"})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json()["albums"][0]["album_id"], 7)


class WriteQueueTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmp.name, "queue.json")

    def tearDown(self):
        self.tmp.cleanup()

    def test_writes_albums_and_stamps_updated_at(self):
        ok = status_mod.write_queue(self.path, [{"album_id": 1}])
        self.assertTrue(ok)
        with open(self.path) as f:
            body = json.load(f)
        self.assertEqual(body["albums"], [{"album_id": 1}])
        self.assertIn("updated_at", body)

    def test_falsy_path_is_a_noop(self):
        self.assertFalse(status_mod.write_queue(None, []))

    def test_leaves_no_temp_file_behind(self):
        status_mod.write_queue(self.path, [])
        self.assertEqual(os.listdir(self.tmp.name), ["queue.json"])

    def test_unwritable_path_returns_false_and_does_not_raise(self):
        # A status/queue write failure must never disturb the pipeline.
        self.assertFalse(status_mod.write_queue(
            os.path.join(self.tmp.name, "no-such-dir", "queue.json"), []))


# --- update_queue: the daemon-side publisher -------------------------------
# These are plain pytest functions rather than TestCase methods so they can take
# the monkeypatch fixture and flip soularr's module-level status globals.

def _entry(**over):
    """A grab_list entry shaped like the batch path builds it (no "album" key)."""
    entry = {
        "title": "Kid A",
        "artist": "Radiohead",
        "files": [
            {"filename": "01.flac", "size": 100,
             "status": {"bytesTransferred": 40}},
            {"filename": "02.flac", "size": 200,
             "status": {"bytesTransferred": 10}},
        ],
    }
    entry.update(over)
    return entry


def _read_queue(s):
    path = os.path.join(os.path.dirname(s.status_file_path), "queue.json")
    with open(path) as f:
        return json.load(f)


def test_update_queue_is_a_noop_when_status_reporting_is_off(s, monkeypatch):
    # Same gate as update_status: run-once/batch runs and the suite emit nothing.
    monkeypatch.setattr(s, "_status_enabled", False)
    assert s.update_queue({7: _entry()}, {7: "downloading"}) is False
    assert not os.path.exists(
        os.path.join(os.path.dirname(s.status_file_path), "queue.json"))


def test_update_queue_is_a_noop_without_a_status_path(s, monkeypatch):
    monkeypatch.setattr(s, "_status_enabled", True)
    monkeypatch.setattr(s, "status_file_path", None)
    assert s.update_queue({7: _entry()}, {7: "downloading"}) is False


def test_update_queue_keys_on_the_seekr_album_id(s, monkeypatch):
    # grab_list is a dict keyed by the Seekr album id, which is exactly the join
    # key Seekr's queue page needs.
    monkeypatch.setattr(s, "_status_enabled", True)
    assert s.update_queue({7: _entry()}, {7: "downloading"}) is True
    albums = _read_queue(s)["albums"]
    assert len(albums) == 1
    assert albums[0]["album_id"] == 7
    assert albums[0]["artist"] == "Radiohead"
    assert albums[0]["title"] == "Kid A"
    assert albums[0]["state"] == "downloading"


def test_update_queue_sums_bytes_from_the_nested_status(s, monkeypatch):
    # bytesTransferred lives on the per-file "status" sub-dict slskd_download_status
    # packs in; "size" is on the file itself.
    monkeypatch.setattr(s, "_status_enabled", True)
    s.update_queue({7: _entry()}, {7: "downloading"})
    album = _read_queue(s)["albums"][0]
    assert album["files"] == 2
    assert album["bytes_done"] == 50
    assert album["bytes_total"] == 300


def test_update_queue_tolerates_files_with_no_status_yet(s, monkeypatch):
    # Between enqueue and the first status poll a file carries no "status".
    monkeypatch.setattr(s, "_status_enabled", True)
    entry = _entry(files=[{"filename": "01.flac", "size": 100}])
    s.update_queue({7: entry}, {})
    album = _read_queue(s)["albums"][0]
    assert album["bytes_done"] == 0
    assert album["bytes_total"] == 100


def test_update_queue_reports_no_state_for_an_unclassified_album(s, monkeypatch):
    # An album whose status could not be read this cycle, or whose import is in
    # flight, is absent from state_by_id — its state is genuinely unknown, so it
    # is published as null rather than guessed at.
    monkeypatch.setattr(s, "_status_enabled", True)
    s.update_queue({7: _entry()}, {})
    assert _read_queue(s)["albums"][0]["state"] is None


def test_update_queue_prefers_the_windowed_entrys_album_record(s, monkeypatch):
    # The windowed path carries the full Seekr album under "album"; fall back to
    # it when the flat title/artist are absent.
    monkeypatch.setattr(s, "_status_enabled", True)
    entry = _entry(title=None, artist=None,
                   album={"id": 7, "title": "Amnesiac",
                          "artistName": "Radiohead"})
    s.update_queue({7: entry}, {7: "stalled"})
    album = _read_queue(s)["albums"][0]
    assert album["title"] == "Amnesiac"
    assert album["artist"] == "Radiohead"


def test_update_queue_publishes_every_admitted_album(s, monkeypatch):
    monkeypatch.setattr(s, "_status_enabled", True)
    s.update_queue({1: _entry(), 2: _entry(), 3: _entry()},
                   {1: "downloading", 2: "not_started"})
    albums = _read_queue(s)["albums"]
    assert sorted(a["album_id"] for a in albums) == [1, 2, 3]


def test_update_queue_survives_a_malformed_entry(s, monkeypatch):
    # A queue snapshot is observational; a junk entry must not raise into the
    # poll loop.
    monkeypatch.setattr(s, "_status_enabled", True)
    assert s.update_queue({7: {"files": None}}, {}) is True
    album = _read_queue(s)["albums"][0]
    assert album["files"] == 0
    assert album["bytes_total"] == 0


# --- The monitor publishes the snapshot each poll cycle --------------------

def _record_queue_calls(s, monkeypatch):
    calls = []
    monkeypatch.setattr(
        s, "update_queue",
        lambda grab_list, state_by_id: calls.append((dict(grab_list),
                                                     dict(state_by_id))))
    return calls


def test_batch_monitor_publishes_the_queue_each_cycle(s, monkeypatch):
    calls = _record_queue_calls(s, monkeypatch)
    monkeypatch.setattr(s, "save_grab_list", lambda p, g: None)
    grab_list = {7: _entry()}

    def fake_poll(grab_list, failed_grab, import_threads, lock):
        return (False, set(), {7: "downloading"})

    monkeypatch.setattr(s, "_poll_cycle", fake_poll)
    s.monitor_downloads(grab_list, [])
    assert calls, "the batch poll loop must publish the queue snapshot"
    published_grab, published_states = calls[0]
    assert 7 in published_grab
    assert published_states == {7: "downloading"}


def test_windowed_monitor_publishes_the_queue_each_cycle(s, monkeypatch):
    from collections import deque

    calls = _record_queue_calls(s, monkeypatch)
    monkeypatch.setattr(s, "save_grab_list", lambda p, g: None)
    monkeypatch.setattr(s, "_apply_not_started_grace", lambda *a, **k: None)
    monkeypatch.setattr(s, "_refill", lambda *a, **k: 0)
    s.max_active_albums = 2

    def fake_poll(grab_list, failed_grab, import_threads, lock):
        grab_list.clear()
        return (False, set(), {7: "stalled"})

    monkeypatch.setattr(s, "_poll_cycle", fake_poll)
    s.monitor_downloads_windowed({7: _entry()}, deque(), [], [], set(), {})
    assert calls, "the windowed poll loop must publish the queue snapshot"
    assert calls[0][1] == {7: "stalled"}


def test_monitor_does_not_reclassify_when_publishing(s, mock_slskd, monkeypatch):
    # Regression guard: classify_album_state mutates each album's stall counter,
    # so publishing the queue must reuse the poll cycle's classification rather
    # than calling it again — a second call per cycle halves the stall window.
    s.stalled_speed_threshold = 100
    s.stalled_speed_polls = 5
    monkeypatch.setattr(s, "save_grab_list", lambda p, g: None)
    counts = {"classify": 0, "cycles": 0}
    real = s.classify_album_state

    def counting(entry):
        counts["classify"] += 1
        return real(entry)

    monkeypatch.setattr(s, "classify_album_state", counting)
    monkeypatch.setattr(
        s, "update_queue",
        lambda grab_list, state_by_id: counts.__setitem__(
            "cycles", counts["cycles"] + 1))
    grab_list = {1: {
        "title": "T", "artist": "A",
        "files": [{"username": "u", "id": "1", "filename": "f", "file_dir": "d",
                   "size": 10,
                   "status": {"state": "InProgress", "bytesTransferred": 5,
                              "averageSpeed": 0}}],
    }}
    mock_slskd.transfers.get_download.return_value = {
        "state": "InProgress", "bytesTransferred": 5, "averageSpeed": 0}
    s.monitor_downloads(grab_list, [])
    assert counts["cycles"] > 1, "expected several poll cycles before the stall"
    assert counts["classify"] == counts["cycles"], (
        "classify_album_state must run exactly once per album per cycle")


if __name__ == "__main__":
    unittest.main()
