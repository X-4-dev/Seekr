"""The seams `run_scan` has to actually connect, driven from the outside.

Every other scan test injects its dependency below the seam: the resolution
tests hand `resolve_tag_id` a fake `SourceLookups` directly, and every
integration run passed `add_artists=False`. That combination is why a scan
whose artist resolution **never ran at all** sat behind 3,691 green tests and
a clean 578-album differential — production called `run_scan` without
`lookups`, `_one_dir` guarded resolution on `if lookups is not None`, and no
test ever started from the outside.

So these tests start where an operator does: "can a scan add an artist that is
not in the database", "does the tier that costs an upstream call ever fire",
"can two scans run at once". They inject a fake source REGISTRY — the thing
production really supplies — and let `run_scan` build everything else.
"""

from __future__ import annotations

import contextlib
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

import collectioninv
import collectionscan
import sourcelookup
from db import Database
from sources import SourceUnavailable

_MBID = "11111111-2222-3333-4444-555555555555"
_RG = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"


class _FakeClient:
    """One source client: a path -> body map, and a record of what was asked.

    `get_strict` is the method `sourcelookup` uses, and using it here is half
    the point — a client that only answered `get` would prove the adapter
    reached *a* method, not that it reached the one that can tell a 404 from
    an outage.
    """

    def __init__(self, bodies=None):
        self.bodies = bodies or {}
        self.calls: list = []
        self.fail = False

    def get_strict(self, path, params=None):
        self.calls.append(path)
        if self.fail:
            raise SourceUnavailable("nope")
        return self.bodies.get(path)

    # Only the Discogs client is ever asked this.
    def search_artists_strict(self, query, per_page=10):
        self.calls.append(f"search:{query}")
        if self.fail:
            raise SourceUnavailable("nope")
        return self.bodies.get(f"search:{query}", [])


class _FakeRegistry:
    def __init__(self, musicbrainz=None, deezer=None, discogs=None):
        self.musicbrainz = musicbrainz or _FakeClient()
        self.deezer = deezer or _FakeClient()
        self.discogs = discogs or _FakeClient()


class _FakeStorage:
    def __init__(self, tree=None):
        self.tree = tree or {}
        #: (reldir, with_track_signal) per inventory call. The scan reads every
        #: folder WITHOUT the signal and re-asks only for one it is adding an
        #: artist for, which is a property of the caller and invisible in the
        #: result — so it is asserted here or nowhere.
        self.signal_calls: list = []
        #: (reldir, with_track_tags) per call. Its OWN list, because the two
        #: flags gate two separate full parses of every audio file and a
        #: test watching only one cannot see the other being asked for by
        #: mistake.
        self.tag_calls: list = []
        self.raise_on_signal_reread = False

    def available(self):
        return True

    def list_artist_dirs(self):
        return sorted(self.tree)

    def inventory(self, artist_reldir, *, with_track_signal=True,
                  with_track_tags=False, known_signatures=None):
        self.signal_calls.append((artist_reldir, with_track_signal))
        self.tag_calls.append((artist_reldir, with_track_tags))
        if with_track_signal and self.raise_on_signal_reread:
            raise OSError("agent went away between the two reads")
        albums = []
        for title, kwargs in self.tree.get(artist_reldir, []):
            kwargs = dict(kwargs)
            albums.append(collectioninv.AlbumObservation(
                title=title,
                year=kwargs.pop("year", None),
                reldir=f"{artist_reldir}/{title}",
                signature=kwargs.pop("signature", (1, 10, 100)),
                **kwargs))
        return collectioninv.ArtistInventory(
            version=collectioninv.INVENTORY_VERSION,
            reldir=artist_reldir, name=artist_reldir, albums=albums)


def _mb_registry(artists):
    """A registry whose MusicBrainz answers /artist/<mbid> for each entry of
    `artists`: {mbid: (answer_id, [linked urls])}."""
    return _FakeRegistry(musicbrainz=_FakeClient({
        f"/artist/{asked}": {
            "id": answer, "name": "X",
            "relations": [{"url": {"resource": u}} for u in urls]}
        for asked, (answer, urls) in artists.items()}))


class _ScanTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self._tmp.cleanup)
        self.db = Database(str(Path(self._tmp.name) / "t.db"))
        self.db.init()

    def _artist(self, name, source_id="1", source="discogs", **extra):
        aid, _ = self.db.add_artist(
            source=source, source_artist_id=source_id, name=name, **extra)
        return aid

    def _album(self, artist_id, title, year=None, **extra):
        row = {"title": title, "year": year, "thumb": None,
               "release_type": "Album", "source": "discogs",
               "source_priority": 0, "discogs_master_id": None,
               "mb_release_group_id": None, "deezer_album_id": None}
        row.update(extra)
        self.db.upsert_albums(artist_id, [row])
        for a in self.db.get_albums_for_artist(artist_id):
            if a["title"] == title:
                return a["id"]
        raise AssertionError(f"album {title!r} was not created")


def _recording_add(db, added):
    """A stand-in for sync.add_and_sync_artist that really adds the row.

    The real one resolves cross-refs, runs an initial sync and consults the
    identity gate; none of that is what is under test here, and faking it
    whole would put the assertion back below the seam. This does the one thing
    the assertion is about — a row that was not in the database is.
    """
    def _add(sources, database, *, source, source_artist_id, name, **kw):
        added.append((source, source_artist_id, name, kw))
        artist_id, created = database.add_artist(
            source=source, source_artist_id=source_artist_id, name=name,
            discogs_id=kw.get("discogs_id"), mb_id=kw.get("mb_id"),
            deezer_id=kw.get("deezer_id"),
            monitor_mode=kw.get("monitor_mode", "all"),
            origins=kw.get("origins"))
        return {"status": "ok" if created else "exists",
                "artist_id": artist_id}
    return _add


class ArtistResolutionRunsTest(_ScanTestCase):
    """The test whose absence let §1.1 ship.

    It starts from the operator's claim — "the scan adds artists the library
    does not hold yet", which is on the page, in the API model and in the
    README — rather than from the resolver's own interface.
    """

    def test_a_scan_adds_an_artist_that_is_not_in_the_database(self):
        registry = _FakeRegistry(
            musicbrainz=_FakeClient({f"/artist/{_MBID}": {
                "id": _MBID, "name": "Aphex Twin"}}))
        added: list = []
        with patch("sync.add_and_sync_artist", _recording_add(self.db, added)):
            summary = collectionscan.run_scan(
                registry, self.db,
                _FakeStorage({"Aphex Twin": [
                    ("Selected Ambient Works", {"artist_ids": [_MBID]})]}),
                add_artists=True)

        self.assertEqual(summary["stats"].get("artists_added"), 1)
        self.assertEqual([n for _s, _i, n, _k in added], ["Aphex Twin"])
        rows = self.db.artists_by_normalized_name(
            collectionscan.normalize_title("Aphex Twin"))
        self.assertEqual([r["name"] for r in rows], ["Aphex Twin"])

    def test_the_upstream_lookup_actually_reaches_the_registry(self):
        """Not "an artist appeared" but "the source client was asked". The
        adapter is the seam that was missing, so its far side is the thing
        worth pinning."""
        mb = _FakeClient({f"/artist/{_MBID}": {"id": _MBID, "name": "Aphex Twin"}})
        with patch("sync.add_and_sync_artist", _recording_add(self.db, [])):
            collectionscan.run_scan(
                _FakeRegistry(musicbrainz=mb), self.db,
                _FakeStorage({"Aphex Twin": [
                    ("Selected Ambient Works", {"artist_ids": [_MBID]})]}),
                add_artists=True)
        self.assertEqual(mb.calls, [f"/artist/{_MBID}"])

    def test_add_artists_false_still_binds_a_folder_to_an_existing_row(self):
        """The identity ladder is not only for adds: a folder whose NAME does
        not name a row still resolves through its tags onto one that exists."""
        aid = self._artist("Aphex Twin", source="musicbrainz",
                           source_id=_MBID, mb_id=_MBID)
        alb = self._album(aid, "Selected Ambient Works", 1992)
        registry = _FakeRegistry(
            musicbrainz=_FakeClient({f"/artist/{_MBID}": {
                "id": _MBID, "name": "Aphex Twin"}}))
        collectionscan.run_scan(
            registry, self.db,
            _FakeStorage({"AFX": [
                ("Selected Ambient Works",
                 {"year": 1992, "artist_ids": [_MBID]})]}),
            add_artists=False)
        self.assertTrue(self.db.get_album(alb)["owned"])

    def test_the_fallback_report_is_filled_by_a_real_run(self):
        """`--diagnose`'s reason sink is only ever written by the resolver, so
        an unwired resolver makes it permanently empty."""
        registry = _FakeRegistry()      # every lookup answers "no such artist"
        summary = collectionscan.run_scan(
            registry, self.db,
            _FakeStorage({"Nobody": [("Album", {"artist_ids": ["not-an-id"]})]}),
            add_artists=False, diagnose=True)
        self.assertEqual(summary["fallback_total"], 1)
        _name, reasons = summary["fallback"][0]
        self.assertIn("not-an-id:unknown_format", reasons)

    def test_a_run_with_no_registry_says_so_in_the_summary(self):
        """`scan_dryrun` legitimately passes None. Everything else that does
        has silently disabled three tiers, so the run reports which it was."""
        summary = collectionscan.run_scan(
            None, self.db, _FakeStorage({}), add_artists=False)
        self.assertFalse(summary["lookups_available"])

    def test_a_run_with_a_registry_reports_lookups_available(self):
        summary = collectionscan.run_scan(
            _FakeRegistry(), self.db, _FakeStorage({}), add_artists=False)
        self.assertTrue(summary["lookups_available"])


