"""B2′'s driver: the selection and the classification, offline.

The proof itself is the shipped `sync.reprove_existing_artist` and is tested
in tests/test_add_and_sync_identity.py. What is testable here without a
network is everything around it -- which rows are eligible, how the beets
albums are bound to a seekr row, and how a verdict is tallied -- and those
are where a probe's figure goes wrong (§13.26: every probe figure is a claim
about the probe as well as about the route).
"""

from __future__ import annotations

import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_REPO_ROOT))

import artistresolve  # noqa: E402
from tools import probe_b2prime_report as probe  # noqa: E402


def _seekr_db(path):
    """A miniature of the real schema: only the columns the probe reads."""
    conn = sqlite3.connect(path)
    conn.executescript("""
        CREATE TABLE artists (
            id INTEGER PRIMARY KEY, name TEXT, source_artist_id TEXT,
            mb_id TEXT, mb_id_origin TEXT,
            deezer_id INTEGER, deezer_id_origin TEXT,
            discogs_id INTEGER, discogs_id_origin TEXT);
        CREATE TABLE albums (
            id INTEGER PRIMARY KEY, artist_id INTEGER, owned INTEGER,
            path TEXT);
    """)
    return conn


class EligibilityTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = str(Path(self.tmp.name) / "seekr.db")
        self.conn = _seekr_db(self.path)

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def _artist(self, aid, **cols):
        keys = ["name"] + list(cols)
        values = [f"A{aid}"] + list(cols.values())
        self.conn.execute(
            f"INSERT INTO artists (id, {', '.join(keys)}) "
            f"VALUES (?, {', '.join('?' * len(keys))})", (aid, *values))
        self.conn.commit()

    def _owns(self, aid, n):
        for i in range(n):
            self.conn.execute(
                "INSERT INTO albums (artist_id, owned, path) VALUES (?,1,?)",
                (aid, f"A{aid}/Album {i}"))
        self.conn.commit()

    def test_a_NULL_origin_id_is_eligible(self):
        self._artist(1, deezer_id=27)
        self._owns(1, 2)
        self.assertEqual([r["id"] for r in probe.eligible_rows(self.path)], [1])

    def test_a_proved_id_is_not_eligible(self):
        self._artist(1, deezer_id=27,
                     deezer_id_origin=artistresolve.ORIGIN_PROVED)
        self._owns(1, 2)
        self.assertEqual(probe.eligible_rows(self.path), [])

    def test_an_artist_owning_ONE_album_is_eligible(self):
        """~~Corroboration needs two independent reference releases, so a
        one-album artist can only ever come back PROVISIONAL.~~ **That
        stopped being true when the lone-provisional gate shipped**: 5.6
        accepts one release plus a tracklist that agrees with ours, and
        `sync._stage3_lone_provisional` is its call site.

        This is the whole point of the change. 7,869 of the 7,948 rows
        outside every file-evidence instrument own exactly one album, and
        excluding them was never a property of the evidence - it was a
        property of what the ladder could do with it."""
        self._artist(1, deezer_id=27)
        self._owns(1, 1)
        self.assertEqual(len(probe.eligible_rows(self.path)), 1)

    def test_an_artist_owning_nothing_is_not_eligible(self):
        """No owned files, no reference set, nothing to prove against.
        This is a property of the evidence and must be REPORTED as
        coverage, not silently dropped."""
        self._artist(1, deezer_id=27)
        self.assertEqual(probe.eligible_rows(self.path), [])

    def test_only_the_guess_columns_of_a_mixed_row_are_selected(self):
        self._artist(1, deezer_id=27,
                     deezer_id_origin=artistresolve.ORIGIN_PROVED,
                     discogs_id=48433)
        self._owns(1, 2)
        rows = probe.eligible_rows(self.path)
        self.assertEqual(len(rows), 1)
        self.assertEqual(probe.guess_columns(rows[0]), ["discogs_id"])


