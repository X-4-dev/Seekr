"""Tests for tools/scan_differential.py — the old scanner against the new one.

`compare()` is pure and is what these cover; the two collectors around it are
IO and are exercised by the run itself.

The expected result of the real run is ZERO differences (see the spec's §0
correction: the two matchers were measured behaviourally identical). That makes
this file's job unusual — it is not proving the comparison finds things, it is
proving the comparison CAN find things, so that a clean report means agreement
rather than a harness that never looked.
"""

from __future__ import annotations

import unittest

from tools import scan_differential as sd


def _v(album_id, tier="title", owned="marked_owned", genres=(), files=0):
    """One side's verdict for one album directory."""
    return {"album_id": album_id, "tier": tier, "owned": owned,
            "genres": list(genres), "file_count": files}


class CompareTest(unittest.TestCase):

    def test_identical_verdicts_report_as_agreement(self):
        report = sd.compare(cli={"A/B": _v(1)}, server={"A/B": _v(1)})
        self.assertEqual(report["agreed"], 1)
        self.assertEqual(report["differences"], [])

    def test_a_different_album_id_is_a_difference(self):
        report = sd.compare(cli={"A/B": _v(1)}, server={"A/B": _v(2)})
        self.assertEqual(report["agreed"], 0)
        self.assertEqual(report["differences"][0]["kind"], "album_id")

    def test_the_same_match_via_a_different_tier_is_still_a_difference(self):
        """A tier change means the two took different routes to the same row.
        That agreement is coincidental and will not hold on the next album, so
        it must be classified rather than counted as agreement."""
        report = sd.compare(cli={"A/B": _v(1, tier="title")},
                            server={"A/B": _v(1, tier="xref_bridge")})
        self.assertEqual(report["differences"][0]["kind"], "tier")

    def test_a_server_only_match_is_a_difference(self):
        report = sd.compare(cli={"A/B": None}, server={"A/B": _v(1)})
        self.assertEqual(report["differences"][0]["kind"], "server_only")

    def test_a_cli_only_match_is_a_difference(self):
        report = sd.compare(cli={"A/B": _v(1)}, server={"A/B": None})
        self.assertEqual(report["differences"][0]["kind"], "cli_only")

    def test_both_agreeing_that_nothing_matched_is_agreement(self):
        """The common case on a partial library, and it must not read as a
        difference or the report drowns in them."""
        report = sd.compare(cli={"A/B": None}, server={"A/B": None})
        self.assertEqual(report["agreed"], 1)
        self.assertEqual(report["differences"], [])

    def test_a_directory_only_the_cli_saw_is_reported_not_dropped(self):
        report = sd.compare(cli={"A/B": _v(1)}, server={})
        self.assertEqual(report["differences"][0]["kind"], "missing_from_server")

    def test_a_directory_only_the_server_saw_is_reported_not_dropped(self):
        report = sd.compare(cli={}, server={"A/B": _v(1)})
        self.assertEqual(report["differences"][0]["kind"], "missing_from_cli")

    def test_a_different_ownership_decision_is_a_difference(self):
        """Matching the same row but disagreeing about whether to own it is
        the difference that actually changes the library."""
        report = sd.compare(cli={"A/B": _v(1, owned="marked_owned")},
                            server={"A/B": _v(1, owned="already_owned")})
        self.assertEqual(report["differences"][0]["kind"], "owned")

    def test_a_different_manifest_size_is_a_difference(self):
        report = sd.compare(cli={"A/B": _v(1, files=10)},
                            server={"A/B": _v(1, files=9)})
        self.assertEqual(report["differences"][0]["kind"], "file_count")

    def test_different_genres_are_a_difference(self):
        report = sd.compare(cli={"A/B": _v(1, genres=["Rock"])},
                            server={"A/B": _v(1, genres=["Rock", "Pop"])})
        self.assertEqual(report["differences"][0]["kind"], "genres")

    def test_genre_ORDER_alone_is_not_a_difference(self):
        """Both sides read the same tag; only the order they happen to emit
        differs, and nothing downstream depends on it. Reporting it would bury
        the real findings under noise."""
        report = sd.compare(cli={"A/B": _v(1, genres=["Rock", "Pop"])},
                            server={"A/B": _v(1, genres=["Pop", "Rock"])})
        self.assertEqual(report["differences"], [])

    def test_one_album_reports_ONE_difference_not_one_per_field(self):
        """A row that differs in several fields at once is one finding to
        classify, not five. The kinds are listed on it."""
        report = sd.compare(
            cli={"A/B": _v(1, tier="title", files=10)},
            server={"A/B": _v(2, tier="global_id", files=9)})
        self.assertEqual(len(report["differences"]), 1)
        self.assertEqual(
            sorted(report["differences"][0]["kinds"]),
            ["album_id", "file_count", "tier"])

    def test_the_report_carries_the_totals(self):
        report = sd.compare(
            cli={"A/B": _v(1), "C/D": _v(2), "E/F": None},
            server={"A/B": _v(1), "C/D": _v(9), "E/F": None})
        self.assertEqual(report["compared"], 3)
        self.assertEqual(report["agreed"], 2)
        self.assertEqual(len(report["differences"]), 1)

    def test_differences_are_sorted_so_two_runs_can_be_diffed(self):
        report = sd.compare(
            cli={"Z/Z": _v(1), "A/A": _v(1)},
            server={"Z/Z": _v(2), "A/A": _v(2)})
        self.assertEqual([d["reldir"] for d in report["differences"]],
                         ["A/A", "Z/Z"])

    def test_an_empty_comparison_is_not_silently_a_pass(self):
        """A harness that looked at nothing must not report success. The whole
        risk of this run is that a clean report means the collector broke."""
        report = sd.compare(cli={}, server={})
        self.assertEqual(report["compared"], 0)
        self.assertTrue(report["empty"])

    def test_a_non_empty_comparison_is_not_flagged_empty(self):
        report = sd.compare(cli={"A/B": None}, server={"A/B": None})
        self.assertFalse(report["empty"])


