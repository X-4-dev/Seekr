"""Belt and braces: each guard must catch on its own.

Four layers stand between a name search and a duplicate artist row:

  1. the anchor resolve refuses to guess          (sync._resolve_mb_anchor)
  2. the cross-ref resolve settles by catalogue   (sync._resolve_mb_guarded)
  3. authority and provenance                     (add_and_sync_artist)
  4. the merge preview shows what got through     (/ui/merge-split-artists)

Layer 4 used to be a page that FOUND the pairs — /ui/duplicate-artists ranked
same-named groups by how much of a catalogue they shared. B5 of the provenance
work retired that: deciding identity by comparing two Seekr rows to each other
is the question that failed four times. What is left of the layer, and what
these tests assert, is the part that was never a comparison — the merge
preview marking which cross-reference id was only ever GUESSED from a name.
An operator brings the pair; layer 4 tells them which id not to keep.

Every test here DISABLES one layer — restoring the exact behaviour it
replaced — and asserts a later one still holds. That is the only way to tell
four independent guards from one interlocked mechanism that happens to pass
its own tests: a mechanism fails wholesale the moment any part of it is
removed.

Where a layer is genuinely NOT independent, this module says so rather than
arranging the fixture to hide it. See the Layer 2 case.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import artistresolve
import sync
from db import Database
from sources import RemoteAlbum
from tests.test_sync import (
    _FakeDeezer, _FakeDiscogs, _FakeMB, _FakeRegistry, _mb_candidate,
    _stub_art_cache,
)

PUNK = "11111111-1111-4111-8111-111111111111"
DNB = "22222222-2222-4222-8222-222222222222"


class _FakeTagLastfm:
    """Last.fm's tag feed: a name, and often no MBID at all — which is what
    sends the importer down the name-resolution path these layers guard."""

    def __init__(self, artists):
        self._artists = artists

    def top_artists_for_tag(self, tag, limit, *, offset=0):
        return self._artists[offset:offset + limit]

    def artist_bio(self, *, mbid=None, name=None):
        return None

    def similar_artists(self, name, count=25, *, offset=0):
        # The add path refreshes the related-artist graph; nothing here cares
        # what it returns, but omitting it makes every add log a traceback.
        return []


class _LayerFixture(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db = Database(str(Path(self._tmp.name) / "test.db"))
        self.db.init()
        # These four layers all sit on the NAME-RESOLUTION path, and since v2
        # `SEEKR_PROVE_IDENTITY` is on by default — with it on there is no
        # name search on the add path for them to stand between, so every
        # test here would pass by doing nothing. The layers still matter: they
        # are what an operator falls back to when the gate is off, and the
        # whole point of this module is that each must hold on its own.
        self.db.set_setting("config.SEEKR_PROVE_IDENTITY", "0")
        # These tests drive add_and_sync_artist, whose last step warms the art
        # cache for real -- the fixture albums carry MB release-group ids, so
        # it was making live HTTPS requests to coverartarchive.org.
        _stub_art_cache(self)

    def tearDown(self):
        self.db.close()
        self._tmp.cleanup()

    def _sources(self, artists, *, candidates=(), rg_titles=None,
                 deezer_albums=(), deezer_resolve=None, mb_albums=None):
        # Both namesakes carry a catalogue, because both are real artists —
        # that is the whole premise of these layers. It also has to be true for
        # the rows to survive add_and_sync_artist's drop_if_empty guard, which
        # discards an identity whose sources return no releases at all.
        if mb_albums is None:
            mb_albums = [RemoteAlbum("Layer Test Record", 2020, "Album",
                                     source_album_id="rg-layer")]
        return _FakeRegistry(
            order=("musicbrainz", "deezer"),
            musicbrainz=_FakeMB(
                albums=list(mb_albums),
                candidate_map={"Culture Shock": list(candidates)},
                rg_titles=rg_titles or {},
            ),
            deezer=_FakeDeezer(albums=list(deezer_albums),
                               resolve_map=deezer_resolve or {}),
            discogs=_FakeDiscogs(resolve_map={}),
            lastfm=_FakeTagLastfm(artists),
        )

    def _ambiguous(self):
        return [_mb_candidate(PUNK, "Culture Shock", 100,
                              disambiguation="UK punk band"),
                _mb_candidate(DNB, "Culture Shock", 90,
                              disambiguation="Drum & Bass Producer")]

    def _preview_rows(self):
        """What the merge preview renders, keyed by artist id.

        Read through merge_artists(dry_run=True) rather than off the table,
        because the preview's provenance markers read plan["survivor"] and
        plan["victims"] — so this asserts the rows the operator actually sees.
        The survivor choice is arbitrary here (lowest id): only the origins
        are under test, and a dry run writes nothing either way.
        """
        ids = sorted(r["id"] for r in self.db.get_artists())
        plan = self.db.merge_artists(ids[0], ids[1:], dry_run=True)
        return {row["id"]: row
                for row in (plan["survivor"], *plan["victims"])}


class Layer1DisabledTest(_LayerFixture):
    """Force an ambiguous name to anchor a row anyway — pre-Task-5 behaviour,
    where the highest-scoring namesake simply won."""

    def _resolve_like_before(self, sources, db, name):
        # Exactly what _resolve_mb_anchor did before the guard: take the
        # best-scoring exact match and report nothing — no refusal, and no
        # namesake note either, since the old code never looked.
        return PUNK, None, None

    def test_the_forced_guess_is_still_recorded_as_a_guess(self):
        # NOTE ON SCOPE. The plan's Task 8 asked Layer 3 to *refuse* to treat
        # a guessed MBID as authoritative here. That refusal was Task 6c, and
        # the user ruled it out on 2026-08-01: a name-resolved MBID keeps its
        # authority, because demoting it does not tighten _resolve_distinct,
        # it switches it off — the maximum-fusion setting. So what Layer 3
        # contributes on this path is 6b: the guess is written down AS a
        # guess, which is what hands Layer 4 something to show. Asserting the
        # refusal instead would assert the reverse of a live ruling.
        with patch.object(sync, "_resolve_mb_anchor", self._resolve_like_before):
            summary = sync.import_lastfm_tag(
                self._sources([{"name": "Culture Shock", "mbid": None}],
                              candidates=self._ambiguous()),
                self.db, "dnb", 25,
            )
        self.assertEqual(summary["added"], 1)
        self.assertEqual(summary["ambiguous"], 0, "Layer 1 is still on")

        row = self._only_artist()
        self.assertEqual(row["mb_id"], PUNK)
        self.assertEqual(row["mb_id_origin"], artistresolve.ORIGIN_NAME)

    def _only_artist(self):
        artists = self.db.get_artists()
        self.assertEqual(len(artists), 1)
        return self.db.get_artist(artists[0]["id"])

    def test_layer_4_still_sees_it_when_the_namesake_arrives(self):
        # The full failure, end to end, with Layer 1 off: the punk band's
        # MBID anchors a row for a name the operator meant differently, then
        # the real artist is added properly. Layer 4 must be able to tell the
        # operator WHICH of the two ids was never confirmed — it no longer
        # finds the pair for them, but it still answers that question.
        with patch.object(sync, "_resolve_mb_anchor", self._resolve_like_before):
            sync.import_lastfm_tag(
                self._sources([{"name": "Culture Shock", "mbid": None}],
                              candidates=self._ambiguous()),
                self.db, "dnb", 25,
            )
        sync.add_and_sync_artist(
            self._sources([]), self.db, source="musicbrainz",
            source_artist_id=DNB, name="Culture Shock", mb_id=DNB,
        )
        rows = self._preview_rows()
        self.assertEqual(len(rows), 2, "the preview did not render both rows")
        by_mb = {r["mb_id"]: r for r in rows.values()}
        self.assertEqual(by_mb[PUNK]["mb_id_origin"],
                         artistresolve.ORIGIN_NAME)
        self.assertEqual(by_mb[DNB]["mb_id_origin"],
                         artistresolve.ORIGIN_SUPPLIED)


class Layer2DisabledTest(_LayerFixture):
    """Force a namesake's MBID onto a row anchored elsewhere — pre-Task-4
    behaviour, where a bare name search won whatever the catalogues said."""

    def _resolve_like_before(self, sources, source, source_artist_id, name):
        return PUNK, artistresolve.ORIGIN_NAME

    def test_the_row_is_still_marked_a_guess_for_layer_4(self):
        with patch.object(sync, "_resolve_mb_guarded", self._resolve_like_before):
            result = sync.add_and_sync_artist(
                self._sources([]), self.db, source="deezer",
                source_artist_id="410770", name="Culture Shock",
                deezer_id=410770,
            )
        row = self.db.get_artist(result["artist_id"])
        self.assertEqual(row["mb_id"], PUNK)
        self.assertEqual(row["mb_id_origin"], artistresolve.ORIGIN_NAME)
        # And when the real artist lands, the pair reaches the preview with
        # the wrong id legible as a guess.
        sync.add_and_sync_artist(
            self._sources([]), self.db, source="musicbrainz",
            source_artist_id=DNB, name="Culture Shock", mb_id=DNB,
        )
        rows = self._preview_rows()
        self.assertEqual(len(rows), 2)
        self.assertEqual(
            {r["mb_id"]: r["mb_id_origin"] for r in rows.values()},
            {PUNK: artistresolve.ORIGIN_NAME,
             DNB: artistresolve.ORIGIN_SUPPLIED},
        )

    def test_layer_3s_promotion_depends_on_layer_2_and_says_so(self):
        # HONEST RESULT, not a passing grade. Task 6a's promotion is fed by
        # Layer 2's verdict: it promotes an 'overlap' origin, and only Layer 2
        # produces one. Disable Layer 2 and the promotion cannot fire, so
        # these two are NOT independent — 6a is an amplifier on Layer 2, and
        # the layer that still catches this case is 4, above.
        #
        # 6b is independent, and that is the half doing the work here.
        with patch.object(sync, "_resolve_mb_guarded", self._resolve_like_before):
            result = sync.add_and_sync_artist(
                self._sources([], deezer_resolve={"Culture Shock": 999}),
                self.db, source="discogs", source_artist_id="6197",
                name="Culture Shock", discogs_id=6197,
            )
        row = self.db.get_artist(result["artist_id"])
        # The Deezer id is attached rather than refused, because a 'name'
        # origin is not promoted to authoritative. That is the accepted cost
        # recorded with the 6c ruling, reproduced here so it is a documented
        # behaviour and not a surprise found in production.
        self.assertEqual(row["deezer_id"], 999)
        self.assertEqual(row["deezer_id_origin"], artistresolve.ORIGIN_NAME)


class AllGuardsDisabledTest(_LayerFixture):
    """Layers 1-3 off. The merge preview is the last line and owes nothing to
    the others: it works off the rows themselves."""

    def test_the_wreckage_is_still_previewable_and_mergeable(self):
        # Rows exactly as the unguarded code produced them: two same-named
        # artists, one holding the other's MBID, no origin recorded anywhere
        # (which is every row added before m023).
        self.db.add_artist(
            source="deezer", source_artist_id="410770", name="Culture Shock",
            deezer_id=410770, mb_id=PUNK, monitor_mode="all",
        )
        self.db.add_artist(
            source="musicbrainz", source_artist_id=DNB, name="Culture Shock",
            mb_id=DNB, monitor_mode="all",
        )
        rows = self._preview_rows()
        self.assertEqual(len(rows), 2)
        # No provenance to show — the preview still renders both rows and the
        # merge still works, it just has less to say about which id to keep.
        # A remedy that only worked for rows the other layers had annotated
        # would be no last line at all.
        self.assertEqual({r["mb_id_origin"] for r in rows.values()}, {None})


if __name__ == "__main__":
    unittest.main()
