"""A feed-supplied MBID must not mint a namesake beside an artist we hold.

The importers (Last.fm tags and similar, the ListenBrainz feeds, Spotify)
hand `_import_artist_list` an MBID when the feed carries one, and it used to
go straight to `add_and_sync_artist`, whose dedup matches on ids alone. A
feed MBID pointing at an obscure namesake therefore created a second row
beside the artist the library already held -- measured on 2026-09-22: 48 such
rows in one run, nearly all the WRONG artist ("Bob Marley" the comedian,
"Offset" = Luke Slater, "Yung Lean" a parody entity), carrying 520 albums, 63
of them wanted.

These drive the real importer against a real database; only the feed, the
MusicBrainz transport and (where a sync would need the network) the add
itself are faked.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import sync
from db import Database
from sources import SourceUnavailable

FEED = "11111111-1111-1111-1111-111111111111"      # what the feed hands us
HELD = "22222222-2222-2222-2222-222222222222"      # what the library holds


class _Feed:
    def __init__(self, artists):
        self._artists = artists

    def top_artists_for_tag(self, tag, limit, *, offset=0):
        return self._artists[offset:offset + limit]


class _MB:
    """MusicBrainz's /artist/<mbid>?inc=url-rels, and a record of asks."""

    def __init__(self, answers=None, *, fail=False):
        self.answers = answers or {}
        self.fail = fail
        self.calls: list = []

    def get_strict(self, path, params=None):
        self.calls.append(path)
        if self.fail:
            raise SourceUnavailable("mb down")
        return self.answers.get(path)


def _mb_answer(asked, *, answer_id=None, disambiguation="", links=()):
    return {f"/artist/{asked}": {
        "id": answer_id or asked, "name": "Bob Marley",
        "disambiguation": disambiguation,
        "relations": [{"url": {"resource": u}} for u in links]}}


class NamesakeGuardTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        self.db = Database(str(Path(tmp.name) / "t.db"))
        self.db.init()
        self.adds: list = []

    def _import(self, mb, *, name="Bob Marley", mbid=FEED, real_add=False):
        sources = SimpleNamespace(
            lastfm=_Feed([{"name": name, "mbid": mbid}]), musicbrainz=mb,
            deezer=None, discogs=None)
        if real_add:
            return sync.import_lastfm_tag(sources, self.db, "reggae", 1,
                                          monitor_mode="none")

        def _add(sources, db, **kw):
            self.adds.append(kw)
            return {"status": "ok", "existed_by": None, "artist_id": 1,
                    "albums_synced": 0, "tracks_fetched": 0}
        with patch.object(sync, "add_and_sync_artist", side_effect=_add):
            return sync.import_lastfm_tag(sources, self.db, "reggae", 1,
                                          monitor_mode="none")

    def _held(self, name="Bob Marley", **ids):
        if "mb_id" in ids:
            source, sid = "musicbrainz", ids["mb_id"]
        elif "discogs_id" in ids:
            source, sid = "discogs", str(ids["discogs_id"])
        else:
            source, sid = "deezer", str(ids["deezer_id"])
        aid, _ = self.db.add_artist(source=source, source_artist_id=sid,
                                    name=name, **ids)
        return aid

    # -- no clash: unchanged, and no MusicBrainz request ------------------

    def test_no_same_named_row_adds_as_before_without_asking_mb(self):
        mb = _MB()
        summary = self._import(mb)
        self.assertEqual(summary["added"], 1)
        self.assertEqual(self.adds[0]["mb_id"], FEED)
        self.assertEqual(mb.calls, [])

    def test_a_row_already_holding_the_mbid_asks_nothing(self):
        self._held(mb_id=FEED)
        mb = _MB()
        self._import(mb)
        self.assertEqual(self.adds[0]["mb_id"], FEED)
        self.assertEqual(mb.calls, [])

    def test_the_mbid_held_under_another_spelling_is_not_a_namesake(self):
        """The id-based dedup already finds a row holding the feed MBID,
        whatever it is called. A same-named row elsewhere must not turn
        the artist we HOLD into a refusal -- the check used to look only
        at same-named rows, so it did."""
        self._held(name="Bob Marley & The Wailers", mb_id=FEED)
        self._held(mb_id=HELD)
        mb = _MB()
        summary = self._import(mb)
        self.assertEqual(summary["ambiguous"], 0)
        self.assertEqual(self.adds[0]["mb_id"], FEED)
        self.assertEqual(mb.calls, [])

    def test_mbs_current_id_held_under_another_spelling_is_reused(self):
        """The feed MBID was merged away into one we hold under another
        name: land on that row by its MBID alone. Handing over a same-named
        row's Discogs id as well would make the dedup see two rows."""
        self._held(name="Bob Marley & The Wailers", mb_id=HELD)
        self._held(discogs_id=77)
        summary = self._import(_MB(_mb_answer(
            FEED, answer_id=HELD,
            links=["https://www.discogs.com/artist/77"])))
        self.assertEqual(summary["ambiguous"], 0)
        self.assertEqual(self.adds[0]["mb_id"], HELD)
        self.assertIsNone(self.adds[0]["discogs_id"])

    def test_a_local_placeholder_is_not_an_identity_to_clash_with(self):
        self.db.add_local_artist("Bob Marley")
        mb = _MB()
        self._import(mb)
        self.assertEqual(self.adds[0]["mb_id"], FEED)
        self.assertEqual(mb.calls, [])

    def test_a_blocked_name_is_held_by_the_gate_before_any_check(self):
        """The importer's pre-pool gate holds a blocked name as a
        placeholder; nothing reaches the namesake check or MusicBrainz."""
        self._held(mb_id=HELD)
        self.db.add_artist_block(name="Bob Marley")
        mb = _MB()
        summary = self._import(mb)
        self.assertEqual(summary["blocked"], 1)
        self.assertEqual(summary["ambiguous"], 0)
        self.assertEqual(mb.calls, [])
        self.assertEqual(self.adds, [])

    # -- MusicBrainz proves it is the artist we hold -------------------------

    def test_a_merged_away_feed_mbid_lands_on_the_held_row(self):
        self._held(mb_id=HELD)
        summary = self._import(_MB(_mb_answer(FEED, answer_id=HELD)))
        self.assertEqual(summary["ambiguous"], 0)
        self.assertEqual(self.adds[0]["mb_id"], HELD)
        self.assertEqual(self.adds[0]["source_artist_id"], HELD)

    def test_a_feed_mbid_linking_the_held_rows_discogs_id_lands_on_it(self):
        self._held(discogs_id=77)
        summary = self._import(_MB(_mb_answer(
            FEED, links=["https://www.discogs.com/artist/77-Bob-Marley"])))
        self.assertEqual(summary["ambiguous"], 0)
        self.assertEqual(self.adds[0]["mb_id"], FEED)
        self.assertEqual(self.adds[0]["discogs_id"], 77)

    def test_end_to_end_the_held_row_gains_the_mbid_and_no_row_is_minted(self):
        held = self._held(deezer_id=5)
        summary = self._import(_MB(_mb_answer(
            FEED, links=["https://www.deezer.com/en/artist/5"])),
            real_add=True)
        self.assertEqual(summary["already_existing"], 1)
        self.assertEqual(summary["added"], 0)
        self.assertEqual(
            len(self.db.artists_by_normalized_name("bob marley")), 1)
        self.assertEqual(self.db.get_artist(held)["mb_id"], FEED)

    # -- anything else is refused and REPORTED ---------------------------------

    def _assert_refused(self, summary):
        self.assertEqual(self.adds, [], "nothing may be added")
        self.assertEqual(summary["added"], 0)
        self.assertEqual(summary["ambiguous"], 1)
        detail = summary["ambiguous_details"][0]
        self.assertEqual(detail["name"], "Bob Marley")
        self.assertEqual(detail["candidates"][0]["mb_id"], FEED)
        self.assertTrue(detail["existing"])
        return detail

    def test_a_different_mb_artist_is_refused_and_reported(self):
        self._held(mb_id=HELD)
        detail = self._assert_refused(self._import(_MB(
            _mb_answer(FEED, disambiguation="comedian"))))
        self.assertEqual(detail["candidates"][0]["disambiguation"],
                         "comedian")
        self.assertIn("release_groups", detail["candidates"][0])

    def test_a_contradicting_link_is_refused(self):
        self._held(discogs_id=77)
        self._assert_refused(self._import(_MB(_mb_answer(
            FEED, links=["https://www.discogs.com/artist/99"]))))

    def test_one_linked_id_does_not_excuse_a_contradicted_one(self):
        self._held(discogs_id=77, deezer_id=5)
        self._assert_refused(self._import(_MB(_mb_answer(
            FEED, links=["https://www.discogs.com/artist/77",
                         "https://www.deezer.com/artist/6"]))))

    def test_no_link_to_check_is_refused(self):
        self._held(discogs_id=77)
        self._assert_refused(self._import(_MB(_mb_answer(FEED))))

    def test_an_mbid_mb_does_not_know_is_refused(self):
        self._held(mb_id=HELD)
        self._assert_refused(self._import(_MB()))

    def test_two_held_rows_both_matching_is_refused(self):
        self._held(discogs_id=77)
        self._held(deezer_id=5)
        self._assert_refused(self._import(_MB(_mb_answer(
            FEED, links=["https://www.discogs.com/artist/77",
                         "https://www.deezer.com/artist/5"]))))

    def test_mb_down_is_a_retry_later_not_an_add(self):
        self._held(mb_id=HELD)
        summary = self._import(_MB(fail=True))
        self.assertEqual(self.adds, [])
        self.assertEqual(summary["added"], 0)
        self.assertEqual(summary["ambiguous"], 0)
        self.assertEqual(summary["failed"], 1)
        self.assertIn("source unavailable", summary["errors"][0])


if __name__ == "__main__":
    unittest.main()
