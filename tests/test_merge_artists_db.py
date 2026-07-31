"""Real-sqlite tests for the artist-merge path.

Covers db.duplicate_artist_candidates (which groups are offered) and
db.merge_artists (the transaction itself), including the parts that regress
silently: the album_aliases re-home, the m021 album_search triggers, and the
unique cross-ref index ordering.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from db import Database


def _album(title, *, source="musicbrainz", source_priority=1, **kw):
    rec = {
        "title": title,
        "year": 2000,
        "thumb": None,
        "release_type": "Album",
        "source": source,
        "source_priority": source_priority,
        "discogs_master_id": None,
        "mb_release_group_id": None,
        "deezer_album_id": None,
    }
    rec.update(kw)
    return rec


class _MergeFixture(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db = Database(str(Path(self._tmp.name) / "test.db"))
        self.db.init()
        # Two rows for one real artist, the Culture Shock shape: a Deezer-
        # anchored row holding the catalogue with a wrong mb_id, and an
        # MB-anchored twin holding the correct one.
        self.survivor, _ = self.db.add_artist(
            source="deezer", source_artist_id="410770", name="Culture Shock",
            deezer_id=410770, discogs_id=57105, mb_id="punk-uuid",
        )
        self.victim, _ = self.db.add_artist(
            source="musicbrainz", source_artist_id="dnb-uuid",
            name="Culture Shock", mb_id="dnb-uuid",
        )

    def tearDown(self):
        self.db.close()
        self._tmp.cleanup()

    def _titles(self, artist_id):
        return sorted(
            a["title"] for a in self.db.get_albums_for_artist(artist_id)
        )

    def _album_id(self, artist_id, title):
        return next(a["id"] for a in self.db.get_albums_for_artist(artist_id)
                    if a["title"] == title)


class DuplicateCandidatesTest(_MergeFixture):
    def test_overlapping_catalogues_are_likely(self):
        self.db.upsert_albums(self.survivor, [_album("Sequence")])
        self.db.upsert_albums(self.victim, [_album("Sequence")])
        cands = self.db.duplicate_artist_candidates()
        self.assertEqual(len(cands), 1)
        self.assertEqual(cands[0]["bucket"], "likely")
        self.assertEqual(cands[0]["shared_titles"], ["sequence"])
        self.assertEqual(cands[0]["default_survivor"], self.survivor)

    def test_no_overlap_is_unlikely(self):
        self.db.upsert_albums(self.survivor, [_album("Sequence")])
        self.db.upsert_albums(self.victim, [_album("Something Else")])
        cands = self.db.duplicate_artist_candidates()
        self.assertEqual(cands[0]["bucket"], "unlikely")
        self.assertEqual(cands[0]["shared_titles"], [])

    def test_unique_names_are_not_offered(self):
        self.db.add_artist(source="musicbrainz", source_artist_id="solo-uuid",
                           name="Nobody Else", mb_id="solo-uuid")
        names = {c["name"] for c in self.db.duplicate_artist_candidates()}
        self.assertNotIn("Nobody Else", names)

    def test_album_and_owned_counts_are_reported(self):
        self.db.upsert_albums(self.survivor, [_album("A"), _album("B")])
        self.db.set_owned(self._album_id(self.survivor, "A"), True)
        self.db.upsert_albums(self.victim, [_album("A")])
        rows = {r["id"]: r
                for r in self.db.duplicate_artist_candidates()[0]["rows"]}
        self.assertEqual(rows[self.survivor]["album_count"], 2)
        self.assertEqual(rows[self.survivor]["owned_count"], 1)
        self.assertEqual(rows[self.victim]["owned_count"], 0)

    def test_shared_titles_do_not_leak_between_name_groups(self):
        # Two unrelated same-name groups. Only the Culture Shock pair really
        # overlaps; the Foo Bar pair merely has ONE member holding a title that
        # happens to match. Counting titles across the whole collided set would
        # report "sequence" as shared for Foo Bar too, and bucket it "likely".
        b1, _ = self.db.add_artist(source="musicbrainz", source_artist_id="b1",
                                   name="Foo Bar", mb_id="b1")
        b2, _ = self.db.add_artist(source="musicbrainz", source_artist_id="b2",
                                   name="Foo Bar", mb_id="b2")
        self.db.upsert_albums(self.survivor, [_album("Sequence")])
        self.db.upsert_albums(self.victim, [_album("Sequence")])
        self.db.upsert_albums(b1, [_album("Sequence")])
        self.db.upsert_albums(b2, [_album("Totally Different")])
        by_name = {c["name"]: c for c in self.db.duplicate_artist_candidates()}
        self.assertEqual(by_name["Culture Shock"]["shared_titles"], ["sequence"])
        self.assertEqual(by_name["Foo Bar"]["shared_titles"], [])
        self.assertEqual(by_name["Foo Bar"]["bucket"], "unlikely")