class XrefTierWiringTest(_ScanTestCase):
    """Tier 3 builds its memo only `if lookups is not None`, so an unwired
    adapter switched the whole tier off along with resolution."""

    def test_the_bridge_fires_without_an_explicit_lookups_argument(self):
        aid = self._artist("Boards Of Canada")
        alb = self._album(aid, "Music Has The Right", 1998,
                          deezer_album_id=4242)
        mb = _FakeClient({f"/release-group/{_RG}": {
            "id": _RG, "title": "Music Has The Right To Children",
            "relations": [
                {"url": {"resource": "https://www.deezer.com/en/album/4242"}}],
        }})
        summary = collectionscan.run_scan(
            _FakeRegistry(musicbrainz=mb), self.db,
            _FakeStorage({"Boards Of Canada": [
                ("Geogaddi", {"year": 2002, "mb_release_group_ids": [_RG]})]}),
            add_artists=False)
        self.assertEqual(summary["stats"].get("albums_matched_via_xref_bridge"), 1)
        self.assertTrue(self.db.get_album(alb)["owned"])


class AlbumTagIdTierWiringTest(_ScanTestCase):
    """Tier 1b — the beets-unified album id — had the same shape of hole.

    `match_album` takes `resolve_album_id` and `_own_matched_albums` forwards it,
    but `run_scan` never built one, so a folder whose files carry an album id
    and no release-group id could only ever bind by title.
    """

    def test_a_musicbrainz_release_tag_binds_by_id_not_by_title(self):
        aid = self._artist("ELO")
        alb = self._album(aid, "No Answer", 1971, mb_release_group_id=_RG)
        release = "99999999-8888-7777-6666-555555555555"
        mb = _FakeClient({f"/release/{release}": {
            "id": release, "title": "The Electric Light Orchestra",
            "release-group": {"id": _RG},
        }})
        summary = collectionscan.run_scan(
            _FakeRegistry(musicbrainz=mb), self.db,
            _FakeStorage({"ELO": [
                ("The Electric Light Orchestra",
                 {"year": 1971, "tag_album_ids": [release]})]}),
            add_artists=False, album_id_tier=True)
        self.assertEqual(summary["stats"].get("albums_matched_via_tag_id"), 1)
        self.assertTrue(self.db.get_album(alb)["owned"])

    def test_the_tier_is_OFF_unless_asked_for(self):
        """Measured 2026-09-10 on 24,916 folders: 7,906 albums reach this
        rung, 7,829 of them already bind correctly by title, and its real
        upside is about 16 albums -- bought with 7,906 to 15,812 rate-limited
        calls. I shipped it on by default before that number existed."""
        aid = self._artist("ELO")
        self._album(aid, "No Answer", 1971, mb_release_group_id=_RG)
        release = "99999999-8888-7777-6666-555555555555"
        mb = _FakeClient({f"/release/{release}": {
            "id": release, "title": "The Electric Light Orchestra",
            "release-group": {"id": _RG}}})
        summary = collectionscan.run_scan(
            _FakeRegistry(musicbrainz=mb), self.db,
            _FakeStorage({"ELO": [
                ("The Electric Light Orchestra",
                 {"year": 1971, "tag_album_ids": [release]})]}),
            add_artists=False)
        self.assertEqual(mb.calls, [], "it spent a lookup nobody asked for")
        self.assertIsNone(summary["stats"].get("albums_matched_via_tag_id"))
        # And the population is still reported, so the trade stays re-derivable.
        self.assertEqual(summary["stats"].get("upstream_reachable_tag_id"), 1)

    def test_a_release_group_tag_never_pays_for_the_lookup(self):
        """Tier 1a answers first, so the id that already matches costs
        nothing. Tier 1b is the expensive rung and must stay behind it."""
        aid = self._artist("ELO")
        self._album(aid, "No Answer", 1971, mb_release_group_id=_RG)
        mb = _FakeClient()
        collectionscan.run_scan(
            _FakeRegistry(musicbrainz=mb), self.db,
            _FakeStorage({"ELO": [
                ("The Electric Light Orchestra",
                 {"year": 1971, "mb_release_group_ids": [_RG],
                  "tag_album_ids": ["11111111-1111-1111-1111-111111111111"]})]}),
            add_artists=False)
        self.assertEqual(mb.calls, [])


class TagFirstTest(_ScanTestCase):
    """`--tag-first` is the documented replacement for `import-collection`, so
    what it does when BOTH bindings are available is its whole contract."""

    def test_a_successful_name_binding_survives_a_resolution_that_finds_nothing(self):
        """The branch is entered unconditionally under tag_first, and it used
        to ASSIGN the resolution result over `artist_ids` — so a folder that
        bound perfectly well by name went unresolved the moment its tags
        resolved to nothing."""
        aid = self._artist("Radiohead")
        alb = self._album(aid, "Kid A", 2000)
        registry = _FakeRegistry()      # nothing resolves
        summary = collectionscan.run_scan(
            registry, self.db,
            _FakeStorage({"Radiohead": [
                ("Kid A", {"year": 2000, "artist_ids": ["not-an-id"]})]}),
            add_artists=False, tag_first=True)
        self.assertIsNone(summary["stats"].get("artist_dirs_unresolved"))
        self.assertTrue(self.db.get_album(alb)["owned"])

    def test_a_tag_that_resolves_elsewhere_wins_over_the_name(self):
        """The other half of the contract: when resolution DOES produce a row,
        tag_first means it, or the flag is inert."""
        by_name = self._artist("Aphex Twin", source_id="55")
        wrong = self._album(by_name, "Drukqs", 2001)
        tagged = self._artist("Aphex Twin (2)", source="musicbrainz",
                              source_id=_MBID, mb_id=_MBID)
        right = self._album(tagged, "Drukqs", 2001)
        registry = _FakeRegistry(
            musicbrainz=_FakeClient({f"/artist/{_MBID}": {
                "id": _MBID, "name": "Aphex Twin"}}))
        collectionscan.run_scan(
            registry, self.db,
            _FakeStorage({"Aphex Twin": [
                ("Drukqs", {"year": 2001, "artist_ids": [_MBID]})]}),
            add_artists=False, tag_first=True)
        self.assertTrue(self.db.get_album(right)["owned"])
        self.assertFalse(self.db.get_album(wrong)["owned"])


class SameNamedNarrowingTest(_ScanTestCase):
    """Several monitored rows share a folder's name. Which one does it mean?

    Refusing outright (the first server-side port) is safe and loses the case
    the CLI actually solved: the folder's own files carry the artist id beets
    matched, and in a real library that id names the correct row for
    essentially every such folder.
    """

    def test_the_files_tag_picks_which_same_named_row_the_folder_means(self):
        established = self._artist("Nirvana", source="musicbrainz",
                                   source_id=_MBID, mb_id=_MBID)
        # A namesake, not a duplicate: an id-less twin would now be merged
        # away after the walk (SameNamedAutoMergeTest), and this test is about
        # which row the folder BINDS to.
        twin = self._artist("Nirvana", source="musicbrainz",
                            source_id=SameNamedAutoMergeTest.OTHER,
                            mb_id=SameNamedAutoMergeTest.OTHER)
        good = self._album(established, "Bleach", 1989)
        bad = self._album(twin, "Bleach", 1989)
        summary = collectionscan.run_scan(
            _FakeRegistry(), self.db,
            _FakeStorage({"Nirvana": [
                ("Bleach", {"year": 1989, "artist_ids": [_MBID]})]}),
            add_artists=False)
        self.assertEqual(
            summary["stats"].get("artists_same_named_narrowed_by_tag"), 1)
        self.assertTrue(self.db.get_album(good)["owned"])
        self.assertFalse(self.db.get_album(bad)["owned"])

    def test_no_usable_tag_still_refuses_rather_than_guessing(self):
        """Narrowing on evidence is not the same as picking one. With nothing
        to narrow ON, the folder falls to the identity ladder — which has the
        Discogs search and a cross-ref lookup, both better than a coin flip."""
        self._artist("Nirvana", source_id="11")
        self._artist("Nirvana", source_id="22")
        summary = collectionscan.run_scan(
            _FakeRegistry(), self.db,
            _FakeStorage({"Nirvana": [("Bleach", {})]}), add_artists=False)
        self.assertEqual(summary["stats"].get("artist_dirs_unresolved"), 1)
        self.assertEqual(
            summary["stats"].get("artists_same_named_ambiguous"), 1)


