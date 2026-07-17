"""Unit tests for downloader.py - the Soularr control-API proxy shim.

Exercises the response shaping with a fake requests-like client: the status
read-through (configured/reachable/staleness annotation, never-raises on a
network fault), the command forwarder (config short-circuit, X-API-Key
header, and the 200/401/403/5xx/unreachable -> structured-result mapping),
the stats fetcher, and the SSE log-stream proxy generator.
No network, matching the suite's offline convention.
"""

from __future__ import annotations

import unittest

import requests

import downloader


class _FakeResponse:
    def __init__(self, status_code, body=None, *, raises_json=False, chunks=None):
        self.status_code = status_code
        self._body = body
        self._raises_json = raises_json
        self._chunks = chunks or []
        self.closed = False

    def json(self):
        if self._raises_json:
            raise ValueError("no json")
        return self._body

    def iter_content(self, chunk_size=None):
        return iter(self._chunks)

    def close(self):
        self.closed = True


class _FakeHttp:
    """Records the last call and returns a canned response, or raises a
    requests exception when constructed with one."""

    def __init__(self, response=None, *, raise_exc=None):
        self._response = response
        self._raise = raise_exc
        self.calls = []

    def get(self, url, timeout=None, headers=None, stream=False):
        self.calls.append(("GET", url, headers, timeout))
        if self._raise is not None:
            raise self._raise
        return self._response

    def post(self, url, headers=None, timeout=None):
        self.calls.append(("POST", url, headers, timeout))
        if self._raise is not None:
            raise self._raise
        return self._response


_BASE = "http://100.64.0.5:8265"


class StatusTest(unittest.TestCase):
    def test_unconfigured_url_short_circuits(self):
        http = _FakeHttp()
        result = downloader.status(None, http=http)
        self.assertEqual(result["configured"], False)
        self.assertEqual(result["reachable"], False)
        self.assertIn("SOULARR_URL", result["error"])
        self.assertEqual(http.calls, [])  # never called out

    def test_live_payload_annotated_fresh(self):
        payload = {"exists": True, "state": "running", "heartbeat": 1000.0,
                   "admitted": 3, "transferring": 2, "pending": 17}
        http = _FakeHttp(_FakeResponse(200, payload))
        result = downloader.status(_BASE, http=http, now=lambda: 1010.0)
        self.assertTrue(result["reachable"])
        self.assertTrue(result["configured"])
        self.assertEqual(result["state"], "running")
        self.assertEqual(result["heartbeat_age"], 10.0)
        self.assertFalse(result["stale"])
        # Hit the right URL with the short timeout.
        method, url, _headers, timeout = http.calls[0]
        self.assertEqual(method, "GET")
        self.assertEqual(url, "http://100.64.0.5:8265/api/status")
        self.assertEqual(timeout, downloader._TIMEOUT)

    def test_stale_heartbeat_flagged(self):
        payload = {"exists": True, "state": "running", "heartbeat": 1000.0}
        http = _FakeHttp(_FakeResponse(200, payload))
        now = 1000.0 + downloader.STALE_THRESHOLD_SECONDS + 1
        result = downloader.status(_BASE, http=http, now=lambda: now)
        self.assertTrue(result["stale"])

    def test_exists_false_has_undefined_liveness(self):
        http = _FakeHttp(_FakeResponse(200, {"exists": False}))
        result = downloader.status(_BASE, http=http, now=lambda: 5.0)
        self.assertTrue(result["reachable"])
        self.assertIsNone(result["heartbeat_age"])
        self.assertIsNone(result["stale"])

    def test_bool_heartbeat_is_not_a_number(self):
        # A stray bool must not be treated as an epoch (bool is an int subclass).
        http = _FakeHttp(_FakeResponse(200, {"exists": True, "heartbeat": True}))
        result = downloader.status(_BASE, http=http, now=lambda: 5.0)
        self.assertIsNone(result["heartbeat_age"])
        self.assertIsNone(result["stale"])

    def test_unreachable_is_structured_not_raised(self):
        http = _FakeHttp(raise_exc=requests.ConnectionError("refused"))
        result = downloader.status(_BASE, http=http)
        self.assertFalse(result["reachable"])
        self.assertTrue(result["configured"])
        self.assertIn("connection", result["error"].lower())
        # The reason string must not leak the URL.
        self.assertNotIn(_BASE, result["error"])

    def test_timeout_is_structured(self):
        http = _FakeHttp(raise_exc=requests.Timeout("slow"))
        result = downloader.status(_BASE, http=http)
        self.assertFalse(result["reachable"])
        self.assertEqual(result["error"], "timed out")

    def test_non_200_is_unreachable(self):
        http = _FakeHttp(_FakeResponse(502))
        result = downloader.status(_BASE, http=http)
        self.assertFalse(result["reachable"])
        self.assertIn("502", result["error"])

    def test_non_json_body_is_unreachable(self):
        http = _FakeHttp(_FakeResponse(200, raises_json=True))
        result = downloader.status(_BASE, http=http)
        self.assertFalse(result["reachable"])
        self.assertIn("non-JSON", result["error"])

    def test_trailing_slash_in_base_url(self):
        http = _FakeHttp(_FakeResponse(200, {"exists": False}))
        downloader.status("http://host:8265/", http=http, now=lambda: 0.0)
        self.assertEqual(http.calls[0][1], "http://host:8265/api/status")


