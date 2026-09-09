"""The new resolver and the CLI's must reach the SAME identity decisions.

Why this exists as its own file, run now rather than left to P6:

The production differential (P6) compares album *matching* for artists already
in the database, because the CLI's dry-run returns a synthetic artist_id = -1
for an artist it would add and so cannot match albums under one. That leaves
artist *resolution* -- the tag-id ladder, the numeric Deezer/Discogs
disambiguation, the name-search refusal gate -- outside anything automated.

After the 2026-09-09 measurement showed the two matchers are behaviourally
identical, resolution became the highest-risk part of this work rather than the
second: it is where ~4,000 lines of CLI logic are DELETED rather than moved,
and it is the part no production differential can reach.

**One fixture world, two adapters.** The temptation is to write CLI fixtures
and server fixtures and check they agree, but then the test proves only that
two hand-written fixtures were made consistent. Here a single `_World` holds
the artists, and both sides are driven from it: the CLI through a fake
SeekrClient that answers the API shapes from the world, the new resolver
through a SourceLookups adapter over the same object. Neither side can see
anything the other cannot.
"""

from __future__ import annotations

import importlib.util
import sys
import tempfile
import unittest
from importlib.machinery import SourceFileLoader
from pathlib import Path

import collectionscan
from db import Database

_REPO = Path(__file__).resolve().parent.parent


def _load_cli():
    name = "_seekr_cli_under_test"
    loader = SourceFileLoader(name, str(_REPO / "seekr"))
    spec = importlib.util.spec_from_loader(name, loader)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


class _World:
    """The upstream sources, as one set of facts.

    `mb`, `deezer` and `discogs` map id -> artist body (or to the sentinel
    FAIL, meaning the lookup itself fails rather than finding nothing).
    `search` maps a query name -> the hit Discogs would answer with.
    """

    FAIL = object()

    def __init__(self, *, mb=None, deezer=None, discogs=None, search=None):
        self.mb = mb or {}
        self.deezer = deezer or {}
        self.discogs = discogs or {}
        self.search = search or {}


class _ServerLookups:
    """The new resolver's view of the world."""

    def __init__(self, world: _World):
        self._w = world

    def _get(self, table, key):
        value = table.get(key, None)
        if value is _World.FAIL:
            raise collectionscan.LookupFailed("upstream failed")
        return value

    def mb_artist(self, mb_id):
        return self._get(self._w.mb, mb_id)

    def deezer_artist(self, deezer_id):
        return self._get(self._w.deezer, int(deezer_id))

    def discogs_artist(self, discogs_id):
        return self._get(self._w.discogs, int(discogs_id))

    def search_discogs(self, name):
        return self._get(self._w.search, name)


class _FakeClient:
    """The CLI's view of the SAME world, answering what SeekrClient answers.

    `SeekrClient.get` returns the PARSED BODY on 200 and the CLI's own
    `_RequestFailed` sentinel otherwise -- it does not return a response
    object. Using the CLI's real sentinel class rather than a stand-in matters:
    `request_failed()` is an isinstance check, and `_fetch_source_artist`
    branches on `.status_code == 404` to turn a miss into None. A hand-rolled
    double that merely looked similar would send the CLI down the wrong branch
    and the differential would be comparing against a fiction.

    Paths mirror main.py's real routes.
    """

    def __init__(self, world: _World, cli):
        self._w = world
        self._cli = cli
        self.calls = []

    def _answer(self, table, key):
        value = table.get(key, None)
        if value is _World.FAIL:
            return self._cli._RequestFailed(502, "fake upstream failure")
        if value is None:
            return self._cli._RequestFailed(404, "not found")
        return value

    def get(self, path, **params):
        self.calls.append(path)
        if path.startswith("/sources/musicbrainz/artists/"):
            return self._answer(self._w.mb, path.rsplit("/", 1)[-1])
        if path.startswith("/sources/deezer/artists/"):
            return self._answer(self._w.deezer, int(path.rsplit("/", 1)[-1]))
        if path.startswith("/sources/discogs/artists/"):
            return self._answer(self._w.discogs, int(path.rsplit("/", 1)[-1]))
        if path == "/artists/search":
            hits = self._w.search.get(params.get("q"), None)
            if hits is _World.FAIL:
                return self._cli._RequestFailed(502, "fake upstream failure")
            return [hits] if hits else []
        raise AssertionError(f"the CLI asked for an unexpected path: {path}")


