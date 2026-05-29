"""Unit tests for the Spotify OAuth helpers and SpotifyClient auth modes.

Pure / no network: the refresh-token flow is exercised with a fake
session so we can assert on the request body and the token-rotation
callback without hitting Spotify.
"""

from __future__ import annotations

import unittest
from urllib.parse import parse_qs, urlparse

from sources.spotify import (
    SPOTIFY_AUTHORIZE_URL,
    SPOTIFY_OAUTH_SCOPES,
    SpotifyClient,
    SpotifyError,
    build_authorize_url,
)


class _FakeResp:
    def __init__(self, status_code: int, payload: dict):
        self.status_code = status_code
        self._payload = payload
        self.text = str(payload)

    def json(self) -> dict:
        return self._payload


class _FakeSession:
    """Captures the last POST and returns a canned response."""

    def __init__(self, resp: _FakeResp):
        self._resp = resp
        self.last_post: dict | None = None

    def post(self, url, headers=None, data=None, timeout=None):
        self.last_post = {"url": url, "headers": headers, "data": data}
        return self._resp


class BuildAuthorizeUrlTest(unittest.TestCase):
    def test_contains_expected_params(self):
        url = build_authorize_url("CID", "https://x/cb", "STATE")
        self.assertTrue(url.startswith(SPOTIFY_AUTHORIZE_URL + "?"))
        q = parse_qs(urlparse(url).query)
        self.assertEqual(q["client_id"], ["CID"])
        self.assertEqual(q["response_type"], ["code"])
        self.assertEqual(q["redirect_uri"], ["https://x/cb"])
        self.assertEqual(q["state"], ["STATE"])
        self.assertEqual(q["scope"], [SPOTIFY_OAUTH_SCOPES])


class RefreshFlowTest(unittest.TestCase):
    def _client(self, resp: _FakeResp, **kw) -> SpotifyClient:
        c = SpotifyClient("CID", "SECRET", **kw)
        c.session = _FakeSession(resp)  # type: ignore[assignment]
        return c

    def test_refresh_token_grant_used(self):
        c = self._client(_FakeResp(200, {"access_token": "AT"}), refresh_token="RT")
        c._authenticate()
        self.assertEqual(c._token, "AT")
        self.assertEqual(c.session.last_post["data"]["grant_type"], "refresh_token")
        self.assertEqual(c.session.last_post["data"]["refresh_token"], "RT")

    def test_client_credentials_grant_when_no_refresh_token(self):
        c = self._client(_FakeResp(200, {"access_token": "AT"}))
        c._authenticate()
        self.assertEqual(
            c.session.last_post["data"]["grant_type"], "client_credentials"
        )

    def test_rotated_refresh_token_persisted(self):
        captured: list[str] = []
        c = self._client(
            _FakeResp(200, {"access_token": "AT", "refresh_token": "NEW"}),
            refresh_token="OLD",
            on_token_refresh=captured.append,
        )
        c._authenticate()
        self.assertEqual(captured, ["NEW"])
        self.assertEqual(c._refresh_token, "NEW")

    def test_unchanged_refresh_token_not_recallbacked(self):
        captured: list[str] = []
        c = self._client(
            _FakeResp(200, {"access_token": "AT", "refresh_token": "SAME"}),
            refresh_token="SAME",
            on_token_refresh=captured.append,
        )
        c._authenticate()
        self.assertEqual(captured, [])

    def test_non_200_raises(self):
        c = self._client(
            _FakeResp(400, {"error": "invalid_client"}), refresh_token="RT"
        )
        with self.assertRaises(SpotifyError):
            c._authenticate()


if __name__ == "__main__":
    unittest.main()
