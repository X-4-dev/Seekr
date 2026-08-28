"""forwarder/router.py - request shape classification.

The browse-vs-search split is the critical behaviour: a browse request carries a
query string but is database-served, so any rule keyed on "?" misroutes every
discography lookup upstream, silently.
"""

from __future__ import annotations

import unittest

from forwarder.router import Shape, cache_key, classify

MBID = "76df3287-6cda-33eb-8e9a-044b5e15ffdd"


class ClassifyTest(unittest.TestCase):
    def test_lookup_by_mbid(self):
        self.assertIs(classify(f"/ws/2/release/{MBID}", {}), Shape.LOOKUP)

    def test_lookup_with_inc_params_is_still_a_lookup(self):
        self.assertIs(
            classify(f"/ws/2/release/{MBID}", {"inc": ["recordings+artist-credits"]}),
            Shape.LOOKUP,
        )

    def test_browse_by_artist_is_not_a_search(self):
        # The whole point: has a query string, belongs on the mirror.
        self.assertIs(
            classify("/ws/2/release-group", {"artist": [MBID], "limit": ["100"]}),
            Shape.BROWSE,
        )

    def test_browse_by_release_group(self):
        self.assertIs(
            classify("/ws/2/release", {"release-group": [MBID]}), Shape.BROWSE
        )

    def test_search_by_query(self):
        self.assertIs(
            classify("/ws/2/release", {"query": ['artist:"Daft Punk"']}), Shape.SEARCH
        )

    def test_query_wins_when_both_present(self):
        # Ambiguous input: treat as search, because only Solr can answer it.
        self.assertIs(
            classify("/ws/2/release", {"query": ["x"], "artist": [MBID]}), Shape.SEARCH
        )

    def test_bare_entity_with_no_params_is_unknown(self):
        self.assertIs(classify("/ws/2/release", {}), Shape.UNKNOWN)

    def test_non_ws2_path_is_unknown(self):
        self.assertIs(classify("/metrics", {}), Shape.UNKNOWN)

    def test_trailing_slash_tolerated(self):
        self.assertIs(classify(f"/ws/2/release/{MBID}/", {}), Shape.LOOKUP)

    def test_uppercase_mbid_is_a_lookup(self):
        self.assertIs(classify(f"/ws/2/release/{MBID.upper()}", {}), Shape.LOOKUP)

    def test_non_mbid_trailing_segment_is_not_a_lookup(self):
        # /ws/2/release/junk is not an MBID lookup; do not send it as one.
        self.assertIs(classify("/ws/2/release/not-an-mbid", {}), Shape.UNKNOWN)

    def test_isrc_lookup_by_non_mbid_key(self):
        # /ws/2/isrc/<isrc> is a real lookup whose key is not an MBID.
        self.assertIs(classify("/ws/2/isrc/GBAYE0601498", {}), Shape.LOOKUP)


class CacheKeyTest(unittest.TestCase):
    def test_param_order_does_not_change_key(self):
        a = cache_key("/ws/2/release", {"query": ["x"], "limit": ["10"]})
        b = cache_key("/ws/2/release", {"limit": ["10"], "query": ["x"]})
        self.assertEqual(a, b)

    def test_entity_case_does_not_change_key(self):
        self.assertEqual(
            cache_key("/ws/2/RELEASE", {"query": ["x"]}),
            cache_key("/ws/2/release", {"query": ["x"]}),
        )

    def test_different_query_gives_different_key(self):
        self.assertNotEqual(
            cache_key("/ws/2/release", {"query": ["x"]}),
            cache_key("/ws/2/release", {"query": ["y"]}),
        )

    def test_fmt_is_excluded_so_json_and_default_share_an_entry(self):
        self.assertEqual(
            cache_key("/ws/2/release", {"query": ["x"], "fmt": ["json"]}),
            cache_key("/ws/2/release", {"query": ["x"]}),
        )

    def test_different_entity_gives_different_key(self):
        # A search for the same terms against a different entity is a different
        # request; the key must not collapse them.
        self.assertNotEqual(
            cache_key("/ws/2/release", {"query": ["x"]}),
            cache_key("/ws/2/artist", {"query": ["x"]}),
        )


if __name__ == "__main__":
    unittest.main()
