"""The offline adjudicator, and the calibration that licenses it.

A5 refuses a cross-ref; the row still holds the id the ungated name search
attached, because every one of the 18,252 production rows predates the gate.
So the refusal's cost is answerable after the fact: is that held id this
artist, or a namesake's?

The test is NOT the name — both pages share it, which is how the wrong one got
picked. It is whether the held id's CATALOGUE contains releases we can already
attribute to this artist. Seekr has already asked that question of every row:
`_collect_deezer` stamps `deezer_album_id` and `_collect_discogs` stamps
`discogs_master_id` on the album rows they produce, so an OWNED album carrying
one is the source's catalogue meeting a folder we own.

That signal is only worth what its error rate says it is, so
`test_calibration_*` pins the arithmetic that measures it against MusicBrainz's
published url-rels — the same anchor C57/C58 used, and one our own name search
had no hand in.
"""

from __future__ import annotations

import importlib.util
import sqlite3
import sys
import unittest
from importlib.machinery import SourceFileLoader
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent


def _load():
    cached = sys.modules.get("_adjudicator_under_test")
    if cached is not None:
        return cached
    path = _REPO_ROOT / "tools" / "adjudicate_refusals.py"
    loader = SourceFileLoader("_adjudicator_under_test", str(path))
    spec = importlib.util.spec_from_loader("_adjudicator_under_test", loader)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["_adjudicator_under_test"] = mod
    loader.exec_module(mod)
    return mod


adj = _load()

SCHEMA = """
CREATE TABLE artists (id INTEGER PRIMARY KEY, name TEXT, mb_id TEXT,
                      deezer_id INTEGER, discogs_id INTEGER);
CREATE TABLE albums (id INTEGER PRIMARY KEY, artist_id INTEGER, title TEXT,
                     owned INTEGER DEFAULT 0, source TEXT,
                     mb_release_group_id TEXT, discogs_master_id INTEGER,
                     discogs_release_id INTEGER, deezer_album_id INTEGER);
"""


def _db():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    return conn


def _artist(conn, artist_id=1, mb_id="mb-1", deezer_id=100, discogs_id=200):
    conn.execute("INSERT INTO artists (id, name, mb_id, deezer_id, discogs_id)"
                 " VALUES (?,?,?,?,?)",
                 (artist_id, "A", mb_id, deezer_id, discogs_id))


def _album(conn, artist_id=1, owned=0, mb=None, dz=None, dc_master=None,
           dc_release=None):
    conn.execute(
        "INSERT INTO albums (artist_id, title, owned, mb_release_group_id,"
        " deezer_album_id, discogs_master_id, discogs_release_id)"
        " VALUES (?,?,?,?,?,?,?)",
        (artist_id, "t", owned, mb, dz, dc_master, dc_release))


class OwnedLinkTest(unittest.TestCase):
    """Does the held id's catalogue reach a folder we own?"""

    def test_an_owned_album_carrying_the_deezer_id_is_the_link(self):
        conn = _db()
        _artist(conn)
        _album(conn, owned=1, mb="rg-1", dz=555)
        facts = adj.catalogue_facts(conn, 1, "deezer")
        self.assertEqual(facts.owned_linked, 1)
        self.assertEqual(adj.adjudicate(facts), "id_is_right")

    def test_discogs_is_read_from_master_OR_release(self):
        """`discogs_release_id` is populated on 19 owned albums of 76,902 and
        `discogs_master_id` on 46,020 — reading only the release id measures
        nothing at all. A standalone release has no master, so both count."""
        conn = _db()
        _artist(conn)
        _album(conn, owned=1, mb="rg-1", dc_release=777)
        self.assertEqual(
            adj.catalogue_facts(conn, 1, "discogs").owned_linked, 1)

    def test_an_UNOWNED_album_carrying_the_id_is_not_a_link(self):
        """The unowned catalogue arrived THROUGH the held id, so of course it
        carries it. Counting it would make every id prove itself."""
        conn = _db()
        _artist(conn)
        _album(conn, owned=1, mb="rg-1")
        _album(conn, owned=0, dz=555)
        facts = adj.catalogue_facts(conn, 1, "deezer")
        self.assertEqual(facts.owned_linked, 0)
        self.assertEqual(adj.adjudicate(facts), "id_is_wrong")

    def test_the_two_sources_are_counted_separately(self):
        conn = _db()
        _artist(conn)
        _album(conn, owned=1, mb="rg-1", dz=555)
        self.assertEqual(adj.catalogue_facts(conn, 1, "deezer").owned_linked, 1)
        self.assertEqual(
            adj.catalogue_facts(conn, 1, "discogs").owned_linked, 0)