class CommandTest(unittest.TestCase):
    def test_rejects_unknown_action(self):
        with self.assertRaises(ValueError):
            downloader.command(_BASE, "key", "explode")

    def test_no_url_short_circuits_400(self):
        http = _FakeHttp()
        code, body = downloader.command(None, "key", "run", http=http)
        self.assertEqual(code, 400)
        self.assertFalse(body["ok"])
        self.assertFalse(body["configured"])
        self.assertEqual(http.calls, [])

    def test_no_api_key_short_circuits_400(self):
        http = _FakeHttp()
        code, body = downloader.command(_BASE, None, "run", http=http)
        self.assertEqual(code, 400)
        self.assertFalse(body["ok"])
        self.assertIn("SOULARR_API_KEY", body["error"])
        self.assertEqual(http.calls, [])

    def test_success_passes_through_and_sends_key(self):
        http = _FakeHttp(_FakeResponse(200, {"ok": True, "command": "run",
                                             "signalled": True}))
        code, body = downloader.command(_BASE, "sekret", "run", http=http)
        self.assertEqual(code, 200)
        self.assertEqual(body, {"ok": True, "command": "run", "signalled": True})
        method, url, headers, timeout = http.calls[0]
        self.assertEqual(method, "POST")
        self.assertEqual(url, "http://100.64.0.5:8265/api/run")
        self.assertEqual(headers, {"X-API-Key": "sekret"})
        self.assertEqual(timeout, downloader._TIMEOUT)

    def test_pause_without_signalled_field(self):
        http = _FakeHttp(_FakeResponse(200, {"ok": True, "command": "pause"}))
        code, body = downloader.command(_BASE, "k", "pause", http=http)
        self.assertEqual(code, 200)
        self.assertEqual(body, {"ok": True, "command": "pause"})
        self.assertNotIn("signalled", body)

    def test_401_maps_to_502_config_hint(self):
        http = _FakeHttp(_FakeResponse(401, {"ok": False, "error": "bad"}))
        code, body = downloader.command(_BASE, "k", "run", http=http)
        self.assertEqual(code, 502)
        self.assertFalse(body["ok"])
        self.assertEqual(body["upstream_status"], 401)
        self.assertIn("SOULARR_API_KEY", body["error"])

    def test_403_maps_to_502_misconfig_hint(self):
        http = _FakeHttp(_FakeResponse(403, {"ok": False, "error": "no key"}))
        code, body = downloader.command(_BASE, "k", "run", http=http)
        self.assertEqual(code, 502)
        self.assertEqual(body["upstream_status"], 403)
        self.assertIn("[WebUI] api_key", body["error"])

    def test_500_surfaces_upstream_error(self):
        http = _FakeHttp(_FakeResponse(
            500, {"ok": False, "error": "failed to write control command"}))
        code, body = downloader.command(_BASE, "k", "run", http=http)
        self.assertEqual(code, 502)
        self.assertEqual(body["upstream_status"], 500)
        self.assertIn("failed to write control command", body["error"])

    def test_unreachable_maps_to_502(self):
        http = _FakeHttp(raise_exc=requests.ConnectionError("nope"))
        code, body = downloader.command(_BASE, "k", "run", http=http)
        self.assertEqual(code, 502)
        self.assertFalse(body["reachable"])
        self.assertIn("unreachable", body["error"])
        self.assertNotIn(_BASE, body["error"])


