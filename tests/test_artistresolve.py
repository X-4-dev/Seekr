"""Tests for artistresolve.py — the pure half of the MB resolution guard.

No network, no database. Everything here operates on sets of already
normalized titles, which is the module's whole contract: the caller
normalizes, the module only counts and compares.
"""

from __future__ import annotations

import unittest

import artistresolve


class ChooseByOverlapTest(unittest.TestCase):
    def test_clear_winner_is_chosen(self):
        # The Culture Shock shape: the Deezer anchor's catalogue overlaps the
        # D&B producer's release groups and not the punk band's.
        winner, evidence = artistresolve.choose_by_overlap(
            {"sequence", "attitude", "troubled mind"},
            {
                "punk-uuid": {"go wild", "onward"},
                "dnb-uuid": {"sequence", "attitude"},
            },
        )
        self.assertEqual(winner, "dnb-uuid")
        self.assertEqual(evidence["reason"], "clear")
        self.assertEqual(evidence["overlaps"], {"punk-uuid": 0, "dnb-uuid": 2})

    def test_tie_on_the_top_overlap_refuses(self):
        # The generic-title hazard: two distinct artists both holding a
        # "Greatest Hits". A tie is not evidence, so nothing is attached.
        # b6498b9 on the sibling branch shipped exactly this bug once.
        winner, evidence = artistresolve.choose_by_overlap(
            {"greatest hits", "live"},
            {
                "a-uuid": {"greatest hits", "something else"},
                "b-uuid": {"greatest hits", "other thing"},
            },
        )
        self.assertIsNone(winner)
        self.assertEqual(evidence["reason"], "tie")

    def test_a_tie_below_the_top_does_not_block_a_winner(self):
        # Only the TOP overlap has to be unique. Two candidates tying on a
        # lower count are irrelevant to the decision.
        winner, evidence = artistresolve.choose_by_overlap(
            {"one", "two", "three"},
            {
                "a-uuid": {"one", "two", "three"},
                "b-uuid": {"one"},
                "c-uuid": {"two"},
            },
        )
        self.assertEqual(winner, "a-uuid")
        self.assertEqual(evidence["reason"], "clear")

    def test_no_candidate_overlaps_refuses(self):
        winner, evidence = artistresolve.choose_by_overlap(
            {"sequence", "attitude"},
            {"a-uuid": {"go wild"}, "b-uuid": {"onward"}},
        )
        self.assertIsNone(winner)
        self.assertEqual(evidence["reason"], "no_overlap")

    def test_empty_anchor_titles_is_no_evidence_not_a_tie(self):
        # An anchor whose catalogue could not be fetched, or that genuinely
        # has no releases yet. Every overlap is 0, but calling that a "tie"
        # would misreport why nothing was chosen.
        winner, evidence = artistresolve.choose_by_overlap(
            set(), {"a-uuid": {"one"}, "b-uuid": {"two"}},
        )
        self.assertIsNone(winner)
        self.assertEqual(evidence["reason"], "no_anchor_titles")

    def test_single_candidate_with_overlap_wins(self):
        winner, evidence = artistresolve.choose_by_overlap(
            {"sequence"}, {"only-uuid": {"sequence", "attitude"}},
        )
        self.assertEqual(winner, "only-uuid")
        self.assertEqual(evidence["reason"], "clear")

    def test_single_candidate_without_overlap_refuses(self):
        # A lone candidate is not a free pass: this function is only reached
        # when the NAME was ambiguous, so an unsupported candidate is still
        # unsupported.
        winner, evidence = artistresolve.choose_by_overlap(
            {"sequence"}, {"only-uuid": {"go wild"}},
        )
        self.assertIsNone(winner)
        self.assertEqual(evidence["reason"], "no_overlap")

    def test_no_candidates_refuses(self):
        winner, evidence = artistresolve.choose_by_overlap({"sequence"}, {})
        self.assertIsNone(winner)
        self.assertEqual(evidence["reason"], "no_candidates")
        self.assertEqual(evidence["overlaps"], {})

    def test_evidence_reports_every_candidate_for_the_log(self):
        # The refusal log is the only trace of a merge that did not happen,
        # so it has to name every candidate, not just the winner.
        _, evidence = artistresolve.choose_by_overlap(
            {"one"},
            {"a-uuid": {"one"}, "b-uuid": {"two"}, "c-uuid": set()},
        )
        self.assertEqual(
            evidence["overlaps"],
            {"a-uuid": 1, "b-uuid": 0, "c-uuid": 0},
        )
        self.assertEqual(evidence["winner"], "a-uuid")

    def test_inputs_are_not_mutated(self):
        anchor = {"one", "two"}
        candidates = {"a-uuid": {"one"}}
        artistresolve.choose_by_overlap(anchor, candidates)
        self.assertEqual(anchor, {"one", "two"})
        self.assertEqual(candidates, {"a-uuid": {"one"}})

    def test_titles_are_compared_exactly_as_given(self):
        # The caller normalizes (matching.normalize_title) and this module
        # does not, so that it agrees with duplicate_artist_candidates, which
        # also normalizes outside. An unnormalized title simply will not
        # match — proving the module adds no folding of its own.
        winner, _ = artistresolve.choose_by_overlap(
            {"Sequence"}, {"a-uuid": {"sequence"}},
        )
        self.assertIsNone(winner)


if __name__ == "__main__":
    unittest.main()
