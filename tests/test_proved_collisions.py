"""m028: what A5 found and deliberately did not act on.

Two logs, not queues. The assertion that matters most in this file is that
neither grows an actionable column -- that is how a log becomes the review
list R18 forbids, by accretion rather than by decision.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from db import Database


class _Fixture(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        # Database() only opens the file; init() runs the migrations.
        self.db = Database(str(Path(self.tmp.name) / "t.db"))
        self.db.init()

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()


class ProvedCollisionTest(_Fixture):
    def test_a_collision_between_two_proved_ids_is_recorded(self):
        self.db.record_proved_collision(
            name="Culture Shock", column="deezer_id", value="410770",
            held_by_artist_id=7, evidence=["isrc:A", "isrc:B"])
        rows = self.db.proved_collision_summary()
        self.assertEqual(rows[0]["name"], "Culture Shock")
        self.assertEqual(rows[0]["column"], "deezer_id")
        self.assertEqual(rows[0]["held_by_artist_id"], 7)
        self.assertIn("isrc:A", rows[0]["evidence"])

    def test_repeated_collisions_do_not_multiply(self):
        for _ in range(3):
            self.db.record_proved_collision(
                name="X", column="deezer_id", value="1",
                held_by_artist_id=2, evidence=[])
        rows = self.db.proved_collision_summary()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["times_seen"], 3)

    def test_first_seen_never_moves(self):
        """It is when this collision first happened, not when we last looked."""
        self.db.record_proved_collision(
            name="X", column="deezer_id", value="1", held_by_artist_id=2,
            evidence=[])
        first = self.db.proved_collision_summary()[0]["first_seen"]
        self.db.record_proved_collision(
            name="X", column="deezer_id", value="1", held_by_artist_id=2,
            evidence=[])
        self.assertEqual(self.db.proved_collision_summary()[0]["first_seen"],
                         first)

    def test_the_summary_has_no_actionable_column(self):
        """Same rule as m027: recording is not escalating. No status, no
        dismissed_at, no assignee -- the moment one appears this has become
        the review list R18 forbids, by accretion rather than decision."""
        self.db.record_proved_collision(
            name="X", column="deezer_id", value="1",
            held_by_artist_id=2, evidence=[])
        self.assertEqual(
            set(self.db.proved_collision_summary()[0]),
            {"name", "column", "value", "held_by_artist_id", "evidence",
             "first_seen", "last_seen", "times_seen"})

    def test_the_column_name_is_validated_not_interpolated(self):
        """`column` names a cross-ref column and is stored as text. A value
        outside the fixed tuple is a bug in the caller, and this table exists
        to be counted -- a junk column name makes the count meaningless."""
        with self.assertRaises(ValueError):
            self.db.record_proved_collision(
                name="X", column="name; DROP TABLE artists", value="1",
                held_by_artist_id=2, evidence=[])

    def test_two_different_ids_are_two_rows(self):
        self.db.record_proved_collision(
            name="X", column="deezer_id", value="1", held_by_artist_id=2,
            evidence=[])
        self.db.record_proved_collision(
            name="Y", column="discogs_id", value="1", held_by_artist_id=3,
            evidence=[])
        self.assertEqual(len(self.db.proved_collision_summary()), 2)


class AnchorDisputeTest(_Fixture):
    def test_a_dispute_records_both_ids(self):
        """Which wrong id it was IS the evidence -- a dispute that recorded
        only "these disagreed" could not be checked against anything."""
        self.db.record_anchor_dispute(
            name="Justice", source="discogs", declared="12345",
            proved="99999", evidence=["isrc:A", "isrc:B"])
        rows = self.db.anchor_dispute_summary()
        self.assertEqual(rows[0]["name"], "Justice")
        self.assertEqual(rows[0]["source"], "discogs")
        self.assertEqual(rows[0]["declared"], "12345")
        self.assertEqual(rows[0]["proved"], "99999")
        self.assertIn("isrc:A", rows[0]["evidence"])

    def test_a_recurring_import_does_not_multiply_rows(self):
        for _ in range(4):
            self.db.record_anchor_dispute(
                name="Justice", source="discogs", declared="12345",
                proved="99999", evidence=[])
        rows = self.db.anchor_dispute_summary()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["times_seen"], 4)

    def test_the_same_folder_proving_a_different_id_is_a_second_row(self):
        """Two different proved answers for one declared anchor is a
        different finding, and collapsing them would hide it."""
        self.db.record_anchor_dispute(
            name="Justice", source="discogs", declared="12345",
            proved="99999", evidence=[])
        self.db.record_anchor_dispute(
            name="Justice", source="discogs", declared="12345",
            proved="77777", evidence=[])
        self.assertEqual(len(self.db.anchor_dispute_summary()), 2)

    def test_the_summary_has_no_actionable_column(self):
        self.db.record_anchor_dispute(
            name="Justice", source="discogs", declared="12345",
            proved="99999", evidence=[])
        self.assertEqual(
            set(self.db.anchor_dispute_summary()[0]),
            {"name", "source", "declared", "proved", "evidence",
             "first_seen", "last_seen", "times_seen"})
