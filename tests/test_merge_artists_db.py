"""Real-sqlite tests for the artist-merge path.

Covers db.duplicate_artist_candidates (which groups are offered) and
db.merge_artists (the transaction itself), including the parts that regress
silently: the album_aliases re-home, the m021 album_search triggers, and the
unique cross-ref index ordering.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

import artistmerge
from db import Database


def _album(title, *, source="musicbrainz", source_priority=1, **kw):
    rec = {
        "title": title,
        "year": 2000,
        "thumb": None,
        "release_type": "Album",
        "source": source,
        "source_priority": source_priority,
        "discogs_master_id": None,
        "mb_release_group_id": None,
        "deezer_album_id": None,
    }
    rec.update(kw)
    return rec


class _MergeFixture(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db = Database(str(Path(self._tmp.name) / "test.db"))
        self.db.init()
        # Two rows for one real artist, the Culture Shock shape: a Deezer-
        # anchored row holding the catalogue with a wrong mb_id, and an
        # MB-anchored twin holding the correct one.
        self.survivor, _ = self.db.add_artist(
            source="deezer", source_artist_id="410770", name="Culture Shock",
            deezer_id=410770, discogs_id=57105, mb_id="punk-uuid",
        )
        self.victim, _ = self.db.add_artist(
            source="musicbrainz", source_artist_id="dnb-uuid",
            name="Culture Shock", mb_id="dnb-uuid",
        )

    def tearDown(self):
        self.db.close()
        self._tmp.cleanup()

    def _titles(self, artist_id):
        return sorted(
            a["title"] for a in self.db.get_albums_for_artist(artist_id)
        )

    def _album_id(self, artist_id, title):
        return next(a["id"] for a in self.db.get_albums_for_artist(artist_id)
                    if a["title"] == title)


class DuplicateCandidatesTest(_MergeFixture):
    def _tracks(self, artist_id, title, names):
        album_id = self._album_id(artist_id, title)
        self.db.save_tracks(album_id, [
            {"medium_number": 1, "position": i + 1, "title": t}
            for i, t in enumerate(names)
        ])

    def test_agreeing_tracklists_are_contamination(self):
        self.db.upsert_albums(self.survivor, [_album("Sequence")])
        self.db.upsert_albums(self.victim, [_album("Sequence")])
        for aid in (self.survivor, self.victim):
            self._tracks(aid, "Sequence", ["One", "Two", "Three", "Four"])
        cands = self.db.duplicate_artist_candidates()
        self.assertEqual(len(cands), 1)
        self.assertEqual(cands[0]["bucket"], "contaminated")
        self.assertEqual(cands[0]["shared_titles"], ["sequence"])
        self.assertEqual(cands[0]["confirmed_releases"], 1)
        self.assertEqual(cands[0]["default_survivor"], self.survivor)

    def test_a_colliding_title_with_different_tracks_is_distinct(self):
        # The case the shipped rule could not see: two artists share a name AND
        # a record title. Reading the collision alone made this "likely one
        # artist" and put a pre-ticked merge two clicks away.
        self.db.upsert_albums(self.survivor, [_album("Sequence")])
        self.db.upsert_albums(self.victim, [_album("Sequence")])
        self._tracks(self.survivor, "Sequence", ["One", "Two", "Three"])
        self._tracks(self.victim, "Sequence", ["Alpha", "Beta", "Gamma"])
        cands = self.db.duplicate_artist_candidates()
        self.assertEqual(cands[0]["bucket"], "distinct")
        self.assertEqual(cands[0]["shared_titles"], ["sequence"])
        self.assertEqual(cands[0]["confirmed_releases"], 0)

    def test_many_one_track_singles_agreeing_is_contamination(self):
        # Videoclub. Nine one-track singles matching track for track; the
        # per-pair MIN_TRACKS rule discarded every one and the group read as
        # "no overlap at all".
        for i in range(3):
            self.db.upsert_albums(self.survivor, [_album(f"Single {i}")])
            self.db.upsert_albums(self.victim, [_album(f"Single {i}")])
            for aid in (self.survivor, self.victim):
                self._tracks(aid, f"Single {i}", [f"Single {i}"])
        cands = self.db.duplicate_artist_candidates()
        self.assertEqual(cands[0]["bucket"], "contaminated")
        self.assertEqual(cands[0]["confirmed_releases"], 3)

    def test_one_agreeing_single_is_not_enough(self):
        self.db.upsert_albums(self.survivor, [_album("Sequence")])
        self.db.upsert_albums(self.victim, [_album("Sequence")])
        for aid in (self.survivor, self.victim):
            self._tracks(aid, "Sequence", ["Sequence"])
        cands = self.db.duplicate_artist_candidates()
        self.assertEqual(cands[0]["bucket"], "distinct")

    def test_a_collision_with_no_tracklists_is_not_confirmed(self):
        # Nothing was fetched, so nothing is known. Absence of evidence must
        # not read as agreement.
        self.db.upsert_albums(self.survivor, [_album("Sequence")])
        self.db.upsert_albums(self.victim, [_album("Sequence")])
        cands = self.db.duplicate_artist_candidates()
        self.assertEqual(cands[0]["bucket"], "distinct")
        self.assertEqual(cands[0]["confirmed_releases"], 0)

    def test_no_overlap_is_undetermined(self):
        # Where a genuine duplicate lives: two rows for one artist divide a
        # catalogue rather than duplicate it.
        self.db.upsert_albums(self.survivor, [_album("Sequence")])
        self.db.upsert_albums(self.victim, [_album("Something Else")])
        cands = self.db.duplicate_artist_candidates()
        self.assertEqual(cands[0]["bucket"], "undetermined")
        self.assertEqual(cands[0]["shared_titles"], [])

    def test_unique_names_are_not_offered(self):
        self.db.add_artist(source="musicbrainz", source_artist_id="solo-uuid",
                           name="Nobody Else", mb_id="solo-uuid")
        names = {c["name"] for c in self.db.duplicate_artist_candidates()}
        self.assertNotIn("Nobody Else", names)

    def test_album_and_owned_counts_are_reported(self):
        self.db.upsert_albums(self.survivor, [_album("A"), _album("B")])
        self.db.set_owned(self._album_id(self.survivor, "A"), True)
        self.db.upsert_albums(self.victim, [_album("A")])
        rows = {r["id"]: r
                for r in self.db.duplicate_artist_candidates()[0]["rows"]}
        self.assertEqual(rows[self.survivor]["album_count"], 2)
        self.assertEqual(rows[self.survivor]["owned_count"], 1)
        self.assertEqual(rows[self.victim]["owned_count"], 0)

    def test_shared_titles_do_not_leak_between_name_groups(self):
        # Two unrelated same-name groups. Only the Culture Shock pair really
        # overlaps; the Foo Bar pair merely has ONE member holding a title that
        # happens to match. Counting titles across the whole collided set would
        # report "sequence" as shared for Foo Bar too, and bucket it "likely".
        b1, _ = self.db.add_artist(source="musicbrainz", source_artist_id="b1",
                                   name="Foo Bar", mb_id="b1")
        b2, _ = self.db.add_artist(source="musicbrainz", source_artist_id="b2",
                                   name="Foo Bar", mb_id="b2")
        self.db.upsert_albums(self.survivor, [_album("Sequence")])
        self.db.upsert_albums(self.victim, [_album("Sequence")])
        self.db.upsert_albums(b1, [_album("Sequence")])
        self.db.upsert_albums(b2, [_album("Totally Different")])
        by_name = {c["name"]: c for c in self.db.duplicate_artist_candidates()}
        self.assertEqual(by_name["Culture Shock"]["shared_titles"], ["sequence"])
        self.assertEqual(by_name["Foo Bar"]["shared_titles"], [])
        self.assertEqual(by_name["Foo Bar"]["bucket"], "undetermined")


class MergeArtistsAlbumsTest(_MergeFixture):
    def test_non_colliding_albums_move(self):
        self.db.upsert_albums(self.survivor, [_album("Sequence")])
        self.db.upsert_albums(self.victim, [_album("The Vega EP")])
        self.db.merge_artists(self.survivor, [self.victim])
        self.assertEqual(self._titles(self.survivor),
                         ["Sequence", "The Vega EP"])
        self.assertIsNone(self.db.get_artist(self.victim))

    def test_dry_run_changes_nothing(self):
        self.db.upsert_albums(self.survivor, [_album("Sequence")])
        self.db.upsert_albums(self.victim, [_album("The Vega EP")])
        plan = self.db.merge_artists(
            self.survivor, [self.victim], dry_run=True)
        self.assertEqual(len(plan["moves"]), 1)
        self.assertIsNotNone(self.db.get_artist(self.victim))
        self.assertEqual(self._titles(self.survivor), ["Sequence"])

    def test_colliding_album_collapses_and_absorbs_owned(self):
        self.db.upsert_albums(self.survivor, [_album("Sequence")])
        self.db.upsert_albums(
            self.victim, [_album("Sequence", deezer_album_id=42)])
        self.db.set_owned(self._album_id(self.victim, "Sequence"), True)
        self.db.merge_artists(self.survivor, [self.victim])
        albums = self.db.get_albums_for_artist(self.survivor)
        self.assertEqual(len(albums), 1)
        self.assertTrue(albums[0]["owned"])
        self.assertEqual(albums[0]["deezer_album_id"], 42)

    def test_alias_is_rehomed_and_survives_victim_deletion(self):
        # The alias _merge_album_group writes lands under the VICTIM's
        # artist_id. If it is not re-homed it cascades away with the victim and
        # the next sync re-creates the album the merge just collapsed.
        self.db.upsert_albums(self.survivor, [_album("Sequence")])
        self.db.upsert_albums(self.victim, [_album("Sequence")])
        self.db.merge_artists(self.survivor, [self.victim])
        with self.db._ro() as conn:
            rows = conn.execute(
                "SELECT artist_id, normalized_title FROM album_aliases"
            ).fetchall()
        self.assertTrue(rows)
        self.assertTrue(all(r["artist_id"] == self.survivor for r in rows))

    def test_moved_albums_are_searchable_under_the_survivor(self):
        # m021's album_search_au trigger fires on UPDATE OF artist_id. If an
        # album is ever moved by delete+insert instead, this regresses silently.
        self.db.upsert_albums(self.victim, [_album("The Vega EP")])
        self.db.merge_artists(self.survivor, [self.victim])
        with self.db._ro() as conn:
            row = conn.execute(
                "SELECT artist_name FROM album_search WHERE title = ?",
                ("The Vega EP",),
            ).fetchone()
        self.assertIsNotNone(row)
        self.assertEqual(row["artist_name"], "Culture Shock")

    def test_similar_edges_move_when_the_survivor_has_none(self):
        # replace_artist_similar ranks by list position; no "rank" key.
        self.db.replace_artist_similar(
            self.victim, [{"name": "Sub Focus", "mbid": None}])
        self.db.merge_artists(self.survivor, [self.victim])
        with self.db._ro() as conn:
            names = [r["neighbor_name"] for r in conn.execute(
                "SELECT neighbor_name FROM artist_similar WHERE artist_id = ?",
                (self.survivor,),
            )]
        self.assertEqual(names, ["Sub Focus"])

    def test_a_blank_marker_row_does_not_block_adopting_edges(self):
        # replace_artist_similar([]) records "fetched, sources had nothing" as
        # a single blank-named marker row. That is not an edge, and must not
        # make the survivor look like it already has neighbours.
        self.db.replace_artist_similar(self.survivor, [])
        self.db.replace_artist_similar(
            self.victim, [{"name": "Sub Focus", "mbid": None}])
        self.db.merge_artists(self.survivor, [self.victim])
        with self.db._ro() as conn:
            names = [r["neighbor_name"] for r in conn.execute(
                "SELECT neighbor_name FROM artist_similar"
                " WHERE artist_id = ? AND neighbor_name != ''",
                (self.survivor,),
            )]
        self.assertEqual(names, ["Sub Focus"])

    def test_two_victims_colliding_on_one_survivor_album_keep_owned(self):
        # Both victims hold "Run"; only the first is owned. The two collisions
        # target the SAME survivor album, so they must be merged in one call —
        # two calls would hand the second a pre-merge snapshot and clobber the
        # owned flag the first one set.
        third, _ = self.db.add_artist(
            source="musicbrainz", source_artist_id="third-uuid",
            name="Culture Shock", mb_id="third-uuid")
        self.db.upsert_albums(self.survivor, [_album("Run")])
        self.db.upsert_albums(self.victim, [_album("Run")])
        self.db.upsert_albums(third, [_album("Run")])
        self.db.set_owned(self._album_id(self.victim, "Run"), True)
        self.db.merge_artists(self.survivor, [self.victim, third])
        albums = self.db.get_albums_for_artist(self.survivor)
        self.assertEqual(len(albums), 1)
        self.assertTrue(albums[0]["owned"])

    def test_survivor_in_victims_is_refused(self):
        with self.assertRaises(ValueError):
            self.db.merge_artists(self.survivor, [self.survivor])

    def test_unknown_artist_is_refused(self):
        with self.assertRaises(ValueError):
            self.db.merge_artists(self.survivor, [999999])

    def test_alias_pointing_at_a_victim_album_does_not_destroy_it(self):
        # dedupe_artist writes exactly this shape: the shared release stayed on
        # the twin, and the alias under the survivor redirects to it. Merging
        # must not make that album its own collision target.
        self.db.upsert_albums(self.victim, [_album("Sequence")])
        album_id = self._album_id(self.victim, "Sequence")
        self.db.set_owned(album_id, True)
        with self.db._tx() as conn:
            conn.execute(
                "INSERT INTO album_aliases"
                " (artist_id, normalized_title, album_id, created_at)"
                " VALUES (?, 'sequence', ?, '2026-01-01T00:00:00+00:00')",
                (self.survivor, album_id),
            )
        self.db.merge_artists(self.survivor, [self.victim])
        albums = self.db.get_albums_for_artist(self.survivor)
        self.assertEqual([a["title"] for a in albums], ["Sequence"])
        self.assertTrue(albums[0]["owned"])

    def test_alias_pointing_outside_the_merge_set_is_ignored(self):
        third, _ = self.db.add_artist(
            source="musicbrainz", source_artist_id="third-uuid",
            name="Unrelated", mb_id="third-uuid")
        self.db.upsert_albums(third, [_album("Sequence")])
        outside_id = self._album_id(third, "Sequence")
        self.db.upsert_albums(self.victim, [_album("Sequence")])
        with self.db._tx() as conn:
            conn.execute(
                "INSERT INTO album_aliases"
                " (artist_id, normalized_title, album_id, created_at)"
                " VALUES (?, 'sequence', ?, '2026-01-01T00:00:00+00:00')",
                (self.survivor, outside_id),
            )
        self.db.merge_artists(self.survivor, [self.victim])
        self.assertEqual(
            [a["title"] for a in self.db.get_albums_for_artist(self.survivor)],
            ["Sequence"])

    def test_rehomed_victim_alias_never_shadows_a_real_album(self):
        self.db.upsert_albums(self.survivor, [_album("Sequence")])
        self.db.upsert_albums(self.victim, [_album("Other")])
        other_id = self._album_id(self.victim, "Other")
        with self.db._tx() as conn:
            conn.execute(
                "INSERT INTO album_aliases"
                " (artist_id, normalized_title, album_id, created_at)"
                " VALUES (?, 'sequence', ?, '2026-01-01T00:00:00+00:00')",
                (self.victim, other_id),
            )
        self.db.merge_artists(self.survivor, [self.victim])
        with self.db._ro() as conn:
            rows = conn.execute(
                "SELECT normalized_title FROM album_aliases WHERE artist_id = ?",
                (self.survivor,),
            ).fetchall()
        self.assertNotIn("sequence", [r["normalized_title"] for r in rows])

    def test_a_redundant_alias_pointing_at_its_own_album_is_kept(self):
        # The alias _merge_album_group writes for a same-title collision points
        # AT the album that owns the title. It is redundant, not dangerous, and
        # the shadow prune must not take it — only aliases pointing elsewhere.
        self.db.upsert_albums(self.survivor, [_album("Sequence")])
        self.db.upsert_albums(self.victim, [_album("Sequence")])
        self.db.merge_artists(self.survivor, [self.victim])
        survivor_album = self.db.get_albums_for_artist(self.survivor)[0]["id"]
        with self.db._ro() as conn:
            rows = conn.execute(
                "SELECT normalized_title, album_id FROM album_aliases"
                " WHERE artist_id = ?", (self.survivor,),
            ).fetchall()
        self.assertEqual([(r["normalized_title"], r["album_id"]) for r in rows],
                         [("sequence", survivor_album)])

    def test_rehomed_alias_pointing_at_a_third_artists_album_is_dropped(self):
        # dedupe_artist merges albums across same-named twins and writes the
        # alias under the VICTIM's artist_id, so a victim can carry a redirect
        # onto an album a third row owns. Re-homing that blind hands the
        # survivor a redirect it cannot resolve, and the cost is not cosmetic:
        # upsert_albums folds the survivor's next sync of that title into the
        # third artist's album and never creates it under the survivor, so the
        # merged artist silently loses the release for good.
        third, _ = self.db.add_artist(
            source="discogs", source_artist_id="third", name="Culture Shock",
            discogs_id=999)
        self.db.upsert_albums(third, [_album("Attitude")])
        third_album = self._album_id(third, "Attitude")
        self.db.upsert_albums(self.survivor, [_album("Sequence")])
        with self.db._tx() as conn:
            conn.execute(
                "INSERT INTO album_aliases"
                " (artist_id, normalized_title, album_id, created_at)"
                " VALUES (?, 'attitude', ?, '2026-01-01T00:00:00+00:00')",
                (self.victim, third_album),
            )
        self.db.merge_artists(self.survivor, [self.victim])
        with self.db._ro() as conn:
            rows = [r["normalized_title"] for r in conn.execute(
                "SELECT normalized_title FROM album_aliases WHERE artist_id = ?",
                (self.survivor,))]
        self.assertNotIn("attitude", rows)
        # ...and the proof of why: the release now lands under the survivor
        # instead of being folded into the third artist's row.
        self.db.upsert_albums(
            self.survivor, [_album("Attitude", mb_release_group_id="rg-att")])
        self.assertIn("Attitude", self._titles(self.survivor))
        with self.db._ro() as conn:
            untouched = conn.execute(
                "SELECT artist_id, mb_release_group_id FROM albums WHERE id = ?",
                (third_album,)).fetchone()
        self.assertEqual(untouched["artist_id"], third)
        self.assertIsNone(untouched["mb_release_group_id"])

    def test_survivor_with_no_albums_absorbs_the_whole_catalogue(self):
        # Only reachable since the card let the operator pick the survivor:
        # default_survivor always chose the row HOLDING the catalogue, so a
        # survivor with nothing of its own never reached this method. Every
        # album is a move, none is a collision, and the FTS rows have to be
        # reindexed under a name that previously owned no albums at all.
        self.db.upsert_albums(
            self.victim, [_album("Sequence"), _album("Attitude")])
        self.assertEqual(self.db.get_albums_for_artist(self.survivor), [])
        plan = self.db.merge_artists(self.survivor, [self.victim])
        self.assertEqual(plan["collisions"], [])
        self.assertEqual(len(plan["moves"]), 2)
        self.assertEqual(self._titles(self.survivor), ["Attitude", "Sequence"])
        with self.db._ro() as conn:
            names = {r["artist_name"] for r in conn.execute(
                "SELECT artist_name FROM album_search")}
        self.assertEqual(names, {"Culture Shock"})
        self.assertIsNone(self.db.get_artist(self.victim))

    def test_album_appearing_after_planning_aborts_the_merge(self):
        # Simulates the gap between the read and the write lock by dropping an
        # album from the plan the same way a late INSERT would.
        import unittest.mock
        self.db.upsert_albums(self.victim, [_album("A"), _album("B")])
        real = artistmerge.build_plan

        def drop_one(*args, **kwargs):
            plan = real(*args, **kwargs)
            plan["moves"] = plan["moves"][:1]
            return plan

        with unittest.mock.patch.object(artistmerge, "build_plan", drop_one):
            with self.assertRaises(RuntimeError):
                self.db.merge_artists(self.survivor, [self.victim])
        self.assertIsNotNone(self.db.get_artist(self.victim))
        self.assertEqual(len(self.db.get_albums_for_artist(self.victim)), 2)


class MergeArtistsIdentityTest(_MergeFixture):
    def test_survivor_ids_are_kept_by_default(self):
        self.db.merge_artists(self.survivor, [self.victim])
        row = self.db.get_artist(self.survivor)
        self.assertEqual(row["mb_id"], "punk-uuid")
        self.assertEqual(row["deezer_id"], 410770)

    def test_victims_mb_id_can_be_adopted(self):
        # The Culture Shock repair: the surviving row keeps its catalogue and
        # its Deezer anchor but takes the correct MBID off the twin. Only
        # possible because the victim row is deleted before this is written —
        # idx_artists_mb_id is UNIQUE.
        self.db.merge_artists(
            self.survivor, [self.victim], keep_ids={"mb_id": "dnb-uuid"})
        row = self.db.get_artist(self.survivor)
        self.assertEqual(row["mb_id"], "dnb-uuid")
        self.assertEqual(row["deezer_id"], 410770)
        # Deezer-anchored, so the anchor is untouched by an mb_id change.
        self.assertEqual(row["source"], "deezer")
        self.assertEqual(row["source_artist_id"], "410770")

    def test_an_adopted_id_brings_its_origin_with_it(self):
        # The Culture Shock repair again, this time watching the provenance.
        # keep_ids exists BECAUSE the survivor's mb_id is a guess, so leaving
        # the origin behind labels the correct id a guess and the discarded
        # guess nothing — on /ui/duplicate-artists, which renders exactly
        # this column to tell the operator which id not to keep.
        db = self.db
        with db._tx() as conn:
            conn.execute(
                "UPDATE artists SET mb_id_origin = 'name' WHERE id = ?",
                (self.survivor,))
            conn.execute(
                "UPDATE artists SET mb_id_origin = 'supplied' WHERE id = ?",
                (self.victim,))
        db.merge_artists(
            self.survivor, [self.victim], keep_ids={"mb_id": "dnb-uuid"})
        row = db.get_artist(self.survivor)
        self.assertEqual(row["mb_id"], "dnb-uuid")
        self.assertEqual(row["mb_id_origin"], "supplied")

    def test_an_unchanged_id_keeps_the_origin_it_had(self):
        # Nothing was replaced, so nothing is relabelled — the same rule
        # set_artist_cross_refs applies to a column it skipped.
        with self.db._tx() as conn:
            conn.execute(
                "UPDATE artists SET mb_id_origin = 'name',"
                " deezer_id_origin = 'overlap' WHERE id = ?",
                (self.survivor,))
        self.db.merge_artists(self.survivor, [self.victim])
        row = self.db.get_artist(self.survivor)
        self.assertEqual(row["mb_id"], "punk-uuid")
        self.assertEqual(row["mb_id_origin"], "name")
        self.assertEqual(row["deezer_id_origin"], "overlap")

    def test_mb_anchored_survivor_moves_its_source_artist_id(self):
        a, _ = self.db.add_artist(source="musicbrainz", source_artist_id="old",
                                  name="Twin Test", mb_id="old")
        b, _ = self.db.add_artist(source="musicbrainz", source_artist_id="new",
                                  name="Twin Test", mb_id="new")
        self.db.merge_artists(a, [b], keep_ids={"mb_id": "new"})
        row = self.db.get_artist(a)
        self.assertEqual(row["mb_id"], "new")
        self.assertEqual(row["source_artist_id"], "new")

    def test_keep_id_owned_by_a_third_artist_is_refused(self):
        third, _ = self.db.add_artist(
            source="musicbrainz", source_artist_id="other-uuid",
            name="Someone Else", mb_id="other-uuid")
        with self.assertRaises(ValueError) as ctx:
            self.db.merge_artists(
                self.survivor, [self.victim],
                keep_ids={"mb_id": "other-uuid"})
        self.assertIn(str(third), str(ctx.exception))
        # Nothing written: the victim is still there.
        self.assertIsNotNone(self.db.get_artist(self.victim))

    def test_unknown_keep_ids_column_is_refused(self):
        with self.assertRaises(ValueError):
            self.db.merge_artists(
                self.survivor, [self.victim], keep_ids={"name": "x"})

    def test_none_keep_id_is_refused(self):
        # build_plan treats an explicit None as "clear this id", but
        # merge_artists never exposes that: omitting the key already means
        # "keep the survivor's value", so a None can only be a caller mistake.
        with self.assertRaises(ValueError):
            self.db.merge_artists(
                self.survivor, [self.victim], keep_ids={"mb_id": None})
        # Nothing written: the victim is still there.
        self.assertIsNotNone(self.db.get_artist(self.victim))

    def test_monitor_mode_takes_the_most_permissive(self):
        self.db.set_monitor_mode(self.survivor, "none")
        self.db.set_monitor_mode(self.victim, "all")
        self.db.merge_artists(self.survivor, [self.victim])
        self.assertEqual(
            self.db.get_artist(self.survivor)["monitor_mode"], "all")

    def test_metadata_gaps_are_filled_from_the_victim(self):
        with self.db._tx() as conn:
            conn.execute(
                "UPDATE artists SET profile = ?, thumb = ? WHERE id = ?",
                ("A drum & bass producer.", "thumb.jpg", self.victim),
            )
        self.db.merge_artists(self.survivor, [self.victim])
        row = self.db.get_artist(self.survivor)
        self.assertEqual(row["profile"], "A drum & bass producer.")
        self.assertEqual(row["thumb"], "thumb.jpg")

    def test_survivor_metadata_is_not_overwritten(self):
        with self.db._tx() as conn:
            conn.execute("UPDATE artists SET profile = ? WHERE id = ?",
                         ("Kept.", self.survivor))
            conn.execute("UPDATE artists SET profile = ? WHERE id = ?",
                         ("Dropped.", self.victim))
        self.db.merge_artists(self.survivor, [self.victim])
        self.assertEqual(self.db.get_artist(self.survivor)["profile"], "Kept.")

    def test_monitor_mode_backfill_when_victim_is_more_permissive(self):
        # The merged monitor_mode is 'all', so BOTH the survivor's original
        # album and the album that just moved off the victim must end up
        # monitored=1 — not just the artists row.
        self.db.set_monitor_mode(self.survivor, "none")
        self.db.upsert_albums(self.survivor, [_album("SurvivorAlbum")])
        self.db.set_monitor_mode(self.victim, "all")
        self.db.upsert_albums(self.victim, [_album("VictimAlbum")])
        self.db.merge_artists(self.survivor, [self.victim])
        albums = {a["title"]: a
                  for a in self.db.get_albums_for_artist(self.survivor)}
        self.assertEqual(albums["SurvivorAlbum"]["monitored"], 1)
        self.assertEqual(albums["VictimAlbum"]["monitored"], 1)

    def test_monitor_mode_backfill_when_survivor_is_more_permissive(self):
        # The merged mode ('all') is unchanged from the survivor's own, but
        # the moved album still arrives carrying the victim's monitored=0 —
        # the backfill must run even when the mode itself didn't change.
        self.db.set_monitor_mode(self.survivor, "all")
        self.db.upsert_albums(self.survivor, [_album("SurvivorAlbum")])
        self.db.set_monitor_mode(self.victim, "none")
        self.db.upsert_albums(self.victim, [_album("VictimAlbum")])
        self.db.merge_artists(self.survivor, [self.victim])
        albums = {a["title"]: a
                  for a in self.db.get_albums_for_artist(self.survivor)}
        self.assertEqual(albums["SurvivorAlbum"]["monitored"], 1)
        self.assertEqual(albums["VictimAlbum"]["monitored"], 1)

    def test_monitor_override_album_is_left_alone_by_the_backfill(self):
        # monitor_override=1 marks an album whose monitored state was set
        # deliberately (set_owned); a merge's mode backfill must respect that
        # the same way set_monitor_mode itself does.
        self.db.set_monitor_mode(self.survivor, "all")
        self.db.upsert_albums(self.survivor, [_album("OwnedAlbum")])
        album_id = self._album_id(self.survivor, "OwnedAlbum")
        self.db.set_owned(album_id, True)  # monitor_override=1, monitored=0
        self.db.set_monitor_mode(self.victim, "all")
        self.db.merge_artists(self.survivor, [self.victim])
        row = next(a for a in self.db.get_albums_for_artist(self.survivor)
                   if a["id"] == album_id)
        self.assertEqual(row["monitor_override"], 1)
        self.assertEqual(row["monitored"], 0)

    def test_source_artist_id_owned_by_a_third_artist_is_refused(self):
        # Migration 002 leaves exactly this shape behind: when two rows
        # collided on mb_id, it NULLs the cross-ref on the loser but leaves
        # that row's source_artist_id intact (migrations.py:208-234). Here
        # `third` is that MB-native leftover (source_artist_id='new',
        # mb_id=NULL), and `victim` is a differently-anchored row that still
        # carries mb_id='new' as a live cross-ref. Nobody's mb_id column
        # equals 'new' except the victim already in the merge set, so the
        # keep_ids ownership check upstream sees no conflict — but adopting
        # it would move the MB-anchored survivor's source_artist_id onto the
        # value `third` already holds, tripping
        # UNIQUE(source, source_artist_id).
        survivor, _ = self.db.add_artist(
            source="musicbrainz", source_artist_id="old",
            name="Twin Test", mb_id="old")
        victim, _ = self.db.add_artist(
            source="deezer", source_artist_id="99999",
            name="Twin Test", mb_id="new")
        third, _ = self.db.add_artist(
            source="musicbrainz", source_artist_id="new",
            name="Someone Else")
        with self.assertRaises(ValueError) as ctx:
            self.db.merge_artists(survivor, [victim], keep_ids={"mb_id": "new"})
        self.assertIn(str(third), str(ctx.exception))
        # Nothing written: the victim is still there and the survivor's
        # source_artist_id is unchanged.
        self.assertIsNotNone(self.db.get_artist(victim))
        self.assertEqual(
            self.db.get_artist(survivor)["source_artist_id"], "old")

    def test_source_artist_id_refusal_also_applies_to_dry_run(self):
        survivor, _ = self.db.add_artist(
            source="musicbrainz", source_artist_id="old",
            name="Twin Test", mb_id="old")
        victim, _ = self.db.add_artist(
            source="deezer", source_artist_id="99999",
            name="Twin Test", mb_id="new")
        self.db.add_artist(
            source="musicbrainz", source_artist_id="new",
            name="Someone Else")
        with self.assertRaises(ValueError):
            self.db.merge_artists(
                survivor, [victim], keep_ids={"mb_id": "new"}, dry_run=True)

    def test_bio_source_is_not_adopted_without_profile(self):
        # profile and bio_source describe the same fact and must come from
        # the same donor. The survivor already has a profile, so its own
        # bio_source (NULL here) must stand rather than picking up the
        # victim's.
        with self.db._tx() as conn:
            conn.execute("UPDATE artists SET profile = ? WHERE id = ?",
                         ("Kept bio.", self.survivor))
            conn.execute(
                "UPDATE artists SET bio_source = ? WHERE id = ?",
                ("discogs", self.victim))
        self.db.merge_artists(self.survivor, [self.victim])
        row = self.db.get_artist(self.survivor)
        self.assertEqual(row["profile"], "Kept bio.")
        self.assertIsNone(row["bio_source"])

    def test_meta_synced_at_is_never_adopted(self):
        # Adopting a victim's freshness timestamp would make the merged
        # artist's still-missing metadata look freshly checked and skip the
        # refetch that would actually fill it in.
        with self.db._tx() as conn:
            conn.execute(
                "UPDATE artists SET meta_synced_at = ? WHERE id = ?",
                ("2099-01-01T00:00:00", self.victim))
        self.db.merge_artists(self.survivor, [self.victim])
        self.assertIsNone(self.db.get_artist(self.survivor)["meta_synced_at"])
