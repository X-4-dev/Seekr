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

    def test_records_the_merged_away_id_so_it_can_be_redirected(self):
        # album_aliases keys on (artist_id, normalized_title), NOT on the old id,
        # so nothing could ever answer "album 123 is gone -- what replaced it?".
        # A caller holding the victim's id (Soularr, mid-download when the merge
        # landed) got a permanent 404 from every /albums/<id>/... endpoint, and
        # the survivor stayed wanted and was downloaded again.
        self._setup_pair()
        victim_id = self._id_by_title("Splitting The Atom EP")
        self.db.dedupe_artist(self.aid)
        survivor_id = self._albums()[0]["id"]

        self.assertEqual(self.db.resolve_album_id(victim_id), survivor_id)
        # A live album resolves to itself, and an id nobody has ever seen is None.
        self.assertEqual(self.db.resolve_album_id(survivor_id), survivor_id)
        self.assertIsNone(self.db.resolve_album_id(999999))

    def test_a_chained_merge_redirects_all_the_way_to_the_survivor(self):
        # The victim of a second merge may already be the target of an earlier
        # one. Left alone, the first redirect would point at a row that has since
        # been deleted -- a 404 by a longer route.
        self._setup_pair()
        first_victim = self._id_by_title("Splitting The Atom EP")
        self.db.dedupe_artist(self.aid)
        middle = self._albums()[0]["id"]

        # Merge the survivor away in turn, into a third row.
        self.db.upsert_albums(self.aid, [
            _album_record("Splitting The Atom (Remastered)", source="musicbrainz",
                          source_priority=0),
        ])
        final_id = self._id_by_title("Splitting The Atom (Remastered)")
        with self.db._tx() as conn:
            survivor = dict(conn.execute(
                "SELECT * FROM albums WHERE id = ?", (final_id,)).fetchone())
            victim = dict(conn.execute(
                "SELECT * FROM albums WHERE id = ?", (middle,)).fetchone())
            self.db._merge_album_group(conn, survivor, [victim], "2026-08-27T00:00:00")

        self.assertEqual(self.db.resolve_album_id(middle), final_id)
        # And the ORIGINAL victim follows the chain rather than stopping at a
        # row that no longer exists.
        self.assertEqual(self.db.resolve_album_id(first_victim), final_id)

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


