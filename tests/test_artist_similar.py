"""Tests for the Related Artists feature's persistence layer — the
artist_similar edge table and its db.Database accessors (migration 018).

Covers: the migration creates the table; replace_artist_similar round-trips a
ranked list and fully supersedes prior edges; get_owned_related resolves
ownership by both MusicBrainz id and folded name and de-dups to one row per
owned neighbour; get_unowned_recommendations ranks by how many owned artists
point at a neighbour and excludes owned ones; and the staleness/backfill
helpers behave.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from db import Database


class _DBFixture(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db = Database(str(Path(self._tmp.name) / "test.db"))
        self.db.init()

    def tearDown(self):
        self.db.close()
        self._tmp.cleanup()

    def _artist(self, name, *, mb_id=None, source="discogs", sid=None):
        aid, _ = self.db.add_artist(
            source=source,
            source_artist_id=sid or name,
            name=name,
            mb_id=mb_id,
        )
        return aid


class MigrationTest(_DBFixture):
    def test_table_exists(self):
        with self.db._ro() as conn:
            tables = {
                r["name"] for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )
            }
        self.assertIn("artist_similar", tables)


class ReplaceArtistSimilarTest(_DBFixture):
    def test_round_trip_ranked(self):
        aid = self._artist("Radiohead")
        self.db.replace_artist_similar(aid, [
            {"name": "Thom Yorke", "mbid": "mbid-thom"},
            {"name": "Atoms for Peace", "mbid": None},
        ])
        with self.db._ro() as conn:
            rows = conn.execute(
                "SELECT neighbor_name, neighbor_mbid, rank, neighbor_norm "
                "FROM artist_similar WHERE artist_id=? ORDER BY rank",
                (aid,),
            ).fetchall()
        self.assertEqual([r["neighbor_name"] for r in rows],
                         ["Thom Yorke", "Atoms for Peace"])
        self.assertEqual([r["rank"] for r in rows], [0, 1])
        self.assertEqual(rows[0]["neighbor_mbid"], "mbid-thom")
        self.assertIsNone(rows[1]["neighbor_mbid"])
        # neighbor_norm is populated (folded name) for ownership matching.
        self.assertTrue(rows[0]["neighbor_norm"])

    def test_replace_supersedes_prior_edges(self):
        aid = self._artist("Radiohead")
        self.db.replace_artist_similar(aid, [{"name": "A", "mbid": None}])
        self.db.replace_artist_similar(aid, [
            {"name": "B", "mbid": None},
            {"name": "C", "mbid": None},
        ])
        with self.db._ro() as conn:
            names = [r["neighbor_name"] for r in conn.execute(
                "SELECT neighbor_name FROM artist_similar WHERE artist_id=? "
                "ORDER BY rank", (aid,),
            )]
        self.assertEqual(names, ["B", "C"])

    def test_blank_names_dropped_and_empty_keeps_edges(self):
        aid = self._artist("Radiohead")
        self.db.replace_artist_similar(aid, [
            {"name": "  ", "mbid": None},   # dropped
            {"name": "Real", "mbid": None},
        ])

        def _names():
            with self.db._ro() as conn:
                return [r["neighbor_name"] for r in conn.execute(
                    "SELECT neighbor_name FROM artist_similar "
                    "WHERE artist_id=? ORDER BY rank", (aid,),
                )]

        self.assertEqual(_names(), ["Real"])  # blank dropped, "Real" kept
        # An empty fetch (source outage / no data) keeps the existing edges
        # rather than wiping them, and still counts as a fresh fetch.
        self.db.replace_artist_similar(aid, [])
        self.assertEqual(_names(), ["Real"])
        self.assertFalse(self.db.artist_similar_stale(aid, ttl_days=30))

    def test_empty_on_unfetched_artist_stamps_invisible_marker(self):
        # "Fetched, sources have nothing" is remembered (the artist reads
        # fresh, so backfill/sync don't retry it every pass), but the marker
        # never leaks into the related/recommendation lists.
        aid = self._artist("Obscure")
        self.db.replace_artist_similar(aid, [])
        self.assertFalse(self.db.artist_similar_stale(aid, ttl_days=30))
        self.assertEqual(self.db.count_artists_needing_similar(30), 0)
        self.assertEqual(self.db.get_owned_related(aid), [])
        self.assertEqual(self.db.get_unowned_recommendations(), [])
        # A later successful fetch supersedes the marker.
        self.db.replace_artist_similar(aid, [{"name": "Found", "mbid": None}])
        with self.db._ro() as conn:
            names = [r["neighbor_name"] for r in conn.execute(
                "SELECT neighbor_name FROM artist_similar WHERE artist_id=?",
                (aid,),
            )]
        self.assertEqual(names, ["Found"])


class OwnedRelatedTest(_DBFixture):
    def test_resolves_by_mbid_and_name(self):
        seed = self._artist("Radiohead", mb_id="mbid-radiohead")
        # Owned neighbour matched by MBID.
        owned_by_mbid = self._artist("Thom Yorke", mb_id="mbid-thom")
        # Owned neighbour matched by folded name (no mbid on the edge).
        owned_by_name = self._artist("Atoms For Peace")
        self.db.replace_artist_similar(seed, [
            {"name": "Thom Yorke", "mbid": "mbid-thom"},
            {"name": "Nobody Owned", "mbid": "mbid-nobody"},
            {"name": "atoms for peace", "mbid": None},  # case-folded match
        ])
        related = self.db.get_owned_related(seed)
        ids = [r["id"] for r in related]
        self.assertIn(owned_by_mbid, ids)
        self.assertIn(owned_by_name, ids)
        self.assertEqual(len(ids), 2)  # the unowned neighbour is excluded
        # Ordered by similarity rank: Thom Yorke (rank 0) before Atoms (rank 2).
        self.assertEqual(ids, [owned_by_mbid, owned_by_name])

    def test_excludes_self(self):
        seed = self._artist("Radiohead", mb_id="mbid-radiohead")
        # An edge that points back at the seed by name must not list itself.
        self.db.replace_artist_similar(seed, [
            {"name": "Radiohead", "mbid": "mbid-radiohead"},
        ])
        self.assertEqual(self.db.get_owned_related(seed), [])

    def test_dedups_to_best_rank(self):
        seed = self._artist("Seed", mb_id="mbid-seed")
        owned = self._artist("Dup", mb_id="mbid-dup")
        # Same owned neighbour reachable by both identity keys at two ranks.
        self.db.replace_artist_similar(seed, [
            {"name": "Dup", "mbid": "mbid-dup"},   # rank 0 (mbid match)
            {"name": "Filler", "mbid": None},
            {"name": "dup", "mbid": None},         # rank 2 (name match)
        ])
        related = self.db.get_owned_related(seed)
        self.assertEqual([r["id"] for r in related], [owned])


class RecommendationsTest(_DBFixture):
    def test_ranks_by_pointed_by_and_excludes_owned(self):
        a1 = self._artist("A1", mb_id="mbid-a1")
        a2 = self._artist("A2", mb_id="mbid-a2")
        a3 = self._artist("A3", mb_id="mbid-a3")
        owned_neighbour = self._artist("Owned", mb_id="mbid-owned")
        # "Popular" is pointed at by all three owned artists; "Niche" by one.
        for a in (a1, a2, a3):
            self.db.replace_artist_similar(a, [
                {"name": "Popular", "mbid": "mbid-pop"},
                {"name": "Owned", "mbid": "mbid-owned"},  # already owned
            ])
        self.db.replace_artist_similar(a1, [
            {"name": "Popular", "mbid": "mbid-pop"},
            {"name": "Niche", "mbid": "mbid-niche"},
        ])
        recs = self.db.get_unowned_recommendations(limit=10, offset=0)
        names = [r["name"] for r in recs]
        # Owned neighbour excluded; Popular ranked ahead of Niche.
        self.assertNotIn("Owned", names)
        self.assertEqual(names[0], "Popular")
        self.assertIn("Niche", names)
        top = recs[0]
        self.assertEqual(top["pointed_by"], 3)
        self.assertEqual(top["mbid"], "mbid-pop")

    def test_pagination(self):
        seed = self._artist("Seed", mb_id="mbid-seed")
        self.db.replace_artist_similar(seed, [
            {"name": f"N{i}", "mbid": f"mbid-{i}"} for i in range(5)
        ])
        page1 = self.db.get_unowned_recommendations(limit=2, offset=0)
        page2 = self.db.get_unowned_recommendations(limit=2, offset=2)
        self.assertEqual(len(page1), 2)
        self.assertEqual(len(page2), 2)
        self.assertFalse(
            {r["name"] for r in page1} & {r["name"] for r in page2}
        )


class StalenessAndBackfillHelpersTest(_DBFixture):
    def test_stale_when_missing(self):
        aid = self._artist("A")
        self.assertTrue(self.db.artist_similar_stale(aid, ttl_days=30))

    def test_fresh_after_store_with_ttl(self):
        aid = self._artist("A")
        self.db.replace_artist_similar(aid, [{"name": "X", "mbid": None}])
        self.assertFalse(self.db.artist_similar_stale(aid, ttl_days=30))

    def test_ttl_zero_forces_stale(self):
        # ttl 0 is the documented force-refresh mode: fresh edges still stale.
        aid = self._artist("A")
        self.db.replace_artist_similar(aid, [{"name": "X", "mbid": None}])
        self.assertTrue(self.db.artist_similar_stale(aid, ttl_days=0))
        self.assertEqual(
            [r["id"] for r in self.db.artists_needing_similar(0, limit=10)],
            [aid],
        )
        self.assertEqual(self.db.count_artists_needing_similar(0), 1)

    def test_needing_and_count(self):
        a1 = self._artist("A1")
        a2 = self._artist("A2")
        self.assertEqual(self.db.count_artists_needing_similar(30), 2)
        self.db.replace_artist_similar(a1, [{"name": "X", "mbid": None}])
        self.assertEqual(self.db.count_artists_needing_similar(30), 1)
        need = self.db.artists_needing_similar(30, limit=10)
        self.assertEqual([r["id"] for r in need], [a2])

    def test_needing_respects_after_id_cursor(self):
        a1 = self._artist("A1")
        a2 = self._artist("A2")
        need = self.db.artists_needing_similar(30, limit=10, after_id=a1)
        self.assertEqual([r["id"] for r in need], [a2])


if __name__ == "__main__":
    unittest.main()
