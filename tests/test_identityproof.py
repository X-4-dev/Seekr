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
