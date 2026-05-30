"""Tests for diagnose_albums._diff_against_db.

The interesting behavior is the source-vs-DB id reconciliation: it must
distinguish a DB row that carries a *different* id (the benign title-twin
collision — two source release groups normalizing to one string, which the
UNIQUE(artist_id, normalized_title) constraint collapses into a single row)
from a DB row whose id is genuinely NULL. It also reports the source-side
normalized-title collisions that cause the former.
"""

from __future__ import annotations

import contextlib
import io
import unittest

from diagnostics import diagnose_albums
from matching import normalize_title


def _capture(label, records, db_by_norm) -> str:
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        diagnose_albums._diff_against_db(label, records, db_by_norm)
    return buf.getvalue()


def _db_row(id_, source="musicbrainz", **ids):
    row = {"id": id_, "source": source,
           "mb_release_group_id": None, "discogs_master_id": None,
           "deezer_album_id": None}
    row.update(ids)
    return row


class DiffAgainstDbTest(unittest.TestCase):
    def test_clean_match_flags_nothing(self):
        out = _capture(
            "MB",
            [{"title": "Bar", "mb_release_group_id": "y1"}],
            {normalize_title("Bar"): [_db_row(3, mb_release_group_id="y1")]},
        )
        self.assertIn("id disagrees (NULL or mismatch): 0", out)
        self.assertIn("colliding on normalized_title: 0", out)

    def test_null_db_value_shown_as_none(self):
        out = _capture(
            "MB",
            [{"title": "Foo", "mb_release_group_id": "x1"}],
            {normalize_title("Foo"): [_db_row(2, mb_release_group_id=None)]},
        )
        self.assertIn("id disagrees (NULL or mismatch): 1", out)
        self.assertIn("source=x1", out)
        self.assertIn("db_row=None", out)

    def test_title_twin_collision_shows_other_id_not_null(self):
        # Two MB release groups normalize to the same title; the DB row can
        # hold only one (beta). alpha must show as a *mismatch* against beta,
        # NOT as NULL, and the collision must be listed.
        records = [
            {"title": "Grey Sheep II", "mb_release_group_id": "alpha"},
            {"title": "Grey Sheep II ", "mb_release_group_id": "beta"},
        ]
        db_by_norm = {
            normalize_title("Grey Sheep II"): [
                _db_row(1, mb_release_group_id="beta"),
            ],
        }
        out = _capture("MB", records, db_by_norm)

        self.assertIn("id disagrees (NULL or mismatch): 1", out)
        self.assertIn("source=alpha", out)
        self.assertIn("db_row='beta'", out)        # the twin's id, not None
        self.assertIn("colliding on normalized_title: 1", out)
        self.assertIn("norm='grey sheep ii'", out)


if __name__ == "__main__":
    unittest.main()
