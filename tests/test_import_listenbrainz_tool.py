"""tools/import_listenbrainz.py and the namesake check.

The chart credits each release group to the artist MBID ListenBrainz mapped
it to -- its own name->id guess. Sent to POST /artists as a plain add, a guess
pointing at an obscure namesake minted a second row beside the artist Seekr
already held (the server importers did the same 48 times on 2026-09-22, and
$uicideboy$'s "parody?" twin came from a chart's bootleg mixtape). The tool
now asks the server to run the importers' namesake check, and reports a
refusal as its own outcome rather than as a failed add.
"""

from __future__ import annotations

import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tools import import_listenbrainz as tool

FEED = "11111111-1111-1111-1111-111111111111"
RG = "99999999-9999-9999-9999-999999999999"


def _group():
    return {"artist_mbid": FEED, "artist_name": "Bob Marley",
            "albums": [{"artist_name": "Bob Marley", "artist_mbids": [FEED],
                        "release_group_mbid": RG,
                        "release_group_name": "Live", "listen_count": 5}]}


_REFUSED = {
    "status": "namesake_refused", "artist_id": None,
    "albums_synced": 0, "tracks_fetched": 0,
    "namesake": {
        "name": "Bob Marley",
        "candidates": [{"mb_id": FEED, "name": "Bob Marley",
                        "disambiguation": "comedian"}],
        "existing": [{"id": 1866, "name": "Bob Marley",
                      "source": "musicbrainz"}],
    },
}


class _Client:
    def __init__(self, post_result):
        self.post_result = post_result
        self.posts: list = []
        self.gets: list = []

    def post(self, path, payload=None, *, timeout=None):
        self.posts.append((path, payload))
        return self.post_result

    def get(self, path, **params):
        self.gets.append(path)
        return []

    def close(self):
        pass


class ResolveArtistTest(unittest.TestCase):
    def test_every_add_asks_for_the_namesake_check(self):
        client = _Client({"status": "ok", "artist_id": 7})
        tool._resolve_artist_id(client, _group())
        self.assertIs(client.posts[0][1]["namesake_check"], True)

    def test_a_normal_add_is_unchanged(self):
        aid, note, refused = tool._resolve_artist_id(
            _Client({"status": "ok", "artist_id": 7}), _group())
        self.assertEqual((aid, refused), (7, None))

    def test_a_409_still_reuses_the_existing_row(self):
        aid, _, refused = tool._resolve_artist_id(_Client(tool.RequestFailed(
            409, "exists", {"detail": {"detail": "x", "artist_id": 12}})),
            _group())
        self.assertEqual((aid, refused), (12, None))

    def test_a_refusal_is_reported_with_who_it_is_and_what_is_held(self):
        aid, note, refused = tool._resolve_artist_id(_Client(_REFUSED),
                                                     _group())
        self.assertIsNone(aid)
        self.assertEqual(refused, _REFUSED["namesake"])
        self.assertIn("comedian", note)
        self.assertIn("1866", note)
        self.assertIn(FEED, note)

    def test_an_mb_outage_is_a_failed_add_not_a_refusal(self):
        aid, note, refused = tool._resolve_artist_id(_Client(
            tool.RequestFailed(503, "MusicBrainz is unavailable")), _group())
        self.assertIsNone(aid)
        self.assertIsNone(refused)
        self.assertIn("503", note)


class MainLoopTest(unittest.TestCase):
    def _run(self, post_result):
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        report = Path(tmp.name) / "r.json"
        ckpt = Path(tmp.name) / "c.json"
        client = _Client(post_result)
        entries = _group()["albums"]
        argv = ["import_listenbrainz", "--limit", "1", "--apply",
                "--report", str(report), "--checkpoint", str(ckpt)]
        out = io.StringIO()
        with patch.object(tool, "fetch_top_release_groups",
                          return_value=entries), \
                patch.object(tool, "SeekrClient", return_value=client), \
                patch.object(sys, "argv", argv), \
                patch.object(sys, "stdout", out), \
                patch.object(sys, "stderr", io.StringIO()):
            tool.main()
        rows = json.loads(report.read_text(encoding="utf-8"))
        done = (json.loads(ckpt.read_text(encoding="utf-8"))
                if ckpt.exists() else [])
        return client, rows, done, out.getvalue()

    def test_a_refused_artist_wants_nothing_and_is_reported(self):
        client, rows, done, out = self._run(_REFUSED)
        self.assertEqual([r["outcome"] for r in rows],
                         [tool.OUT_NAMESAKE_REFUSED])
        self.assertIn("comedian", rows[0]["note"])
        self.assertEqual(client.gets, [], "no album listing, no want")
        self.assertIn(tool.OUT_NAMESAKE_REFUSED, out)

    def test_a_refused_artist_is_not_checkpointed(self):
        """Adding the namesake by hand later must let a re-run pick its
        albums up; a refusal costs one MusicBrainz call to re-ask."""
        _, _, done, _ = self._run(_REFUSED)
        self.assertNotIn(FEED, done)


if __name__ == "__main__":
    unittest.main()