class SameNamedAutoMergeTest(_ScanTestCase):
    """The folder's files name ONE of several same-named rows. The rest go.

    The tags only prove which row the FOLDER belongs to; they say nothing
    about whether the other row is the same artist. So a twin is merged only
    when it carries no cross-reference that contradicts the survivor's -- a
    different MBID is MusicBrainz saying "a different artist of that name".
    """

    OTHER = "22222222-3333-4444-5555-666666666666"

    def _scan(self, tree, registry=None, **kw):
        kw.setdefault("add_artists", False)
        return collectionscan.run_scan(
            registry or _FakeRegistry(), self.db, _FakeStorage(tree), **kw)

    def _established(self, name="$uicideboy$", **extra):
        return self._artist(name, source="musicbrainz", source_id=_MBID,
                            mb_id=_MBID, **extra)

    def test_an_id_less_twin_is_merged_into_the_row_the_tags_name(self):
        keep = self._established()
        twin, _ = self.db.add_local_artist("$uicideboy$")
        only_on_twin = self._album(twin, "Long Term Effects of Suffering")
        summary = self._scan({"$uicideboy$": [
            ("I Want to Die in New Orleans", {"artist_ids": [_MBID]})]})
        self.assertEqual(summary["stats"].get("artists_auto_merged"), 1)
        self.assertIsNone(self.db.get_artist(twin))
        self.assertEqual(self.db.get_album(only_on_twin)["artist_id"], keep)

    def test_a_twin_holding_an_id_the_survivor_lacks_hands_it_over(self):
        keep = self._established()
        twin = self._artist("$uicideboy$", source_id="4820166",
                            discogs_id=4820166)
        summary = self._scan({"$uicideboy$": [
            ("Stop Staring at the Shadows", {"artist_ids": [_MBID]})]},
            _mb_registry({_MBID: (_MBID, [
                "https://www.discogs.com/artist/4820166"])}))
        self.assertEqual(summary["stats"].get("artists_auto_merged"), 1)
        self.assertIsNone(self.db.get_artist(twin))
        self.assertEqual(self.db.get_artist(keep)["discogs_id"], 4820166)

    def test_a_twin_with_a_different_mbid_is_a_namesake_and_is_kept(self):
        keep = self._established("Prometheus")
        twin = self._artist("Prometheus", source="musicbrainz",
                            source_id=self.OTHER, mb_id=self.OTHER)
        summary = self._scan({"Prometheus": [
            ("Spiritual Healing", {"artist_ids": [_MBID]})]})
        self.assertIsNone(summary["stats"].get("artists_auto_merged"))
        self.assertEqual(
            summary["stats"].get(
                "artists_auto_merge_refused_conflicting_ids"), 1)
        self.assertIsNotNone(self.db.get_artist(keep))
        self.assertIsNotNone(self.db.get_artist(twin))

    def test_a_conflicting_deezer_id_also_refuses(self):
        self._established("Miles", deezer_id=1)
        twin = self._artist("Miles", source="deezer", source_id="2",
                            deezer_id=2)
        summary = self._scan({"Miles": [("Album", {"artist_ids": [_MBID]})]})
        self.assertIsNone(summary["stats"].get("artists_auto_merged"))
        self.assertIsNotNone(self.db.get_artist(twin))

    def test_tags_naming_two_of_the_rows_merge_nothing(self):
        self._established("Nirvana")
        other = self._artist("Nirvana", source_id="77", discogs_id=77)
        summary = self._scan({"Nirvana": [
            ("Bleach", {"artist_ids": [_MBID]}),
            ("Nevermind", {"artist_ids": ["77"]})]})
        self.assertIsNone(summary["stats"].get("artists_auto_merged"))
        self.assertIsNotNone(self.db.get_artist(other))

    def test_two_folders_naming_different_survivors_merge_nothing(self):
        """Same folded name, two folders, each tagged for a different row:
        the library holds BOTH artists, so neither row is a duplicate."""
        a = self._established("Culture Shock")
        b = self._artist("Culture Shock", source_id="99", discogs_id=99)
        summary = self._scan({
            "Culture Shock": [("Onwards", {"artist_ids": [_MBID]})],
            "CULTURE SHOCK": [("Punk", {"artist_ids": ["99"]})],
        })
        self.assertIsNone(summary["stats"].get("artists_auto_merged"))
        self.assertIsNotNone(self.db.get_artist(a))
        self.assertIsNotNone(self.db.get_artist(b))

    def test_a_dry_run_merges_nothing_and_says_it_would(self):
        self._established()
        twin, _ = self.db.add_local_artist("$uicideboy$")
        summary = self._scan({"$uicideboy$": [
            ("Album", {"artist_ids": [_MBID]})]}, dry_run=True)
        self.assertEqual(
            summary["stats"].get("artists_auto_merge_dry_run"), 1)
        self.assertIsNone(summary["stats"].get("artists_auto_merged"))
        self.assertIsNotNone(self.db.get_artist(twin))

    def test_two_twins_that_contradict_each_other_merge_only_one(self):
        """Each twin is merged against the survivor AS IT NOW IS, so the
        second can't slip in an id the first already handed over."""
        keep = self._established()
        first = self._artist("$uicideboy$", source_id="5", discogs_id=5)
        second = self._artist("$uicideboy$", source_id="6", discogs_id=6)
        summary = self._scan({"$uicideboy$": [
            ("Album", {"artist_ids": [_MBID]})]},
            _mb_registry({_MBID: (_MBID, [
                "https://www.discogs.com/artist/5"])}))
        self.assertEqual(summary["stats"].get("artists_auto_merged"), 1)
        self.assertEqual(
            summary["stats"].get(
                "artists_auto_merge_refused_conflicting_ids"), 1)
        self.assertEqual(self.db.get_artist(keep)["discogs_id"], 5)
        self.assertIsNone(self.db.get_artist(first))
        self.assertIsNotNone(self.db.get_artist(second))

    def test_a_row_gone_before_the_merge_pass_is_skipped(self):
        keep = self._established()
        twin, _ = self.db.add_local_artist("$uicideboy$")
        stats: dict = {}
        with self.db._tx() as conn:
            conn.execute("DELETE FROM artists WHERE id = ?", (twin,))
        collectionscan._merge_same_named_twins(
            self.db, [("$uicideboy$", keep, (twin,), True)], stats=stats)
        self.assertEqual(stats, {})
        self.assertIsNotNone(self.db.get_artist(keep))

    def test_a_refused_merge_does_not_fail_the_scan(self):
        keep = self._established()
        twin, _ = self.db.add_local_artist("$uicideboy$")
        with patch.object(self.db, "merge_artists",
                          side_effect=RuntimeError("raced a sync")):
            summary = self._scan({"$uicideboy$": [
                ("Album", {"artist_ids": [_MBID]})]})
        self.assertEqual(summary["stats"].get("artists_auto_merge_failed"), 1)
        self.assertIsNotNone(self.db.get_artist(twin))
        self.assertIsNotNone(self.db.get_artist(keep))

    def test_the_summary_lists_merges_and_refusals_with_reasons(self):
        self._established()
        twin, _ = self.db.add_local_artist("$uicideboy$")
        third = "33333333-4444-5555-6666-777777777777"
        self._artist("Prometheus", source="musicbrainz", source_id=third,
                     mb_id=third)
        self._artist("Prometheus", source="musicbrainz",
                     source_id=self.OTHER, mb_id=self.OTHER)
        summary = self._scan({
            "$uicideboy$": [("Album", {"artist_ids": [_MBID]})],
            "Prometheus": [("Album", {"artist_ids": [third]})],
        })
        self.assertEqual(summary["auto_merged_total"], 1)
        self.assertEqual(summary["auto_merged"][0][0], "$uicideboy$")
        self.assertIn(f"{twin} into", summary["auto_merged"][0][1])
        self.assertEqual(summary["auto_merge_refused_total"], 1)
        self.assertEqual(summary["auto_merge_refused"][0][0], "Prometheus")
        self.assertIn("mb_id", summary["auto_merge_refused"][0][1])


