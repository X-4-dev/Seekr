"""Golden equivalence: the forwarder must return what musicbrainz.org returns.

Network-touching and opt-in. Run against a deployed forwarder with:

    MBF_GOLDEN_URL=http://100.64.10.3:5001 \
      ./.venv/Scripts/python -m unittest tests.test_forwarder_golden -v

Speed that changes match decisions is a regression, not a win.
"""

from __future__ import annotations

import os
import time
import unittest

import requests

FORWARDER = os.environ.get("MBF_GOLDEN_URL")
UPSTREAM = "https://musicbrainz.org"
UA = {"User-Agent": "seekr-mb-forwarder-test/1.0 ( you@example.com )"}

RELEASE = "76df3287-6cda-33eb-8e9a-044b5e15ffdd"      # Portishead - Dummy
RELEASE_GROUP = "48140466-cff6-3222-bd55-63c27e43190d"
ARTIST = "056e4f3e-d505-4dad-8ec1-d04f521cbb56"        # Daft Punk
INC = "recordings+artist-credits+isrcs+work-rels"


def _get(url, params, headers=None, tries=6):
    """GET with backoff. musicbrainz.org intermittently answers 503 'server busy'.

    The backoff matters for the UPSTREAM arm of the comparison, not the
    forwarder: without it a transient upstream wobble fails this test and looks
    like a mirror defect. If this raises for the upstream URL, that is a
    statement about musicbrainz.org's health, not about the forwarder.
    """
    last = None
    for attempt in range(tries):
        try:
            resp = requests.get(url, params=params, headers=headers, timeout=60)
        except requests.RequestException as exc:
            last = exc
        else:
            if resp.status_code == 200:
                return resp
            last = resp
        time.sleep(0.5 * (2 ** attempt))
    detail = (
        f"{last.status_code}: {last.text[:100]}"
        if isinstance(last, requests.Response) else repr(last)
    )
    raise AssertionError(f"{url} never returned 200 after {tries} tries ({detail})")


@unittest.skipUnless(FORWARDER, "set MBF_GOLDEN_URL to run")
class GoldenTest(unittest.TestCase):
    def _both(self, path, params):
        mine = _get(f"{FORWARDER}{path}", params)
        theirs = _get(f"{UPSTREAM}{path}", params, headers=UA)
        return mine.json(), theirs.json()

    def test_release_lookup_matches_upstream(self):
        mine, theirs = self._both(
            f"/ws/2/release/{RELEASE}", {"inc": INC, "fmt": "json"}
        )
        self.assertEqual(mine.get("id"), theirs.get("id"))
        self.assertEqual(mine.get("title"), theirs.get("title"))
        self.assertEqual(
            len(mine.get("media", [])), len(theirs.get("media", [])),
            "disc count differs -- match decisions would change",
        )
        mine_tracks = [
            t.get("title") for m in mine.get("media", []) for t in m.get("tracks", [])
        ]
        their_tracks = [
            t.get("title") for m in theirs.get("media", []) for t in m.get("tracks", [])
        ]
        self.assertEqual(
            mine_tracks, their_tracks,
            "tracklist differs -- beets ranks on this, so matches would change",
        )

    def test_release_group_lookup_resolves_the_same_releases(self):
        # This is the tier-A resolution step: these ids become --search-id args.
        mine, theirs = self._both(
            f"/ws/2/release-group/{RELEASE_GROUP}", {"inc": "releases", "fmt": "json"}
        )
        self.assertEqual(
            sorted(r["id"] for r in mine.get("releases", [])),
            sorted(r["id"] for r in theirs.get("releases", [])),
        )

    def test_release_group_browse_matches_upstream(self):
        mine, theirs = self._both(
            "/ws/2/release-group",
            {"artist": ARTIST, "limit": "100", "fmt": "json"},
        )
        self.assertEqual(
            mine.get("release-group-count"), theirs.get("release-group-count"),
            "discography size differs between mirror and upstream",
        )


if __name__ == "__main__":
    unittest.main()