class StatsTest(unittest.TestCase):
    def test_unconfigured_url_short_circuits(self):
        http = _FakeHttp()
        result = downloader.stats(None, "key", http=http)
        self.assertFalse(result["configured"])
        self.assertFalse(result["reachable"])
        self.assertIn("SOULARR_URL", result["error"])
        self.assertEqual(http.calls, [])

    def test_sends_api_key_header(self):
        payload = {"exists": True, "totals": {}, "runs": [], "quality": [],
                   "peers": [], "failures": []}
        http = _FakeHttp(_FakeResponse(200, payload))
        downloader.stats(_BASE, "sekret", http=http)
        _, _, headers, _ = http.calls[0]
        self.assertEqual(headers, {"X-API-Key": "sekret"})

    def test_no_api_key_sends_no_auth_header(self):
        payload = {"exists": False, "totals": {}, "runs": [], "quality": [],
                   "peers": [], "failures": []}
        http = _FakeHttp(_FakeResponse(200, payload))
        downloader.stats(_BASE, None, http=http)
        _, _, headers, _ = http.calls[0]
        self.assertNotIn("X-API-Key", headers or {})

    def test_200_with_payload_returns_ok_true(self):
        payload = {"exists": True, "totals": {"runs": 5, "imported": 42,
                   "failed": 2, "bytes_downloaded": 1234},
                   "runs": [], "quality": [], "peers": [], "failures": []}
        http = _FakeHttp(_FakeResponse(200, payload))
        result = downloader.stats(_BASE, "k", http=http)
        self.assertTrue(result["ok"])
        self.assertTrue(result["configured"])
        self.assertTrue(result["reachable"])
        self.assertTrue(result["exists"])
        self.assertEqual(result["totals"]["runs"], 5)

    def test_transport_envelope_wins_over_upstream_body(self):
        # A stray reachable/ok/configured key in Soularr's stats body must not
        # clobber seekr's transport envelope (which reflects the real fetch),
        # or the UI would render an error state on a healthy 200.
        payload = {"exists": True, "reachable": False, "ok": False,
                   "configured": False, "totals": {}, "quality": [],
                   "peers": [], "failures": []}
        http = _FakeHttp(_FakeResponse(200, payload))
        result = downloader.stats(_BASE, "k", http=http)
        self.assertTrue(result["reachable"])
        self.assertTrue(result["ok"])
        self.assertTrue(result["configured"])
        self.assertTrue(result["exists"])  # non-envelope payload still flows

    def test_exists_false_passes_through(self):
        payload = {"exists": False, "totals": {}, "runs": [], "quality": [],
                   "peers": [], "failures": []}
        http = _FakeHttp(_FakeResponse(200, payload))
        result = downloader.stats(_BASE, "k", http=http)
        self.assertTrue(result["ok"])
        self.assertFalse(result["exists"])

    def test_401_returns_auth_error(self):
        http = _FakeHttp(_FakeResponse(401, {}))
        result = downloader.stats(_BASE, "wrong", http=http)
        self.assertTrue(result["auth_error"])
        self.assertTrue(result["reachable"])
        self.assertIn("SOULARR_API_KEY", result["error"])
        self.assertNotIn("ok", result)

    def test_non_200_returns_error(self):
        http = _FakeHttp(_FakeResponse(503, {}))
        result = downloader.stats(_BASE, "k", http=http)
        self.assertFalse(result.get("ok"))
        self.assertIn("503", result["error"])

    def test_non_json_body_returns_error(self):
        http = _FakeHttp(_FakeResponse(200, raises_json=True))
        result = downloader.stats(_BASE, "k", http=http)
        self.assertFalse(result.get("ok"))
        self.assertIn("non-JSON", result["error"])

    def test_connection_error_returns_unreachable(self):
        http = _FakeHttp(raise_exc=requests.ConnectionError("nope"))
        result = downloader.stats(_BASE, "k", http=http)
        self.assertFalse(result["reachable"])
        self.assertNotIn(_BASE, result["error"])

    def test_timeout_returns_unreachable(self):
        http = _FakeHttp(raise_exc=requests.Timeout("slow"))
        result = downloader.stats(_BASE, "k", http=http)
        self.assertFalse(result["reachable"])
        self.assertEqual(result["error"], "timed out")

    def test_hits_stats_url(self):
        http = _FakeHttp(_FakeResponse(200, {"exists": False, "totals": {},
                         "runs": [], "quality": [], "peers": [], "failures": []}))
        downloader.stats("http://host:8265/", "k", http=http)
        self.assertEqual(http.calls[0][1], "http://host:8265/api/stats")

    def test_window_is_forwarded_as_query_param(self):
        http = _FakeHttp(_FakeResponse(200, {"exists": False, "window": "30d",
                         "totals": {}, "quality": [], "peers": [], "failures": []}))
        downloader.stats("http://host:8265/", "k", window="30d", http=http)
        self.assertEqual(http.calls[0][1], "http://host:8265/api/stats?window=30d")

    def test_no_window_omits_query_param(self):
        http = _FakeHttp(_FakeResponse(200, {"exists": False, "totals": {},
                         "quality": [], "peers": [], "failures": []}))
        downloader.stats("http://host:8265/", "k", http=http)
        self.assertNotIn("?", http.calls[0][1])


