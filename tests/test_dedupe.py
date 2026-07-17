"""Tests for cross-source album dedup.

Two layers:
  - dedupe.py pure logic: the tracklist signature, the title gate, clustering,
    survivor selection. The title-gate cases are pinned against real DB pairs
    (the merge rule must accept the EP/Single variants and reject the
    "(Hook)"/"(Verse)" style false positives).
  - db.Database.dedupe_artist + the upsert alias redirect: the actual merge,
    alias recording, and that a future upsert of a merged-away title no longer
    re-creates the row.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

import dedupe
from db import Database
from matching import normalize_title


def _album_record(
    title: str,
    year: int | None = 2000,
    *,
    release_type: str = "Album",
    source: str = "discogs",
    source_priority: int = 0,
    discogs_master_id: int | None = None,
    mb_release_group_id: str | None = None,
    deezer_album_id: int | None = None,
    thumb: str | None = None,
) -> dict:
    return {
        "title": title,
        "year": year,
        "thumb": thumb,
        "release_type": release_type,
        "source": source,
        "source_priority": source_priority,
        "discogs_master_id": discogs_master_id,
        "mb_release_group_id": mb_release_group_id,
        "deezer_album_id": deezer_album_id,
    }


def _tracks(*titles: str) -> list[dict]:
    return [
        {"medium_number": 1, "position": i, "title": t}
        for i, t in enumerate(titles, start=1)
    ]


# ---------------------------------------------------------------------------
# Pure logic
# ---------------------------------------------------------------------------


class TrackSignatureTest(unittest.TestCase):
    def test_position_numbering_ignored(self):
        a = [{"medium_number": 1, "position": 1, "title": "One"},
             {"medium_number": 1, "position": 2, "title": "Two"}]
        b = [{"medium_number": 1, "position": 5, "title": "One"},
             {"medium_number": 1, "position": 9, "title": "Two"}]
        self.assertEqual(dedupe.track_signature(a), dedupe.track_signature(b))

    def test_order_preserved(self):
        a = dedupe.track_signature(_tracks("One", "Two"))
        b = dedupe.track_signature(_tracks("Two", "One"))
        self.assertNotEqual(a, b)

    def test_title_normalized(self):
        a = dedupe.track_signature(_tracks("Café"))
        b = dedupe.track_signature(_tracks("Cafe"))
        self.assertEqual(a, b)

    def test_all_empty_signature_is_unmatchable(self):
        self.assertEqual(dedupe.track_signature(_tracks("!!!", "???")), ())


class TitleGateTest(unittest.TestCase):
    def test_accepts_real_variants(self):
        for a, b in [
            ("Splitting The Atom", "Splitting The Atom EP"),
            ("Liquid Sleep", "Liquid Sleep EP"),
            ("Honey", "Honey - Single"),
            ("Backlash", "Backlash (Single)"),
            ("The Wolf & The King", "The Wolf and the King"),
            ("Rewind", "Rewind (feat. Lil Yachty)"),
        ]:
            self.assertTrue(dedupe.titles_match(a, b), f"{a!r} ~ {b!r}")

    def test_rejects_false_positives(self):
        for a, b in [
            ("Undastatement (Hook)", "Undastatement (Verse)"),
            ("100 Kilo Herz", "EP"),
            ("Hits", "Rock & Pop Legends"),
        ]:
            self.assertFalse(dedupe.titles_match(a, b), f"{a!r} !~ {b!r}")


class FindGroupsTest(unittest.TestCase):
    def test_groups_same_tracks_similar_titles(self):
        albums = [
            {"id": 1, "title": "Splitting The Atom",
             "tracks": _tracks("Atom", "Splitting")},
            {"id": 2, "title": "Splitting The Atom EP",
             "tracks": _tracks("Atom", "Splitting")},
        ]
        groups = dedupe.find_duplicate_groups(albums)
        self.assertEqual(len(groups), 1)
        self.assertEqual({a["id"] for a in groups[0]}, {1, 2})

    def test_same_tracks_unrelated_titles_not_grouped(self):
        albums = [
            {"id": 1, "title": "Hits", "tracks": _tracks("A", "B")},
            {"id": 2, "title": "Rock & Pop Legends", "tracks": _tracks("A", "B")},
        ]
        self.assertEqual(dedupe.find_duplicate_groups(albums), [])

    def test_different_tracks_not_grouped(self):
        albums = [
            {"id": 1, "title": "Live", "tracks": _tracks("A", "B")},
            {"id": 2, "title": "Live EP", "tracks": _tracks("A", "C")},
        ]
        self.assertEqual(dedupe.find_duplicate_groups(albums), [])

    def test_albums_without_tracks_ignored(self):
        albums = [
            {"id": 1, "title": "X EP", "tracks": []},
            {"id": 2, "title": "X", "tracks": []},
        ]
        self.assertEqual(dedupe.find_duplicate_groups(albums), [])


class SurvivorTest(unittest.TestCase):
    def test_owned_wins(self):
        group = [
            {"id": 1, "owned": 0, "source_priority": 0},
            {"id": 2, "owned": 1, "source_priority": 5},
        ]
        self.assertEqual(dedupe.choose_survivor(group)["id"], 2)

    def test_priority_then_id(self):
        group = [
            {"id": 3, "owned": 0, "source_priority": 1},
            {"id": 1, "owned": 0, "source_priority": 0},
            {"id": 2, "owned": 0, "source_priority": 0},
        ]
        self.assertEqual(dedupe.choose_survivor(group)["id"], 1)

    def test_owned_conflict_distinct_paths(self):
        group = [
            {"owned": 1, "path": "/a"},
            {"owned": 1, "path": "/b"},
        ]
        self.assertTrue(dedupe.owned_conflict(group))
        self.assertFalse(dedupe.owned_conflict(
            [{"owned": 1, "path": "/a"}, {"owned": 0, "path": None}]
        ))


# ---------------------------------------------------------------------------
# DB integration
# ---------------------------------------------------------------------------


class _DBFixture(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db = Database(str(Path(self._tmp.name) / "test.db"))
        self.db.init()
        self.aid, _ = self.db.add_artist(
            source="discogs", source_artist_id="1", name="Massive Attack",
        )

    def tearDown(self):
        self.db.close()
        self._tmp.cleanup()

    def _albums(self):
        return self.db.get_albums_for_artist(self.aid)

    def _id_by_title(self, title):
        return next(a["id"] for a in self._albums() if a["title"] == title)


class DedupeArtistTest(_DBFixture):
    def _setup_pair(self):
        self.db.upsert_albums(self.aid, [
            _album_record("Splitting The Atom", source="musicbrainz",
                          source_priority=1, mb_release_group_id="rg-1"),
            _album_record("Splitting The Atom EP", source="deezer",
                          source_priority=2, deezer_album_id=99),
        ])
        for title in ("Splitting The Atom", "Splitting The Atom EP"):
            self.db.save_tracks(self._id_by_title(title), [
                {"medium_number": 1, "position": 1, "title": "Splitting the Atom"},
                {"medium_number": 1, "position": 2, "title": "Girl I Love You"},
            ])

    def test_dry_run_changes_nothing(self):
        self._setup_pair()
        plans = self.db.dedupe_artist(self.aid, dry_run=True)
        self.assertEqual(len(plans), 1)
        self.assertEqual(len(self._albums()), 2)

    def test_merges_and_keeps_higher_priority(self):
        self._setup_pair()
        self.db.dedupe_artist(self.aid)
        albums = self._albums()
        self.assertEqual(len(albums), 1)
        survivor = albums[0]
        # MusicBrainz had the lower source_priority, so its title survives.
        self.assertEqual(survivor["title"], "Splitting The Atom")
        # Both sources' cross-ref ids are folded onto the survivor.
        self.assertEqual(survivor["mb_release_group_id"], "rg-1")
        self.assertEqual(survivor["deezer_album_id"], 99)

    def test_records_alias(self):
        self._setup_pair()
        self.db.dedupe_artist(self.aid)
        survivor_id = self._albums()[0]["id"]
        with self.db._ro() as conn:
            rows = conn.execute(
                "SELECT normalized_title, album_id FROM album_aliases "
                "WHERE artist_id = ?", (self.aid,),
            ).fetchall()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["normalized_title"],
                         normalize_title("Splitting The Atom EP"))
        self.assertEqual(rows[0]["album_id"], survivor_id)

    def test_genres_unioned(self):
        self._setup_pair()
        mb_id = self._id_by_title("Splitting The Atom")
        dz_id = self._id_by_title("Splitting The Atom EP")
        self.db.set_album_genres(mb_id, ["Trip Hop"])
        self.db.set_album_genres(dz_id, ["Electronic"])
        self.db.dedupe_artist(self.aid)
        survivor_id = self._albums()[0]["id"]
        genres = {g["name"] for g in self.db.get_genres_for_album(survivor_id)}
        self.assertEqual(genres, {"Trip Hop", "Electronic"})

    def test_owned_survivor_kept(self):
        self._setup_pair()
        dz_id = self._id_by_title("Splitting The Atom EP")
        with self.db._tx() as conn:
            conn.execute(
                "UPDATE albums SET owned = 1, path = ? WHERE id = ?",
                ("/music/sta", dz_id),
            )
        self.db.dedupe_artist(self.aid)
        albums = self._albums()
        self.assertEqual(len(albums), 1)
        # The owned Deezer row is kept despite its lower priority — it maps to
        # files on disk.
        self.assertEqual(albums[0]["id"], dz_id)
        self.assertEqual(albums[0]["path"], "/music/sta")

    def test_owned_pathless_survivor_adopts_owned_victims_path(self):
        # An owned-but-pathless survivor (owned via the web UI) outranks an
        # owned victim that has a scan-reported path. The merged row must keep
        # that path or its on-disk files are orphaned — owned with nowhere to
        # download from.
        self._setup_pair()
        mb_id = self._id_by_title("Splitting The Atom")       # priority 1 -> survivor
        dz_id = self._id_by_title("Splitting The Atom EP")    # priority 2 -> victim
        with self.db._tx() as conn:
            # Survivor owned but path NULL; victim owned WITH a path + manifest.
            conn.execute("UPDATE albums SET owned = 1 WHERE id = ?", (mb_id,))
            conn.execute(
                "UPDATE albums SET owned = 1, path = ? WHERE id = ?",
                ("Massive Attack/Splitting The Atom", dz_id),
            )
        self.db.set_album_files_bulk([(dz_id, [("01 track.flac", 100, 1.0)])])
        self.db.dedupe_artist(self.aid)
        albums = self._albums()
        self.assertEqual(len(albums), 1)
        survivor = albums[0]
        self.assertEqual(survivor["id"], mb_id)               # priority won
        self.assertEqual(survivor["path"],
                         "Massive Attack/Splitting The Atom")  # path carried
        # The victim's file manifest moved onto the survivor (remote listings
        # keep working without a rescan).
        self.assertEqual(
            [f["relpath"] for f in self.db.get_album_files(survivor["id"])],
            ["01 track.flac"],
        )

    def test_both_owned_distinct_paths_skipped(self):
        self._setup_pair()
        for title, path in [("Splitting The Atom", "/m/a"),
                            ("Splitting The Atom EP", "/m/b")]:
            with self.db._tx() as conn:
                conn.execute(
                    "UPDATE albums SET owned = 1, path = ? WHERE id = ?",
                    (path, self._id_by_title(title)),
                )
        self.db.dedupe_artist(self.aid)
        self.assertEqual(len(self._albums()), 2)  # left for manual review

    def test_non_matching_titles_not_merged(self):
        self.db.upsert_albums(self.aid, [
            _album_record("Undastatement (Hook)", source="deezer"),
            _album_record("Undastatement (Verse)", source="deezer"),
        ])
        for title in ("Undastatement (Hook)", "Undastatement (Verse)"):
            self.db.save_tracks(self._id_by_title(title), [
                {"medium_number": 1, "position": 1, "title": "Undastatement"},
            ])
        self.db.dedupe_artist(self.aid)
        self.assertEqual(len(self._albums()), 2)


class UpsertAliasRedirectTest(_DBFixture):
    def test_merged_title_not_recreated(self):
        # Establish and merge the pair.
        self.db.upsert_albums(self.aid, [
            _album_record("Splitting The Atom", source="musicbrainz",
                          source_priority=1, mb_release_group_id="rg-1"),
            _album_record("Splitting The Atom EP", source="deezer",
                          source_priority=2, deezer_album_id=99),
        ])
        for title in ("Splitting The Atom", "Splitting The Atom EP"):
            self.db.save_tracks(self._id_by_title(title), [
                {"medium_number": 1, "position": 1, "title": "A"},
                {"medium_number": 1, "position": 2, "title": "B"},
            ])
        self.db.dedupe_artist(self.aid)
        self.assertEqual(len(self._albums()), 1)

        # A later Deezer sync re-lists the "...EP" variant. The alias must
        # redirect it onto the canonical row instead of inserting a new one.
        self.db.upsert_albums(self.aid, [
            _album_record("Splitting The Atom EP", source="deezer",
                          source_priority=2, deezer_album_id=99),
        ])
        albums = self._albums()
        self.assertEqual(len(albums), 1)
        self.assertEqual(albums[0]["title"], "Splitting The Atom")


if __name__ == "__main__":
    unittest.main()
