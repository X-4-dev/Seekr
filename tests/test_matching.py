"""Smoke tests for matching.py — normalize_title, find_matching_album,
YEAR_DIR_RE. These are the pure-function backbone of every importer's
"is this album in our DB?" decision, so a regression here silently
breaks ownership matching across the entire app."""

from __future__ import annotations

import unittest

from matching import (
    YEAR_DIR_RE,
    album_key,
    find_matching_album,
    normalize_title,
    strip_disambiguation,
)


class AlbumKeyTest(unittest.TestCase):
    def test_equals_normalize_title_when_that_is_non_empty(self):
        for title in ("Dummy", "DUMMY!", "4:00 AM", "Ágætis byrjun", "#3"):
            self.assertEqual(album_key(title), normalize_title(title))

    def test_symbol_only_titles_get_distinct_keys(self):
        # normalize_title folds all of these to "", which the albums table's
        # UNIQUE(artist_id, normalized_title) turned into one row.
        keys = [album_key(t) for t in ("+", "×", "÷", "=", "-", "!!!")]
        self.assertNotIn("", keys)
        self.assertEqual(len(set(keys)), len(keys))

    def test_symbol_key_folds_whitespace(self):
        self.assertEqual(album_key("( )"), album_key("()"))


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

    def test_ampersand_folds_to_and(self):
        # "&" becomes "and" so the two spellings of a title match.
        self.assertEqual(normalize_title("Alpha & Omega"), "alpha and omega")
        self.assertEqual(normalize_title("Alpha and Omega"), "alpha and omega")
        self.assertEqual(normalize_title("Drum & Bass"), "drum and bass")
        self.assertEqual(
            find_matching_album("Alpha and Omega", 1996,
                                [{"title": "Alpha & Omega", "year": 1996}])["title"],
            "Alpha & Omega",
        )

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

    def test_substring_must_land_on_token_boundaries(self):
        # A one- or two-character title is a substring of almost any folder
        # name, which made short-titled albums act as a wildcard inside their
        # own artist's catalogue. Measured on the production snapshot: 63 real
        # folders matched a <=3-char title this way, 55 of them already owned.
        for local, candidate in (
            ("Minstrel in the Gallery", "A"),        # 'a' inside "gallery"
            ("Diamond Star Halos (deluxe)", "X"),    # 'x' inside "deluxe"
            ("All We Know Is Falling", "Now"),       # 'now' inside "know"
            ("God Forgives, I Don't", "Go"),         # 'go' inside "god"
            ("OCS: 35 Reasons Why Life Goes On", "C"),
        ):
            with self.subTest(local=local, candidate=candidate):
                self.assertIsNone(
                    find_matching_album(local, None, [{"title": candidate}]))

    def test_short_title_still_matches_as_a_whole_token(self):
        # The guard is about word boundaries, not length: a genuinely short
        # album title still matches when it stands alone in the folder name.
        for local, candidate in (
            ("C.M.B. (Expanded Edition)", "C.M.B."),
            ("R.I.B. (Rest In Beer)", "R.I.B."),
            ("Si (deluxe edition)", "Si"),
            ("Rez / Cowgirl (Atomic Hooligan Mix)", "Rez"),
        ):
            with self.subTest(local=local, candidate=candidate):
                m = find_matching_album(local, None, [{"title": candidate}])
                self.assertIsNotNone(m)
                self.assertEqual(m["title"], candidate)

    def test_unspecific_guard_costs_a_real_match_and_that_is_the_trade(self):
        # "A (40th Anniversary Edition)" IS Jethro Tull's album "A", and this
        # refuses it — because it is indistinguishable from "A Song For
        # Jeffrey" -> "A", which is wrong. The tie is broken toward refusing:
        # a missed match leaves the album unowned and it gets re-fetched, which
        # is visible and self-correcting, while a wrong match marks an album
        # owned that the collection does not have, so it is never fetched and
        # nothing ever reports it. A plain "A (1980)" folder is unaffected —
        # YEAR_DIR_RE strips the year and the exact tier takes it.
        self.assertIsNone(
            find_matching_album("A (40th Anniversary Edition)", None,
                                [{"title": "A"}]))
        self.assertEqual(
            find_matching_album("A", 1980, [{"title": "A", "year": 1980}])["title"],
            "A")

    def test_single_unspecific_token_is_not_a_substring_match(self):
        # Token alignment alone still lets a title that normalizes to one
        # throwaway word match anything containing that word: "A Song For
        # Jeffrey" -> "A", "Armand Van Helden EP" -> "EP", "Orient & Occident"
        # -> "... and ...". If the album really were titled "EP" the folder
        # would be "EP (year)" and the exact tier would have taken it already.
        for local, candidate in (
            ("A Song For Jeffrey", "A"),
            ("Armand Van Helden EP", "EP"),
            ("The Time Frequency EP", "EP"),
            ("Orient & Occident", "... and ..."),
        ):
            with self.subTest(local=local, candidate=candidate):
                self.assertIsNone(
                    find_matching_album(local, None, [{"title": candidate}]))

    def test_exact_match_on_an_unspecific_title_still_works(self):
        # The guard is on the SUBSTRING tier only — an album genuinely titled
        # "EP" still matches its own folder through the exact tier.
        m = find_matching_album("EP", 2001, [{"title": "EP", "year": 2001}])
        self.assertEqual(m["title"], "EP")

    def test_underscore_separator_does_not_weld_tokens_together(self):
        # normalize_title strips "_" with no replacement so that "4_00 AM"
        # matches "4:00 AM" — but on a split release the same "_" stands in for
        # a "/" and welds two words into one ("Plumpy Chunks_Electric Disco" ->
        # "plumpy chunkselectric disco"), which defeats the token-boundary
        # comparison. Measured: 28 real albums lost their match to this.
        for local, candidate in (
            ("Plumpy Chunks_Electric Disco", "Plumpy Chunks"),
            ("Let Loose_Deluxe", "Let Loose"),
            ("808_90", "90"),
        ):
            with self.subTest(local=local, candidate=candidate):
                m = find_matching_album(local, None, [{"title": candidate}])
                self.assertIsNotNone(m)
                self.assertEqual(m["title"], candidate)

    def test_underscore_variant_does_not_reopen_the_wildcard(self):
        # Splitting on "_" must not hand the guard back what it just took:
        # a welded title still cannot match a throwaway token.
        self.assertIsNone(
            find_matching_album("Rez _ Cowgirl", None, [{"title": "A"}]))
        self.assertIsNone(
            find_matching_album("Some Album_Bonus", None, [{"title": "EP"}]))

    def test_equivalence_tiers_beat_containment(self):
        # The substring tier ran before the roman/unit/noise and space-fold
        # tiers, so a shorter catalogue title won by containment over the
        # release the folder actually is -- and was marked owned.
        for local, titles, want in (
            ("Greatest Hits Vol. 2", ["Greatest Hits", "Greatest Hits Volume 2"],
             "Greatest Hits Volume 2"),
            ("Sunshine Part 3", ["Sunshine", "Sunshine 3"], "Sunshine 3"),
            ("Step II", ["Step", "Step 2"], "Step 2"),
            ("Funzone", ["Fun", "Fun Zone"], "Fun Zone"),
        ):
            with self.subTest(local=local):
                m = find_matching_album(
                    local, None, [{"title": t} for t in titles])
                self.assertEqual(m["title"], want)

    def test_numbered_sibling_is_not_a_substring_match(self):
        # A volume 2 folder must not mark volume 1 owned, in either direction.
        self.assertIsNone(find_matching_album(
            "Greatest Hits Vol. 2", None, [{"title": "Greatest Hits"}]))
        self.assertIsNone(find_matching_album(
            "Greatest Hits", None, [{"title": "Greatest Hits Vol. 2"}]))
        self.assertIsNone(find_matching_album(
            "Step II", None, [{"title": "Step"}]))

    def test_a_disc_or_side_number_is_not_a_sibling(self):
        # One disc of a release still binds to the release itself.
        for local in ("Mellon Collie Disc 2", "Mellon Collie (Disk 1)",
                      "Mellon Collie Side 3"):
            with self.subTest(local=local):
                m = find_matching_album(
                    local, None, [{"title": "Mellon Collie"}])
                self.assertIsNotNone(m)

    def test_a_year_or_edition_number_is_not_a_sibling(self):
        for local in ("Dummy 1994", "Dummy (2014 Remaster)"):
            with self.subTest(local=local):
                m = find_matching_album(local, None, [{"title": "Dummy"}])
                self.assertEqual(m["title"], "Dummy")

    def test_multi_token_substring_still_matches(self):
        m = find_matching_album(
            "Greatest Hits Deluxe Edition", None, [{"title": "Greatest Hits"}])
        self.assertEqual(m["title"], "Greatest Hits")

    def test_numbered_siblings_spelled_out_never_fuzzy_match(self):
        # The fuzzy tier's digit guard is what stops "Vol 1" collapsing into
        # "Vol 2", but it only sees DIGITS — a number spelled as a word leaves
        # both multisets empty and the guard waves the pair through on ratio
        # alone. Measured on the production snapshot: 4,216 sibling pairs are
        # mutually fuzzy-matchable this way, including every part of Björk's
        # eight-part Biophilia Remixes.
        for local, sibling in (
            ("The Lost Songs Volume One", "The Lost Songs Volume Two"),
            ("Biophilia Remixes, Part Five", "Biophilia Remixes, Part Seven"),
            ("The Best of UB40, Volume One", "The Best Of UB40 - Volume Two"),
        ):
            with self.subTest(local=local, sibling=sibling):
                self.assertIsNone(
                    find_matching_album(local, None, [{"title": sibling}]))

    def test_roman_numerals_above_the_folded_range_are_guarded(self):
        # _ROMAN_MAP stopped at xii, so anything above it also reached the
        # fuzzy tier carrying no digits at all.
        for local, sibling in (
            ("Anthology Volume XIII", "Anthology Volume XIV"),
            ("The Collection Part XIV", "The Collection Part XV"),
            ("Retrospective Chapter XVIII", "Retrospective Chapter XVII"),
        ):
            with self.subTest(local=local, sibling=sibling):
                self.assertIsNone(
                    find_matching_album(local, None, [{"title": sibling}]))

    def test_the_same_number_written_two_ways_now_matches(self):
        # The same fold that separates siblings joins duplicates: 619 real
        # groups in the library are one release written both ways.
        for local, same in (
            ("Anjunabeats, Volume One", "Anjunabeats Volume 1"),
            ("Ten Years of Akala", "10 Years of Akala"),
            ("The Four Seasons", "The 4 Seasons"),
            ("World Peace III", "World Peace Three"),
            ("Trigram Eight", "Trigram 8"),
        ):
            with self.subTest(local=local, same=same):
                m = find_matching_album(local, None, [{"title": same}])
                self.assertIsNotNone(m)
                self.assertEqual(m["title"], same)

    def test_genuine_spelling_drift_still_fuzzy_matches(self):
        # The tier must keep doing its job — these differ by typos, not by a
        # number, so nothing above should block them.
        for local, other in (
            ("Farewell Andromedia", "Farewell Andromeda"),
            ("Higher State Of Conciousness", "Higher State of Consciousness"),
        ):
            with self.subTest(local=local, other=other):
                self.assertIsNotNone(
                    find_matching_album(local, None, [{"title": other}]))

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

    # --- symbol-only titles (normalize to "" but match by symbol key) ---

    def test_symbol_only_title_exact_match(self):
        # Ed Sheeran's "÷": both sides normalize to "" but must still match.
        candidates = [{"title": "+", "year": 2011}, {"title": "÷", "year": 2017}]
        m = find_matching_album("÷", 2017, candidates)
        self.assertIsNotNone(m)
        self.assertEqual(m["title"], "÷")

    def test_symbol_title_whitespace_folded(self):
        # Sigur Rós "( )" vs "()" — symbol key drops whitespace.
        candidates = [{"title": "()", "year": 2002}]
        m = find_matching_album("( )", 2002, candidates)
        self.assertIsNotNone(m)

    def test_symbol_title_no_false_match(self):
        # A symbol title must not match a word title (keys differ, no substring).
        candidates = [{"title": "OK Computer", "year": 1997}]
        self.assertIsNone(find_matching_album("+", None, candidates))

    def test_distinct_symbol_titles_do_not_match(self):
        # "+" must not match "÷" — exact symbol-key equality only.
        candidates = [{"title": "÷", "year": 2017}]
        self.assertIsNone(find_matching_album("+", 2011, candidates))

    def test_accent_insensitive_match(self):
        candidates = [{"title": "Cafe Tacuba", "year": 1992}]
        m = find_matching_album("Café Tacuba", 1992, candidates)
        self.assertIsNotNone(m)

    # --- Tier 4: roman numeral folding + noise-token tolerance ---

    def test_roman_numeral_step_i_vs_1(self):
        # "Infections of a Different Kind (Step I)" vs "...(Step 1)"
        candidates = [
            {"title": "Infections of a Different Kind (Step 1)", "year": 2018}
        ]
        m = find_matching_album(
            "Infections of a Different Kind (Step I)", 2018, candidates
        )
        self.assertIsNotNone(m)

    def test_noise_token_part_dropped(self):
        # "Sunshine Part 3" (local) vs "Sunshine 3" (Discogs)
        candidates = [{"title": "Sunshine 3", "year": 2017}]
        m = find_matching_album("Sunshine Part 3", 2017, candidates)
        self.assertIsNotNone(m)

    def test_noise_token_part_on_remote(self):
        # reverse: local omits "Part", remote includes it
        candidates = [{"title": "Sunshine Part 3", "year": 2017}]
        m = find_matching_album("Sunshine 3", 2017, candidates)
        self.assertIsNotNone(m)

    def test_different_number_tokens_do_not_match(self):
        # "Vol 1" vs "Vol 2" must NOT match — differ on a non-noise token
        candidates = [{"title": "Live Vol 2", "year": 2000}]
        self.assertIsNone(find_matching_album("Live Vol 1", 2000, candidates))

    def test_substituted_noise_tokens_do_not_match(self):
        # A noise token may be ADDED/OMITTED on one side, but never SUBSTITUTED
        # for a different noise token. "Live EP" and "Live LP" are distinct
        # formats and must not collapse together just because both differing
        # tokens happen to be in the noise set.
        self.assertIsNone(
            find_matching_album("Live EP", 2000, [{"title": "Live LP", "year": 2000}])
        )
        self.assertIsNone(
            find_matching_album("Songs Vol", 2000, [{"title": "Songs Side", "year": 2000}])
        )

    def test_noise_drop_preserves_token_order(self):
        # Dropping a noise token must still respect order — "A Part B" vs "B A"
        # (reordered) is not a noise-only deletion and must not match.
        self.assertIsNone(
            find_matching_album("A Part B", 2000, [{"title": "B A", "year": 2000}])
        )

    # --- Tier 5: space-fold match ---

    def test_space_fold_funzone(self):
        # "Balboa Fun Zone" (local) vs "Balboa FunZone" (Discogs)
        candidates = [{"title": "Balboa FunZone", "year": 1988}]
        m = find_matching_album("Balboa Fun Zone", 1988, candidates)
        self.assertIsNotNone(m)

    def test_space_fold_does_not_match_different_chars(self):
        # Space-fold must not match titles that differ in actual characters
        candidates = [{"title": "Funzone", "year": 1988}]
        self.assertIsNone(find_matching_album("Fun Zone Extra", 1988, candidates))

    # --- Tier 6: fuzzy (typo / spelling drift) ---

    def test_fuzzy_typo_extra_letter(self):
        # Local folder has a typo ("Andromedia"); the real release is
        # "Andromeda". A single-character drift on a long title is a fuzzy
        # match — no exact/substring/space-fold tier catches it.
        candidates = [{"title": "Farewell Andromeda", "year": 1973}]
        m = find_matching_album("Farewell Andromedia", None, candidates)
        self.assertIsNotNone(m)
        self.assertEqual(m["title"], "Farewell Andromeda")

    def test_fuzzy_picks_closest_ratio(self):
        # Among several fuzzy candidates the highest similarity wins.
        candidates = [
            {"title": "Farewell Andromeda", "year": 1973},
            {"title": "Farewell Andromedaaa", "year": 1999},
        ]
        m = find_matching_album("Farewell Andromedia", None, candidates)
        self.assertEqual(m["title"], "Farewell Andromeda")

    def test_fuzzy_digit_guard_rejects_numbered_siblings(self):
        # Textually near-identical but the digit runs differ → never a match.
        # "Greatest Hits Volume 1" vs "Greatest Hits Volume 2".
        self.assertIsNone(find_matching_album(
            "Greatest Hits Volume 1", None,
            [{"title": "Greatest Hits Volume 2", "year": 2002}],
        ))

    def test_fuzzy_digit_guard_after_roman_fold(self):
        # Roman numerals fold to digits BEFORE the guard runs. Without folding,
        # "Concerto IV" and "Concerto VI" carry no digits and are highly
        # similar (a two-char swap), so the fuzzy tier would match them. After
        # folding they become "concerto 4" vs "concerto 6" — distinct digit
        # runs — and are correctly rejected.
        self.assertIsNone(find_matching_album(
            "Concerto IV", None,
            [{"title": "Concerto VI", "year": 1990}],
        ))

    def test_fuzzy_digit_guard_ignores_leading_zeros(self):
        # A zero-padded number is the SAME number, so the guard must not treat
        # "Sampler 05" and "Sampler 5" as numbered siblings. Real pair from the
        # 2026-07-29 scan, rejected at ratio 0.99.
        m = find_matching_album(
            "KMS 25th Anniversary Classics - Sampler 05", None,
            [{"title": "KMS 25th Anniversary Classics - Sampler 5",
              "year": 2012}],
        )
        self.assertIsNotNone(m)
        self.assertEqual(m["title"],
                         "KMS 25th Anniversary Classics - Sampler 5")

    def test_fuzzy_digit_guard_still_separates_padded_siblings(self):
        # Stripping the padding must not also collapse genuinely different
        # numbers. Also from the 2026-07-29 scan, and correctly rejected.
        self.assertIsNone(find_matching_album(
            "Epic Action & Adventure, Volume 03", None,
            [{"title": "Epic Action & Adventure Volume 01", "year": 2007}],
        ))

    def test_fuzzy_digit_guard_keeps_a_padded_zero(self):
        # "00" and "0" are both zero; "10" is not.
        self.assertIsNone(find_matching_album(
            "Test Series Volume 00", None,
            [{"title": "Test Series Volume 10", "year": 2000}],
        ))

    def test_fuzzy_min_length_excludes_short_titles(self):
        # Short titles where one edit swings the ratio too far stay exact-only:
        # "Fear" must not fuzzy-match "Year".
        self.assertIsNone(
            find_matching_album("Fear", None, [{"title": "Year", "year": 1980}])
        )

    def test_fuzzy_low_similarity_rejected(self):
        # A shared distinctive token but otherwise different titles
        # ("2007 Xmas Mix" vs "Justice XMAS Mix") is below threshold AND fails
        # the digit guard — deliberately left unmatched to avoid false hits.
        self.assertIsNone(find_matching_album(
            "2007 Xmas Mix", None,
            [{"title": "Justice XMAS Mix", "year": 2007}],
        ))


