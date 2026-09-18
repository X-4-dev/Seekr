"""Each client gets the deadline that matches ITS patience.

beets gives up after 10s, so a 504 at 9s is the right answer for it. But
WhatLastGenre sets NO timeout on its requests and does not retry a 503/504 --
any status other than 200/404 raises, and that album loses its MusicBrainz
data. On 2026-09-18, while musicbrainz.org answered slowly (4-8s to first
byte), 13 of 92 searches in five minutes were cut off at 9s, and most were
WhatLastGenre's. It would have waited for them.

Patient clients (MBF_PATIENT_CLIENTS, matched on the User-Agent prefix) get
MBF_PATIENT_TIMEOUT and MBF_PATIENT_READ_TIMEOUT instead. Still BOUNDED: a
client that waits forever is exactly the one a stall would hang forever.
"""

from __future__ import annotations

import tempfile
import threading
import time
import unittest
from pathlib import Path

from forwarder.app import Forwarder
from forwarder.cache import SearchCache
from forwarder.config import Config
from forwarder.metrics import Metrics
from forwarder.upstream import Upstream


class _SlowUpstream:
    """Answers after `delay`, recording the budget it was given."""

    def __init__(self, delay):
        self.delay = delay
        self.budgets = []

    def search(self, path, query_string, timeout=None, read_timeout=None):
        self.budgets.append((timeout, read_timeout))
        time.sleep(self.delay)
        return 200, b'{"count":1}'


def _call(app, ua, path="/ws/2/release-group", query="query=x"):
    captured = {}

    def start_response(status, headers):
        captured["status"] = status

    b"".join(app({
        "PATH_INFO": path, "QUERY_STRING": query, "REQUEST_METHOD": "GET",
        "REMOTE_ADDR": "100.64.10.20", "HTTP_USER_AGENT": ua,
    }, start_response))
    return captured["status"]


class ClientBudgetTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.cfg = Config.from_env({
            "MBF_CACHE_PATH": str(Path(self._tmp.name) / "c.db"),
            "MBF_REQUEST_TIMEOUT": "0.3",
            "MBF_PATIENT_TIMEOUT": "1.5",
            "MBF_PATIENT_READ_TIMEOUT": "7",
        })
        self.cache = SearchCache(self.cfg.cache_path, 7 * 86400, 86400)
        self.upstream = _SlowUpstream(delay=0.6)
        self.app = Forwarder(self.cfg, self.cache, self.upstream, Metrics(),
                             mirror_session=object())

    def tearDown(self):
        self.cache.close()
        self._tmp.cleanup()

    def test_beets_is_cut_off_at_the_short_deadline(self):
        self.assertEqual(_call(self.app, "beets/2.12.0 https://beets.io/"),
                         "504 Gateway Timeout")

    def test_whatlastgenre_waits_for_the_answer(self):
        self.assertEqual(_call(self.app, "whatlastgenre/0.2.1"), "200 OK")

    def test_the_patient_budget_reaches_the_upstream(self):
        _call(self.app, "whatlastgenre/0.2.1", query="query=y")
        self.assertEqual(self.upstream.budgets[-1], (1.5, 7.0))

    def test_an_unknown_client_gets_the_short_deadline(self):
        # Unknown patience: the short deadline is the safe default, since a
        # client with a ~10s timeout would otherwise sit through a long one.
        self.assertEqual(_call(self.app, "somethingelse/1.0"), "504 Gateway Timeout")

    def test_the_patient_deadline_is_still_a_deadline(self):
        self.upstream.delay = 5.0
        started = time.monotonic()
        self.assertEqual(_call(self.app, "whatlastgenre/0.2.1", query="query=z"),
                         "504 Gateway Timeout")
        self.assertLess(time.monotonic() - started, 3.0)


class ConfigTest(unittest.TestCase):
    def test_defaults(self):
        cfg = Config.from_env({})
        self.assertIn("whatlastgenre", cfg.patient_clients)
        self.assertGreater(cfg.patient_timeout, cfg.request_timeout)
        self.assertGreater(cfg.patient_read_timeout, cfg.read_timeout)

    def test_patient_clients_are_configurable_and_can_be_emptied(self):
        cfg = Config.from_env({"MBF_PATIENT_CLIENTS": " a/ , B "})
        self.assertEqual(cfg.patient_clients, ("a/", "b"))
        self.assertEqual(Config.from_env({"MBF_PATIENT_CLIENTS": ","}).patient_clients, ())


class _Resp:
    status_code = 200
    headers = {}

    def iter_content(self, chunk_size=None):
        yield b'{"count":1}'

    def close(self):
        pass


class UpstreamBudgetTest(unittest.TestCase):
    def test_an_explicit_budget_sets_the_deadline_and_read_timeout(self):
        seen = {}

        class _Sess:
            headers = {}

            def get(self, *a, **k):
                seen["timeout"] = k["timeout"]
                return _Resp()

            def close(self):
                pass

        cfg = Config.from_env({"MBF_GLOBAL_RATE": "1000"})
        up = Upstream(cfg, Metrics(), session_factory=lambda _p: _Sess(),
                      rate_limiter_factory=lambda: type(
                          "L", (), {"acquire": lambda self, *a, **k: True})())
        up.search("/ws/2/release", "query=a", timeout=25.0, read_timeout=10.0)
        self.assertEqual(seen["timeout"], (cfg.connect_timeout, 10.0))
        up.search("/ws/2/release", "query=b")
        self.assertEqual(seen["timeout"], (cfg.connect_timeout, cfg.read_timeout))


if __name__ == "__main__":
    unittest.main()
