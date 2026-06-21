"""Unit tests for downloader.py - the Soularr control-API proxy shim.

Exercises the response shaping with a fake requests-like client: the status
read-through (configured/reachable/staleness annotation, never-raises on a
network fault) and the command forwarder (config short-circuit, X-API-Key
header, and the 200/401/403/5xx/unreachable -> structured-result mapping).
No network, matching the suite's offline convention.
"""

from __future__ import annotations

import unittest

import requests

import downloader


class _FakeResponse:
    def __init__(self, status_code, body=None, *, raises_json=False):
        self.status_code = status_code
        self._body = body
        self._raises_json = raises_json

    def json(self):
        if self._raises_json:
            raise ValueError("no json")
        return self._body


class _FakeHttp:
    """Records the last call and returns a canned response, or raises a
    requests exception when constructed with one."""

    def __init__(self, response=None, *, raise_exc=None):
        self._response = response
        self._raise = raise_exc
        self.calls = []

    def get(self, url, timeout=None):
        self.calls.append(("GET", url, None, timeout))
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


if __name__ == "__main__":
    unittest.main()
