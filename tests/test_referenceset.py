"""Pure rules for the reference-set wire schema.

The CLI cannot import this module (it is stdlib + requests only), so the
schema exists twice and these tests plus tests/test_reference_set_contract.py
are what stop the copies drifting the way matching.py's did.
"""

from __future__ import annotations

import unittest

import referenceset


class NormalizeTest(unittest.TestCase):
    def test_trims_and_drops_empty_keys(self):
        out = referenceset.normalize({
            "title": "  Discovery  ", "barcode": "  ", "catalognum": None,
            "label": "Virgin", "source": "musicbrainz",
        })
        self.assertEqual(out["title"], "Discovery")
        self.assertNotIn("barcode", out)
        self.assertNotIn("catalognum", out)
        self.assertEqual(out["label"], "Virgin")

    def test_sentinel_labels_read_as_absent(self):
        """TPUB carries '[no label]' in the wild. Stored as a label it would
        make thousands of unrelated releases agree on catno+label."""
        for sentinel in ("[no label]", "Not On Label", "none", "  "):
            out = referenceset.normalize({"label": sentinel})
            self.assertNotIn("label", out, f"{sentinel!r} must read as absent")

    def test_catno_without_label_is_dropped(self):
        """'001' is thousands of releases across labels; the pair is the key."""
        out = referenceset.normalize({"catalognum": "001"})
        self.assertNotIn("catalognum", out)

    def test_catno_with_label_is_kept(self):
        out = referenceset.normalize({"catalognum": "WAP 300", "label": "Warp"})
        self.assertEqual(out["catalognum"], "WAP 300")
        self.assertEqual(out["label"], "Warp")

    def test_catno_dropped_when_its_label_was_a_sentinel(self):
        """The sentinel scrub runs first, so a catno paired only with
        '[no label]' must fall with it rather than survive alone."""
        out = referenceset.normalize({
            "catalognum": "WAP 300", "label": "[no label]"})
        self.assertNotIn("label", out)
        self.assertNotIn("catalognum", out)

    def test_durations_are_ints_and_align_with_titles(self):
        out = referenceset.normalize({
            "track_titles": ["A", "B"], "track_durations": [10.4, 20.6]})
        self.assertEqual(out["track_durations"], [10, 21])

    def test_mismatched_track_lists_are_dropped_together(self):
        """A duration that does not line up with a title is worse than no
        duration -- the bridge matches title AND duration as a pair."""
        out = referenceset.normalize({
            "track_titles": ["A", "B"], "track_durations": [10]})
        self.assertNotIn("track_titles", out)
        self.assertNotIn("track_durations", out)

    def test_titles_without_durations_survive_alone(self):
        """A title list is still weak evidence for section 5.7's candidate
        verification even when no duration came with it."""
        out = referenceset.normalize({"track_titles": ["A", "B"]})
        self.assertEqual(out["track_titles"], ["A", "B"])
        self.assertNotIn("track_durations", out)

    def test_a_zero_duration_invalidates_the_pair(self):
        """A zero-length track is an unreadable file, not a real duration,
        and accept_candidate would refuse it anyway."""
        out = referenceset.normalize({
            "track_titles": ["A", "B"], "track_durations": [0, 20]})
        self.assertNotIn("track_durations", out)

    def test_year_is_range_checked(self):
        self.assertEqual(referenceset.normalize({"year": 2001})["year"], 2001)
        self.assertNotIn("year", referenceset.normalize({"year": 1234}))
        self.assertNotIn("year", referenceset.normalize({"year": "abcd"}))

    def test_never_raises_on_junk(self):
        for junk in ({"track_durations": "nope"}, {"year": "abcd"},
                     {"track_titles": 5}, {}, {"label": 7}):
            referenceset.normalize(junk)

    def test_non_dict_input_is_an_empty_result(self):
        self.assertEqual(referenceset.normalize(None), {})
        self.assertEqual(referenceset.normalize("nope"), {})