class TierBreakdownTest(unittest.TestCase):
    """Which tier each side used, per album, summarised.

    Worth reporting even when the verdicts agree: a collection binding mostly
    by title on one side and mostly by id on the other is the same answer
    reached two ways, and that is a finding about the tags, not the matcher.
    """

    def test_it_counts_each_sides_tiers(self):
        report = sd.compare(
            cli={"A/B": _v(1, tier="title"), "C/D": _v(2, tier="title")},
            server={"A/B": _v(1, tier="title"), "C/D": _v(2, tier="tag_id")})
        self.assertEqual(report["tiers"]["cli"], {"title": 2})
        self.assertEqual(report["tiers"]["server"], {"tag_id": 1, "title": 1})

    def test_unmatched_albums_are_counted_under_their_own_key(self):
        report = sd.compare(cli={"A/B": None}, server={"A/B": None})
        self.assertEqual(report["tiers"]["cli"], {"(no match)": 1})


class RenderTest(unittest.TestCase):
    def test_a_clean_report_says_so_plainly(self):
        text = sd.render(sd.compare(cli={"A/B": _v(1)}, server={"A/B": _v(1)}))
        self.assertIn("1 compared", text)
        self.assertIn("0 differences", text)

    def test_an_empty_report_is_flagged_loudly_not_reported_as_clean(self):
        text = sd.render(sd.compare(cli={}, server={}))
        self.assertIn("NOTHING WAS COMPARED", text)

    def test_a_difference_names_the_directory_and_both_verdicts(self):
        text = sd.render(sd.compare(cli={"Artist/Album": _v(1)},
                                    server={"Artist/Album": _v(2)}))
        self.assertIn("Artist/Album", text)
        self.assertIn("album_id", text)


if __name__ == "__main__":
    unittest.main()