def _as_tuple(resolved):
    """The decision, stripped to what actually matters downstream.

    Compared rather than the objects themselves because the two sides build
    different classes; what has to agree is the identity chosen and the ids
    attached to it -- including `origins`, since that is what marks a
    name-search guess as a guess and a wrong value there is invisible until
    something downstream trusts a guess as a fact.
    """
    if resolved is None:
        return None
    return (
        resolved.source, str(resolved.source_artist_id), resolved.name,
        resolved.discogs_id, resolved.mb_id, resolved.deezer_id,
        dict(resolved.origins or {}),
    )


class _DifferentialTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not (_REPO / "seekr").exists():
            raise unittest.SkipTest(
                "the seekr CLI is gone; this differential has served its "
                "purpose and should be deleted with it")
        cls.cli = _load_cli()

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self._tmp.cleanup)
        self.db = Database(str(Path(self._tmp.name) / "t.db"))
        self.db.init()

    def _cli_ctx(self, world):
        """A _CollectionCtx wired to the fake client, with the CLI's module
        globals pointed at the same blocklist the DB holds."""
        import threading

        cli = self.cli
        # Point the CLI's module-level blocklist globals at the SAME rows the
        # DB holds, so neither side gets a different answer about what is a
        # bucket folder. The CLI reads these from a module global that
        # load_artist_blocks() normally fills from the API.
        keys, mb_ids = self.db.blocked_artist_keys()
        cli._blocked_name_keys = frozenset(keys)
        cli._blocked_mb_ids = frozenset(mb_ids)
        return cli._CollectionCtx(
            client=_FakeClient(world, cli), dry_run=True, monitor_mode="all",
            monitored_by_discogs={}, monitored_by_mb={},
            monitored_by_deezer={}, monitored_by_name={},
            monitored_lock=threading.Lock(),
            stats={}, stats_lock=threading.Lock(),
            unmatched=[], unmatched_lock=threading.Lock(),
        )

    def _both(self, world, tag_id, dir_name):
        """Resolve one tag id on both sides against the same world."""
        mine = collectionscan.resolve_tag_id(
            self.db, _ServerLookups(world), tag_id, dir_name)
        theirs = self.cli._resolve_tag_id(
            self._cli_ctx(world), tag_id, dir_name)
        return _as_tuple(mine), _as_tuple(theirs)

    def _both_by_name(self, world, dir_name):
        mine = collectionscan.resolve_from_name(
            self.db, _ServerLookups(world), dir_name)
        theirs = self.cli._resolve_from_name(self._cli_ctx(world), dir_name)
        return _as_tuple(mine), _as_tuple(theirs)


_MBID = "11111111-2222-3333-4444-555555555555"
_VA_MBID = "89ad4ac3-39f7-470e-963a-56509c546377"


