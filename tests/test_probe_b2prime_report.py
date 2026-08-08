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
            id INTEGER PRIMARY KEY, name TEXT,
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

    def test_an_artist_owning_one_album_is_not_eligible(self):
        """Corroboration needs two independent reference releases, so a
        one-album artist can only ever come back PROVISIONAL. Including
        them would measure the library's album-count distribution rather
        than the ids."""
        self._artist(1, deezer_id=27)
        self._owns(1, 1)
        self.assertEqual(probe.eligible_rows(self.path), [])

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
