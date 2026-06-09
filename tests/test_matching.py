"""Smoke tests for matching.py — normalize_title, find_matching_album,
YEAR_DIR_RE. These are the pure-function backbone of every importer's
"is this album in our DB?" decision, so a regression here silently
breaks ownership matching across the entire app."""

from __future__ import annotations

import unittest

from matching import (
    YEAR_DIR_RE,
    find_matching_album,
    normalize_title,
    strip_disambiguation,
)


class StripDisambiguationTest(unittest.TestCase):
    def test_strips_trailing_number(self):
        self.assertEqual(strip_disambiguation("Dubstar (2)"), "Dubstar")
        self.assertEqual(strip_disambiguation("Nirvana (3)"), "Nirvana")

    def test_strips_multi_digit(self):
        self.assertEqual(strip_disambiguation("Genesis (12)"), "Genesis")

    def test_leaves_plain_name_untouched(self):
        self.assertEqual(strip_disambiguation("Radiohead"), "Radiohead")

    def test_keeps_non_disambiguation_parentheses(self):
        # Only a trailing parenthesized integer is a Discogs disambiguator;
        # real names with parentheses (or non-numeric ones) are preserved.
        self.assertEqual(
            strip_disambiguation("Godspeed You! Black Emperor"),
            "Godspeed You! Black Emperor",
        )
        self.assertEqual(strip_disambiguation("Sunn O)))"), "Sunn O)))")
        self.assertEqual(
            strip_disambiguation("Therapy? (UK)"), "Therapy? (UK)"
        )

    def test_only_trailing_suffix_removed(self):
        # A parenthesized number mid-name is part of the title, not a suffix.
        self.assertEqual(
            strip_disambiguation("blink (182) live"), "blink (182) live"
        )

    def test_handles_empty(self):
        self.assertEqual(strip_disambiguation(""), "")


class NormalizeTitleTest(unittest.TestCase):
    def test_ligature_folding(self):
        self.assertEqual(normalize_title("Mötley Crüe"), "motley crue")
        self.assertEqual(normalize_title("Ágætis byrjun"), "agaetis byrjun")
        self.assertEqual(normalize_title("Sigur Rós"), "sigur ros")
        self.assertEqual(normalize_title("Björk"), "bjork")

    def test_underscore_stripping(self):
        # Filesystem-sanitized "4:00 AM" lands on disk as "4_00 AM";
        # both must normalize to the same canonical form.
        self.assertEqual(normalize_title("4:00 AM"), normalize_title("4_00 AM"))
        self.assertEqual(normalize_title("4:00 AM"), "400 am")

    def test_punctuation_drop(self):
        self.assertEqual(normalize_title("Hello, World!"), "hello world")
        self.assertEqual(normalize_title("OK Computer"), "ok computer")

    def test_whitespace_collapse(self):
        self.assertEqual(normalize_title("foo   bar"), "foo bar")
        self.assertEqual(
            normalize_title("  leading and trailing  "),
            "leading and trailing",
        )

    def test_casefold(self):
        self.assertEqual(
            normalize_title("PORTISHEAD"),
            normalize_title("Portishead"),
        )


class FindMatchingAlbumTest(unittest.TestCase):
    def test_exact_with_year_in_tolerance_wins(self):
        candidates = [
            {"title": "Dummy", "year": 1994},
            {"title": "Dummy (Deluxe)", "year": 2008},
        ]
        m = find_matching_album("Dummy", 1994, candidates)
        self.assertIsNotNone(m)
        self.assertEqual(m["year"], 1994)

    def test_year_within_tolerance(self):
        # ±1 year tolerance (reissue drift).
        candidates = [{"title": "Dummy", "year": 1995}]
        m = find_matching_album("Dummy", 1994, candidates)
        self.assertIsNotNone(m)
        self.assertEqual(m["year"], 1995)

    def test_exact_title_falls_through_year_mismatch(self):
        candidates = [{"title": "Dummy", "year": 2008}]  # 14yr drift
        m = find_matching_album("Dummy", 1994, candidates)
        self.assertIsNotNone(m)  # still matches on title alone

    def test_substring_fallback_picks_shortest(self):
        candidates = [
            {"title": "Dummy (Special Edition Bonus Disc)", "year": 2008},
            {"title": "Dummy (Reissue)", "year": 2008},
        ]
        m = find_matching_album("Dummy", 1994, candidates)
        self.assertEqual(m["title"], "Dummy (Reissue)")

    def test_no_match_returns_none(self):
        self.assertIsNone(
            find_matching_album("Unrelated", None, [{"title": "Foo"}])
        )

    def test_empty_candidates(self):
        self.assertIsNone(find_matching_album("Anything", 2000, []))

    def test_empty_normalized_local_title_returns_none(self):
        # "!!!" normalizes to "" — an empty needle is a substring of every
        # candidate, so without the guard this would "match" arbitrarily.
        candidates = [{"title": "OK Computer", "year": 1997}]
        self.assertIsNone(find_matching_album("!!!", None, candidates))

    def test_empty_normalized_candidate_skipped(self):
        # A candidate whose title folds to "" must not substring-match
        # (the empty string is contained in every local title).
        candidates = [{"title": "!!!", "year": 2000}]
        self.assertIsNone(find_matching_album("Loud", None, candidates))

    def test_accent_insensitive_match(self):
        candidates = [{"title": "Cafe Tacuba", "year": 1992}]
        m = find_matching_album("Café Tacuba", 1992, candidates)
        self.assertIsNotNone(m)


class YearDirRegexTest(unittest.TestCase):
    def test_with_year(self):
        m = YEAR_DIR_RE.match("Dummy (1994)")
        self.assertIsNotNone(m)
        self.assertEqual(m.group(1), "Dummy")
        self.assertEqual(m.group(2), "1994")

    def test_with_trailing_whitespace(self):
        m = YEAR_DIR_RE.match("Dummy (1994)  ")
        self.assertIsNotNone(m)
        self.assertEqual(m.group(1), "Dummy")

    def test_without_year(self):
        self.assertIsNone(YEAR_DIR_RE.match("Just a Title"))

    def test_non_four_digit_year_rejected(self):
        self.assertIsNone(YEAR_DIR_RE.match("Dummy (94)"))


if __name__ == "__main__":
    unittest.main()