class NoiseTokenAbbreviationTest(unittest.TestCase):
    """Tier 4's noise set mixes two different kinds of word.

    "ep"/"lp" name different *formats* and "side"/"act" different *positions*,
    so substituting one for the other must stay refused. But "vol"/"volume",
    "pt"/"part" and "disk"/"disc" are the same word spelled two ways, and
    refusing that substitution costs real matches: tier 4 rejects them, tier 5
    can't help (the letters differ), and tier 6 only rescues a title that
    reaches MIN_FUZZY_LEN — so short titles like "Vol. 2" never bind to
    "Volume Two" at all. Measured on the production snapshot: 29 within-artist
    pairs, 11 of them with byte-identical tracklists that dedupe would merge.
    """

    def test_vol_matches_volume(self):
        self.assertIsNotNone(find_matching_album(
            "Vol. 2", None, [{"title": "Volume 2", "year": 1996}]))

    def test_vol_matches_volume_spelled_out(self):
        # Below MIN_FUZZY_LEN on the "Vol. 2" side, so tier 6 cannot rescue it.
        self.assertIsNotNone(find_matching_album(
            "Vol. 2", None, [{"title": "Volume Two", "year": 1996}]))

    def test_pt_matches_part(self):
        self.assertIsNotNone(find_matching_album(
            "Motor, Pt. 1", None, [{"title": "Motor EP, Part I", "year": 2011}]))

    def test_disk_matches_disc(self):
        self.assertIsNotNone(find_matching_album(
            "Anthology Disk 2", None, [{"title": "Anthology Disc 2", "year": 1999}]))

    def test_abbreviation_fold_still_respects_numbers(self):
        # Canonicalising the unit word must not make the number irrelevant.
        self.assertIsNone(find_matching_album(
            "Vol. 2", None, [{"title": "Volume 3", "year": 1996}]))

    def test_ep_and_lp_are_still_not_interchangeable(self):
        # The whole point of the subsequence rule (§16.4). Different formats.
        self.assertIsNone(find_matching_album(
            "Live EP", 2000, [{"title": "Live LP", "year": 2000}]))

    def test_side_and_vol_are_still_not_interchangeable(self):
        self.assertIsNone(find_matching_album(
            "Songs Vol", 2000, [{"title": "Songs Side", "year": 2000}]))

    def test_chapter_and_part_are_still_not_interchangeable(self):
        # "Chapter 3" and "Part 3" are different divisions, not two spellings.
        self.assertIsNone(find_matching_album(
            "The Archive Chapter 3", None,
            [{"title": "The Archive Part 3", "year": 2012}]))


