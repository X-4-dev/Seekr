"""Tests for sources/deezer.py — focused on resolve_artist, which has
caused silent data-loss.

The 2026-05 incident (second order, after the MB filter bug): resolve_artist
compared names with a raw .lower() and, on no exact match, blindly returned
the top search hit. For artists whose tag name differs from Deezer's catalog
spelling by punctuation/accents (curly vs straight quotes, en-dash vs hyphen)
or script (CJK/Cyrillic vs a romanized entry), the exact match failed and the
top hit was frequently a thin tribute/karaoke/duplicate page with no
discography. Those artists got a deezer_id stored but synced zero albums, so
no album row ever received a deezer_album_id.

These tests lock in:
  1. Normalized name matching (punctuation/accent-insensitive).
  2. Among same-name candidates, the one with the larger catalog wins.
  3. No-match falls back to the most-populated result, not results[0].
  4. Empty search -> None.
"""

from __future__ import annotations

import unittest
from unittest.mock import patch

from sources.deezer import DeezerClient


def _make_client() -> DeezerClient:
    return DeezerClient(token="", user_agent="seekr-test/1.0 ( test@example.com )")


def _result(id_, name, nb_album=0, nb_fan=0):
    return {"id": id_, "name": name, "nb_album": nb_album, "nb_fan": nb_fan}


class ResolveArtistTest(unittest.TestCase):
    def _resolve(self, name, results):
        client = _make_client()
        with patch.object(client, "get", return_value={"data": results}):
            return client.resolve_artist(name)

    def test_none_when_no_results(self):
        self.assertIsNone(self._resolve("Nobody", []))

    def test_punctuation_insensitive_match(self):
        """Tag name with a curly apostrophe must match Deezer's straight one."""
        rid = self._resolve(
            "Rag’n’Bone Man",                       # curly U+2019
            [_result(99, "Rag'n'Bone Man", nb_album=7)],      # straight quote
        )
        self.assertEqual(rid, 99)

    def test_endash_vs_hyphen_match(self):
        rid = self._resolve(
            "Bachman–Turner Overdrive",                  # en-dash
            [_result(42, "Bachman-Turner Overdrive", nb_album=12)],
        )
        self.assertEqual(rid, 42)

    def test_prefers_larger_catalog_among_same_name(self):
        """The 'Cat Stevens' case: an empty duplicate page must lose to the
        populated canonical one even though both match the name exactly."""
        rid = self._resolve(
            "Cat Stevens",
            [
                _result(1, "Cat Stevens", nb_album=0, nb_fan=3),     # thin dup
                _result(2, "Cat Stevens", nb_album=30, nb_fan=900),  # real
            ],
        )
        self.assertEqual(rid, 2)

    def test_no_name_match_picks_most_populated_not_first(self):
        """Non-Latin / unmatched name: fall back to the result with the real
        discography, not whatever Deezer ranked first."""
        rid = self._resolve(
            "かめりあ",                       # かめりあ
            [
                _result(10, "Camellia Tribute", nb_album=0, nb_fan=5),
                _result(11, "Camellia", nb_album=40, nb_fan=5000),
            ],
        )
        self.assertEqual(rid, 11)

    def test_exact_match_wins_over_more_populated_other_name(self):
        """A correctly-named smaller artist beats a huge differently-named one."""
        rid = self._resolve(
            "Some Artist",
            [
                _result(1, "Some Artist Mega Hits", nb_album=500),
                _result(2, "Some Artist", nb_album=4),
            ],
        )
        self.assertEqual(rid, 2)


if __name__ == "__main__":
    unittest.main()
