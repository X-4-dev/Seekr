"""Pure decision vocabulary for A5.

A verdict is a pure function of evidence. Nothing here fetches, and nothing
here writes -- which is what makes every refusal path cheap to test, and
refusal paths are where this design lives or dies.
"""

from __future__ import annotations

import unittest

import identityproof


class VerdictTest(unittest.TestCase):
    def test_the_three_statuses_are_distinct(self):
        statuses = {identityproof.PROVED, identityproof.PROVISIONAL,
                    identityproof.REFUSED}
        self.assertEqual(len(statuses), 3)

    def test_a_refusal_carries_its_reason(self):
        v = identityproof.refuse("no candidate corroborated")
        self.assertEqual(v.status, identityproof.REFUSED)
        self.assertIsNone(v.artist_id)
        self.assertIn("no candidate", v.reason)

    def test_a_proof_records_which_stage_and_key_decided(self):
        """R1: the *_origin column must be able to say what proved an id, and
        'proved' alone is not an audit trail."""
        v = identityproof.Verdict(
            status=identityproof.PROVED, source="deezer", artist_id="27",
            stage="stage1", key="isrc:GBDUW0000053",
            evidence=["isrc:GBDUW0000053", "isrc:GBAYE2400666"])
        self.assertEqual(v.stage, "stage1")
        self.assertEqual(v.key, "isrc:GBDUW0000053")
        self.assertEqual(len(v.evidence), 2)

    def test_a_candidate_accumulates_evidence(self):
        c = identityproof.Candidate(source="deezer", artist_id="27",
                                    stage="stage1")
        c.add("isrc:A")
        c.add("isrc:B")
        c.add("isrc:A")          # the same key twice is ONE fact
        self.assertEqual(c.evidence, ["isrc:A", "isrc:B"])

    def test_evidence_count_is_distinct_keys_not_lookups(self):
        """R9 wants two INDEPENDENT reference releases. Asking the same ISRC
        twice is one fact asked twice, and counting it as two would satisfy
        corroboration with a single release."""
        c = identityproof.Candidate(source="deezer", artist_id="27",
                                    stage="stage1")
        for _ in range(5):
            c.add("isrc:A")
        self.assertEqual(c.corroboration, 1)

    def test_only_a_proved_verdict_is_proved(self):
        """`is_proved` gates what gets attached with origin='proved', so a
        provisional verdict answering True here would launder a hypothesis
        into a fact in the one column that distinguishes them."""
        for status in (identityproof.PROVISIONAL, identityproof.REFUSED):
            self.assertFalse(
                identityproof.Verdict(status=status, artist_id="27").is_proved,
                status)
        self.assertTrue(
            identityproof.Verdict(status=identityproof.PROVED,
                                  artist_id="27").is_proved)

    def test_two_candidates_do_not_share_an_evidence_list(self):
        """A mutable default would make every Candidate accumulate into one
        list, and corroboration counts that list -- so a single release would
        satisfy R9 as soon as a second candidate existed."""
        a = identityproof.Candidate(source="deezer", artist_id="1",
                                    stage="stage1")
        b = identityproof.Candidate(source="deezer", artist_id="2",
                                    stage="stage1")
        a.add("isrc:A")
        self.assertEqual(b.evidence, [])


