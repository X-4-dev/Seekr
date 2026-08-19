"""The pure split rule: which of a row's albums move with which source."""

import unittest

import artistsplit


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