class PathJoinTest(unittest.TestCase):
    def test_the_last_two_components_are_the_key(self):
        """seekr stores 'Artist/Album (Year)'; beets stores that plus a
        filename, and may store it absolute. The shared key is the album
        directory's last two components."""
        self.assertEqual(
            probe.dir_key(b"/srv/music/Nina Simone/Blue For You/01 x.mp3"),
            "nina simone/blue for you")
        self.assertEqual(probe.dir_key("Nina Simone/Blue For You"),
                         "nina simone/blue for you")

    def test_backslashes_fold_to_forward_slashes(self):
        self.assertEqual(probe.dir_key(r"Nina Simone\Blue For You"),
                         "nina simone/blue for you")

    def test_a_dotted_album_directory_is_not_mistaken_for_a_file(self):
        """The filename is stripped by AUDIO EXTENSION, not by the presence
        of a dot. 'Album Vol. 2' and 'B.E.P' are directories, and stripping
        either would key the album on its parent -- silently binding a
        reference set to the wrong artist, which is the one failure this
        join exists to avoid."""
        self.assertEqual(probe.dir_key("Sub/Artist/Album Vol. 2"),
                         "artist/album vol. 2")
        self.assertEqual(probe.dir_key(b"/music/A/B.E.P/track.mp3"),
                         "a/b.e.p")

    def test_undecodable_bytes_do_not_crash_the_run(self):
        """A real library holds filenames that are not valid UTF-8. One of
        them must cost that album, not the whole pass."""
        self.assertIsInstance(probe.dir_key(b"A/B\xff/x.mp3"), str)


class ClassifyTest(unittest.TestCase):
    def test_an_overturn_and_an_agreement_are_counted_apart(self):
        row = {"artist_id": 1, "name": "X", "status": "reported",
               "examined": ["deezer_id", "discogs_id"],
               "columns": [
                   {"column": "deezer_id", "origin": None, "held": "27",
                    "proved": "999", "agrees": False},
                   {"column": "discogs_id", "origin": "name",
                    "held": "48433", "proved": "48433", "agrees": True}]}
        tally = probe.tally_columns([row])
        self.assertEqual(tally["deezer_id"]["overturns"], 1)
        self.assertEqual(tally["deezer_id"]["agrees"], 0)
        self.assertEqual(tally["discogs_id"]["agrees"], 1)
        self.assertEqual(tally["discogs_id"]["overturns"], 0)

    def test_a_refusal_is_counted_as_a_refusal_and_never_as_an_overturn(self):
        """The distinction the whole instrument rests on: a refusal is the
        sources declining to answer, not evidence against the held id.
        Counting one as an overturn is how a refusal rate masquerades as a
        contamination rate."""
        row = {"artist_id": 1, "name": "X", "status": "reported",
               "examined": ["deezer_id"], "columns": []}
        tally = probe.tally_columns([row])
        self.assertEqual(tally["deezer_id"]["refused"], 1)
        self.assertEqual(tally["deezer_id"]["overturns"], 0)

    def test_zero_examined_is_not_a_clean_result(self):
        """Trap 6.1, made mechanical. A run that examined nothing must not
        render as a run that found nothing."""
        self.assertTrue(probe.is_vacuous([
            {"artist_id": 1, "name": "X", "status": "reported",
             "examined": [], "columns": []}]))
        self.assertFalse(probe.is_vacuous([
            {"artist_id": 1, "name": "X", "status": "reported",
             "examined": ["deezer_id"], "columns": []}]))


if __name__ == "__main__":
    unittest.main()