class SameNamedAutoMergeGuardsTest(_ScanTestCase):
    """The conservative edges of the twin merge: MusicBrainz's own record, the
    anchor, the tag's namespace, monitoring, and the sync locks."""

    OTHER = SameNamedAutoMergeTest.OTHER

    def _scan(self, tree, registry=None, **kw):
        kw.setdefault("add_artists", False)
        return collectionscan.run_scan(
            registry or _FakeRegistry(), self.db, _FakeStorage(tree), **kw)

    def _mb(self, answers):
        """A MusicBrainz that answers /artist/<mbid> with the id it maps to."""
        return _FakeRegistry(musicbrainz=_FakeClient({
            f"/artist/{asked}": {"id": answer, "name": "X"}
            for asked, answer in answers.items()}))

    def _pair(self, name="Culture Shock"):
        keep = self._artist(name, source="musicbrainz", source_id=_MBID,
                            mb_id=_MBID)
        twin = self._artist(name, source="musicbrainz", source_id=self.OTHER,
                            mb_id=self.OTHER)
        return keep, twin

    def _tree(self, name="Culture Shock", tag=_MBID):
        return {name: [("Album", {"artist_ids": [tag]})]}

    # -- MusicBrainz redirects ---------------------------------------------

    def test_a_twin_whose_mbid_mb_merged_into_the_survivors_is_merged(self):
        keep, twin = self._pair()
        summary = self._scan(self._tree(), self._mb(
            {_MBID: _MBID, self.OTHER: _MBID}))
        self.assertEqual(summary["stats"].get("artists_auto_merged"), 1)
        self.assertEqual(
            summary["stats"].get("artists_auto_merged_via_mb_redirect"), 1)
        self.assertIsNone(self.db.get_artist(twin))
        self.assertEqual(self.db.get_artist(keep)["mb_id"], _MBID)

    def test_a_survivor_whose_mbid_was_merged_away_takes_the_current_one(self):
        """The tags carry the OLD id (beets wrote them before MB merged), so
        the survivor is the stale row; it ends up holding MB's current id."""
        keep, twin = self._pair()
        summary = self._scan(self._tree(), self._mb(
            {_MBID: self.OTHER, self.OTHER: self.OTHER}))
        self.assertEqual(summary["stats"].get("artists_auto_merged"), 1)
        self.assertIsNone(self.db.get_artist(twin))
        row = self.db.get_artist(keep)
        self.assertEqual(row["mb_id"], self.OTHER)
        self.assertEqual(row["source_artist_id"], self.OTHER)

    def test_mbids_mb_keeps_apart_are_refused(self):
        keep, twin = self._pair()
        summary = self._scan(self._tree(), self._mb(
            {_MBID: _MBID, self.OTHER: self.OTHER}))
        self.assertIsNone(summary["stats"].get("artists_auto_merged"))
        self.assertEqual(summary["stats"].get(
            "artists_auto_merge_refused_conflicting_ids"), 1)
        self.assertIsNotNone(self.db.get_artist(twin))

    def test_an_mbid_mb_does_not_know_proves_nothing(self):
        keep, twin = self._pair()
        summary = self._scan(self._tree(), self._mb({_MBID: _MBID}))
        self.assertIsNone(summary["stats"].get("artists_auto_merged"))
        self.assertIsNotNone(self.db.get_artist(twin))

    def test_mb_unreachable_refuses_rather_than_guesses(self):
        keep, twin = self._pair()
        registry = self._mb({_MBID: _MBID, self.OTHER: _MBID})
        registry.musicbrainz.fail = True
        summary = self._scan(self._tree(), registry)
        self.assertIsNone(summary["stats"].get("artists_auto_merged"))
        self.assertGreaterEqual(
            summary["stats"].get("artists_auto_merge_mb_unavailable"), 1)
        self.assertIsNotNone(self.db.get_artist(twin))

    def test_an_mb_redirect_does_not_excuse_a_second_conflicting_id(self):
        self._artist("Culture Shock", source="musicbrainz",
                     source_id=_MBID, mb_id=_MBID, deezer_id=1)
        twin = self._artist("Culture Shock", source="musicbrainz",
                            source_id=self.OTHER, mb_id=self.OTHER,
                            deezer_id=2)
        summary = self._scan(self._tree(), self._mb(
            {_MBID: _MBID, self.OTHER: _MBID}))
        self.assertIsNone(summary["stats"].get("artists_auto_merged"))
        self.assertIsNotNone(self.db.get_artist(twin))

    def test_mb_is_asked_before_the_sync_locks_are_taken(self):
        """A lookup costs a rate-limited second or two; holding the sync
        locks across a few hundred of them would block the sync button."""
        self._pair()
        registry = self._mb({_MBID: _MBID, self.OTHER: _MBID})
        seen = []

        @contextlib.contextmanager
        def guard():
            seen.append(len(registry.musicbrainz.calls))
            yield True
        self._scan(self._tree(), registry, merge_guard=guard)
        self.assertEqual(len(seen), 1)
        self.assertGreaterEqual(seen[0], 2)

    # -- MusicBrainz must LINK any id the twin hands over -------------------

    def _discogs_twin(self, discogs_id=4820166):
        keep = self._artist("Culture Shock", source="musicbrainz",
                            source_id=_MBID, mb_id=_MBID)
        twin = self._artist("Culture Shock", source_id=str(discogs_id),
                            discogs_id=discogs_id)
        return keep, twin

    def test_a_handed_over_id_mb_links_is_merged(self):
        keep, twin = self._discogs_twin()
        summary = self._scan(self._tree(), _mb_registry({_MBID: (_MBID, [
            "https://www.discogs.com/artist/1",
            "https://www.discogs.com/artist/4820166-Name"])}))
        self.assertEqual(summary["stats"].get("artists_auto_merged"), 1)
        self.assertEqual(self.db.get_artist(keep)["discogs_id"], 4820166)
        self.assertIn("MusicBrainz links discogs_id 4820166",
                      summary["auto_merged"][0][1])

    def test_a_handed_over_id_mb_contradicts_is_refused(self):
        """Klima, measured: the Discogs-only twin was a different artist,
        and MB's own link on the survivor said so."""
        keep, twin = self._discogs_twin(23616)
        summary = self._scan(self._tree(), _mb_registry({_MBID: (_MBID, [
            "https://www.discogs.com/artist/133929"])}))
        self.assertIsNone(summary["stats"].get("artists_auto_merged"))
        self.assertEqual(summary["stats"].get(
            "artists_auto_merge_refused_unconfirmed"), 1)
        self.assertIsNotNone(self.db.get_artist(twin))
        self.assertIn("a different artist",
                      summary["auto_merge_refused"][0][1])

    def test_a_handed_over_id_mb_has_no_link_for_is_refused(self):
        keep, twin = self._discogs_twin()
        summary = self._scan(self._tree(), _mb_registry({_MBID: (_MBID, [
            "https://www.deezer.com/artist/77"])}))
        self.assertIsNone(summary["stats"].get("artists_auto_merged"))
        self.assertIsNotNone(self.db.get_artist(twin))
        self.assertIn("no discogs link", summary["auto_merge_refused"][0][1])

    def test_a_handed_over_id_is_refused_when_mb_cannot_be_asked(self):
        keep, twin = self._discogs_twin()
        registry = _mb_registry({_MBID: (_MBID, [
            "https://www.discogs.com/artist/4820166"])})
        registry.musicbrainz.fail = True
        summary = self._scan(self._tree(), registry)
        self.assertIsNone(summary["stats"].get("artists_auto_merged"))
        self.assertIsNotNone(self.db.get_artist(twin))

    def test_an_id_less_twin_needs_no_link_and_asks_nothing(self):
        self._artist("Culture Shock", source="musicbrainz", source_id=_MBID,
                     mb_id=_MBID)
        twin, _ = self.db.add_local_artist("Culture Shock")
        registry = _FakeRegistry()
        summary = self._scan(self._tree(), registry)
        self.assertEqual(summary["stats"].get("artists_auto_merged"), 1)
        self.assertEqual(registry.musicbrainz.calls, [])

    def test_mb_redirect_proof_still_needs_the_handed_over_ids_linked(self):
        """OGUZ, measured: MB proves the MBIDs one artist, but the twin's
        Discogs id is not the one MB links -- so the id is not carried in."""
        self._artist("Culture Shock", source="musicbrainz", source_id=_MBID,
                     mb_id=_MBID)
        twin = self._artist("Culture Shock", source="musicbrainz",
                            source_id=self.OTHER, mb_id=self.OTHER,
                            discogs_id=6672500)
        summary = self._scan(self._tree(), _mb_registry({
            _MBID: (_MBID, ["https://www.discogs.com/artist/6005348"]),
            self.OTHER: (_MBID, ["https://www.discogs.com/artist/6005348"]),
        }))
        self.assertIsNone(summary["stats"].get("artists_auto_merged"))
        self.assertIsNotNone(self.db.get_artist(twin))

    # -- the blocklist ----------------------------------------------------------

    def test_a_blocked_name_is_never_merged(self):
        """The scan never name-binds a blocked folder, so this is the second
        line: driven directly, as a stray twin record would reach it."""
        keep = self._artist("Compilations", source="musicbrainz",
                            source_id=_MBID, mb_id=_MBID)
        twin, _ = self.db.add_local_artist("Compilations")
        self.db.add_artist_block(name="Compilations")
        stats, outcomes = {}, []
        collectionscan._merge_same_named_twins(
            self.db, [("Compilations", keep, (twin,), True)],
            stats=stats, outcomes=outcomes)
        self.assertEqual(stats.get("artists_auto_merge_refused_blocked"), 1)
        self.assertIsNotNone(self.db.get_artist(twin))
        self.assertIn("blocklist", outcomes[0][2])

    def test_a_blocked_mbid_on_either_row_is_never_merged(self):
        self._artist("Culture Shock", source="musicbrainz", source_id=_MBID,
                     mb_id=_MBID)
        twin = self._artist("Culture Shock", source="musicbrainz",
                            source_id=self.OTHER, mb_id=self.OTHER)
        self.db.add_artist_block(mb_id=self.OTHER)
        summary = self._scan(self._tree(), _mb_registry({
            _MBID: (_MBID, []), self.OTHER: (_MBID, [])}))
        self.assertIsNone(summary["stats"].get("artists_auto_merged"))
        self.assertEqual(summary["stats"].get(
            "artists_auto_merge_refused_blocked"), 1)
        self.assertIsNotNone(self.db.get_artist(twin))

    # -- the anchor ---------------------------------------------------------

    def test_an_anchor_on_another_mbid_counts_as_carrying_it(self):
        """migration 002 cleared the column and left the anchor: the row IS
        that other artist, even with mb_id empty."""
        self._artist("Culture Shock", source="musicbrainz", source_id=_MBID,
                     mb_id=_MBID)
        twin = self._artist("Culture Shock", source="musicbrainz",
                            source_id=self.OTHER)
        summary = self._scan(self._tree(), self._mb(
            {_MBID: _MBID, self.OTHER: self.OTHER}))
        self.assertIsNone(summary["stats"].get("artists_auto_merged"))
        self.assertIsNotNone(self.db.get_artist(twin))

    # -- the tag's namespace ------------------------------------------------

    def test_a_numeric_tag_alone_never_authorises_a_merge(self):
        keep = self._artist("Culture Shock", source_id="77", discogs_id=77)
        twin, _ = self.db.add_local_artist("Culture Shock")
        summary = self._scan(self._tree(tag="77"))
        self.assertEqual(
            summary["stats"].get("artists_same_named_narrowed_by_tag"), 1)
        self.assertIsNone(summary["stats"].get("artists_auto_merged"))
        self.assertEqual(summary["stats"].get(
            "artists_auto_merge_refused_numeric_tag_only"), 1)
        self.assertIsNotNone(self.db.get_artist(twin))
        self.assertIsNotNone(self.db.get_artist(keep))

    # -- monitoring -----------------------------------------------------------

    def test_a_merge_that_would_widen_monitoring_is_refused(self):
        keep = self._artist("Culture Shock", source="musicbrainz",
                            source_id=_MBID, mb_id=_MBID,
                            monitor_mode="selected")
        twin = self._artist("Culture Shock", source_id="9", discogs_id=9,
                            monitor_mode="all")
        summary = self._scan(self._tree(), _mb_registry({_MBID: (_MBID, [
            "https://www.discogs.com/artist/9"])}))
        self.assertEqual(summary["stats"].get(
            "artists_auto_merge_refused_monitor_widening"), 1)
        self.assertIsNotNone(self.db.get_artist(twin))
        self.assertEqual(self.db.get_artist(keep)["monitor_mode"], "selected")

    def test_a_narrower_twin_merges_and_the_survivor_keeps_its_mode(self):
        keep = self._artist("Culture Shock", source="musicbrainz",
                            source_id=_MBID, mb_id=_MBID,
                            monitor_mode="selected")
        self.db.add_local_artist("Culture Shock")   # monitor_mode 'none'
        summary = self._scan(self._tree())
        self.assertEqual(summary["stats"].get("artists_auto_merged"), 1)
        self.assertEqual(self.db.get_artist(keep)["monitor_mode"], "selected")

    # -- the sync locks -------------------------------------------------------

    def test_nothing_merges_when_the_sync_locks_are_busy(self):
        self._artist("Culture Shock", source="musicbrainz", source_id=_MBID,
                     mb_id=_MBID)
        twin, _ = self.db.add_local_artist("Culture Shock")

        @contextlib.contextmanager
        def busy():
            yield False
        summary = self._scan(self._tree(), merge_guard=busy)
        self.assertEqual(summary["stats"].get(
            "artists_auto_merge_skipped_sync_running"), 1)
        self.assertIsNotNone(self.db.get_artist(twin))

    def test_merges_run_inside_the_guard(self):
        self._artist("Culture Shock", source="musicbrainz", source_id=_MBID,
                     mb_id=_MBID)
        twin, _ = self.db.add_local_artist("Culture Shock")
        inside = []
        real = self.db.merge_artists

        @contextlib.contextmanager
        def guard():
            inside.append(True)
            try:
                yield True
            finally:
                inside.append(False)

        def spy(*a, **kw):
            self.assertEqual(inside, [True])
            return real(*a, **kw)
        with patch.object(self.db, "merge_artists", side_effect=spy):
            summary = self._scan(self._tree(), merge_guard=guard)
        self.assertEqual(summary["stats"].get("artists_auto_merged"), 1)
        self.assertIsNone(self.db.get_artist(twin))

    def test_an_integrity_error_is_a_failed_merge_not_a_failed_scan(self):
        self._artist("Culture Shock", source="musicbrainz", source_id=_MBID,
                     mb_id=_MBID)
        twin, _ = self.db.add_local_artist("Culture Shock")
        with patch.object(self.db, "merge_artists",
                          side_effect=sqlite3.IntegrityError("UNIQUE")):
            summary = self._scan(self._tree())
        self.assertEqual(summary["stats"].get("artists_auto_merge_failed"), 1)
        self.assertIsNotNone(self.db.get_artist(twin))


