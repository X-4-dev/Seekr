"""A4 -- every import path passes its reference set to the resolver.

The evidence is already in a response Seekr pays for and throws away: the
tag, the seed artist and the release group all sit one frame up from the
{"name","mbid"} narrowing these clients apply. sync.py:1487's docstring says
these paths "supply only a name"; that is false, and it is why the importers
were the worst of the three doors.
"""

from __future__ import annotations

import unittest
from unittest import mock

# Verified against the source: the class is LastfmClient (lowercase f), and
# BOTH constructors take a mandatory user_agent.
from sources.lastfm import LastfmClient
from sources.listenbrainz import ListenBrainzClient

UA = "seekr-test/1.0"


class LastFmReferenceSetTest(unittest.TestCase):
    def _client(self):
        return LastfmClient("k", UA)

    def test_tag_travels_with_each_entry(self):
        payload = {"topartists": {"artist": [
            {"name": "Aphrodite", "mbid": "mb-1"},
            {"name": "Nobody", "mbid": ""},
        ]}}
        client = self._client()
        with mock.patch.object(client, "get_json", return_value=payload):
            out = client.top_artists_for_tag("drum and bass", limit=2)
        self.assertEqual(out[0]["name"], "Aphrodite")
        self.assertEqual(out[0]["mbid"], "mb-1")
        self.assertEqual(out[0]["tags"], ["drum and bass"])
        # The entry with no MBID is exactly the one the tag exists to help.
        self.assertIsNone(out[1]["mbid"])
        self.assertEqual(out[1]["tags"], ["drum and bass"])

    def test_tag_entries_carry_no_seed(self):
        payload = {"topartists": {"artist": [{"name": "A", "mbid": "mb-1"}]}}
        client = self._client()
        with mock.patch.object(client, "get_json", return_value=payload):
            out = client.top_artists_for_tag("rock", limit=1)
        self.assertIsNone(out[0]["seed_artist"])

    def test_seed_artist_travels_with_similar_entries(self):
        """A similar-artist result is similar TO something, and that is a real
        constraint on identity."""
        payload = {"similarartists": {"artist": [
            {"name": "Boards of Canada", "mbid": "mb-2"}]}}
        client = self._client()
        with mock.patch.object(client, "get_json", return_value=payload):
            out = client.similar_artists("Aphex Twin", limit=1)
        self.assertEqual(out[0]["seed_artist"], "Aphex Twin")
        self.assertEqual(out[0]["tags"], [])

    def test_existing_consumers_are_unaffected(self):
        """Widening the dict is additive: name and mbid keep their meaning."""
        payload = {"topartists": {"artist": [{"name": "A", "mbid": "mb-1"}]}}
        client = self._client()
        with mock.patch.object(client, "get_json", return_value=payload):
            out = client.top_artists_for_tag("rock", limit=1)
        self.assertEqual(out[0]["name"], "A")
        self.assertEqual(out[0]["mbid"], "mb-1")


class ListenBrainzReferenceSetTest(unittest.TestCase):
    def _client(self):
        return ListenBrainzClient(UA)

    def test_sitewide_chart_entries_carry_the_reference_keys(self):
        payload = {"payload": {"artists": [
            {"artist_name": "Videoclub", "artist_mbid": "mb-3"},
            {"artist_name": "Nameless", "artist_mbid": None},
        ]}}
        client = self._client()
        with mock.patch.object(client, "get_json", return_value=payload):
            out = client.top_artists_sitewide(limit=2)
        self.assertEqual(out[0]["mbid"], "mb-3")
        self.assertEqual(out[0]["tags"], [])
        self.assertIsNone(out[0]["seed_artist"])

    def test_release_group_survives(self):
        """Measured 100% fill -- it identifies the artist outright, and
        dropping it forces a name search that is not needed."""
        payload = {"payload": {"release_groups": [{
            "artist_name": "Videoclub",
            "release_group_mbid": "rg-1",
            "artist_mbids": ["mb-3"],
            "release_group_name": "Euphories",
        }]}}
        client = self._client()
        with mock.patch.object(client, "get_json", return_value=payload):
            out = client.top_release_groups_sitewide(limit=1)
        self.assertEqual(out[0]["release_group_mbid"], "rg-1")
        self.assertEqual(out[0]["mbid"], "mb-3")

    def test_similar_entries_carry_their_seed(self):
        payload = [{"artist_mbid": "mb-4", "name": "Videoclub", "score": 1}]
        client = self._client()
        with mock.patch.object(client, "get_json", return_value=payload):
            out = client.similar_artists("mb-seed", limit=1)
        self.assertEqual(out[0]["seed_artist"], "mb-seed")


class R17Test(unittest.TestCase):
    """A ListenBrainz sitewide-chart entry with no artist_mbid is skipped and
    reported, never name-resolved. A popularity rank is not identity, and
    name-resolving a chart entry is the exact path that produces fusion --
    two different artists collapsing onto one row, the second never added at
    all, reported as success. Measured cost of the rule: 2.8% of entries."""

    def test_partitions_on_the_identifier(self):
        from sync import _partition_by_identifier
        entries = [{"name": "A", "mbid": "mb-1"}, {"name": "B", "mbid": None}]
        keep, skipped = _partition_by_identifier(entries, require_mbid=True)
        self.assertEqual([e["name"] for e in keep], ["A"])
        self.assertEqual([e["name"] for e in skipped], ["B"])

    def test_blank_mbid_counts_as_missing(self):
        from sync import _partition_by_identifier
        keep, skipped = _partition_by_identifier(
            [{"name": "B", "mbid": "   "}], require_mbid=True)
        self.assertEqual(keep, [])
        self.assertEqual(len(skipped), 1)

    def test_disabled_keeps_everything(self):
        """Only the LB sitewide chart is MBID-only; the other paths still
        have a reference set to fall back on."""
        from sync import _partition_by_identifier
        entries = [{"name": "A", "mbid": None}]
        keep, skipped = _partition_by_identifier(entries, require_mbid=False)
        self.assertEqual(len(keep), 1)
        self.assertEqual(skipped, [])


if __name__ == "__main__":
    unittest.main()