class TagIdResolutionDifferentialTest(_DifferentialTest):

    def test_a_musicbrainz_id_resolves_the_same_way(self):
        world = _World(mb={_MBID: {"name": "Radiohead"}})
        mine, theirs = self._both(world, _MBID, "Radiohead")
        self.assertEqual(mine, theirs)
        self.assertEqual(mine[0], "musicbrainz")

    def test_the_various_artists_mbid_is_refused_on_both_sides(self):
        world = _World(mb={_VA_MBID: {"name": "Various Artists"}})
        mine, theirs = self._both(world, _VA_MBID, "Various Artists")
        self.assertEqual(mine, theirs)
        self.assertIsNone(mine)

    def test_a_musicbrainz_404_is_refused_on_both_sides(self):
        world = _World(mb={})
        mine, theirs = self._both(world, _MBID, "Radiohead")
        self.assertEqual(mine, theirs)
        self.assertIsNone(mine)

    def test_a_musicbrainz_api_failure_is_refused_on_both_sides(self):
        """A failure and a 404 must not be collapsed: one is evidence about
        the id, the other about the network."""
        world = _World(mb={_MBID: _World.FAIL})
        mine, theirs = self._both(world, _MBID, "Radiohead")
        self.assertEqual(mine, theirs)
        self.assertIsNone(mine)

    def test_a_numeric_id_matching_only_deezer(self):
        world = _World(deezer={99: {"name": "Portishead"}},
                       discogs={99: {"name": "Some Other Band"}})
        mine, theirs = self._both(world, "99", "Portishead")
        self.assertEqual(mine, theirs)
        self.assertEqual(mine[0], "deezer")

    def test_a_numeric_id_matching_only_discogs(self):
        world = _World(deezer={99: {"name": "Some Other Band"}},
                       discogs={99: {"name": "Portishead"}})
        mine, theirs = self._both(world, "99", "Portishead")
        self.assertEqual(mine, theirs)
        self.assertEqual(mine[0], "discogs")

    def test_a_numeric_id_matching_BOTH_prefers_discogs_on_both_sides(self):
        """The tag cannot say which namespace was meant, so this is a
        deterministic coin flip. Both sides must flip it the same way, and
        both must attach both ids."""
        world = _World(deezer={99: {"name": "Portishead"}},
                       discogs={99: {"name": "Portishead"}})
        mine, theirs = self._both(world, "99", "Portishead")
        self.assertEqual(mine, theirs)
        self.assertEqual(mine[0], "discogs")
        self.assertEqual(mine[3], 99)   # discogs_id
        self.assertEqual(mine[5], 99)   # deezer_id

    def test_a_numeric_id_matching_NEITHER_name_is_refused_on_both_sides(self):
        """The collision guard: a Discogs/Deezer id that maps to an unrelated
        artist not in the credit."""
        world = _World(deezer={99: {"name": "Unrelated"}},
                       discogs={99: {"name": "Also Unrelated"}})
        mine, theirs = self._both(world, "99", "Portishead")
        self.assertEqual(mine, theirs)
        self.assertIsNone(mine)

    def test_a_numeric_id_absent_from_both_namespaces(self):
        world = _World(deezer={}, discogs={})
        mine, theirs = self._both(world, "99", "Portishead")
        self.assertEqual(mine, theirs)
        self.assertIsNone(mine)

    def test_a_numeric_id_where_one_namespace_fails(self):
        world = _World(deezer={99: _World.FAIL},
                       discogs={99: {"name": "Unrelated"}})
        mine, theirs = self._both(world, "99", "Portishead")
        self.assertEqual(mine, theirs)
        self.assertIsNone(mine)

    def test_a_numeric_id_where_one_fails_and_the_other_matches(self):
        """A partial failure that still yields a unique name match must
        resolve, not refuse -- otherwise a flaky source turns a good tag into
        an unresolved folder."""
        world = _World(deezer={99: _World.FAIL},
                       discogs={99: {"name": "Portishead"}})
        mine, theirs = self._both(world, "99", "Portishead")
        self.assertEqual(mine, theirs)
        self.assertEqual(mine[0], "discogs")

    def test_an_unrecognised_id_format_is_refused_on_both_sides(self):
        for junk in ("not-an-id", "", "  ", "12ab34"):
            with self.subTest(tag_id=junk):
                mine, theirs = self._both(_World(), junk, "Portishead")
                self.assertEqual(mine, theirs)
                self.assertIsNone(mine)

    def test_the_name_check_runs_through_the_shared_ladder(self):
        """A folder beets wrote as `Motorhead` against Discogs' `Motörhead`,
        and a collaboration folder against one contributor. Both sides must
        route through the same ladder -- it now lives in matching.py."""
        cases = [
            ({"name": "Motörhead"}, "Motörhead"),
            ({"name": "Ray Charles"}, "Ray Charles & Milt Jackson"),
            ({"name": "Simon & Garfunkel"}, "Simon and Garfunkel"),
            ({"name": "Stereo MC's"}, "Stereo MCs"),
        ]
        for body, folder in cases:
            with self.subTest(folder=folder):
                world = _World(deezer={7: body}, discogs={})
                mine, theirs = self._both(world, "7", folder)
                self.assertEqual(mine, theirs)


