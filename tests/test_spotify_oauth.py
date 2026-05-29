"""Unit tests for the Spotify OAuth helpers and SpotifyClient auth modes.

Pure / no network: the refresh-token flow is exercised with a fake
session so we can assert on the request body and the token-rotation
callback without hitting Spotify.
"""

from __future__ import annotations

import unittest
from urllib.parse import parse_qs, urlparse

from unittest.mock import patch

from sources.spotify import (
    SPOTIFY_AUTHORIZE_URL,
    SPOTIFY_OAUTH_SCOPES,
    SpotifyClient,
    SpotifyError,
    build_authorize_url,
    exchange_code,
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


class ExchangeCodeTest(unittest.TestCase):
    """exchange_code uses module-level requests.post (not the session), so
    patch that. Must reject responses missing either token."""

    def test_success_returns_token_body(self):
        body = {"access_token": "AT", "refresh_token": "RT", "expires_in": 3600}
        with patch("sources.spotify.requests.post",
                   return_value=_FakeResp(200, body)):
            out = exchange_code("CID", "SECRET", "code123", "https://x/cb")
        self.assertEqual(out["refresh_token"], "RT")

    def test_non_200_raises(self):
        with patch("sources.spotify.requests.post",
                   return_value=_FakeResp(400, {"error": "bad"})):
            with self.assertRaises(SpotifyError):
                exchange_code("CID", "SECRET", "code", "https://x/cb")

    def test_missing_refresh_token_raises(self):
        with patch("sources.spotify.requests.post",
                   return_value=_FakeResp(200, {"access_token": "AT"})):
            with self.assertRaises(SpotifyError):
                exchange_code("CID", "SECRET", "code", "https://x/cb")


class _FakeGetSession:
    """Session whose .get returns canned responses in sequence; .post returns
    a fresh access token so _authenticate succeeds."""

    def __init__(self, get_responses):
        self._get_responses = list(get_responses)
        self.get_calls = []

    def get(self, url, params=None, headers=None, timeout=None):
        self.get_calls.append({"url": url, "params": params})
        return self._get_responses.pop(0)

    def post(self, url, headers=None, data=None, timeout=None):
        return _FakeResp(200, {"access_token": "AT"})


class GetAndPlaylistTest(unittest.TestCase):
    def _client(self, get_responses):
        c = SpotifyClient("CID", "SECRET")
        c.session = _FakeGetSession(get_responses)  # type: ignore[assignment]
        return c

    def test_get_authenticates_then_returns_json(self):
        c = self._client([_FakeResp(200, {"ok": True})])
        self.assertEqual(c._get("/x"), {"ok": True})
        self.assertEqual(c._token, "AT")  # lazily authenticated

    def test_404_raises_private_playlist_hint(self):
        c = self._client([_FakeResp(404, {})])
        with self.assertRaises(SpotifyError):
            c._get("/playlists/x")

    def test_401_triggers_single_reauth(self):
        # First GET 401 -> re-auth -> second GET 200.
        c = self._client([_FakeResp(401, {}), _FakeResp(200, {"ok": 1})])
        self.assertEqual(c._get("/x"), {"ok": 1})
        self.assertEqual(len(c.session.get_calls), 2)

    def test_playlist_unique_artists_dedups_and_counts(self):
        page1 = _FakeResp(200, {
            "items": [
                {"track": {"artists": [
                    {"id": "a1", "name": "Alpha"},
                    {"id": "a2", "name": "Beta"},
                ]}},
                {"track": {"artists": [{"id": "a1", "name": "Alpha"}]}},  # repeat
                {"track": {"artists": [{"id": None, "name": "skip"}]}},   # no id
            ],
            "next": "https://api.spotify.com/next",
        })
        page2 = _FakeResp(200, {
            "items": [{"track": {"artists": [{"id": "a3", "name": "Gamma"}]}}],
            "next": None,
        })
        c = self._client([page1, page2])
        artists = c.playlist_unique_artists("pl")
        by_id = {a.spotify_id: a for a in artists}
        self.assertEqual(set(by_id), {"a1", "a2", "a3"})
        self.assertEqual(by_id["a1"].track_count, 2)  # counted twice
        self.assertEqual(by_id["a2"].track_count, 1)


if __name__ == "__main__":
    unittest.main()