class TagIdentityOverrideTest(_ScanTestCase):
    """A folder that binds by NAME to a row its files disagree with.

    Two distinct artists share a name, the library monitors one, and a folder
    of the OTHER one's albums lands on the monitored row purely because the
    strings match. Nothing downstream can see it: the binding looks healthy and
    every album under it simply reports as unmatched.
    """

    OTHER = "22222222-3333-4444-5555-666666666666"

    def _sources(self):
        return _FakeRegistry(musicbrainz=_FakeClient({
            f"/artist/{self.OTHER}": {"id": self.OTHER, "name": "Nirvana"}}))

    def test_the_folder_rebinds_to_the_artist_its_files_name(self):
        wrong = self._artist("Nirvana", source="musicbrainz",
                             source_id=_MBID, mb_id=_MBID)
        wrong_album = self._album(wrong, "Bleach", 1989)
        # Stored under a disambiguated name, so it does NOT collide on the
        # folded name and the name bind picks `wrong` unaided -- which is the
        # situation the guard exists for. MusicBrainz still calls it
        # "Nirvana", which is what makes it a legitimate rebind target.
        right = self._artist("Nirvana (UK)", source="musicbrainz",
                             source_id=self.OTHER, mb_id=self.OTHER)
        right_album = self._album(right, "Bleach", 1989)
        summary = collectionscan.run_scan(
            self._sources(), self.db,
            _FakeStorage({"Nirvana": [
                ("Bleach", {"year": 1989, "artist_ids": [self.OTHER]})]}),
            add_artists=True)
        self.assertEqual(summary["stats"].get("artists_rebound_by_tag"), 1)
        self.assertTrue(self.db.get_album(right_album)["owned"])
        self.assertFalse(self.db.get_album(wrong_album)["owned"])

    def test_the_disagreement_is_counted_even_when_it_is_not_acted_on(self):
        """Detecting it is a set comparison against ids already in hand, so it
        is free. ACTING on it costs one MusicBrainz lookup per disagreeing
        folder, on a population nobody has measured -- so the count is
        available from a run that spends nothing."""
        aid = self._artist("Nirvana", source="musicbrainz",
                           source_id=_MBID, mb_id=_MBID)
        alb = self._album(aid, "Bleach", 1989)
        mb = _FakeClient()
        summary = collectionscan.run_scan(
            _FakeRegistry(musicbrainz=mb), self.db,
            _FakeStorage({"Nirvana": [
                ("Bleach", {"year": 1989, "artist_ids": [self.OTHER]})]}),
            add_artists=False)
        self.assertEqual(summary["stats"].get("tag_identity_disagreements"), 1)
        self.assertEqual(mb.calls, [], "it spent a lookup it could not act on")
        self.assertIsNone(summary["stats"].get("artists_rebound_by_tag"))
        # The name binding stands, so the folder is still owned under it.
        self.assertTrue(self.db.get_album(alb)["owned"])

    def test_a_run_with_no_lookups_at_all_still_counts_it(self):
        """The population has to be sizeable from a DRY RUN, which passes no
        source registry -- that is the cheap place to measure it, and the
        whole reason the count sits before the gate. Gating the call site on
        `lookups` made the counter unreachable from exactly the run an
        operator would use to decide."""
        aid = self._artist("Nirvana", source="musicbrainz",
                           source_id=_MBID, mb_id=_MBID)
        summary = collectionscan.run_scan(
            None, self.db,                      # no registry: lookups is None
            _FakeStorage({"Nirvana": [
                ("Bleach", {"year": 1989, "artist_ids": [self.OTHER]})]}),
            add_artists=True)
        self.assertFalse(summary["lookups_available"])
        self.assertEqual(summary["stats"].get("tag_identity_disagreements"), 1)
        self.assertIsNone(summary["stats"].get("artists_rebound_by_tag"))

    def test_an_agreeing_tag_is_not_counted_as_a_disagreement(self):
        aid = self._artist("Nirvana", source="musicbrainz",
                           source_id=_MBID, mb_id=_MBID)
        self._album(aid, "Bleach", 1989)
        summary = collectionscan.run_scan(
            _FakeRegistry(), self.db,
            _FakeStorage({"Nirvana": [
                ("Bleach", {"year": 1989, "artist_ids": [_MBID]})]}),
            add_artists=True)
        self.assertIsNone(summary["stats"].get("tag_identity_disagreements"))

    def test_a_tag_that_agrees_costs_no_upstream_call(self):
        """The overwhelmingly common case. Deciding agreement in memory is
        what makes this affordable at all."""
        aid = self._artist("Nirvana", source="musicbrainz",
                           source_id=_MBID, mb_id=_MBID)
        self._album(aid, "Bleach", 1989)
        mb = _FakeClient()
        collectionscan.run_scan(
            _FakeRegistry(musicbrainz=mb), self.db,
            _FakeStorage({"Nirvana": [
                ("Bleach", {"year": 1989, "artist_ids": [_MBID]})]}),
            add_artists=False)
        self.assertEqual(mb.calls, [])

    def test_a_row_with_no_mb_id_is_never_overridden(self):
        """"This row has no MBID" is not evidence that it is the wrong row."""
        aid = self._artist("Nirvana", source_id="11")
        alb = self._album(aid, "Bleach", 1989)
        mb = _FakeClient()
        collectionscan.run_scan(
            _FakeRegistry(musicbrainz=mb), self.db,
            _FakeStorage({"Nirvana": [
                ("Bleach", {"year": 1989, "artist_ids": [self.OTHER]})]}),
            add_artists=False)
        self.assertEqual(mb.calls, [])
        self.assertTrue(self.db.get_album(alb)["owned"])

    def test_a_tag_naming_an_unrelated_artist_never_moves_the_folder(self):
        """A beets mistag must not drag a whole discography off its binding,
        so a rebind target has to share the folder name."""
        aid = self._artist("Nirvana", source="musicbrainz",
                           source_id=_MBID, mb_id=_MBID)
        alb = self._album(aid, "Bleach", 1989)
        self._artist("Someone Else", source="musicbrainz",
                     source_id=self.OTHER, mb_id=self.OTHER)
        registry = _FakeRegistry(musicbrainz=_FakeClient({
            f"/artist/{self.OTHER}": {"id": self.OTHER,
                                      "name": "Someone Else"}}))
        summary = collectionscan.run_scan(
            registry, self.db,
            _FakeStorage({"Nirvana": [
                ("Bleach", {"year": 1989, "artist_ids": [self.OTHER]})]}),
            add_artists=False)
        self.assertIsNone(summary["stats"].get("artists_rebound_by_tag"))
        self.assertTrue(self.db.get_album(alb)["owned"])

    def test_a_numeric_tag_is_ignored(self):
        """Discogs and Deezer ids overlap, so a numeric disagreement is not
        evidence of one."""
        aid = self._artist("Nirvana", source="musicbrainz",
                           source_id=_MBID, mb_id=_MBID)
        self._album(aid, "Bleach", 1989)
        mb = _FakeClient()
        collectionscan.run_scan(
            _FakeRegistry(musicbrainz=mb), self.db,
            _FakeStorage({"Nirvana": [
                ("Bleach", {"year": 1989, "artist_ids": ["123456"]})]}),
            add_artists=False)
        self.assertEqual(mb.calls, [])

    def test_a_rebind_that_collapses_back_to_the_bound_row_is_refused(self):
        """The add path dedups by cross-ref, so a "distinct" same-named MB
        artist can resolve straight back into the row we are escaping. Logging
        a rebind to the same id would be a lie."""
        aid = self._artist("Nirvana", source="musicbrainz",
                           source_id=_MBID, mb_id=_MBID)
        alb = self._album(aid, "Bleach", 1989)
        # The tagged MBID is not on any row, and the add returns the row the
        # folder is already bound to.
        def _collapsing(sources, database, **kw):
            return {"status": "exists", "artist_id": aid}
        registry = self._sources()
        with patch("sync.add_and_sync_artist", _collapsing):
            summary = collectionscan.run_scan(
                registry, self.db,
                _FakeStorage({"Nirvana": [
                    ("Bleach", {"year": 1989, "artist_ids": [self.OTHER]})]}),
                add_artists=True)
        self.assertIsNone(summary["stats"].get("artists_rebound_by_tag"))
        self.assertTrue(self.db.get_album(alb)["owned"])