class NameSearchDifferentialTest(_DifferentialTest):

    def test_a_clean_name_search_hit_resolves_the_same_way(self):
        world = _World(search={"Portishead": {
            "name": "Portishead", "discogs_id": 42, "thumb": "t.jpg"}})
        mine, theirs = self._both_by_name(world, "Portishead")
        self.assertEqual(mine, theirs)
        self.assertEqual(mine[0], "discogs")

    def test_the_guess_is_marked_as_a_guess_on_both_sides(self):
        """origins={'discogs_id': 'name'} is what stops a name-search guess
        being stored indistinguishably from an id an operator supplied. It is
        in the compared tuple deliberately."""
        world = _World(search={"Portishead": {
            "name": "Portishead", "discogs_id": 42}})
        mine, theirs = self._both_by_name(world, "Portishead")
        self.assertEqual(mine, theirs)
        self.assertEqual(mine[6], {"discogs_id": "name"})

    def test_a_contaminating_hit_is_refused_on_both_sides(self):
        """Discogs answers a query no artist could match with its nearest
        release-text hit. Binding that is a wrong owner written silently."""
        world = _World(search={"Captain Hook, Freedom Fighters": {
            "name": "Sound Era", "discogs_id": 9}})
        mine, theirs = self._both_by_name(
            world, "Captain Hook, Freedom Fighters")
        self.assertEqual(mine, theirs)
        self.assertIsNone(mine)

    def test_a_diacritic_spelling_is_accepted_on_both_sides(self):
        """The exactness arm: refusing on artist_lookup_key alone would cost
        every folder in an asciify_paths collection."""
        world = _World(search={"Motorhead": {
            "name": "Motörhead", "discogs_id": 9}})
        mine, theirs = self._both_by_name(world, "Motorhead")
        self.assertEqual(mine, theirs)
        self.assertIsNotNone(mine)

    def test_no_results_is_refused_on_both_sides(self):
        mine, theirs = self._both_by_name(_World(search={}), "Nobody At All")
        self.assertEqual(mine, theirs)
        self.assertIsNone(mine)

    def test_a_search_api_failure_is_refused_on_both_sides(self):
        world = _World(search={"Portishead": _World.FAIL})
        mine, theirs = self._both_by_name(world, "Portishead")
        self.assertEqual(mine, theirs)
        self.assertIsNone(mine)

    def test_a_bucket_folder_never_reaches_the_search_on_either_side(self):
        """Both must skip BEFORE the call: it is rate-limited, and at best it
        resolves a bucket to a junk row."""
        world = _World(search={"Various Artists": {
            "name": "Various Artists", "discogs_id": 1}})
        mine, theirs = self._both_by_name(world, "Various Artists")
        self.assertEqual(mine, theirs)
        self.assertIsNone(mine)


class LadderOrderDifferentialTest(_DifferentialTest):
    """The whole ladder, not just its rungs: tags first, name second."""

    def _both_identity(self, world, dir_name, tag_ids):
        mine = collectionscan.resolve_artist_identity(
            self.db, _ServerLookups(world), dir_name, tag_ids)
        theirs = self.cli._resolve_from_tags(
            self._cli_ctx(world), tag_ids, dir_name) if tag_ids else []
        if not theirs:
            one = self.cli._resolve_from_name(self._cli_ctx(world), dir_name)
            theirs = [one] if one is not None else []
        return [_as_tuple(r) for r in mine], [_as_tuple(r) for r in theirs]

    def test_a_resolvable_tag_stops_the_ladder_before_the_name_search(self):
        world = _World(
            mb={_MBID: {"name": "Radiohead"}},
            search={"Radiohead": {"name": "Wrong Answer", "discogs_id": 1}})
        mine, theirs = self._both_identity(world, "Radiohead", [_MBID])
        self.assertEqual(mine, theirs)
        self.assertEqual(len(mine), 1)
        self.assertEqual(mine[0][0], "musicbrainz")

    def test_an_unresolvable_tag_falls_through_to_the_name_search(self):
        world = _World(
            mb={},
            search={"Radiohead": {"name": "Radiohead", "discogs_id": 42}})
        mine, theirs = self._both_identity(world, "Radiohead", [_MBID])
        self.assertEqual(mine, theirs)
        self.assertEqual(mine[0][0], "discogs")

    def test_a_collaboration_folder_resolves_to_several_artists(self):
        """This is what lets one directory be owned under every contributor.
        Owning it under only the first leaves the rest showing it as wanted."""
        second = "22222222-3333-4444-5555-666666666666"
        world = _World(mb={_MBID: {"name": "Ray Charles"},
                           second: {"name": "Milt Jackson"}})
        mine, theirs = self._both_identity(
            world, "Ray Charles & Milt Jackson", [_MBID, second])
        self.assertEqual(mine, theirs)
        self.assertEqual(len(mine), 2)

    def test_duplicate_tag_ids_collapse_identically(self):
        world = _World(mb={_MBID: {"name": "Radiohead"}})
        mine, theirs = self._both_identity(
            world, "Radiohead", [_MBID, _MBID, _MBID])
        self.assertEqual(mine, theirs)
        self.assertEqual(len(mine), 1)

    def test_nothing_resolves_on_either_side(self):
        mine, theirs = self._both_identity(_World(), "Nobody", ["not-an-id"])
        self.assertEqual(mine, theirs)
        self.assertEqual(mine, [])


if __name__ == "__main__":
    unittest.main()
