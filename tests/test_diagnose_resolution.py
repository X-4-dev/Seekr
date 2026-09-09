"""The folder<->credit ladder these checks use now lives in matching.py.

This file used to carry CliMirrorAgreementTest, which held a hand-copied
mirror of that ladder to the CLI's original, case for case. The mirror had
silently fallen behind once -- it kept the whole-name rungs while the CLI
gained credit-split passes, so this diagnostic reported false mismatches in
the one tool used to find real mis-bindings.

Both the mirror and the CLI are gone: diagnose_resolution imports the ladder
from matching.py, so there is one definition and nothing to keep in step.

Tests for the diagnose_resolution diagnostic — specifically its id-first
album matching (mirror of the scan's _match_album_by_tag_ids), which lets a
release stored under a different title than the folder still match via the MB
release-group-id."""

from __future__ import annotations

import unittest

import diagnostics.diagnose_resolution as dr


class _StubDB:
    def __init__(self, by_aid):
        self._b = by_aid

    def albums(self, aid):
        return self._b.get(aid, [])


class MatchesAnyTest(unittest.TestCase):
    def setUp(self):
        self.db = _StubDB({1: [{
            "title": "The Electric Light Orchestra", "year": 1971,
            "owned": 1, "mb_release_group_id": "rg-elo-debut",
        }]})

    def test_release_group_id_matches_across_title_difference(self):
        # Folder title differs, but the rg-id matches -> match.
        self.assertTrue(
            dr._matches_any(self.db, "No Answer", 1971, [1], ["rg-elo-debut"]))

    def test_no_rg_and_title_differs_is_no_match(self):
        self.assertFalse(
            dr._matches_any(self.db, "No Answer", 1971, [1], None))

    def test_wrong_rg_id_is_no_match(self):
        self.assertFalse(
            dr._matches_any(self.db, "No Answer", 1971, [1], ["rg-other"]))

    def test_title_match_still_works_without_rg(self):
        self.assertTrue(
            dr._matches_any(self.db, "The Electric Light Orchestra", 1971, [1]))


class NameMatchesCreditTest(unittest.TestCase):
    def test_exact_name(self):
        self.assertTrue(dr._name_matches_credit("Vini Vici", "Vini Vici"))

    def test_collab_component(self):
        self.assertTrue(dr._name_matches_credit(
            "Vini Vici", "Armin van Buuren, Vini Vici, Alok"))

    def test_mismatch(self):
        self.assertFalse(dr._name_matches_credit(
            "McCoy Tyner", "Armin van Buuren, Vini Vici, Alok"))

    def test_empty(self):
        self.assertFalse(dr._name_matches_credit("", "Whoever"))
        self.assertFalse(dr._name_matches_credit("Whoever", ""))


class PunctuationVariantTest(unittest.TestCase):
    """Mirror of the CLI's spelling rungs. A mirror that rejects what the
    scan accepts reports a mismatch on correctly-bound folders."""

    def test_apostrophe_is_not_a_distinction(self):
        self.assertTrue(dr._name_matches_credit("Stereo MC's", "Stereo MCs"))

    def test_unicode_dash_matches_ascii_hyphen(self):
        self.assertTrue(
            dr._name_matches_credit("The B-52's", "The B‐52s"))

    def test_there_is_no_leading_article_rung(self):
        # Withdrawn in the CLI (it collapsed `X` onto `The X`, and Prodigy /
        # The Prodigy are separate Discogs artists), so withdrawn here.
        self.assertFalse(dr._name_matches_credit("Prodigy", "The Prodigy"))
        self.assertFalse(dr._name_matches_credit(
            "Notorious B.I.G.", "The Notorious B.I.G_"))

    def test_the_inverted_article_rung_is_untouched(self):
        # The mirror previously lacked this entirely -- a pre-existing drift.
        self.assertTrue(
            dr._name_matches_credit("The Beach Boys", "Beach Boys, The"))

    def test_the_disambiguation_suffix_is_ignored(self):
        # Also missing from the mirror before: Discogs writes "Alice Cooper
        # (2)", a folder never carries the suffix.
        self.assertTrue(
            dr._name_matches_credit("Alice Cooper (2)", "Alice Cooper"))

    def test_spelling_rungs_reach_every_pass_not_just_the_first(self):
        # The mirror compared credit components with a bare lookup key, so
        # the apostrophe fold stopped at the whole-name pass. The CLI routes
        # every pass through _name_matches_bare; now so does this.
        self.assertTrue(dr._name_matches_credit(
            "Stereo MC's", "Chase & Status, Stereo MCs"))

    def test_a_and_an_are_never_stripped(self):
        self.assertFalse(dr._name_matches_credit("The Cure", "Cure, A"))

    def test_still_rejects_genuinely_different_names(self):
        self.assertFalse(dr._name_matches_credit("Anime", "Anima"))


