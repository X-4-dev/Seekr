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


class ChooseByCatalogueSizeTest(unittest.TestCase):
    """The anchor path's evidence: not overlap (there is nothing local to
    overlap with yet) but whether each same-named entity is an artist at all.

    Every number here is from the 111 real ambiguous names measured on
    2026-08-01 — see docs/superpowers/reports/.
    """

    def test_a_giant_beats_a_fragment(self):
        # 'The Beatles': 1042 release groups against a 1960s doo-wop group
        # with 6. Refusing this was 27% of a popular import.
        winner, ev = artistresolve.choose_by_catalogue_size(
            {"fab-four": 1042, "doo-wop": 6})
        self.assertEqual(winner, "fab-four")
        self.assertEqual(ev["reason"], artistresolve.REASON_ONE_CATALOGUE)

    def test_two_real_catalogues_refuse(self):
        # 'Justice': French electro 85, the drum & bass producer 63. Both are
        # real artists and the operator owns both — picking one would be the
        # coin flip, and worse, would silently swallow the other on a later
        # import.
        winner, ev = artistresolve.choose_by_catalogue_size(
            {"electro": 85, "dnb": 63})
        self.assertIsNone(winner)
        self.assertEqual(ev["reason"], artistresolve.REASON_RIVAL_CATALOGUES)

    def test_a_close_pair_refuses_even_when_both_are_large(self):
        # 'Air': French band 83, Japanese band 47.
        self.assertIsNone(artistresolve.choose_by_catalogue_size(
            {"fr": 83, "jp": 47, "namlook": 9})[0])

    def test_rivals_below_the_floor_are_not_rivals(self):
        # 'Jin': BTS 14, a drum & bass Jin with 1, a K-pop Jin with 0.
        winner, _ = artistresolve.choose_by_catalogue_size(
            {"bts": 14, "dnb": 1, "lovelyz": 0})
        self.assertEqual(winner, "bts")

    def test_a_small_real_artist_beats_a_fragment_without_needing_the_ratio(self):
        # The obscure-collection case, and the reason the ratio is applied
        # only to rivals that clear the floor. Five release groups is a real
        # if small artist; two is a fragment. Demanding 8x here would refuse
        # nearly every obscure name — the ratio exists to keep two REAL
        # catalogues contested, not to make a small artist prove itself
        # against a nobody.
        winner, _ = artistresolve.choose_by_catalogue_size(
            {"obscure": 5, "fragment": 2})
        self.assertEqual(winner, "obscure")

    def test_nobody_has_a_catalogue(self):
        # Also what a total probe failure looks like: every count 0. No
        # evidence is not a tie, and it must not resolve to whoever sorts
        # first.
        winner, ev = artistresolve.choose_by_catalogue_size(
            {"a": 0, "b": 0})
        self.assertIsNone(winner)
        self.assertEqual(ev["reason"], artistresolve.REASON_NO_CATALOGUE)

    def test_a_lone_candidate_still_needs_a_catalogue(self):
        self.assertIsNone(artistresolve.choose_by_catalogue_size({"a": 1})[0])
        self.assertEqual(
            artistresolve.choose_by_catalogue_size({"a": 3})[0], "a")

    def test_empty_input_refuses(self):
        winner, ev = artistresolve.choose_by_catalogue_size({})
        self.assertIsNone(winner)
        self.assertEqual(ev["reason"], artistresolve.REASON_NO_CATALOGUE)

    def test_the_ratio_boundary_is_exact(self):
        # At exactly the ratio the leader wins; a hair under and it refuses.
        # Pinned because both constants were fitted to measured data and a
        # later "tidy-up" of >= to > would move the boundary silently.
        r = artistresolve.CATALOGUE_RATIO
        self.assertEqual(
            artistresolve.choose_by_catalogue_size({"big": 10 * r, "small": 10})[0],
            "big")
        self.assertIsNone(
            artistresolve.choose_by_catalogue_size(
                {"big": 10 * r - 1, "small": 10})[0])

    def test_evidence_carries_every_count(self):
        # A refusal writes nothing, so the evidence is the only record of why.
        _, ev = artistresolve.choose_by_catalogue_size({"a": 85, "b": 63})
        self.assertEqual(ev["counts"], {"a": 85, "b": 63})


class NarrowByPunctuationTest(unittest.TestCase):
    """The punctuation tier, added after measuring the guard against six real
    Last.fm tag imports: one refusal in four was caused only by
    normalize_title dropping punctuation, not by a real shared name."""

    def _c(self, name):
        return {"mb_id": name, "name": name, "score": 100,
                "disambiguation": "", "exact": True}

    def test_a_unique_punctuation_match_wins(self):
        # The measured case. "OOMPH!" and "Oomph" both fold to "oomph", but
        # only one is spelled the way the name was asked for.
        out = artistresolve.narrow_by_punctuation(
            "OOMPH!", [self._c("Oomph!"), self._c("Oomph")])
        self.assertEqual([c["name"] for c in out], ["Oomph!"])

    def test_case_alone_does_not_distinguish(self):
        # Capitalisation is house style, not identity. Two candidates
        # differing only in case are still two candidates.
        out = artistresolve.narrow_by_punctuation(
            "ear", [self._c("EAR"), self._c("Ear")])
        self.assertEqual(len(out), 2)

    def test_two_punctuation_matches_stay_ambiguous(self):
        # Also the measured 'Dottie' and 'avara' shape: the tier cannot
        # separate them, so the normalized verdict stands and the operator
        # still sees every candidate.
        out = artistresolve.narrow_by_punctuation(
            "Dottie", [self._c("dottie"), self._c("Dottie")])
        self.assertEqual(len(out), 2)

    def test_a_partial_narrowing_still_reports_every_candidate(self):
        # Two strict matches out of three. The verdict is 'ambiguous' either
        # way, so this is about the REPORT: a refusal writes nothing, and the
        # candidate list with its disambiguation comments is the entire thing
        # the operator gets. Dropping the third entity because it only
        # matched after folding would hide a real same-named artist from the
        # person being asked to choose.
        cands = [self._c("Dottie"), self._c("dottie"), self._c("Dot-tie")]
        out = artistresolve.narrow_by_punctuation("Dottie", cands)
        self.assertEqual(len(out), 3)

    def test_no_punctuation_match_leaves_the_list_alone(self):
        # The tier says nothing here — every candidate matched only after
        # folding — so nothing may be dropped. Returning [] would turn an
        # ambiguity into a silent "no match at all".
        cands = [self._c("E.A.R."), self._c("E-A-R")]
        out = artistresolve.narrow_by_punctuation("EAR", cands)
        self.assertEqual(len(out), 2)

    def test_surrounding_whitespace_is_not_punctuation(self):
        out = artistresolve.narrow_by_punctuation(
            "  Oomph!  ", [self._c("Oomph!"), self._c("Oomph")])
        self.assertEqual([c["name"] for c in out], ["Oomph!"])

    def test_an_empty_candidate_list_stays_empty(self):
        self.assertEqual(artistresolve.narrow_by_punctuation("x", []), [])


if __name__ == "__main__":
    unittest.main()
