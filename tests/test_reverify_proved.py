"""A8/R14 — a proved id whose catalogue no longer contains a reference release.

D3 trusts a proved id wholesale: once proved, its catalogue is ingested whole
and nothing questions it again. R14 is what makes that trust revocable.

The signal is catalogue overlap against the artist's OWNED albums, and both
halves of that matter:

  - **Owned** albums are backed by audio on disk, so they are not downstream
    of the cross-reference being tested. §13's recurring trap is that every
    signal derived from a mis-resolved id AGREES with the contamination; an
    owned album does not, because a file existing is not an opinion.
  - **Overlap** is an established tier here (`artistresolve.choose_by_overlap`,
    `ORIGIN_OVERLAP`), not the forbidden "who is the artist called X?" — the
    question is whether a known catalogue contains records we hold, not
    whether two names look alike.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import artistresolve
import sync
from db import Database
from sources import RemoteAlbum, SourceUnavailable


def _album(title, *, owned):
    return {"title": title, "year": 2000, "thumb": None,
            "release_type": "Album", "source": "musicbrainz",
            "source_priority": 1, "discogs_master_id": None,
            "mb_release_group_id": None, "deezer_album_id": None,
            "owned": owned}


class _Deezer:
    def __init__(self, catalogue=None, raises=None):
        self.catalogue, self.raises = catalogue or {}, raises
        self.calls = []

    def list_albums(self, artist_id):
        self.calls.append(artist_id)
        if self.raises:
            raise self.raises
        return [RemoteAlbum(title=t, year=2000, release_type="Album")
                for t in self.catalogue.get(str(artist_id), [])]


class _Sources:
    def __init__(self, deezer=None):
        self.deezer, self.musicbrainz, self.discogs = deezer, None, None


class ReverifyTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Database(str(Path(self.tmp.name) / "t.db"))
        self.db.init()
        self.artist_id, _ = self.db.add_artist(
            source="musicbrainz", source_artist_id="mb-1", name="Videoclub",
            mb_id="mb-1", deezer_id=27,
            origins={"mb_id": artistresolve.ORIGIN_SUPPLIED,
                     "deezer_id": artistresolve.ORIGIN_PROVED})

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def _own(self, *titles):
        self.db.upsert_albums(
            self.artist_id, [_album(t, owned=1) for t in titles],
            source_artist_id="mb-1", origin="files")
        with self.db._tx() as conn:
            conn.execute("UPDATE albums SET owned = 1 WHERE artist_id = ?",
                         (self.artist_id,))

    def test_a_catalogue_containing_an_owned_album_is_not_reported(self):
        self._own("Euphories", "Amour Plastique")
        sources = _Sources(deezer=_Deezer({"27": ["Euphories", "Other"]}))
        found = sync.reverify_proved_ids(sources, self.db)
        self.assertEqual(found["checked"], 1)
        self.assertEqual(found["findings"], [])

    def test_a_catalogue_containing_NONE_of_them_is_reported(self):
        """The revocation R14 exists for: the id was proved once, and its
        catalogue and our files have nothing in common any more."""
        self._own("Euphories", "Amour Plastique")
        sources = _Sources(deezer=_Deezer({"27": ["Something Else"]}))
        found = sync.reverify_proved_ids(sources, self.db)
        self.assertEqual(len(found["findings"]), 1)
        self.assertEqual(found["findings"][0]["column"], "deezer_id")
        self.assertEqual(found["findings"][0]["value"], "27")
        self.assertEqual(found["findings"][0]["artist_id"], self.artist_id)

    def test_titles_are_compared_normalized(self):
        """Two sources spell one release differently; a raw string compare
        would report every artist whose punctuation differs."""
        self._own("Amour Plastique")
        sources = _Sources(deezer=_Deezer({"27": ["amour  plastique!"]}))
        self.assertEqual(
            sync.reverify_proved_ids(sources, self.db)["findings"], [])

    def test_a_symbol_only_owned_title_overlaps_its_catalogue_entry(self):
        """The stored key keeps a symbol-only title (m045); the catalogue
        side must key it the same way or "÷" never overlaps "÷"."""
        self._own("÷")
        sources = _Sources(deezer=_Deezer({"27": ["÷", "Other"]}))
        self.assertEqual(
            sync.reverify_proved_ids(sources, self.db)["findings"], [])

    def test_an_artist_owning_nothing_is_skipped_entirely(self):
        """With no owned album there is no files-backed reference to overlap
        against, so a zero overlap says nothing -- and reporting it would
        flood the result with 95.7% of the library."""
        sources = _Sources(deezer=_Deezer({"27": ["Anything"]}))
        found = sync.reverify_proved_ids(sources, self.db)
        self.assertEqual(found["checked"], 0)
        self.assertEqual(found["findings"], [])
        self.assertEqual(sources.deezer.calls, [])

    def test_an_unproved_id_is_not_checked(self):
        """R14 is about revoking the trust D3 places in a PROVED id. A
        name-origin id was never trusted that way, and B-phase owns it."""
        self._own("Euphories")
        self.db.set_cross_ref_origin(self.artist_id, "deezer_id",
                                     artistresolve.ORIGIN_NAME)
        sources = _Sources(deezer=_Deezer({"27": ["Something Else"]}))
        found = sync.reverify_proved_ids(sources, self.db)
        self.assertEqual(found["checked"], 0)
        self.assertEqual(sources.deezer.calls, [])

    def test_an_empty_catalogue_is_reported_not_silently_passed(self):
        """A proved id whose catalogue is now empty contains no reference
        release either -- the wording of R14 covers it and it is the shape a
        deleted or merged upstream artist takes."""
        self._own("Euphories")
        sources = _Sources(deezer=_Deezer({"27": []}))
        self.assertEqual(
            len(sync.reverify_proved_ids(sources, self.db)["findings"]), 1)

    def test_an_outage_is_not_a_finding(self):
        """The whole point of R14 is to revoke trust. Revoking it because a
        source was briefly down would be §13.26 with consequences -- and this
        pass runs unattended, so nobody would see the 503."""
        self._own("Euphories")
        sources = _Sources(deezer=_Deezer(raises=SourceUnavailable("down")))
        found = sync.reverify_proved_ids(sources, self.db)
        self.assertEqual(found["findings"], [])
        self.assertEqual(found["errors"], 1)

    def test_the_pass_is_bounded(self):
        """18k artists x one catalogue fetch is not a background job, it is an
        outage. The caller must be able to cap it."""
        self._own("Euphories")
        sources = _Sources(deezer=_Deezer({"27": ["Something Else"]}))
        found = sync.reverify_proved_ids(sources, self.db, limit=0)
        self.assertEqual(found["checked"], 0)
        self.assertEqual(sources.deezer.calls, [])

    def test_owned_album_titles_searches_on_artist_id_not_on_owned(self):
        """Found on the production snapshot, not here: without the `+owned`
        the planner picks idx_albums_owned_release_key and searches on
        `owned = 1` alone -- scanning all 76,595 owned albums once PER ARTIST
        and then filtering. Measured 256 ms/artist against 0.09 ms with the
        fix, so reverify_proved_ids' default limit of 500 would have spent
        ~128 seconds in SQLite before making a request.

        Asserted on the string the method actually runs. A hand-retyped query
        proves nothing about this one, and an index choice regresses in
        silence -- this test failed to exist, which is why the defect shipped
        to a live database before anything noticed."""
        with self.db._ro() as conn:
            plan = " ".join(r["detail"] for r in conn.execute(
                "EXPLAIN QUERY PLAN " + Database._OWNED_TITLES_SQL,
                (self.artist_id,)))
        self.assertIn("idx_albums_artist_owned_monitored", plan)
        self.assertIn("artist_id=?", plan)
        self.assertNotIn("SCAN albums", plan)

    def test_it_reports_rather_than_acting(self):
        """R14 says detect and report. Retracting a catalogue on an automated
        overlap check is D8's machinery fired by a weaker signal than D8
        requires, and §0.5 forbids exactly that kind of initiative."""
        self._own("Euphories")
        sources = _Sources(deezer=_Deezer({"27": ["Something Else"]}))
        sync.reverify_proved_ids(sources, self.db)
        row = self.db.get_artist(self.artist_id)
        self.assertEqual(row["deezer_id"], 27)
        self.assertEqual(row["deezer_id_origin"], artistresolve.ORIGIN_PROVED)
