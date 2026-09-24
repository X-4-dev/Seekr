"""End-to-end forwarder behaviour against a fake mirror and fake upstream.

No real network. Each test drives the whole app object, so the wiring between
router, cache, upstream and mirror proxy is exercised rather than mocked.
"""

from __future__ import annotations

import socket
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest.mock import patch

from forwarder.app import Forwarder
from forwarder.cache import SearchCache
from forwarder.config import Config
from forwarder.metrics import Metrics

MBID = "76df3287-6cda-33eb-8e9a-044b5e15ffdd"


class _Handler(BaseHTTPRequestHandler):
    body = b'{"count":1,"id":"served"}'
    status = 200
    seen: list = []

    def do_GET(self):
        type(self).seen.append(self.path)
        payload = type(self).body
        self.send_response(type(self).status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *args):
        pass


def _start_server():
    handler = type("H", (_Handler,), {"seen": []})
    srv = HTTPServer(("127.0.0.1", 0), handler)
    # shutdown() blocks until serve_forever next polls: 0.5s by default, per test.
    threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05},
                     daemon=True).start()
    return srv, handler


class _RecordingUpstream:
    def __init__(self):
        self.calls = []
        self.status = 200
        self.body = b'{"count":0}'

    def search(self, path, query_string):
        self.calls.append(path)
        return self.status, self.body


def _call(app, path, query=""):
    captured = {}

    def start_response(status, headers):
        captured["status"] = status

    body = b"".join(app({
        "PATH_INFO": path,
        "QUERY_STRING": query,
        "REQUEST_METHOD": "GET",
        "REMOTE_ADDR": "100.64.10.20",
        "HTTP_USER_AGENT": "beets/2.12.0",
    }, start_response))
    return captured["status"], body


class IntegrationTest(unittest.TestCase):
    def setUp(self):
        self.mirror_srv, self.mirror_handler = _start_server()
        port = self.mirror_srv.server_address[1]
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.cfg = Config.from_env({
            "MBF_MIRROR_URL": f"http://127.0.0.1:{port}",
            "MBF_CACHE_PATH": str(Path(self._tmp.name) / "c.db"),
        })
        self.cache = SearchCache(self.cfg.cache_path, 7 * 86400, 86400)
        self.metrics = Metrics()
        self.upstream = _RecordingUpstream()
        self.app = Forwarder(self.cfg, self.cache, self.upstream, self.metrics)

    def tearDown(self):
        try:
            self.mirror_srv.shutdown()
        except Exception:
            pass
        self.mirror_srv.server_close()
        self.cache.close()
        self._tmp.cleanup()

    def test_lookup_reaches_the_real_mirror_server(self):
        status, body = _call(self.app, f"/ws/2/release/{MBID}", "inc=recordings")
        self.assertEqual(status, "200 OK")
        self.assertIn(b"served", body)
        self.assertEqual(len(self.mirror_handler.seen), 1)

    def test_browse_reaches_the_mirror_and_never_upstream(self):
        _call(self.app, "/ws/2/release-group", f"artist={MBID}&limit=100")
        self.assertEqual(len(self.mirror_handler.seen), 1)
        self.assertEqual(self.upstream.calls, [])

    def test_the_mirror_receives_the_query_string_intact(self):
        # A browse is useless if limit/offset are dropped in transit.
        _call(self.app, "/ws/2/release-group", f"artist={MBID}&limit=100&offset=200")
        seen = self.mirror_handler.seen[0]
        self.assertIn("limit=100", seen)
        self.assertIn("offset=200", seen)

    def test_mirror_down_falls_back_through_the_metered_upstream(self):
        port = self.mirror_srv.server_address[1]
        self.mirror_srv.shutdown()
        self.mirror_srv.server_close()
        # A connect to the closed port is refused -- instantly on Linux, but
        # after ~2s on Windows, which retries the SYN; with the mirror
        # session's two connect retries that was 7s. Refuse at the socket
        # instead, for that port only: urllib3's retries and requests'
        # wrapping still run exactly as they would against the dead port.
        real_connect = socket.socket.connect

        def refuse_mirror(sock, address):
            if address[1] == port:
                raise ConnectionRefusedError(10061, "refused")
            return real_connect(sock, address)

        with patch.object(socket.socket, "connect", refuse_mirror):
            _call(self.app, f"/ws/2/release/{MBID}", "")
        self.assertEqual(
            len(self.upstream.calls), 1,
            "a mirror outage must degrade to upstream, not error",
        )
        self.assertIn("mirror_unreachable", self.metrics.render())
        # The route must say it FELL BACK. Labelling this "mirror" would let a
        # deployment run for months on the upstream path with every log line
        # claiming the mirror served it.
        self.assertIn('route="mirror_fallback"', self.metrics.render())
        self.assertNotIn('route="mirror"', self.metrics.render())

    def test_cache_unavailable_still_serves(self):
        self.cache.close()  # subsequent cache calls raise
        status, _ = _call(self.app, "/ws/2/release", "query=abc")
        self.assertEqual(
            status, "200 OK",
            "the cache is an optimisation, never a dependency",
        )
        self.assertIn("cache_error", self.metrics.render())

    def test_search_result_is_cached_across_calls_end_to_end(self):
        self.upstream.body = b'{"count":5}'
        _call(self.app, "/ws/2/release", "query=abc")
        _call(self.app, "/ws/2/release", "query=abc")
        self.assertEqual(len(self.upstream.calls), 1)


if __name__ == "__main__":
    unittest.main()
