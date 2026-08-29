"""The library listing sorts on the folded name, and agrees with its own rail.

Three things decide where an artist appears in the library, and before this
they could disagree: the A-Z rail filters `normalized_name`, the listing
sorted raw `name`, and the drawer divider read the raw first character. So
"Ágætis" answered A on the rail but sorted past Z under a "#" band, and
"#Compilations" — a collection bucket folder whose on-disk sort marker the UI
does not print — answered C but sorted ahead of A.

All three now fold through `matching.normalize_title`. These tests pin that,
plus the index that keeps the sort off the table's bio text.
"""

from __future__ import annotations

import sqlite3
import tempfile
import unittest
import unittest.mock
from pathlib import Path

import matching
import migrations
import web
from db import Database


class _Fixture(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.path = Path(self._tmp.name) / "test.db"
        self.db = Database(str(self.path))
        self.db.init()

    def tearDown(self):
        self.db.close()
        self._tmp.cleanup()

    def _add(self, *names):
        for i, name in enumerate(names):
            self.db.add_artist(source="discogs", source_artist_id=f"s{i}",
                               name=name)

    def _names(self, **kw):
        return [a["name"] for a in self.db.get_artists(with_genres=False, **kw)]


class FoldedSortTest(_Fixture):
    def test_bucket_folder_sorts_under_its_display_letter(self):
        self._add("Aphex Twin", "#Compilations", "Coil", "Curve", "Dilla")
        self.assertEqual(
            self._names(),
            ["Aphex Twin", "Coil", "#Compilations", "Curve", "Dilla"],
        )

    def test_accented_names_sort_at_their_base_letter(self):
        # Raw-name ordering put every accented initial past Z, while the rail
        # had always filed them under the base letter.
        self._add("Air", "Ágætis", "Amon Tobin", "Björk", "Blur", "Zappa")
        self.assertEqual(
            self._names(),
            ["Ágætis", "Air", "Amon Tobin", "Björk", "Blur", "Zappa"],
        )

    def test_leading_punctuation_sorts_at_its_first_letter(self):
        self._add("Amon Tobin", "...And You Will Know Us", "Autechre")
        self.assertEqual(
            self._names(),
            ["Amon Tobin", "...And You Will Know Us", "Autechre"],
        )

    def test_a_real_hash_name_still_sorts_as_a_symbol(self):
        # '#1 Dads' folds to '1 dads' — a digit, so it stays in the '#'
        # bucket. Only names that fold to a letter move.
        self._add("#1 Dads", "Aphex Twin")
        self.assertEqual(self._names(), ["#1 Dads", "Aphex Twin"])

    def test_ties_on_the_fold_are_broken_deterministically(self):
        # "V.A." and "VA" share a fold; without the tiebreak the total order
        # is unspecified and OFFSET paging can repeat or skip a row.
        self._add("VA", "V.A.")
        self.assertEqual(self._names(), ["V.A.", "VA"])

    def test_paging_stays_consistent_with_the_full_listing(self):
        self._add("Aphex Twin", "#Compilations", "Ágætis", "Coil", "VA",
                  "V.A.", "Curve", "Dilla")
        whole = self._names()
        paged = []
        for offset in range(0, len(whole), 3):
            paged += self._names(limit=3, offset=offset)
        self.assertEqual(paged, whole)


class SortAgreesWithTheRailTest(_Fixture):
    """The rail, the divider band and the sort must name the same letter for
    every row — a disagreement opens a stray band in the middle of a run."""

    NAMES = ("Aphex Twin", "Ágætis", "#Compilations", "Coil", "#1 Dads",
             "Björk", "The Beatles", "2Pac", "東京", "...And You Will Know Us")

    def setUp(self):
        super().setUp()
        self._add(*self.NAMES)

    def test_every_row_sorts_inside_its_own_rail_bucket(self):
        initial = web.templates.env.filters["initial"]
        for name in self.NAMES:
            letter = initial(name)
            self.assertIn(name, self._names(letter=letter),
                          f"{name!r} shows the band {letter!r} but the rail "
                          f"for that letter does not return it")

    def _runs(self):
        """The divider bands in page order, one entry per band opened."""
        initial = web.templates.env.filters["initial"]
        bands = [initial(n) for n in self._names()]
        return [b for i, b in enumerate(bands) if i == 0 or bands[i - 1] != b]

    def test_each_letter_band_opens_exactly_once(self):
        # A letter band opening twice is the visible symptom of sort/bucket
        # disagreement: the run it labels is not contiguous. This is what
        # raw-name ordering broke — "Ágætis" sorted past Z, so the A run was
        # split and a '#' band opened inside it.
        runs = self._runs()
        letters = [b for b in runs if b != "#"]
        self.assertEqual(len(letters), len(set(letters)), runs)

    def test_the_hash_band_only_ever_opens_at_the_ends(self):
        # '#' is not a letter bucket but a remainder — "everything whose fold
        # does not start a-z" — so it straddles both ends of a codepoint sort:
        # digits ('2Pac') below A, non-Latin scripts ('東京') above Z. It
        # therefore legitimately opens twice, and always has. What matters is
        # that it never interrupts a letter run.
        runs = self._runs()
        hashes = [i for i, b in enumerate(runs) if b == "#"]
        self.assertTrue(set(hashes) <= {0, len(runs) - 1}, runs)

    def test_the_rail_count_agrees_with_the_rows_it_returns(self):
        for letter in ("A", "C", "B", "T", "#"):
            self.assertEqual(self.db.count_artists(letter=letter),
                             len(self._names(letter=letter)), letter)

    def test_every_row_is_reachable_from_exactly_one_rail_letter(self):
        seen = []
        for letter in [*"ABCDEFGHIJKLMNOPQRSTUVWXYZ", "#"]:
            seen += self._names(letter=letter)
        self.assertEqual(sorted(seen), sorted(self.NAMES))


class DisplayAliasTest(unittest.TestCase):
    def test_alias_only_changes_what_is_printed(self):
        self.assertEqual(matching.display_name("#Compilations"), "Compilations")
        # ...and the printed form folds to the same key, so it prints under
        # the letter it sorts and files under.
        self.assertEqual(matching.normalize_title("#Compilations"),
                         matching.normalize_title("Compilations"))

    def test_every_alias_folds_back_to_its_key(self):
        for key, shown in matching.DISPLAY_ALIASES.items():
            self.assertEqual(matching.normalize_title(shown), key)

    def test_an_alias_that_folds_elsewhere_is_refused(self):
        with unittest.mock.patch.dict(
                matching.DISPLAY_ALIASES, {"compilations": "Zompilations"},
                clear=True):
            with self.assertRaises(ValueError):
                matching._check_display_aliases()


class SortIndexTest(_Fixture):
    """MEASURED on a production-shaped table (18k artists, 31 MiB of bios),
    one 120-row page: 0.08/0.11/0.21 ms at offsets 0/2400/9000 with the
    covering index, against 0.16/19.85/73.19 ms with m011's narrow one. The
    narrow index sorts from the index but reads `name` back from the table,
    so each row OFFSET skips is a lookup through the bio text. Only this test
    reports the difference."""

    def _plan(self, sql):
        with sqlite3.connect(self.path) as conn:
            return [r[-1] for r in conn.execute("EXPLAIN QUERY PLAN " + sql)]

    def _listing_sql(self, offset=0):
        # The string db.get_artists actually builds for the library index.
        return (f"SELECT id, name FROM artists"
                f" ORDER BY {migrations.ARTIST_ORDER_BY}"
                f" LIMIT 121 OFFSET {offset}")

    def test_the_listing_sort_is_a_covering_index_scan(self):
        plan = self._plan(self._listing_sql())
        self.assertTrue(
            any("COVERING INDEX idx_artists_normalized_name" in p
                for p in plan),
            f"the library sort fell off its index: {plan}",
        )

    def test_no_sort_step_at_any_depth(self):
        for offset in (0, 2400, 9000):
            plan = self._plan(self._listing_sql(offset))
            self.assertFalse([p for p in plan if "TEMP B-TREE" in p],
                             f"offset {offset}: {plan}")

    def test_the_index_carries_both_sort_terms(self):
        with sqlite3.connect(self.path) as conn:
            ddl = conn.execute(
                "SELECT sql FROM sqlite_master WHERE name = ?",
                ("idx_artists_normalized_name",),
            ).fetchone()
        self.assertIsNotNone(ddl, "m035 did not leave the index in place")
        for term in migrations.ARTIST_ORDER_BY.split(", "):
            self.assertIn(term, ddl[0])

    def test_the_rail_filter_still_uses_the_index(self):
        # m035 replaced m011's index rather than adding a second one, so the
        # prefix probes that relied on it must still be indexed.
        plan = self._plan("SELECT id, name FROM artists"
                          " WHERE normalized_name LIKE 'c%'")
        self.assertTrue(
            any("idx_artists_normalized_name" in p for p in plan), plan)


if __name__ == "__main__":
    unittest.main()
