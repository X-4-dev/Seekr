"""Smoke tests for sources/spotify.py:parse_playlist_arg.

This is the parser behind POST /import/spotify's `playlist` field; a
loose host check here would mean we accept playlists from arbitrary
spoofed hosts. The tightened host check (exact 'spotify.com' or
*.spotify.com) is the regression-sensitive bit."""

from __future__ import annotations

import unittest

from sources.spotify import parse_playlist_arg

# Real-looking 22-char playlist ID for the happy-path tests.
_OK_ID = "37i9dQZF1DXcBWIGoYBM5M"


class HappyPathTest(unittest.TestCase):
    def test_bare_id(self):
        self.assertEqual(parse_playlist_arg(_OK_ID), _OK_ID)

    def test_uri(self):
        self.assertEqual(parse_playlist_arg(f"spotify:playlist:{_OK_ID}"), _OK_ID)

    def test_open_spotify_url(self):
        url = f"https://open.spotify.com/playlist/{_OK_ID}"
        self.assertEqual(parse_playlist_arg(url), _OK_ID)

    def test_https_with_query_string(self):
        url = f"https://open.spotify.com/playlist/{_OK_ID}?si=abc123"
        self.assertEqual(parse_playlist_arg(url), _OK_ID)

    def test_http_scheme_accepted(self):
        # We don't force HTTPS — the ID extraction is the only thing
        # we use this URL for, never an outbound fetch.
        url = f"http://open.spotify.com/playlist/{_OK_ID}"
        self.assertEqual(parse_playlist_arg(url), _OK_ID)


class HostValidationTest(unittest.TestCase):
    """The substring-match bug (`"spotify.com" in netloc`) is the
    regression we're guarding against here."""

    def test_evil_lookalike_rejected(self):
        url = f"https://evil-spotify.com.attacker/playlist/{_OK_ID}"
        with self.assertRaises(ValueError):
            parse_playlist_arg(url)

    def test_arbitrary_subdomain_attacker_rejected(self):
        url = f"https://spotify.com.attacker.example/playlist/{_OK_ID}"
        with self.assertRaises(ValueError):
            parse_playlist_arg(url)

    def test_non_spotify_url_rejected(self):
        with self.assertRaises(ValueError):
            parse_playlist_arg(f"https://example.com/playlist/{_OK_ID}")


class MalformedInputTest(unittest.TestCase):
    def test_wrong_length_id_rejected(self):
        with self.assertRaises(ValueError):
            parse_playlist_arg("short")

    def test_non_alphanumeric_id_rejected(self):
        # 22 chars but with a hyphen (illegal in Spotify IDs).
        with self.assertRaises(ValueError):
            parse_playlist_arg("a" * 21 + "-")

    def test_wrong_uri_namespace_rejected(self):
        with self.assertRaises(ValueError):
            parse_playlist_arg(f"spotify:track:{_OK_ID}")

    def test_url_without_playlist_segment(self):
        with self.assertRaises(ValueError):
            parse_playlist_arg("https://open.spotify.com/album/" + _OK_ID)

    def test_empty_rejected(self):
        with self.assertRaises(ValueError):
            parse_playlist_arg("")


if __name__ == "__main__":
    unittest.main()
