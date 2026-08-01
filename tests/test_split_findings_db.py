"""Recording, dismissing and re-raising a split finding."""

import tempfile
import unittest
from pathlib import Path

from db import Database


def _finding(mb="punk", dz=410770):
    return {
        "sources": ("deezer", "musicbrainz"),
        "xrefs": {"deezer": dz, "musicbrainz": mb},
        "counts": {"deezer": 89, "musicbrainz": 12},
        "shared": 0,
    }


class SplitFindingsTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db = Database(str(Path(self._tmp.name) / "t.db"))
        self.db.init()
        self.artist_id, _ = self.db.add_artist(
            source="deezer", source_artist_id="410770",
            name="Culture Shock", deezer_id=410770, mb_id="punk",
            monitor_mode="all",
        )

    def tearDown(self):
        self.db.close()
        self._tmp.cleanup()

    def test_recorded_finding_is_listed(self):
        self.db.record_split_finding(self.artist_id, _finding())
        rows = self.db.split_findings()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["artist_id"], self.artist_id)
        self.assertEqual(rows[0]["name"], "Culture Shock")
        self.assertEqual(rows[0]["evidence"]["counts"]["deezer"], 89)

    def test_recording_twice_does_not_duplicate(self):
        self.db.record_split_finding(self.artist_id, _finding())
        self.db.record_split_finding(self.artist_id, _finding())
        self.assertEqual(len(self.db.split_findings()), 1)

    def test_dismissed_finding_is_hidden(self):
        self.db.record_split_finding(self.artist_id, _finding())
        self.db.dismiss_split_finding(self.artist_id)
        self.assertEqual(self.db.split_findings(), [])

    def test_dismissal_survives_the_same_finding_recurring(self):
        # The nightly sync re-observes the same disagreement. An operator who
        # said "these are one artist" must not be asked again.
        self.db.record_split_finding(self.artist_id, _finding())
        self.db.dismiss_split_finding(self.artist_id)
        self.db.record_split_finding(self.artist_id, _finding())
        self.assertEqual(self.db.split_findings(), [])

    def test_dismissal_lapses_when_an_id_changes(self):
        # A different id pair is a different question.
        self.db.record_split_finding(self.artist_id, _finding())
        self.db.dismiss_split_finding(self.artist_id)
        self.db.record_split_finding(self.artist_id, _finding(mb="other"))
        self.assertEqual(len(self.db.split_findings()), 1)

    def test_clearing_removes_it(self):
        self.db.record_split_finding(self.artist_id, _finding())
        self.db.clear_split_finding(self.artist_id)
        self.assertEqual(self.db.split_findings(), [])

    def test_unparseable_evidence_does_not_take_the_page_down(self):
        # Display data. A finding nobody can parse must still list, because
        # the artist link is the part that lets the operator act.
        self.db.record_split_finding(self.artist_id, _finding())
        with self.db._tx() as conn:
            conn.execute(
                "UPDATE artist_split_findings SET evidence = 'not json'")
        rows = self.db.split_findings()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["evidence"], {})

    def test_listing_rides_the_open_findings_partial_index(self):
        # Partial indexes in this schema regress silently — a column added to
        # the SELECT or a tweak to the WHERE can quietly turn this into a full
        # scan of every finding ever recorded, dismissed ones included. Assert
        # the plan for the REAL SQL string, not a paraphrase of it.
        import inspect
        import re
        body = inspect.getsource(Database.split_findings)
        sql = re.search(r'"""\s*\n(\s*SELECT.*?)"""', body, re.S).group(1)
        with self.db._ro() as conn:
            plan = [r["detail"]
                    for r in conn.execute("EXPLAIN QUERY PLAN " + sql)]
        self.assertIn("idx_split_findings_open", " ".join(plan))

    def test_listing_never_selects_the_bio_text(self):
        # artists.profile holds ~31 MiB across the table; selecting it turns a
        # page view into a full table read (the _m022 lesson). The page reads
        # this on every view, so pin the column list.
        self.db.record_split_finding(self.artist_id, _finding())
        self.assertNotIn("profile", self.db.split_findings()[0])


if __name__ == "__main__":
    unittest.main()