class Stage0Test(unittest.TestCase):
    def _rs(self, *releases):
        return {"version": 1, "origin": "files", "releases": list(releases)}

    def test_takes_the_artist_id_from_a_matching_namespace(self):
        rs = self._rs({"source": "musicbrainz", "artist_id": "mb-1"})
        c = identityproof.stage0(rs, "musicbrainz")
        self.assertEqual(c.artist_id, "mb-1")
        self.assertEqual(c.stage, "stage0")

    def test_ignores_an_artist_id_from_another_namespace(self):
        """A MusicBrainz UUID is not a Deezer id, and beets writes a whole id
        triple from exactly one namespace."""
        rs = self._rs({"source": "musicbrainz", "artist_id": "mb-1"})
        self.assertIsNone(identityproof.stage0(rs, "deezer"))

    def test_an_unset_namespace_is_never_assumed(self):
        """A3 leaves `source` unset for a NUMERIC artist id, because numeric
        means Deezer or Discogs and the tag does not say which. Guessing here
        would attach a Discogs id to a Deezer row."""
        rs = self._rs({"artist_id": "4085"})
        for target in ("deezer", "discogs", "musicbrainz"):
            self.assertIsNone(identityproof.stage0(rs, target), target)

    def test_several_releases_agreeing_corroborate(self):
        rs = self._rs({"source": "musicbrainz", "artist_id": "mb-1",
                       "isrc": "A"},
                      {"source": "musicbrainz", "artist_id": "mb-1",
                       "isrc": "B"})
        c = identityproof.stage0(rs, "musicbrainz")
        self.assertEqual(c.corroboration, 2)

    def test_releases_disagreeing_is_no_stage0_answer(self):
        """Two different artist ids in one folder's tags is a collaboration or
        a mis-tag; either way it is not proof of one identity."""
        rs = self._rs({"source": "musicbrainz", "artist_id": "mb-1"},
                      {"source": "musicbrainz", "artist_id": "mb-2"})
        self.assertIsNone(identityproof.stage0(rs, "musicbrainz"))

    def test_empty_reference_set(self):
        self.assertIsNone(identityproof.stage0(None, "musicbrainz"))
        self.assertIsNone(identityproof.stage0(self._rs(), "musicbrainz"))

    def test_two_releases_sharing_one_identifier_corroborate_once(self):
        """The same record tagged twice -- a duplicate folder, or a CD and a
        vinyl rip of one release -- is ONE reference release. Counting it
        twice would let a single record prove an id at stage 2."""
        rs = self._rs({"source": "musicbrainz", "artist_id": "mb-1",
                       "isrc": "A"},
                      {"source": "musicbrainz", "artist_id": "mb-1",
                       "isrc": "A"})
        self.assertEqual(identityproof.stage0(rs, "musicbrainz").corroboration,
                         1)

    def test_a_release_with_no_identifier_still_keys_on_its_title(self):
        """A folder whose tags name an artist id but carry no release key is
        still one reference release. Its evidence key falls back to the title
        so two such folders corroborate and one does not."""
        rs = self._rs({"source": "musicbrainz", "artist_id": "mb-1",
                       "title": "Discovery"},
                      {"source": "musicbrainz", "artist_id": "mb-1",
                       "title": "Homework"})
        self.assertEqual(identityproof.stage0(rs, "musicbrainz").corroboration,
                         2)

    def test_a_malformed_release_entry_is_skipped_not_fatal(self):
        rs = {"version": 1, "origin": "files",
              "releases": [None, "nonsense",
                           {"source": "musicbrainz", "artist_id": "mb-1"}]}
        self.assertEqual(identityproof.stage0(rs, "musicbrainz").artist_id,
                         "mb-1")


