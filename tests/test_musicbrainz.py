"""Tests for sources/musicbrainz.py — focused on failure-mode semantics
that have caused silent data-loss bugs in the past.

The 2026-05 incident: a server-side type= filter in the /release-group
browse URL was malformed (pipe-delimited list, which MB doesn't accept),
making MB return 200 OK with release-group-count=0 for every artist.
`list_albums` then silently returned, sync_artist stamped synced_at as
if the artist had genuinely no releases, and 14k+ artists ended up with
no mb_release_group_id populated on any of their albums.

The tests here lock in two guarantees:
  1. list_albums RAISES on transport failure (not silent return).
  2. list_albums passes through MB's 200-OK-empty case as a normal empty
     iterator (an artist legitimately having no release groups is fine).
"""

from __future__ import annotations

import unittest
from unittest.mock import patch

from sources.musicbrainz import MusicBrainzClient, MusicBrainzError


def _make_client() -> MusicBrainzClient:
    return MusicBrainzClient(
        token="", user_agent="seekr-test/1.0 ( test@example.com )",
    )


class ListAlbumsFailureTest(unittest.TestCase):
    def test_raises_when_get_returns_none(self):
        """get_json returns None on HTTP/transport failure. list_albums must
        surface that as an exception so sync_artist refuses to stamp
        synced_at and the artist is retried on the next pass."""
        client = _make_client()
        with patch.object(client, "get", return_value=None):
            with self.assertRaises(MusicBrainzError):
                list(client.list_albums("d818f471-6f94-4758-8ef6-55c45f29c328"))

    def test_empty_200_passes_through(self):
        """A real artist with zero release groups (or one whose releases
        have all been merged away) is a legitimate 200-OK with an empty
        list. That must NOT raise — it should just yield nothing."""
        client = _make_client()
        empty_body = {
            "release-group-count": 0,
            "release-group-offset": 0,
            "release-groups": [],
        }
        with patch.object(client, "get", return_value=empty_body):
            result = list(
                client.list_albums("d818f471-6f94-4758-8ef6-55c45f29c328")
            )
        self.assertEqual(result, [])


class ListAlbumsQueryShapeTest(unittest.TestCase):
    def test_no_type_filter_in_params(self):
        """Regression guard for the 2026-05 incident: the request must NOT
        carry a `type=` param. MB's browse endpoint doesn't accept the
        pipe-delimited list we used to send, and matched zero results for
        every artist. Client-side _classify handles type filtering."""
        client = _make_client()
        captured: list[dict] = []

        def fake_get(_path, params=None):
            captured.append(dict(params or {}))
            return {
                "release-group-count": 0,
                "release-groups": [],
            }

        with patch.object(client, "get", side_effect=fake_get):
            list(client.list_albums("d818f471-6f94-4758-8ef6-55c45f29c328"))

        self.assertEqual(len(captured), 1)
        self.assertNotIn(
            "type", captured[0],
            "list_albums must not send a type= filter — MB doesn't accept the "
            "pipe-delimited list, and client-side _classify already filters.",
        )
        # Sanity: the other params we DO need are still there.
        self.assertEqual(
            captured[0].get("artist"), "d818f471-6f94-4758-8ef6-55c45f29c328",
        )
        self.assertEqual(captured[0].get("limit"), 100)


if __name__ == "__main__":
    unittest.main()
