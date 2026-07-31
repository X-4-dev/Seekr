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

    def test_missing_release_group_count_raises(self):
        """The page count is what tells "that was everything" apart from
        "that was page 1 of 9". Defaulting a missing count to 0 made the
        offset check pass immediately, so the discography was truncated to
        the first 100 release groups, no error was raised, and sync_artist
        stamped synced_at on the truncated result — the same silent
        truncation this module's other guards exist to prevent."""
        client = _make_client()
        body = {
            "release-groups": [
                {"id": f"rg{i}", "title": f"RG{i}", "primary-type": "Album"}
                for i in range(100)
            ],
        }  # no release-group-count
        with patch.object(client, "get", return_value=body):
            with self.assertRaises(MusicBrainzError):
                list(client.list_albums("artist-uuid"))

    def test_non_integer_release_group_count_raises(self):
        client = _make_client()
        body = {
            "release-group-count": "lots",
            "release-groups": [
                {"id": "rg1", "title": "RG1", "primary-type": "Album"},
            ],
        }
        with patch.object(client, "get", return_value=body):
            with self.assertRaises(MusicBrainzError):
                list(client.list_albums("artist-uuid"))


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


class ResolveArtistTest(unittest.TestCase):
    """resolve_artist shares the shape of the Deezer fix: normalize_title
    comparison instead of raw .lower(), and a logged best-effort fallback
    (ranked by MB search `score`) instead of a blind artists[0]."""

    def _resolve(self, name, artists):
        client = _make_client()
        with patch.object(client, "get", return_value={"artists": artists}):
            return client.resolve_artist(name)

    @staticmethod
    def _artist(uuid, name, score=0):
        return {"id": uuid, "name": name, "score": score}

    def test_none_when_no_results(self):
        self.assertIsNone(self._resolve("Nobody", []))

    def test_punctuation_insensitive_match(self):
        rid = self._resolve(
            "Rag’n’Bone Man",                                  # curly U+2019
            [self._artist("uuid-rag", "Rag'n'Bone Man", score=100)],
        )
        self.assertEqual(rid, "uuid-rag")

    def test_score_breaks_ties_among_same_name(self):
        rid = self._resolve(
            "The Beatles",
            [
                self._artist("uuid-low", "The Beatles", score=50),
                self._artist("uuid-high", "The Beatles", score=100),
            ],
        )
        self.assertEqual(rid, "uuid-high")

    def test_no_name_match_picks_best_score_not_first(self):
        rid = self._resolve(
            "Unmatchable Name",
            [
                self._artist("uuid-a", "Something Else", score=40),
                self._artist("uuid-b", "Another Thing", score=90),
            ],
        )
        self.assertEqual(rid, "uuid-b")

    def test_score_as_string_is_coerced(self):
        """MB has historically returned score as a string; must not crash."""
        rid = self._resolve(
            "Mismatch",
            [
                self._artist("uuid-a", "X", score="55"),
                self._artist("uuid-b", "Y", score="80"),
            ],
        )
        self.assertEqual(rid, "uuid-b")


class ClassifyTest(unittest.TestCase):
    """_classify prefers a recognised secondary type over the primary."""

    def test_secondary_type_wins(self):
        rg = {"primary-type": "Album", "secondary-types": ["Compilation"]}
        self.assertEqual(MusicBrainzClient._classify(rg), "Compilation")

    def test_primary_type_when_no_secondary(self):
        rg = {"primary-type": "Album", "secondary-types": []}
        self.assertEqual(MusicBrainzClient._classify(rg), "Album")

    def test_unknown_primary_is_other(self):
        self.assertEqual(MusicBrainzClient._classify({"primary-type": "Mystery"}), "Other")


class ListAlbumsParseTest(unittest.TestCase):
    def test_parses_and_paginates(self):
        client = _make_client()
        page1 = {
            "release-group-count": 2,
            "release-groups": [
                {"id": "rg1", "title": "First", "primary-type": "Album",
                 "first-release-date": "1994-08-22"},
            ],
        }
        page2 = {
            "release-group-count": 2,
            "release-groups": [
                {"id": "rg2", "title": "Second", "primary-type": "EP",
                 "first-release-date": "1700"},  # out-of-range year -> None
            ],
        }
        with patch.object(client, "get", side_effect=[page1, page2]):
            albums = list(client.list_albums("artist-uuid"))
        self.assertEqual([a.title for a in albums], ["First", "Second"])
        self.assertEqual(albums[0].year, 1994)
        self.assertEqual(albums[0].source_album_id, "rg1")
        self.assertEqual(albums[1].release_type, "EP")
        self.assertIsNone(albums[1].year)


class FetchTracksTest(unittest.TestCase):
    def test_picks_earliest_official_and_parses_media(self):
        client = _make_client()
        rg_body = {"releases": [
            {"id": "rel-late", "status": "Official", "date": "2010"},
            {"id": "rel-early", "status": "Official", "date": "1994"},
        ]}
        rel_body = {"media": [
            {"position": 1, "tracks": [
                {"position": 1, "title": "Mysterons"},
                {"position": 2, "recording": {"title": "Sour Times"}},  # title via recording
            ]},
            {"position": 2, "tracks": [
                {"position": 1, "title": "Disc2"},
            ]},
        ]}
        captured = []

        def fake_get(path, params=None):
            captured.append(path)
            return rg_body if path.startswith("/release-group/") else rel_body

        with patch.object(client, "get", side_effect=fake_get):
            tracks = client.fetch_tracks("rg-id")

        # The earliest Official release (1994) was chosen.
        self.assertIn("/release/rel-early", captured[1])
        self.assertEqual(len(tracks), 3)
        self.assertEqual(tracks[1].title, "Sour Times")  # from recording fallback
        self.assertEqual(tracks[2].medium_number, 2)

    def test_none_when_rg_missing(self):
        client = _make_client()
        with patch.object(client, "get", return_value=None):
            self.assertIsNone(client.fetch_tracks("rg"))

    def test_none_when_no_releases(self):
        client = _make_client()
        with patch.object(client, "get", return_value={"releases": []}):
            self.assertIsNone(client.fetch_tracks("rg"))


if __name__ == "__main__":
    unittest.main()