class CorroborationTest(unittest.TestCase):
    def _cand(self, artist_id, *keys, source="deezer", stage="stage1"):
        c = identityproof.Candidate(source=source, artist_id=artist_id,
                                    stage=stage)
        for k in keys:
            c.add(k)
        return c

    def test_two_independent_releases_prove_an_id(self):
        v = identityproof.corroborate([self._cand("27", "isrc:A", "isrc:B")])
        self.assertTrue(v.is_proved)
        self.assertEqual(v.artist_id, "27")
        self.assertEqual(len(v.evidence), 2)

    def test_one_release_is_provisional_not_proved(self):
        """P0.2: both lookups answer only 77% of the time, so the
        single-release path is PRIMARY, not a fallback -- but it is not proof
        on its own either. It becomes proof when a tracklist agrees (stage 3),
        and stays provisional otherwise so its catalogue can be quarantined
        rather than discarded (D4)."""
        v = identityproof.corroborate([self._cand("27", "isrc:A")])
        self.assertEqual(v.status, identityproof.PROVISIONAL)
        self.assertEqual(v.artist_id, "27")

    def test_no_candidates_is_a_refusal(self):
        v = identityproof.corroborate([])
        self.assertEqual(v.status, identityproof.REFUSED)

    def test_two_candidates_both_corroborated_is_a_refusal(self):
        """Measured: Deezer holds TWO artist ids for Gustavo Santaolalla.
        Picking one silently is what this design exists to stop; the caller
        decides whether that is two artists (R15) or a dedupe question."""
        v = identityproof.corroborate([
            self._cand("27", "isrc:A", "isrc:B"),
            self._cand("99", "isrc:C", "isrc:D"),
        ])
        self.assertEqual(v.status, identityproof.REFUSED)
        self.assertIn("two", v.reason.lower())

    def test_a_clear_leader_beats_a_single_stray_lookup(self):
        """Four of five measured disagreements were a guest credit or a
        collaboration -- one stray lookup against a corroborated leader. This
        is the ONE ranking allowed, and it is a threshold, not a score: the
        leader must clear MIN_CORROBORATION and the rival must not."""
        v = identityproof.corroborate([
            self._cand("27", "isrc:A", "isrc:B", "isrc:C"),
            self._cand("99", "isrc:D"),
        ])
        self.assertTrue(v.is_proved)
        self.assertEqual(v.artist_id, "27")

    def test_the_verdict_names_the_key_that_decided(self):
        v = identityproof.corroborate([self._cand("27", "isrc:A", "isrc:B")])
        self.assertEqual(v.key, "isrc:A")
        self.assertEqual(v.stage, "stage1")

    def test_min_corroboration_is_a_named_constant(self):
        self.assertEqual(identityproof.MIN_CORROBORATION, 2)

    def test_two_uncorroborated_candidates_is_a_refusal_not_a_coin_flip(self):
        """One lookup each for two different ids. Neither leads, so there is
        nothing to be provisional ABOUT -- returning the first would be the
        silent pick this design removes, and sort order is not evidence."""
        v = identityproof.corroborate([
            self._cand("27", "isrc:A"),
            self._cand("99", "isrc:B"),
        ])
        self.assertEqual(v.status, identityproof.REFUSED)

    def test_a_provisional_verdict_carries_its_source(self):
        """The caller attaches the id to a specific column and later
        quarantines it by (source, artist_id); a verdict that forgot which
        source answered would quarantine the wrong catalogue."""
        v = identityproof.corroborate(
            [self._cand("27", "isrc:A", source="discogs")])
        self.assertEqual(v.source, "discogs")
        self.assertEqual(v.status, identityproof.PROVISIONAL)

    def test_the_refusal_names_both_colliding_ids(self):
        """Task 8 records this population from the log, so a reason that says
        only "two candidates" leaves nothing to count."""
        v = identityproof.corroborate([
            self._cand("27", "isrc:A", "isrc:B"),
            self._cand("99", "isrc:C", "isrc:D"),
        ])
        self.assertIn("27", v.reason)
        self.assertIn("99", v.reason)


class CollectTest(unittest.TestCase):
    def test_one_id_answering_several_keys_accumulates(self):
        cands = identityproof.collect([
            ("deezer", "27", "isrc:A", "stage1"),
            ("deezer", "27", "isrc:B", "stage1"),
        ])
        self.assertEqual(len(cands), 1)
        self.assertEqual(cands[0].corroboration, 2)

    def test_an_absent_answer_contributes_nothing(self):
        self.assertEqual(identityproof.collect([("deezer", None, "isrc:A",
                                                 "stage1")]), [])

    def test_ids_are_compared_as_strings(self):
        """Deezer answers with an int and stage 1b with an int from a URL,
        while stage 0 reads a string off a tag. Two spellings of one id would
        look like the two-candidate collision that REFUSES."""
        cands = identityproof.collect([
            ("deezer", 27, "isrc:A", "stage1"),
            ("deezer", "27", "isrc:B", "stage1"),
        ])
        self.assertEqual(len(cands), 1)
        self.assertEqual(cands[0].corroboration, 2)

    def test_the_stage_recorded_is_the_one_that_first_answered(self):
        cands = identityproof.collect([
            ("deezer", "27", "isrc:A", "stage1"),
            ("deezer", "27", "urlrel:mb-1", "stage1b"),
        ])
        self.assertEqual(cands[0].stage, "stage1")
