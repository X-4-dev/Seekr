"""The pure split rules: what counts as two artists, and what moves."""

import unittest

import artistsplit


def _cat(xref, titles):
    return {"xref": xref, "titles": set(titles)}


class CatalogueDisagreementTest(unittest.TestCase):
    def test_disjoint_catalogues_are_a_disagreement(self):
        finding = artistsplit.catalogue_disagreement({
            "musicbrainz": _cat("mbid-punk", {"time flies", "go wild", "bomb"}),
            "deezer": _cat(410770, {"sequence", "sequel", "transit ep"}),
        })
        self.assertIsNotNone(finding)
        self.assertEqual(finding["sources"], ("deezer", "musicbrainz"))
        self.assertEqual(finding["shared"], 0)
        self.assertEqual(finding["counts"],
                         {"deezer": 3, "musicbrainz": 3})
        self.assertEqual(finding["xrefs"],
                         {"deezer": 410770, "musicbrainz": "mbid-punk"})

    def test_one_shared_title_is_not_a_disagreement(self):
        # The whole safety argument: partial overlap means one artist seen
        # through two catalogues, not two artists.
        self.assertIsNone(artistsplit.catalogue_disagreement({
            "musicbrainz": _cat("m", {"sequence", "a", "b"}),
            "deezer": _cat(1, {"sequence", "c", "d"}),
        }))

    def test_a_side_below_the_floor_is_not_a_rival(self):
        self.assertIsNone(artistsplit.catalogue_disagreement({
            "musicbrainz": _cat("m", {"a", "b", "c", "d"}),
            "deezer": _cat(1, {"x", "y"}),          # 2 < CATALOGUE_FLOOR
        }))

    def test_a_single_source_cannot_disagree(self):
        self.assertIsNone(artistsplit.catalogue_disagreement({
            "musicbrainz": _cat("m", {"a", "b", "c"}),
        }))

    def test_empty_catalogues_are_not_evidence(self):
        self.assertIsNone(artistsplit.catalogue_disagreement({
            "musicbrainz": _cat("m", set()),
            "deezer": _cat(1, set()),
        }))

    def test_three_sources_reports_the_largest_disjoint_pair(self):
        finding = artistsplit.catalogue_disagreement({
            "musicbrainz": _cat("m", {"a", "b", "c"}),
            "deezer": _cat(1, {"x", "y", "z", "w", "v"}),
            "discogs": _cat(7, {"a", "b", "c", "q"}),   # agrees with MB
        })
        # deezer vs discogs is disjoint and larger than deezer vs musicbrainz.
        self.assertEqual(finding["sources"], ("deezer", "discogs"))

    def test_signature_is_stable_and_identifies_the_id_pair(self):
        finding = artistsplit.catalogue_disagreement({
            "musicbrainz": _cat("mbid-punk", {"a", "b", "c"}),
            "deezer": _cat(410770, {"x", "y", "z"}),
        })
        self.assertEqual(artistsplit.signature(finding),
                         "deezer:410770|musicbrainz:mbid-punk")


class ProposeSplitTest(unittest.TestCase):
    def _albums(self):
        return [
            {"id": 1, "title": "Time Flies", "mb_release_group_id": "rg1",
             "deezer_album_id": None, "discogs_master_id": None, "owned": 0},
            {"id": 2, "title": "Sequence", "mb_release_group_id": "rg2",
             "deezer_album_id": 88123, "discogs_master_id": None, "owned": 1},
            {"id": 3, "title": "Whatever", "mb_release_group_id": None,
             "deezer_album_id": 5001, "discogs_master_id": None, "owned": 0},
            {"id": 4, "title": "Orphan", "mb_release_group_id": None,
             "deezer_album_id": None, "discogs_master_id": None, "owned": 0},
        ]

    def test_albums_follow_the_moving_source(self):
        plan = artistsplit.propose_split(self._albums(), {"musicbrainz"})
        self.assertEqual([a["id"] for a in plan["move"]], [1])
        self.assertEqual([a["id"] for a in plan["stay"]], [3, 4])

    def test_an_album_carrying_both_sides_is_unsettled_and_stays(self):
        plan = artistsplit.propose_split(self._albums(), {"musicbrainz"})
        self.assertEqual([a["id"] for a in plan["unsettled"]], [2])
        self.assertNotIn(2, [a["id"] for a in plan["move"]])
        self.assertEqual(plan["unsettled"][0]["carries"],
                         ["deezer", "musicbrainz"])

    def test_an_album_with_no_source_ids_stays(self):
        plan = artistsplit.propose_split(self._albums(), {"musicbrainz"})
        self.assertIn(4, [a["id"] for a in plan["stay"]])

    def test_standalone_release_id_attributes_to_discogs(self):
        # A Discogs standalone release carries discogs_release_id and no
        # master id. Without it in SOURCE_OF_COLUMN the row reads as carrying
        # no source at all, so a split that moves discogs would leave it
        # behind on the wrong artist.
        albums = [
            {"id": 9, "title": "Single", "mb_release_group_id": None,
             "deezer_album_id": None, "discogs_master_id": None,
             "discogs_release_id": 1469870, "owned": 0},
        ]
        plan = artistsplit.propose_split(albums, {"discogs"})
        self.assertEqual([a["id"] for a in plan["move"]], [9])

    def test_moving_every_source_leaves_nothing_behind(self):
        plan = artistsplit.propose_split(
            self._albums(), {"musicbrainz", "deezer", "discogs"})
        self.assertEqual([a["id"] for a in plan["move"]], [1, 2, 3])
        self.assertEqual([a["id"] for a in plan["stay"]], [4])
        self.assertEqual(plan["unsettled"], [])


if __name__ == "__main__":
    unittest.main()