class TrackSignalTest(_ScanTestCase):
    """The track signal is read for the folders that USE it, and no others.

    Measured 2026-09-10 against the production collection (24,916 folders):
    `read_track_signal` was 78.5s of 91.4s -- **87% of all per-folder work**,
    462ms per album against 57ms for the sample tags, 9ms for the signature and
    2ms for the file manifest. Its only consumer is
    `_reference_set_from_inventory`, whose only caller is `_add_resolved`, so
    every folder binding to an artist the library already holds was decoding
    ten audio headers and discarding all of them.

    What must not regress is the other half: an artist that IS added still
    reaches the identity gate with its tracklists, because they are the only
    evidence stage 3 has.
    """

    def test_the_main_pass_never_asks_for_it(self):
        aid = self._artist("Radiohead")
        self._album(aid, "Kid A", 2000)
        storage_backend = _FakeStorage(
            {"Radiohead": [("Kid A", {"year": 2000})]})
        collectionscan.run_scan(_FakeRegistry(), self.db, storage_backend,
                                add_artists=False)
        self.assertEqual(storage_backend.signal_calls, [("Radiohead", False)])

    def test_a_blocked_folder_never_asks_for_it_either(self):
        """A bucket folder is held as a local placeholder; nothing on that
        path builds a reference set."""
        storage_backend = _FakeStorage(
            {"Various Artists": [("Some Comp", {"year": 1999})]})
        collectionscan.run_scan(_FakeRegistry(), self.db, storage_backend,
                                add_artists=False)
        self.assertEqual([f for _d, f in storage_backend.signal_calls],
                         [False])

    def test_the_add_path_re_asks_for_it(self):
        registry = _FakeRegistry(
            musicbrainz=_FakeClient({f"/artist/{_MBID}": {
                "id": _MBID, "name": "Aphex Twin"}}))
        storage_backend = _FakeStorage({"Aphex Twin": [
            ("Selected Ambient Works", {"artist_ids": [_MBID]})]})
        with patch("sync.add_and_sync_artist", _recording_add(self.db, [])):
            summary = collectionscan.run_scan(
                registry, self.db, storage_backend, add_artists=True)
        self.assertEqual(storage_backend.signal_calls,
                         [("Aphex Twin", False), ("Aphex Twin", True)])
        self.assertEqual(summary["stats"].get("track_signal_rereads"), 1)

    def test_the_added_artist_still_reaches_the_gate_with_its_tracklists(self):
        """The property the whole change must not break. A thinner reference
        set is a weaker identity proof -- which is the failure this would
        cause, and which no timing test would notice."""
        registry = _FakeRegistry(
            musicbrainz=_FakeClient({f"/artist/{_MBID}": {
                "id": _MBID, "name": "Aphex Twin"}}))
        storage_backend = _FakeStorage({"Aphex Twin": [
            ("Selected Ambient Works", {
                "artist_ids": [_MBID], "isrc": "GBAAA0000001",
                "track_titles": ["Xtal", "Tha"],
                "track_durations": [293, 552]})]})
        added: list = []
        with patch("sync.add_and_sync_artist", _recording_add(self.db, added)):
            collectionscan.run_scan(registry, self.db, storage_backend,
                                    add_artists=True)
        self.assertTrue(added)
        reference_set = added[0][3].get("reference_set")
        self.assertIsNotNone(reference_set, "the add carried no evidence")
        release = reference_set["releases"][0]
        self.assertEqual(release.get("track_titles"), ["Xtal", "Tha"])
        self.assertEqual(release.get("track_durations"), [293, 552])

    def test_a_failed_re_read_still_adds_the_artist(self):
        """A thinner reference set means a weaker proof; losing the folder
        means no artist at all, and the collection was readable moments ago."""
        registry = _FakeRegistry(
            musicbrainz=_FakeClient({f"/artist/{_MBID}": {
                "id": _MBID, "name": "Aphex Twin"}}))
        storage_backend = _FakeStorage({"Aphex Twin": [
            ("Selected Ambient Works", {"artist_ids": [_MBID]})]})
        storage_backend.raise_on_signal_reread = True
        added: list = []
        with patch("sync.add_and_sync_artist", _recording_add(self.db, added)):
            summary = collectionscan.run_scan(
                registry, self.db, storage_backend, add_artists=True)
        self.assertEqual([n for _s, _i, n, _k in added], ["Aphex Twin"])
        self.assertEqual(summary["stats"].get("track_signal_reread_failed"), 1)

    def test_the_re_read_keeps_only_the_albums_the_run_is_working_on(self):
        """Under --incremental the caller has filtered the inventory down to
        the CHANGED albums, and the reference set is built from those on
        purpose. Re-reading the whole folder and using all of it would quietly
        widen the evidence an incremental rebind acts on."""
        registry = _FakeRegistry(
            musicbrainz=_FakeClient({f"/artist/{_MBID}": {
                "id": _MBID, "name": "Aphex Twin"}}))
        unchanged = ("Selected Ambient Works", {
            "artist_ids": [_MBID], "isrc": "GBAAA0000001",
            "signature": (1, 10, 100)})
        # A first pass against an artist the library already holds, purely to
        # populate the signature cache for both albums.
        aid = self._artist("Aphex Twin", source_id="99")
        self._album(aid, "Selected Ambient Works")
        self._album(aid, "Drukqs")
        collectionscan.run_scan(
            registry, self.db,
            _FakeStorage({"Aphex Twin": [
                unchanged,
                ("Drukqs", {"artist_ids": [_MBID], "isrc": "GBAAA0000002",
                            "signature": (2, 20, 200)})]}),
            add_artists=False)
        self.db.remove_artist(aid)
        added: list = []
        with patch("sync.add_and_sync_artist", _recording_add(self.db, added)):
            collectionscan.run_scan(
                registry, self.db,
                _FakeStorage({"Aphex Twin": [
                    unchanged,
                    ("Drukqs", {"artist_ids": [_MBID],
                                "isrc": "GBAAA0000002",
                                "signature": (9, 90, 900)})]}),
                add_artists=True, incremental=True)
        self.assertTrue(added)
        titles = {r["title"] for r in added[0][3]["reference_set"]["releases"]}
        self.assertEqual(titles, {"Drukqs"})