class MultiValueKeyTest(unittest.TestCase):
    """A `;`-joined tag is not an identifier, and this is where that is caught.

    A track legitimately carries several ISRCs, and beets joins them with
    `;`. `/ws/2/isrc/AAA;BBB` is not a lookup of either one -- MusicBrainz
    answers **400**, which `get_json_strict` correctly refuses to read as
    "not found" and raises for. On the identification path that propagates
    out of `prove_identity` and the artist gets no verdict at all.

    **10.8% of the beets library's ISRC-bearing items carry a joined value**
    (43,293 of 400,184), so this is a common shape rather than an edge case.

    The `seekr` CLI has always handled it -- `_sanitize_release_keys` splits
    and takes beets' primary, and its docstring names this exact 400. But
    that docstring also says it "mirrors referenceset.normalize server-side",
    and the split existed on only one of the two. Two copies of a rule, and
    the one that shipped the claim was the one missing it: the standing
    hazard on this project, found this time by a probe that built its
    reference set from the beets DB instead of from the CLI.
    """

    def test_a_joined_isrc_keeps_only_the_first(self):
        out = referenceset.normalize(
            {"isrc": "GBAHW0000149;GBUM72105129"})
        self.assertEqual(out["isrc"], "GBAHW0000149")

    def test_a_joined_barcode_keeps_only_the_first(self):
        out = referenceset.normalize({"barcode": "5099969406225;724384960612"})
        self.assertEqual(out["barcode"], "5099969406225")

    def test_a_joined_catalognum_keeps_only_the_first(self):
        out = referenceset.normalize(
            {"catalognum": "CDP 7 46469 2;7469 2", "label": "Parlophone"})
        self.assertEqual(out["catalognum"], "CDP 7 46469 2")

    def test_surrounding_whitespace_is_stripped_from_the_part(self):
        out = referenceset.normalize({"isrc": " GBAHW0000149 ; GBUM72105129 "})
        self.assertEqual(out["isrc"], "GBAHW0000149")

    def test_a_single_value_is_untouched(self):
        out = referenceset.normalize({"isrc": "GBAHW0000149"})
        self.assertEqual(out["isrc"], "GBAHW0000149")

    def test_a_joined_value_that_is_only_separators_is_dropped(self):
        """`;;` leaves no usable part, and absent beats wrong."""
        self.assertNotIn("isrc", referenceset.normalize({"isrc": ";;"}))

    def test_the_release_ID_keys_are_NOT_split(self):
        """A UUID contains no ';', so splitting them buys nothing and risks
        mangling an id whose format nobody here controls. Only the three
        keys the CLI splits are split."""
        rid = "0000abcd-0000-4000-8000-000000000001"
        out = referenceset.normalize({"release_id": rid})
        self.assertEqual(out["release_id"], rid)

    def test_it_agrees_with_the_CLI_on_the_shape_that_found_it(self):
        """The drift is the finding, so pin the two together on a real
        value from the library."""
        raw = "NLF711605465;PLB381601564"
        self.assertEqual(referenceset.normalize({"isrc": raw})["isrc"],
                         "NLF711605465")


class IsEmptyTest(unittest.TestCase):
    def test_a_title_alone_is_not_evidence(self):
        """A title is what the name search already gives us, and rule 2
        forbids evidence downstream of our own name search."""
        self.assertTrue(referenceset.is_empty(
            {"version": 1, "origin": "files", "releases": [{"title": "X"}]}))

    def test_an_identifier_is_evidence(self):
        self.assertFalse(referenceset.is_empty(
            {"version": 1, "origin": "files",
             "releases": [{"title": "X", "isrc": "GBDUW0000059"}]}))

    def test_track_titles_are_evidence(self):
        """They are the bridge's input, and an owned folder supplies them
        even when it carries no release key at all."""
        self.assertFalse(referenceset.is_empty(
            {"version": 1, "origin": "files",
             "releases": [{"title": "X", "track_titles": ["a"]}]}))

    def test_none_and_empty_are_empty(self):
        self.assertTrue(referenceset.is_empty(None))
        self.assertTrue(referenceset.is_empty({}))
        self.assertTrue(referenceset.is_empty(
            {"version": 1, "origin": "files", "releases": []}))


class BuildTest(unittest.TestCase):
    def test_build_stamps_version_and_origin(self):
        out = referenceset.build("files", [{"isrc": "GBDUW0000059"}])
        self.assertEqual(out["version"], referenceset.SCHEMA_VERSION)
        self.assertEqual(out["origin"], "files")
        self.assertEqual(len(out["releases"]), 1)

    def test_build_drops_releases_that_normalize_to_nothing(self):
        out = referenceset.build("files", [{}, {"label": "  "},
                                           {"isrc": "GBDUW0000059"}])
        self.assertEqual(len(out["releases"]), 1)


if __name__ == "__main__":
    unittest.main()