class LogStreamTest(unittest.TestCase):
    def _drain(self, gen):
        """Collect all chunks from the generator into a single bytes value."""
        return b"".join(gen)

    def test_unconfigured_url_yields_error_event(self):
        chunks = self._drain(downloader.log_stream(None, "k"))
        self.assertIn(b"not configured", chunks)

    def test_401_yields_auth_error_event(self):
        http = _FakeHttp(_FakeResponse(401))
        chunks = self._drain(downloader.log_stream(_BASE, "k", http=http))
        self.assertIn(b"API key required", chunks)

    def test_non_200_yields_error_event(self):
        http = _FakeHttp(_FakeResponse(404))
        chunks = self._drain(downloader.log_stream(_BASE, "k", http=http))
        self.assertIn(b"404", chunks)

    def test_chunks_are_proxied(self):
        data = [b"data: line1\n\n", b"data: line2\n\n"]
        http = _FakeHttp(_FakeResponse(200, chunks=data))
        chunks = self._drain(downloader.log_stream(_BASE, "k", http=http))
        self.assertEqual(chunks, b"data: line1\n\ndata: line2\n\n")

    def test_sends_api_key_header(self):
        http = _FakeHttp(_FakeResponse(200, chunks=[]))
        self._drain(downloader.log_stream(_BASE, "sekret", http=http))
        _, _, headers, _ = http.calls[0]
        self.assertEqual(headers.get("X-API-Key"), "sekret")

    def test_no_api_key_omits_header(self):
        http = _FakeHttp(_FakeResponse(200, chunks=[]))
        self._drain(downloader.log_stream(_BASE, None, http=http))
        _, _, headers, _ = http.calls[0]
        self.assertNotIn("X-API-Key", headers)

    def test_connection_error_yields_error_event(self):
        http = _FakeHttp(raise_exc=requests.ConnectionError("nope"))
        chunks = self._drain(downloader.log_stream(_BASE, "k", http=http))
        self.assertIn(b"connection refused", chunks)

    def test_timeout_yields_error_event(self):
        http = _FakeHttp(raise_exc=requests.Timeout("slow"))
        chunks = self._drain(downloader.log_stream(_BASE, "k", http=http))
        self.assertIn(b"timed out", chunks)

    def test_response_is_closed_on_normal_exit(self):
        resp = _FakeResponse(200, chunks=[b"data: hi\n\n"])
        http = _FakeHttp(resp)
        self._drain(downloader.log_stream(_BASE, "k", http=http))
        self.assertTrue(resp.closed)

    def test_response_is_closed_on_generator_exit(self):
        """GeneratorExit (client disconnect) must still trigger resp.close()."""
        resp = _FakeResponse(200, chunks=[b"data: a\n\n", b"data: b\n\n"])
        http = _FakeHttp(resp)
        gen = downloader.log_stream(_BASE, "k", http=http)
        next(gen)  # start + receive first chunk
        gen.close()  # simulate client disconnect → GeneratorExit
        self.assertTrue(resp.closed)

    def test_hits_stream_url(self):
        http = _FakeHttp(_FakeResponse(200, chunks=[]))
        self._drain(downloader.log_stream("http://host:8265/", "k", http=http))
        self.assertEqual(http.calls[0][1], "http://host:8265/stream?tail=200")

    def test_terminal_faults_emit_fatal_event(self):
        """Every unrecoverable path must end with the `fatal` SSE frame so the
        browser stops auto-reconnecting a dead endpoint. Without it, a down or
        misconfigured Soularr produces a ~3s reconnect storm."""
        cases = [
            downloader.log_stream(None, "k"),
            downloader.log_stream(_BASE, "k", http=_FakeHttp(_FakeResponse(401))),
            downloader.log_stream(_BASE, "k", http=_FakeHttp(_FakeResponse(503))),
            downloader.log_stream(
                _BASE, "k", http=_FakeHttp(raise_exc=requests.ConnectionError("x"))
            ),
            downloader.log_stream(
                _BASE, "k", http=_FakeHttp(raise_exc=requests.Timeout("x"))
            ),
        ]
        for gen in cases:
            self.assertIn(b"event: fatal", self._drain(gen))

    def test_normal_stream_end_has_no_fatal_event(self):
        """A clean end of the upstream stream (e.g. Soularr restart) must NOT
        send `fatal` — EventSource should be allowed to reconnect on a blip."""
        http = _FakeHttp(_FakeResponse(200, chunks=[b"data: hi\n\n"]))
        chunks = self._drain(downloader.log_stream(_BASE, "k", http=http))
        self.assertNotIn(b"event: fatal", chunks)


if __name__ == "__main__":
    unittest.main()
