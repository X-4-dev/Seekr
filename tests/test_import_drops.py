"""R19 -- every drop is recorded, so the drop rule stays falsifiable.

R18 forbids handing the operator a work queue. It does not forbid keeping
evidence, and without evidence the residue is discarded with no way to ever
check the assumption that justifies discarding it (spec 0.6 soft spot 1).
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from db import Database


class ImportDropTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Database(str(Path(self.tmp.name) / "t.db"))
        self.db.init()

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def test_records_what_was_tried(self):
        self.db.record_import_drop(
            name="Some Obscure Act", door="spotify",
            identifiers_tried=["spotify_artist:4tZ", "track:Do I Do"])
        rows = self.db.import_drop_summary()
        self.assertEqual(rows[0]["name"], "Some Obscure Act")
        self.assertEqual(rows[0]["door"], "spotify")
        self.assertIn("spotify_artist:4tZ", rows[0]["identifiers_tried"])
        self.assertEqual(rows[0]["times_seen"], 1)

    def test_repeated_drops_of_one_name_do_not_multiply(self):
        """A recurring import re-drops the same entry every run; the record
        is evidence that it cannot be placed, not a tally of retries."""
        for _ in range(3):
            self.db.record_import_drop(
                name="X", door="lastfm", identifiers_tried=["tag:rock"])
        rows = self.db.import_drop_summary()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["times_seen"], 3)

    def test_first_seen_is_not_moved_by_a_later_drop(self):
        self.db.record_import_drop(name="X", door="lastfm",
                                   identifiers_tried=[])
        first = self.db.import_drop_summary()[0]["first_seen"]
        self.db.record_import_drop(name="X", door="lastfm",
                                   identifiers_tried=[])
        self.assertEqual(self.db.import_drop_summary()[0]["first_seen"], first)

    def test_the_same_name_from_two_doors_is_two_records(self):
        """Which door failed is part of the evidence: an entry Spotify cannot
        place may be trivially placeable from Last.fm."""
        self.db.record_import_drop(name="X", door="lastfm",
                                   identifiers_tried=[])
        self.db.record_import_drop(name="X", door="spotify",
                                   identifiers_tried=[])
        self.assertEqual(len(self.db.import_drop_summary()), 2)

    def test_summary_is_a_count_plus_a_log_not_a_queue(self):
        """R18: nothing here may look like actionable work. No status column,
        no dismiss, no assignee -- if one appears, R18 has been violated by
        accretion rather than by decision."""
        self.db.record_import_drop(name="X", door="lastfm",
                                   identifiers_tried=[])
        columns = set(self.db.import_drop_summary()[0])
        self.assertEqual(
            columns,
            {"name", "door", "identifiers_tried", "first_seen", "last_seen",
             "times_seen"})

    def test_empty_summary_when_nothing_was_dropped(self):
        self.assertEqual(self.db.import_drop_summary(), [])


if __name__ == "__main__":
    unittest.main()