class NarrowToLeadTest(unittest.TestCase):
    """Task 0 of the single-release plan: the host-side builder must apply the
    same LEAD rule the CLI applies.

    Until 2026-08-12 `tools/probe_b2prime_report.py` carried **0** occurrences
    of `_reference_set_for_lead` against the CLI's 3, so every host-side run
    built reference sets from releases the row merely appears on. That is not
    a hypothetical: it wrote 11 wrong ids in the B2' apply run (C141), and
    non-lead sets account for 69.4% of all defended overturns (C145).

    A single-release artist is MORE exposed, not less: if its one release is
    non-lead the set is 100% non-lead, with no second release to dilute it.
    """

    @staticmethod
    def _row(mb_id=None, deezer_id=None, discogs_id=None, source_artist_id=None):
        return {"id": 1, "name": "Test", "mb_id": mb_id, "deezer_id": deezer_id,
                "discogs_id": discogs_id, "source_artist_id": source_artist_id}

    @staticmethod
    def _rs(*releases):
        return {"version": 1, "origin": "files", "releases": list(releases)}

    def test_a_release_this_row_does_not_lead_is_dropped(self):
        kept = {"title": "Ours", "credited_artist_ids": ["us", "them"]}
        dropped = {"title": "Theirs", "credited_artist_ids": ["them", "us"]}
        out = probe.narrow_to_lead(self._rs(kept, dropped), self._row(mb_id="us"))
        self.assertEqual([r["title"] for r in out["releases"]], ["Ours"])

    def test_a_row_leading_nothing_yields_NO_reference_set(self):
        """None, not an empty set. The files say nothing about this row's own
        identity, so A5 must refuse rather than prove whoever leads."""
        guest = {"title": "Theirs", "credited_artist_ids": ["them", "us"]}
        self.assertIsNone(
            probe.narrow_to_lead(self._rs(guest), self._row(mb_id="us")))

    def test_a_single_name_credit_is_kept_untouched(self):
        """No `credited_artist_ids` means no lead question to answer."""
        solo = {"title": "Solo"}
        out = probe.narrow_to_lead(self._rs(solo), self._row(mb_id="us"))
        self.assertEqual([r["title"] for r in out["releases"]], ["Solo"])

    def test_the_lead_check_matches_ANY_id_the_row_holds(self):
        """A tag MBID can resolve to a Discogs-anchored row, so the credit's
        id may sit in a different column than the anchor."""
        led = {"title": "Ours", "credited_artist_ids": ["4242", "them"]}
        out = probe.narrow_to_lead(self._rs(led), self._row(deezer_id=4242))
        self.assertEqual([r["title"] for r in out["releases"]], ["Ours"])

    def test_narrowing_never_mutates_the_input(self):
        """The set is built once per artist; filtering in place would let one
        row's verdict decide the next one's."""
        original = self._rs({"title": "Ours", "credited_artist_ids": ["us", "x"]},
                            {"title": "Theirs", "credited_artist_ids": ["x", "us"]})
        probe.narrow_to_lead(original, self._row(mb_id="us"))
        self.assertEqual(len(original["releases"]), 2)

    def test_it_is_the_CLI_rule_and_not_a_second_copy(self):
        """matching.py is this project's standing example of what a hand-copied
        rule costs. Assert the port CALLS the shipped one."""
        from tools.probe_verdict_distribution import _cli
        self.assertTrue(hasattr(_cli, "_reference_set_for_lead"))
        self.assertIs(probe._LEAD_RULE, _cli._reference_set_for_lead)