class ApiNameIsItselfACreditTest(unittest.TestCase):
    """This is a MIRROR of the CLI's matcher, and a mirror that lags reports
    a mismatch on folders the real scan now binds -- a false positive in the
    one tool used to find real ones. Deezer's collaboration pseudo-artists
    (id 1467795 is named "Captain Hook, Freedom Fighters") make the source
    name itself a multi-credit string, so both sides have to split."""

    def test_multi_credit_api_name_matches_a_doubled_folder(self):
        self.assertTrue(dr._name_matches_credit(
            "Captain Hook, Freedom Fighters",
            "Captain Hook, Freedom Fighters, Captain Hook, Freedom Fighters"))

    def test_single_credit_folder_never_splits_the_api_name(self):
        self.assertFalse(
            dr._name_matches_credit("Earth, Wind & Fire", "Earth"))

    def test_a_shared_fragment_is_not_enough(self):
        # Subset, not overlap -- see the CLI. "both sides split" is not a
        # guard, because a comma-bearing artist name splits too.
        self.assertFalse(dr._name_matches_credit(
            "Earth, Wind & Fire", "Earth, Roots & Water"))
        self.assertFalse(dr._name_matches_credit(
            "Tyler, The Creator", "Frank Ocean, Tyler"))

    def test_api_name_is_not_split_on_ampersand(self):
        self.assertFalse(
            dr._name_matches_credit("Chase & Status", "Chase, Sub Focus"))


class RowsForTagIdsTest(unittest.TestCase):
    def _db(self, *, by_mb=None, by_discogs=None, by_deezer=None):
        db = dr._DB.__new__(dr._DB)  # bypass __init__ (no sqlite needed)
        db.by_mb = by_mb or {}
        db.by_discogs = by_discogs or {}
        db.by_deezer = by_deezer or {}
        return db

    def test_numeric_collision_is_rejected(self):
        # 5119 maps to McCoy Tyner, but the folder is an Armin collab.
        db = self._db(by_deezer={5119: {"id": 3, "name": "McCoy Tyner"}})
        self.assertEqual(
            db.rows_for_tag_ids(["5119"], "Armin van Buuren, Vini Vici"), [])

    def test_numeric_name_match_accepted(self):
        db = self._db(by_discogs={7: {"id": 2, "name": "Vini Vici"}})
        rows = db.rows_for_tag_ids(["7"], "Armin van Buuren, Vini Vici, Alok")
        self.assertEqual([r["id"] for r in rows], [2])

    def test_mb_uuid_is_unconditional(self):
        uuid = "974781ac-0f7d-4922-a537-ac1f611ea247"
        db = self._db(by_mb={uuid: {"id": 9, "name": "Whoever"}})
        rows = db.rows_for_tag_ids([uuid], "A Totally Different Folder")
        self.assertEqual([r["id"] for r in rows], [9])


if __name__ == "__main__":
    unittest.main()