class UpstreamReachabilityTest(_ScanTestCase):
    """How many albums would reach a tier that costs an upstream call.

    Counted by the scan itself, while it already has the folder open. It used
    to be a second single-threaded walk in scan_dryrun -- ~89 minutes on the
    production collection to produce two integers, four times longer than the
    scan it annotated -- and it could only ever produce an UPPER BOUND, because
    it counted albums carrying an id rather than albums that actually fall
    through to the tier.
    """

    def test_an_album_bound_by_the_free_id_rung_reaches_neither(self):
        aid = self._artist("ELO")
        self._album(aid, "No Answer", 1971, mb_release_group_id=_RG)
        summary = collectionscan.run_scan(
            _FakeRegistry(), self.db,
            _FakeStorage({"ELO": [("No Answer", {
                "year": 1971, "mb_release_group_ids": [_RG],
                "tag_album_ids": ["x"]})]}),
            add_artists=False)
        self.assertIsNone(summary["stats"].get("upstream_reachable_xref"))
        self.assertIsNone(summary["stats"].get("upstream_reachable_tag_id"))

    def test_an_album_the_free_rung_misses_reaches_the_album_id_tier(self):
        aid = self._artist("ELO")
        self._album(aid, "No Answer", 1971)
        summary = collectionscan.run_scan(
            _FakeRegistry(), self.db,
            _FakeStorage({"ELO": [("No Answer", {
                "year": 1971, "tag_album_ids": ["some-release-id"]})]}),
            add_artists=False)
        self.assertEqual(summary["stats"].get("upstream_reachable_tag_id"), 1)

    def test_only_an_album_no_free_tier_bound_reaches_the_bridge(self):
        """`hits` being empty IS the bridge's entry condition, which is why
        this is exact where the old estimate was a guess: an album that
        matched by TITLE carries its release-group id and never gets there."""
        aid = self._artist("ELO")
        self._album(aid, "No Answer", 1971)
        bound = collectionscan.run_scan(
            _FakeRegistry(), self.db,
            _FakeStorage({"ELO": [("No Answer", {
                "year": 1971, "mb_release_group_ids": [_RG]})]}),
            add_artists=False)
        self.assertIsNone(bound["stats"].get("upstream_reachable_xref"))

        unbound = collectionscan.run_scan(
            _FakeRegistry(), self.db,
            _FakeStorage({"ELO": [("Nothing Like It", {
                "year": 1999, "mb_release_group_ids": [_RG]})]}),
            add_artists=False)
        self.assertEqual(unbound["stats"].get("upstream_reachable_xref"), 1)

    def test_a_numeric_release_group_tag_is_not_a_musicbrainz_id(self):
        """beets writes the Discogs MASTER id into its MusicBrainz-named
        release-group field, and the bridge skips those rather than pay a round
        trip the endpoint can only 400. The counter must skip them too."""
        aid = self._artist("ELO")
        self._album(aid, "No Answer", 1971)
        summary = collectionscan.run_scan(
            _FakeRegistry(), self.db,
            _FakeStorage({"ELO": [("Nothing Like It", {
                "year": 1999, "mb_release_group_ids": ["123456"]})]}),
            add_artists=False)
        self.assertIsNone(summary["stats"].get("upstream_reachable_xref"))


class ScanRunStateTest(unittest.TestCase):
    """One owner of "a scan is running", because there are two surfaces.

    `POST /scan` and `/ui/scan` are parallel consumers of one runner. Two locks
    meant two concurrent scans writing ownership, manifests, genres and
    signatures for overlapping album ids — and each recording a signature cache
    reflecting work the other partly did.
    """

    def test_both_surfaces_share_one_lock(self):
        import main
        import web
        self.assertIs(main.SCAN_RUN, collectionscan.SCAN_RUN)
        self.assertIs(web._scan_panel.lock, collectionscan.SCAN_RUN.lock)

    def test_a_held_run_refuses_a_second_start(self):
        run = collectionscan.ScanRun()
        self.assertTrue(run.begin())
        self.assertFalse(run.begin())
        run.release()
        self.assertTrue(run.begin())
        run.release()

    def test_releasing_an_unheld_run_is_not_an_error(self):
        """The background job releases in a `finally`. A run that never
        acquired must not turn one failure into a crash on the way out."""
        collectionscan.ScanRun().release()

    def test_state_is_replaced_not_mutated(self):
        run = collectionscan.ScanRun()
        before = run.state
        run.state = {**before, "progress": {"done": 1, "total": 2}}
        self.assertEqual(before, {"summary": None, "error": None,
                                  "progress": None})


class CancellationTest(_ScanTestCase):
    """A full scan can run for hours. Before this the only way to stop one was
    to restart the container, which left the operator watching a progress bar
    with no way out and no idea what a restart would cost."""

    def _tree(self, n):
        return {f"Artist {i:02d}": [("Album", {"year": 2000})]
                for i in range(n)}

    def test_a_cancelled_run_stops_and_says_so(self):
        stop = threading.Event()
        seen: list = []

        def _progress(done, total):
            seen.append(done)
            if done == 2:
                stop.set()

        summary = collectionscan.run_scan(
            _FakeRegistry(), self.db, _FakeStorage(self._tree(20)),
            add_artists=False, progress=_progress, should_stop=stop.is_set)
        self.assertTrue(summary["cancelled"])
        self.assertGreater(summary["stats"].get("artist_dirs_cancelled", 0), 0)

    def test_what_it_already_wrote_stands(self):
        """Ownership only ever goes one way, so a prefix of a full run is a
        correct partial result rather than a half-applied change."""
        aid = self._artist("Artist 00", source_id="0")
        alb = self._album(aid, "Album", 2000)
        stop = threading.Event()
        collectionscan.run_scan(
            _FakeRegistry(), self.db, _FakeStorage(self._tree(20)),
            add_artists=False,
            progress=lambda done, total: stop.set() if done == 3 else None,
            should_stop=stop.is_set)
        self.assertTrue(self.db.get_album(alb)["owned"])

    def test_a_folder_never_visited_keeps_no_signature(self):
        """Or the next --incremental run would skip folders this one never
        looked at, and the miss would be permanent."""
        for i in range(6):
            aid = self._artist(f"Artist {i:02d}", source_id=str(i))
            self._album(aid, "Album", 2000)
        stop = threading.Event()
        stop.set()                       # cancelled before the first folder
        collectionscan.run_scan(
            _FakeRegistry(), self.db, _FakeStorage(self._tree(6)),
            add_artists=False, should_stop=stop.is_set)
        self.assertEqual(self.db.get_scan_signatures("default"), {})

    def test_an_uncancelled_run_does_not_claim_to_be_cancelled(self):
        summary = collectionscan.run_scan(
            _FakeRegistry(), self.db, _FakeStorage(self._tree(2)),
            add_artists=False, should_stop=lambda: False)
        self.assertFalse(summary["cancelled"])

    def test_cancelling_when_nothing_runs_is_refused(self):
        run = collectionscan.ScanRun()
        self.assertFalse(run.request_cancel())

    def test_a_stale_cancel_does_not_stop_the_next_run(self):
        """The gap between one run ending and the next starting is real, and a
        cancel that lands in it must not stop a run the operator never saw."""
        run = collectionscan.ScanRun()
        self.assertTrue(run.begin())
        run.request_cancel()
        run.release()
        self.assertTrue(run.begin())
        self.assertFalse(run.cancelled.is_set())
        run.release()