class CandidatesApplyTheLeadRuleTest(unittest.TestCase):
    """The SEAM, not the rule.

    `narrow_to_lead` passing its own tests proves nothing about whether
    anything calls it — and "the guard exists but has no caller" is this
    project's most repeated defect: `drop_if_empty` never had `POST /artists`
    as a caller (C70), `_maybe_reprove` has no call site on either bulk path
    (C122), and `sync_all_artists` has none at all (C131). Each was found by
    executing the path, never by reading it.
    """

    #: beets' multi-value separator: backslash + U+2400 SYMBOL FOR NULL.
    SEP = "\␀"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.seekr = str(Path(self.tmp.name) / "seekr.db")
        self.beets = str(Path(self.tmp.name) / "beets.db")

    def _build(self, credits):
        """One artist owning len(credits) albums; `credits` is a list of the
        albumartist-id lists beets holds for each."""
        s = _seekr_db(self.seekr)
        s.execute("INSERT INTO artists (id, name, source_artist_id, mb_id, "
                  "mb_id_origin, deezer_id, deezer_id_origin) "
                  "VALUES (1, 'Us', 'us', 'us', NULL, 27, NULL)")
        for n in range(len(credits)):
            s.execute("INSERT INTO albums (id, artist_id, owned, path) "
                      "VALUES (?, 1, 1, ?)", (n + 1, f"Us/Album {n} (2020)"))
        s.commit(); s.close()

        b = sqlite3.connect(self.beets)
        b.executescript("""
            CREATE TABLE albums (
                id INTEGER PRIMARY KEY, albumartist TEXT, album TEXT,
                year INTEGER, mb_albumartistid TEXT, mb_albumartistids TEXT,
                mb_albumid TEXT, mb_releasegroupid TEXT, barcode TEXT,
                catalognum TEXT, label TEXT);
            CREATE TABLE items (
                id INTEGER PRIMARY KEY, album_id INTEGER, title TEXT,
                length REAL, isrc TEXT, disc INTEGER, track INTEGER, path BLOB);
        """)
        for n, ids in enumerate(credits):
            b.execute("INSERT INTO albums (id, albumartist, album, year, "
                      "mb_albumartistid, mb_albumartistids, mb_albumid) "
                      "VALUES (?, 'Us', ?, 2020, ?, ?, ?)",
                      (n + 1, f"Album {n}", ids[0], self.SEP.join(ids),
                       f"rel-{n}"))
            b.execute("INSERT INTO items (album_id, title, length, disc, track, "
                      "path) VALUES (?, 'Track', 200.0, 1, 1, ?)",
                      (n + 1, f"/music/Us/Album {n} (2020)/01.mp3".encode()))
        b.commit(); b.close()

    def test_an_artist_leading_its_albums_is_examined(self):
        self._build([["us", "them"], ["us", "them"]])
        out = probe.candidates(self.seekr, self.beets)
        self.assertEqual(len(out), 1)
        self.assertEqual(len(out[0]["reference_set"]["releases"]), 2)

    def test_an_artist_leading_NOTHING_is_dropped_entirely(self):
        """Both albums credit `us` second. Before the port this row was
        examined against another artist's records and could overturn its id
        to that artist's — which is C141's 11 reverted applies exactly."""
        self._build([["them", "us"], ["them", "us"]])
        self.assertEqual(probe.candidates(self.seekr, self.beets), [])

    def test_a_partly_led_artist_keeps_ONLY_the_albums_it_leads(self):
        self._build([["us", "them"], ["them", "us"]])
        out = probe.candidates(self.seekr, self.beets)
        self.assertEqual(len(out), 1)
        self.assertEqual(len(out[0]["reference_set"]["releases"]), 1)

    def test_ONE_owned_album_produces_a_candidate(self):
        """The other half of Task 2. `eligible_rows` selecting a row buys
        nothing if `candidates` then drops it for having a single release --
        the same have-a-rule-with-no-caller shape as C70/C122/C131."""
        self._build([["us"]])
        out = probe.candidates(self.seekr, self.beets)
        self.assertEqual(len(out), 1)
        self.assertEqual(len(out[0]["reference_set"]["releases"]), 1)

    def test_a_single_album_artist_that_leads_NOTHING_is_still_dropped(self):
        """Task 0 and Task 2 must not cancel out. A one-album row whose one
        album is another artist's record is the MOST exposed case there is:
        the set is 100% non-lead with no second release to dilute it."""
        self._build([["them", "us"]])
        self.assertEqual(probe.candidates(self.seekr, self.beets), [])

    def test_an_artist_whose_albums_are_not_IN_beets_produces_nothing(self):
        """Zero releases is the real floor, and it is guarded twice.

        A seekr row can own albums that no beets album matches — a path
        rename, an import that never completed, the 22 rows absent from the
        2026-07-29 snapshot. `records` is then empty, and an empty reference
        set must not be examined against nothing.

        Removing `len(records) < 1` alone does NOT break this, because
        `narrow_to_lead` returns None for a set with no releases and the
        caller drops it. That is defence in depth and it is deliberate — but
        it means the outer guard has no behavioural witness of its own, so
        this test names both and fails if BOTH go.
        """
        s = _seekr_db(self.seekr)
        s.execute("INSERT INTO artists (id, name, source_artist_id, mb_id, "
                  "mb_id_origin, deezer_id, deezer_id_origin) "
                  "VALUES (1, 'Us', 'us', 'us', NULL, 27, NULL)")
        s.execute("INSERT INTO albums (id, artist_id, owned, path) "
                  "VALUES (1, 1, 1, 'Us/Nowhere In Beets (2020)')")
        s.commit(); s.close()

        b = sqlite3.connect(self.beets)
        b.executescript("""
            CREATE TABLE albums (
                id INTEGER PRIMARY KEY, albumartist TEXT, album TEXT,
                year INTEGER, mb_albumartistid TEXT, mb_albumartistids TEXT,
                mb_albumid TEXT, mb_releasegroupid TEXT, barcode TEXT,
                catalognum TEXT, label TEXT);
            CREATE TABLE items (
                id INTEGER PRIMARY KEY, album_id INTEGER, title TEXT,
                length REAL, isrc TEXT, disc INTEGER, track INTEGER, path BLOB);
        """)
        b.commit(); b.close()

        self.assertEqual(probe.candidates(self.seekr, self.beets), [])