class PositiveControlTest(unittest.TestCase):
    """C58's lesson: without a control, a case that cannot be decided scores
    as contamination. It fired on 5 of 25 in the hand-check."""

    def test_owning_nothing_is_undecidable_not_contamination(self):
        conn = _db()
        _artist(conn)
        _album(conn, owned=0, dz=555)
        facts = adj.catalogue_facts(conn, 1, "deezer")
        self.assertEqual(facts.owned_total, 0)
        self.assertEqual(adj.adjudicate(facts), "undecidable")

    def test_owned_albums_that_link_to_NOTHING_are_undecidable(self):
        """If not one owned album carries an MB release-group id either, the
        row's owned side was never matched to any catalogue, and the absence
        of a Deezer link says nothing about the Deezer id."""
        conn = _db()
        _artist(conn)
        _album(conn, owned=1)
        facts = adj.catalogue_facts(conn, 1, "deezer")
        self.assertEqual(facts.owned_mb_linked, 0)
        self.assertEqual(adj.adjudicate(facts), "undecidable")

    def test_a_held_id_of_None_is_its_own_answer(self):
        conn = _db()
        _artist(conn, deezer_id=None)
        _album(conn, owned=1, mb="rg-1")
        facts = adj.catalogue_facts(conn, 1, "deezer")
        self.assertEqual(adj.adjudicate(facts), "no_id_held")


class CatalogueSizeTest(unittest.TestCase):
    """What a refusal actually removes from the discography."""

    def test_gross_counts_every_unowned_album_carrying_the_id(self):
        conn = _db()
        _artist(conn)
        _album(conn, owned=1, mb="rg-1", dz=1)
        _album(conn, owned=0, dz=2)
        _album(conn, owned=0, dz=3, mb="rg-9")
        facts = adj.catalogue_facts(conn, 1, "deezer")
        self.assertEqual(facts.gross_unowned, 2)

    def test_marginal_counts_only_what_no_other_source_supplies(self):
        """A release MusicBrainz also lists survives the refusal. Only the
        albums this source ALONE knows actually leave the discography."""
        conn = _db()
        _artist(conn)
        _album(conn, owned=1, mb="rg-1", dz=1)
        _album(conn, owned=0, dz=2)                   # deezer only
        _album(conn, owned=0, dz=3, mb="rg-9")        # MB has it too
        _album(conn, owned=0, dz=4, dc_master=5)      # discogs has it too
        facts = adj.catalogue_facts(conn, 1, "deezer")
        self.assertEqual(facts.gross_unowned, 3)
        self.assertEqual(facts.marginal_unowned, 1)

    def test_marginal_for_discogs_excludes_mb_and_deezer(self):
        conn = _db()
        _artist(conn)
        _album(conn, owned=1, mb="rg-1", dc_master=1)
        _album(conn, owned=0, dc_master=2)
        _album(conn, owned=0, dc_master=3, dz=9)
        facts = adj.catalogue_facts(conn, 1, "discogs")
        self.assertEqual(facts.gross_unowned, 2)
        self.assertEqual(facts.marginal_unowned, 1)


class RowLookupTest(unittest.TestCase):
    def test_an_mb_id_held_by_two_rows_is_reported_not_picked(self):
        """73 overlapping duplicate groups exist. Picking one silently is the
        thing this whole project refuses to do."""
        conn = _db()
        _artist(conn, artist_id=1, mb_id="dup")
        _artist(conn, artist_id=2, mb_id="dup")
        self.assertEqual(adj.seekr_rows_for_mb(conn, "dup"), [1, 2])

    def test_an_unknown_mb_id_yields_no_rows(self):
        conn = _db()
        _artist(conn, mb_id="mb-1")
        self.assertEqual(adj.seekr_rows_for_mb(conn, "nope"), [])


class CalibrationTest(unittest.TestCase):
    """The instrument's own error rate, measured against MB's url-rels.

    A row whose held id MATCHES MB's published one is presumed correct; if the
    owned-link signal calls those 'wrong', the signal manufactures
    contamination. A row that DISAGREES is presumed wrong (95% hand-confirmed,
    C58); if the signal calls those 'right', it hides it.
    """

    def test_agreement_with_mb_is_the_correct_id_stratum(self):
        got = adj.calibration_bucket(held_id=100, mb_ids=[100])
        self.assertEqual(got, "agree")

    def test_a_different_id_is_the_disagree_stratum(self):
        self.assertEqual(adj.calibration_bucket(held_id=100, mb_ids=[999]),
                         "disagree")

    def test_mb_publishing_nothing_is_not_a_disagreement(self):
        """Silence is not evidence of a wrong id — it is MB having no link.
        Counting it as disagreement was the error that would have inflated
        C57's 6.8% several-fold."""
        self.assertEqual(adj.calibration_bucket(held_id=100, mb_ids=[]),
                         "mb_silent")

    def test_holding_no_id_is_neither(self):
        self.assertEqual(adj.calibration_bucket(held_id=None, mb_ids=[100]),
                         "absent")

    def test_ids_are_compared_as_strings(self):
        """Deezer answers with an int, the DB stores an int, MB's url parses
        to a str. 27 and '27' scoring as a disagreement would put the
        best-linked rows in the contaminated bucket."""
        self.assertEqual(adj.calibration_bucket(held_id=27, mb_ids=["27"]),
                         "agree")

    def test_any_of_several_published_ids_matching_is_agreement(self):
        """MB can publish more than one link for an artist. Requiring the
        first to match would score a legitimate second page as contamination."""
        self.assertEqual(adj.calibration_bucket(held_id=2, mb_ids=[1, 2]),
                         "agree")