class NoiseTokenGuardTest(unittest.TestCase):
    """Tier 4 must not undo the guard tier 3 applies one tier earlier.

    `_contains_token_run` refuses a needle that is a single unspecific token
    ("A", "EP", "The") because it would otherwise wildcard its way through the
    artist's catalogue — the §15.3 defect that marked 55 albums wrongly owned.
    `_noise_token_equivalent` had no equivalent guard, so the same one-token
    needle still matched anything that was itself only noise tokens plus that
    word.
    """

    def test_single_unspecific_token_does_not_match_via_noise_drop(self):
        # Jethro Tull's "A" must not bind to a "Side A".
        self.assertIsNone(find_matching_album(
            "A", None, [{"title": "Side A", "year": 1980}]))

    def test_single_unspecific_token_does_not_match_trailing_noise(self):
        self.assertIsNone(find_matching_album(
            "A", None, [{"title": "A EP", "year": 1980}]))

    def test_specific_one_token_title_still_matches(self):
        # The guard keys on *unspecific*, not on length: a real one-word title
        # keeps its noise-drop match.
        self.assertIsNotNone(find_matching_album(
            "Marquee", None, [{"title": "Marquee EP", "year": 1999}]))

    def test_empty_token_list_is_not_noise_equivalent(self):
        # A title that normalizes away has no tokens. find_matching_album
        # guards this upstream, but the helper must not depend on that: an
        # empty needle matching every all-noise title is the empty-needle
        # hazard `_symbol_key` exists to avoid.
        from matching import _noise_token_equivalent
        self.assertFalse(_noise_token_equivalent([], ["ep"]))
        self.assertFalse(_noise_token_equivalent(["chapter"], []))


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