class StatsUnderConcurrencyTest(_ScanTestCase):
    """`stats[key] = stats.get(key, 0) + 1` is three bytecodes with a thread
    switch available between them, and every worker bumps the same counters.

    The tier counters are what P6's differential compares, so a lost increment
    reads as a disagreement between two scans rather than as the race it is.
    """

    def test_concurrent_bumps_do_not_lose_increments(self):
        stats = collectionscan._Counters()
        threads = [
            threading.Thread(target=lambda: [
                collectionscan._bump(stats, "n") for _ in range(2000)])
            for _ in range(8)
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(stats["n"], 8 * 2000)

    def test_two_folders_resolving_one_artist_do_not_double_add(self):
        """A collaboration folder and its lead's own folder both resolve to
        the same MBID, and under `workers>1` they reach the add at the same
        moment. The DB is the serialisation point -- `add_artist` returns the
        existing row when a concurrent insert wins the cross-ref race -- so
        what this pins is that the scan LETS it be, rather than pre-checking
        and racing itself."""
        registry = _FakeRegistry(
            musicbrainz=_FakeClient({f"/artist/{_MBID}": {
                "id": _MBID, "name": "Aphex Twin"}}))
        added: list = []
        tree = {f"Folder {i:02d}": [("Album", {"artist_ids": [_MBID]})]
                for i in range(12)}
        with patch("sync.add_and_sync_artist", _recording_add(self.db, added)):
            collectionscan.run_scan(
                registry, self.db, _FakeStorage(tree),
                add_artists=True, workers=8)
        rows = self.db.artists_by_normalized_name(
            collectionscan.normalize_title("Aphex Twin"))
        self.assertEqual(len(rows), 1,
                         f"{len(rows)} rows for one MBID: {rows}")

    def test_a_parallel_scan_still_produces_a_correct_result(self):
        """A SMOKE test, and deliberately labelled as one.

        It passed before `_Counters` existed, because the race it would have
        to catch is timing-dependent and does not reliably manifest on 40
        folders. The guard that actually holds the counters together is
        `test_concurrent_bumps_do_not_lose_increments`, which hammers `_bump`
        from eight threads. This one only asserts that a `workers=8` run
        reaches the same answer as a serial one -- worth having, and not
        evidence about the race.
        """
        for i in range(40):
            aid = self._artist(f"Artist {i:02d}", source_id=str(i))
            self._album(aid, "Album", 2000)
        tree = {f"Artist {i:02d}": [("Album", {"year": 2000})]
                for i in range(40)}
        summary = collectionscan.run_scan(
            _FakeRegistry(), self.db, _FakeStorage(tree),
            add_artists=False, workers=8)
        self.assertEqual(summary["stats"].get("albums_marked_owned"), 40)
        self.assertEqual(summary["stats"].get("albums_matched_via_title"), 40)


class BlocklistSnapshotTest(_ScanTestCase):
    """The blocklist is read ONCE per run, not once per folder.

    `db.blocked_artist_keys` states the contract itself: every caller resolves
    it once per operation, and that is not an optimisation -- it is what stops
    an operator's edit made mid-run from leaving one worker refusing a name
    another has already admitted. The port read it inside `is_blocked_dir`, so
    a scan re-queried it once per artist folder and once per MusicBrainz tag,
    from every worker at once.
    """

    def _counting_db(self):
        calls = []
        real = self.db.blocked_artist_keys

        def _counted():
            calls.append(1)
            return real()
        self.db.blocked_artist_keys = _counted
        return calls

    def test_a_forty_folder_scan_reads_the_blocklist_once(self):
        for i in range(40):
            aid = self._artist(f"Artist {i:02d}", source_id=str(i))
            self._album(aid, "Album", 2000)
        calls = self._counting_db()
        collectionscan.run_scan(
            _FakeRegistry(), self.db,
            _FakeStorage({f"Artist {i:02d}": [("Album", {"year": 2000})]
                          for i in range(40)}),
            add_artists=False)
        self.assertEqual(len(calls), 1)

    def test_resolution_does_not_re_read_it_per_tag(self):
        calls = self._counting_db()
        collectionscan.run_scan(
            _FakeRegistry(), self.db,
            _FakeStorage({"Nobody": [
                ("Album", {"artist_ids": [_MBID, _RG]})]}),
            add_artists=False)
        self.assertEqual(len(calls), 1)

    def test_a_caller_outside_a_run_still_gets_a_fresh_read(self):
        """`scan_dryrun` calls is_blocked_dir
        directly, with no run to snapshot from."""
        self.db.add_artist_block(name="Compilations")
        self.assertTrue(collectionscan.is_blocked_dir(self.db, "Compilations"))
        self.assertFalse(collectionscan.is_blocked_dir(self.db, "Radiohead"))


class GlobalIdFreshnessTest(_ScanTestCase):
    """Tier 4's rows come from a memo that lives for the whole run.

    Every other tier queries `get_albums_for_artist` fresh per folder. This one
    caches by (column, value), so a row a previous folder already owned is
    still cached as unowned -- and gets reported as newly owned a second time.
    The write is idempotent, so this is a defect in the REPORT rather than the
    database, and `albums_marked_owned` is a headline number on the page.
    """

    def test_an_album_owned_by_an_earlier_folder_is_not_counted_twice(self):
        rg = "cccccccc-dddd-eeee-ffff-000000000000"
        # One album row carrying a global id, reachable from two folders that
        # bind to DIFFERENT artists -- which is what tier 4 exists for.
        holder = self._artist("Holder", source_id="1")
        album = self._album(holder, "Shared Release", 2001,
                            mb_release_group_id=rg)
        self._artist("First", source_id="2")
        self._artist("Second", source_id="3")
        summary = collectionscan.run_scan(
            _FakeRegistry(), self.db,
            _FakeStorage({
                "First": [("Only Here", {"year": 2001,
                                         "mb_release_group_ids": [rg]})],
                "Second": [("Only Here", {"year": 2001,
                                          "mb_release_group_ids": [rg]})],
            }),
            add_artists=False)
        self.assertEqual(summary["stats"].get("albums_matched_via_global_id"),
                         2, "both folders should reach tier 4")
        self.assertTrue(self.db.get_album(album)["owned"])
        self.assertEqual(
            summary["stats"].get("albums_marked_owned"), 1,
            "the second folder re-reported an album the first already owned")
        self.assertEqual(summary["stats"].get("albums_already_owned"), 1)


class MemoTest(unittest.TestCase):
    def test_the_empty_value_is_declared_not_inferred_from_arity(self):
        """It used to be `None if len(key) == 1 else []` — a coincidence of the
        two call sites, not a property. A third one-argument lookup returning a
        list would get None and crash where it was used."""
        def _boom(_key):
            raise collectionscan.LookupFailed("down")

        self.assertEqual(collectionscan._Memo(_boom, empty=[])("x"), [])
        self.assertIsNone(collectionscan._Memo(_boom, empty=None)("x"))

    def test_a_failure_is_not_cached(self):
        calls = []

        def _flaky(key):
            calls.append(key)
            if len(calls) == 1:
                raise collectionscan.LookupFailed("transient")
            return {"ok": key}

        memo = collectionscan._Memo(_flaky, empty=None)
        self.assertIsNone(memo("a"))
        self.assertEqual(memo("a"), {"ok": "a"})


class DuplicateHitTest(_ScanTestCase):
    """Two artist rows returning the SAME album row is one hit, not two."""

    def test_one_album_row_reached_twice_is_written_once(self):
        aid = self._artist("Sleaford Mods", source_id="11")
        alb = self._album(aid, "Divide And Exit", 2014)
        storage_backend = _FakeStorage(
            {"Sleaford Mods": [("Divide And Exit", {"year": 2014})]})
        inv = storage_backend.inventory("Sleaford Mods")
        stats = collectionscan._Counters()
        # The same artist id twice is the cheap stand-in for two ids whose
        # discographies overlap; `_own_matched_albums` cannot tell them apart,
        # which is exactly the point.
        collectionscan._own_matched_albums(
            self.db, inv, [aid, aid], dry_run=False, stats=stats,
            resolve_album_id=None, xref=None, global_lookup=None)
        self.assertEqual(stats.get("albums_marked_owned"), 1)
        self.assertTrue(self.db.get_album(alb)["owned"])


class AdapterTest(unittest.TestCase):
    """The adapter is a translation layer and nothing else: it must not
    re-implement what `sourcelookup` does, and it must preserve the one
    distinction the resolver is built on."""

    def test_a_source_outage_becomes_LookupFailed_not_a_miss(self):
        client = _FakeClient()
        client.fail = True
        lookups = collectionscan._SourceLookups(
            _FakeRegistry(musicbrainz=client))
        with self.assertRaises(collectionscan.LookupFailed):
            lookups.mb_artist(_MBID)

    def test_a_source_that_answered_and_holds_nothing_is_a_miss(self):
        lookups = collectionscan._SourceLookups(_FakeRegistry())
        self.assertIsNone(lookups.mb_artist(_MBID))

    def test_it_goes_through_sourcelookup_rather_than_its_own_parsing(self):
        """If the adapter ever grew its own url-rels parser this would still
        pass by accident, so it asserts the call, not the answer."""
        with patch.object(sourcelookup, "musicbrainz_release_group_xref",
                          return_value={"deezer_album_id": 7}) as spy:
            lookups = collectionscan._SourceLookups(_FakeRegistry())
            self.assertEqual(lookups.mb_release_group_xref(_RG),
                             {"deezer_album_id": 7})
        self.assertEqual(spy.call_count, 1)


if __name__ == "__main__":
    unittest.main()