class OwnedBandTest(unittest.TestCase):
    """The instrument is weakest exactly where the refused population lives.

    Measured on the `agree` stratum: a Discogs id that IS correct is called
    wrong 19.1% of the time when the row owns ONE album, and 0% when it owns
    six or more. A single flat error rate applied to a tail of thin rows
    understates the correction by half, so every figure is banded.
    """

    def test_the_bands_are_the_ones_the_calibration_measured(self):
        self.assertEqual(adj.owned_band(0), "0")
        self.assertEqual(adj.owned_band(1), "1")
        self.assertEqual(adj.owned_band(2), "2")
        self.assertEqual(adj.owned_band(4), "3-5")
        self.assertEqual(adj.owned_band(5), "3-5")
        self.assertEqual(adj.owned_band(6), "6+")
        self.assertEqual(adj.owned_band(900), "6+")


class FalseWrongRateTest(unittest.TestCase):
    def test_an_unmeasured_band_is_None_not_zero(self):
        """A band with no calibration data must not read as a perfect one —
        that would apply a 0% correction exactly where the correction is
        unknown."""
        self.assertIsNone(adj.false_wrong_rate({"by_band": {}}, "1"))

    def test_the_rate_is_wrong_over_decided(self):
        cal = {"by_band": {"agree|1": {"id_is_right": 8, "id_is_wrong": 2,
                                       "undecidable": 90}}}
        self.assertAlmostEqual(adj.false_wrong_rate(cal, "1"), 0.2)


class PrevalenceCorrectionTest(unittest.TestCase):
    """Raw counts are what the instrument SAID, not what is true.

    With sensitivity s = P(says right | is right) and leakage
    h = P(says right | is wrong), an observed split (R, W) over N rows implies
    a true wrong count of (W - (1-s)N) / (s - h). Reporting W itself
    overstates contamination by every correct id the signal missed — 19.1% of
    them on a one-album Discogs row.
    """

    def test_a_perfect_instrument_returns_what_it_observed(self):
        got = adj.correct_prevalence(observed_wrong=20, n=100,
                                     sensitivity=1.0, leakage=0.0)
        self.assertAlmostEqual(got, 20.0)

    def test_a_blind_instrument_removes_the_whole_observation(self):
        """s = 1 - fwr = 0.8 means 20 of 100 correct ids are called wrong by
        construction, so an observed 20 wrong is entirely instrument error."""
        got = adj.correct_prevalence(observed_wrong=20, n=100,
                                     sensitivity=0.8, leakage=0.0)
        self.assertAlmostEqual(got, 0.0)

    def test_leakage_inflates_the_estimate_back_up(self):
        """Ids the instrument wrongly calls RIGHT are contamination it hid,
        so the true count is higher than the naive correction."""
        got = adj.correct_prevalence(observed_wrong=30, n=100,
                                     sensitivity=0.9, leakage=0.2)
        self.assertAlmostEqual(got, (30 - 10) / 0.7)

    def test_it_never_returns_a_negative_count(self):
        """Sampling noise can put the observation below the false-positive
        floor. A negative contamination count is not a finding, it is zero."""
        got = adj.correct_prevalence(observed_wrong=5, n=100,
                                     sensitivity=0.8, leakage=0.0)
        self.assertEqual(got, 0.0)

    def test_it_never_exceeds_the_population(self):
        got = adj.correct_prevalence(observed_wrong=100, n=100,
                                     sensitivity=0.9, leakage=0.5)
        self.assertEqual(got, 100.0)

    def test_an_uninvertible_instrument_is_None_not_a_number(self):
        """s == h means the signal says 'right' just as often for a wrong id
        as for a correct one — it carries no information and the correction
        divides by zero. Returning a number there would invent one."""
        self.assertIsNone(adj.correct_prevalence(observed_wrong=20, n=100,
                                                 sensitivity=0.5, leakage=0.5))


class OverturnTest(unittest.TestCase):
    """Does A5 agree with the guess, or replace it?

    C74 saw both proved ids match the ids the row already held and noted that
    A5 verified the name search rather than overturning it — on two artists.
    Over a census the question is answerable, and an id A5 proves that differs
    from the held one is the design doing the thing it was built for.
    """

    def test_the_same_id_is_agreement(self):
        self.assertEqual(adj.overturn(proved_id="27", held_id=27), "agrees")

    def test_a_different_id_is_an_overturn(self):
        self.assertEqual(adj.overturn(proved_id="99", held_id=27), "overturns")

    def test_nothing_held_means_A5_supplied_an_id_from_nothing(self):
        self.assertEqual(adj.overturn(proved_id="99", held_id=None), "fills")

    def test_no_verdict_id_is_not_an_overturn(self):
        self.assertEqual(adj.overturn(proved_id=None, held_id=27), "no_verdict")


if __name__ == "__main__":
    unittest.main()