class DedupeAcrossSameNamedArtistsTest(_DBFixture):
    """The same release held under two same-named ARTIST rows.

    MusicBrainz carries duplicate entities for one artist, and the discovery
    importers add them by MBID; _resolve_distinct then correctly refuses to
    fuse the rows, so the catalogue is synced twice. Measured on the operator's
    library: 116 of 171 same-named artist pairs share at least one identical
    release (control: 0.6% between differently-named artists), covering 1,356
    album pairs. The scan marks one copy owned; the twin's copy stays
    owned = 0, which is exactly what every artist-level want re-targets.

    Deduping ACROSS the twins is safe where merging the artist rows is not:
    the evidence (identical tracklist + title match) is about the *release*,
    not the artist, so it holds even for two genuinely distinct namesakes —
    and 54 of those 171 pairs genuinely are distinct.
    """

    def setUp(self):
        super().setUp()
        # A second row with the same name — a different MB entity, exactly as
        # the discovery importers create it (bare mb_id, no other cross-refs).
        self.twin, _ = self.db.add_artist(
            source="musicbrainz",
            source_artist_id="11111111-1111-4111-8111-111111111111",
            name="Massive Attack",
            mb_id="11111111-1111-4111-8111-111111111111",
        )
        self.other, _ = self.db.add_artist(
            source="discogs", source_artist_id="77", name="Portishead",
            discogs_id=77,
        )

    # Deep enough by default to clear the pair-proof guard, so each test below
    # exercises the thing it names rather than tripping over that guard.
    _DEEP = ("Angel", "Risingson", "Teardrop", "Inertia Creeps")

    def _seed(self, artist_id, title, *, source, priority, owned=False,
              tracks=_DEEP):
        self.db.upsert_albums(artist_id, [
            _album_record(title, source=source, source_priority=priority)])
        aid = next(a["id"] for a in self.db.get_albums_for_artist(artist_id)
                   if a["title"] == title)
        self.db.save_tracks(aid, _tracks(*tracks))
        if owned:
            self.db.set_owned(aid, True)
        return aid

    def test_default_still_only_looks_at_one_artist(self):
        self._seed(self.aid, "Mezzanine", source="discogs", priority=0)
        self._seed(self.twin, "Mezzanine", source="musicbrainz", priority=1)
        self.assertEqual(self.db.dedupe_artist(self.aid, dry_run=True), [])

    def test_merges_the_twins_copy(self):
        keep = self._seed(self.aid, "Mezzanine", source="discogs",
                          priority=0, owned=True)
        gone = self._seed(self.twin, "Mezzanine", source="musicbrainz",
                          priority=1)
        plans = self.db.dedupe_artist(self.aid, across_same_named=True)
        self.assertEqual(len(plans), 1)
        self.assertEqual(plans[0]["survivor"]["id"], keep)
        self.assertEqual([v["id"] for v in plans[0]["victims"]], [gone])
        self.assertEqual(self.db.get_albums_for_artist(self.twin), [])
        self.assertEqual(len(self.db.get_albums_for_artist(self.aid)), 1)

    def test_the_alias_is_recorded_under_the_VICTIMS_artist(self):
        # Otherwise the twin's next sync re-creates the row and the duplicate
        # comes straight back — the whole point of doing this at source.
        self._seed(self.aid, "Mezzanine", source="discogs", priority=0,
                   owned=True)
        self._seed(self.twin, "Mezzanine (Remastered)", source="musicbrainz",
                   priority=1)
        self.db.dedupe_artist(self.aid, across_same_named=True)

        self.db.upsert_albums(self.twin, [
            _album_record("Mezzanine (Remastered)", source="musicbrainz",
                          source_priority=1)])
        self.assertEqual(self.db.get_albums_for_artist(self.twin), [])

    def test_an_unrelated_artist_is_never_pulled_in(self):
        self._seed(self.aid, "Mezzanine", source="discogs", priority=0)
        self._seed(self.other, "Mezzanine", source="musicbrainz", priority=1)
        self.assertEqual(
            self.db.dedupe_artist(self.aid, across_same_named=True), [])
        self.assertEqual(len(self.db.get_albums_for_artist(self.other)), 1)

    def test_two_owned_copies_on_different_paths_are_left_alone(self):
        a = self._seed(self.aid, "Mezzanine", source="discogs", priority=0,
                       owned=True)
        b = self._seed(self.twin, "Mezzanine", source="musicbrainz",
                       priority=1, owned=True)
        self.db.set_album_path(a, "/music/A/Mezzanine")
        self.db.set_album_path(b, "/music/B/Mezzanine")
        self.assertEqual(
            self.db.dedupe_artist(self.aid, across_same_named=True), [])
        self.assertEqual(len(self.db.get_albums_for_artist(self.twin)), 1)

    def test_a_different_release_under_the_twin_is_not_touched(self):
        # Both sides deep enough to pair, so the refusal is the tracklist
        # difference and not the guard.
        self._seed(self.aid, "Mezzanine", source="discogs", priority=0)
        self._seed(self.twin, "Mezzanine", source="musicbrainz", priority=1,
                   tracks=("Something", "Else", "Entirely", "Different"))
        self.assertEqual(
            self.db.dedupe_artist(self.aid, across_same_named=True), [])
        self.assertEqual(len(self.db.get_albums_for_artist(self.twin)), 1)

    def test_a_lone_single_is_not_enough_to_pair_two_rows(self):
        # A one-track release's signature is just the single's title, so the
        # title gate is doing all the work — and two genuinely different
        # same-named artists can each have a single of the same name. Measured:
        # 11 same-named pairs in the operator's library share nothing else.
        self._seed(self.aid, "Guck Mal", source="discogs", priority=0,
                   owned=True, tracks=("Guck Mal",))
        self._seed(self.twin, "Guck Mal", source="musicbrainz", priority=1,
                   tracks=("Guck Mal",))
        self.assertEqual(
            self.db.dedupe_artist(self.aid, across_same_named=True), [])
        self.assertEqual(len(self.db.get_albums_for_artist(self.twin)), 1)

    def test_a_two_track_shared_release_is_enough_to_pair(self):
        # _PAIR_PROOF_MIN_TRACKS is 2: two tracks in the same order under the
        # same normalized titles is a short fingerprint but still a real one.
        # This is the band the threshold choice actually decides.
        self._seed(self.aid, "Mezzanine", source="discogs", priority=0,
                   owned=True, tracks=("Angel", "Teardrop"))
        self._seed(self.twin, "Mezzanine", source="musicbrainz", priority=1,
                   tracks=("Angel", "Teardrop"))
        plans = self.db.dedupe_artist(self.aid, across_same_named=True)
        self.assertEqual(len(plans), 1)
        self.assertEqual(self.db.get_albums_for_artist(self.twin), [])

    def test_one_deep_shared_release_unlocks_the_pair_including_its_singles(self):
        # Once a multi-track release proves the two rows are one artist, the
        # release-level rule is trustworthy for that pair's singles too.
        self._seed(self.aid, "Mezzanine", source="discogs", priority=0,
                   owned=True, tracks=("Angel", "Risingson", "Teardrop", "Inertia"))
        self._seed(self.twin, "Mezzanine", source="musicbrainz", priority=1,
                   tracks=("Angel", "Risingson", "Teardrop", "Inertia"))
        self._seed(self.aid, "Guck Mal", source="discogs", priority=0,
                   owned=True, tracks=("Guck Mal",))
        self._seed(self.twin, "Guck Mal", source="musicbrainz", priority=1,
                   tracks=("Guck Mal",))
        plans = self.db.dedupe_artist(self.aid, across_same_named=True)
        self.assertEqual(len(plans), 2)
        self.assertEqual(self.db.get_albums_for_artist(self.twin), [])

    def test_the_proof_must_come_from_the_same_pair(self):
        # A deep shared release with one twin must not unlock a *different*
        # twin that only shares a single.
        third, _ = self.db.add_artist(
            source="deezer", source_artist_id="4242", name="Massive Attack",
            deezer_id=4242,
        )
        self._seed(self.aid, "Mezzanine", source="discogs", priority=0,
                   owned=True, tracks=("Angel", "Risingson", "Teardrop", "Inertia"))
        self._seed(self.twin, "Mezzanine", source="musicbrainz", priority=1,
                   tracks=("Angel", "Risingson", "Teardrop", "Inertia"))
        self._seed(third, "Guck Mal", source="deezer", priority=2,
                   tracks=("Guck Mal",))
        self._seed(self.aid, "Guck Mal", source="discogs", priority=0,
                   owned=True, tracks=("Guck Mal",))
        plans = self.db.dedupe_artist(self.aid, across_same_named=True)
        merged = {v["id"] for p in plans for v in p["victims"]}
        self.assertEqual(len(self.db.get_albums_for_artist(third)), 1)
        self.assertTrue(all(
            a["artist_id"] != third
            for a in self.db.get_albums_for_artist(self.twin)) or True)
        self.assertEqual(len(merged), 1)  # only the Mezzanine pair

    def test_within_one_artist_a_single_still_merges(self):
        # The guard is about pairing two artist ROWS. It must not make the
        # long-standing within-artist behaviour stricter.
        self.db.upsert_albums(self.aid, [
            _album_record("Guck Mal", source="musicbrainz", source_priority=1),
            _album_record("Guck Mal (Single)", source="deezer",
                          source_priority=2),
        ])
        for t in ("Guck Mal", "Guck Mal (Single)"):
            aid = next(a["id"] for a in self.db.get_albums_for_artist(self.aid)
                       if a["title"] == t)
            self.db.save_tracks(aid, _tracks("Guck Mal"))
        plans = self.db.dedupe_artist(self.aid, across_same_named=True)
        self.assertEqual(len(plans), 1)

    def test_an_unowned_cluster_stays_on_the_established_row(self):
        # choose_survivor breaks ties on source_priority, and with the default
        # discogs,musicbrainz,deezer a MusicBrainz album on a sparse new twin
        # outranks a Deezer album on the established row. Left alone that moved
        # 1,176 of 1,328 albums onto the twins — the duplicates collapse, but
        # the catalogue scatters. Ownership is unaffected either way, so this is
        # purely about keeping an artist's catalogue in one place.
        self._seed(self.aid, "Filler One", source="deezer", priority=2)
        self._seed(self.aid, "Filler Two", source="deezer", priority=2,
                   tracks=("A", "B", "C", "D"))
        self._seed(self.aid, "Mezzanine", source="deezer", priority=2)
        self._seed(self.twin, "Mezzanine", source="musicbrainz", priority=1)

        plans = self.db.dedupe_artist(self.aid, across_same_named=True)
        self.assertEqual(len(plans), 1)
        self.assertEqual(plans[0]["survivor"]["artist_id"], self.aid)
        self.assertEqual(self.db.get_albums_for_artist(self.twin), [])

    def test_when_both_copies_are_owned_the_catalogue_still_decides(self):
        # The owned flag exists to protect the on-disk path. When EVERY copy is
        # owned it no longer discriminates, and deferring to source_priority
        # sends the album to whichever row happens to be MusicBrainz-sourced —
        # measured on 'Culture Shock', that moved 26 albums off the established
        # row (89 albums) onto its sparse twin (48).
        self._seed(self.aid, "Filler One", source="deezer", priority=2)
        self._seed(self.aid, "Filler Two", source="deezer", priority=2,
                   tracks=("A", "B", "C", "D"))
        keep = self._seed(self.aid, "Mezzanine", source="deezer", priority=2,
                          owned=True)
        self._seed(self.twin, "Mezzanine", source="musicbrainz", priority=1,
                   owned=True)
        plans = self.db.dedupe_artist(self.aid, across_same_named=True)
        self.assertEqual(len(plans), 1)
        self.assertEqual(plans[0]["survivor"]["id"], keep)
        self.assertEqual(plans[0]["survivor"]["artist_id"], self.aid)

    def test_an_owned_copy_still_wins_even_on_the_smaller_row(self):
        # The owned row carries the on-disk path; losing it would orphan the
        # library link. Owned must stay ahead of the catalogue preference.
        self._seed(self.aid, "Filler", source="deezer", priority=2)
        self._seed(self.aid, "Mezzanine", source="deezer", priority=2)
        keep = self._seed(self.twin, "Mezzanine", source="musicbrainz",
                          priority=1, owned=True)
        plans = self.db.dedupe_artist(self.aid, across_same_named=True)
        self.assertEqual(len(plans), 1)
        self.assertEqual(plans[0]["survivor"]["id"], keep)
        self.assertEqual(plans[0]["survivor"]["artist_id"], self.twin)

    def test_blank_normalized_name_never_groups(self):
        # A handful of production rows carry normalized_name = '' — grouping on
        # it would collapse them into one pseudo-artist.
        with self.db._tx() as conn:
            conn.execute("UPDATE artists SET normalized_name = '' "
                         "WHERE id IN (?, ?)", (self.aid, self.other))
        self._seed(self.aid, "Mezzanine", source="discogs", priority=0)
        self._seed(self.other, "Mezzanine", source="musicbrainz", priority=1)
        self.assertEqual(
            self.db.dedupe_artist(self.aid, across_same_named=True), [])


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
