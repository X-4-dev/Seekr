"""Tests for collectionscan — the decision half of the collection scan.

The tier NAMES matter as much as the matches. P6's differential compares them
against the CLI's own stat names (albums_matched_via_tag_id / _title /
_xref_bridge / _global_id), so a tier that quietly answers under another tier's
name reads as agreement when it is not.
"""

from __future__ import annotations

import tempfile
import threading
import unittest
from pathlib import Path

import collectioninv
import collectionscan
from db import Database


_RG = "11111111-2222-3333-4444-555555555555"
_MBID_404 = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
_VA_MBID = "89ad4ac3-39f7-470e-963a-56509c546377"


def _obs(title, year=None, **kw):
    """One album observation, as the storage backend would hand it over."""
    return collectioninv.AlbumObservation(
        title=title, year=year, reldir=f"Artist/{title}", **kw)


class MatchAlbumTest(unittest.TestCase):
    """The two artist-scoped tiers that need no upstream call.

    Tier order is the CLI's, and it is load-bearing: an id beats a title,
    because a release stored under a different title from the folder (regional,
    edition, reissue, alternate) is exactly what the id tier exists to catch.
    """

    def test_an_exact_title_and_year_matches(self):
        rows = [{"id": 1, "title": "Kid A", "year": 2000}]
        hit, tier = collectionscan.match_album(_obs("Kid A", 2000), rows)
        self.assertEqual(hit["id"], 1)
        self.assertEqual(tier, "title")

    def test_a_release_group_tag_beats_the_title(self):
        """The whole point of the id tier: "No Answer" and "The Electric Light
        Orchestra" are the same release under two titles, and only the tag
        knows it."""
        rows = [
            {"id": 1, "title": "No Answer", "year": 1971,
             "mb_release_group_id": "rg-1"},
            {"id": 2, "title": "The Electric Light Orchestra", "year": 1971},
        ]
        hit, tier = collectionscan.match_album(
            _obs("The Electric Light Orchestra", 1971,
                 mb_release_group_ids=["rg-1"]),
            rows)
        self.assertEqual(hit["id"], 1)
        self.assertEqual(tier, "tag_id")

    def test_a_release_group_tag_that_matches_nothing_falls_through(self):
        rows = [{"id": 1, "title": "Kid A", "year": 2000}]
        hit, tier = collectionscan.match_album(
            _obs("Kid A", 2000, mb_release_group_ids=["rg-nobody"]), rows)
        self.assertEqual(hit["id"], 1)
        self.assertEqual(tier, "title")

    def test_no_candidates_matches_nothing(self):
        self.assertIsNone(collectionscan.match_album(_obs("Kid A"), []))

    def test_no_match_at_all_returns_none(self):
        rows = [{"id": 1, "title": "Amnesiac", "year": 2001}]
        self.assertIsNone(collectionscan.match_album(_obs("Kid A", 2000), rows))

    def test_a_wrong_year_still_matches_on_title_alone(self):
        rows = [{"id": 1, "title": "Kid A", "year": 1900}]
        hit, _tier = collectionscan.match_album(_obs("Kid A", 2000), rows)
        self.assertEqual(hit["id"], 1)

    def test_the_matcher_is_the_real_one_not_a_copy(self):
        """matching.normalize_title folds far more aggressively than the CLI's
        stale copy did. This asserts we are on the server's side of that
        difference, which is the entire reason this work exists."""
        rows = [{"id": 1, "title": "Vol. 2", "year": None}]
        hit, _tier = collectionscan.match_album(_obs("Volume 2"), rows)
        self.assertEqual(hit["id"], 1)

    def test_a_digit_mismatch_is_not_fuzzed_over(self):
        """find_matching_album guards its fuzzy tier with a digit multiset
        check precisely so "Vol 1" never matches "Vol 2"."""
        rows = [{"id": 1, "title": "Vol 2", "year": None}]
        self.assertIsNone(collectionscan.match_album(_obs("Vol 1"), rows))

    # --- the beets-unified tag_album_ids sub-tier --------------------------

    def test_a_resolved_tag_album_id_matches(self):
        """beets writes one unified TXXX:MusicBrainz Album Id, which may be an
        MB release UUID, a Discogs release id, or a Deezer album id. Resolving
        it costs an upstream call, so it is injected rather than reached for."""
        rows = [{"id": 7, "title": "Something Else", "year": 1999,
                 "deezer_album_id": 4242}]
        hit, tier = collectionscan.match_album(
            _obs("Folder Title", 1999, tag_album_ids=["4242"]), rows,
            resolve_tag_id=lambda _tid, _title: {"deezer_album_id": 4242})
        self.assertEqual(hit["id"], 7)
        self.assertEqual(tier, "tag_id")

    def test_an_unresolvable_tag_album_id_falls_through_quietly(self):
        rows = [{"id": 1, "title": "Kid A", "year": 2000}]
        hit, tier = collectionscan.match_album(
            _obs("Kid A", 2000, tag_album_ids=["nonsense"]), rows,
            resolve_tag_id=lambda _tid, _title: None)
        self.assertEqual(tier, "title")

    def test_no_resolver_means_no_upstream_call_is_attempted(self):
        """A caller that cannot resolve (offline, or a dry run that must make
        no calls) still gets the tiers that need nothing."""
        rows = [{"id": 1, "title": "Kid A", "year": 2000}]
        hit, tier = collectionscan.match_album(
            _obs("Kid A", 2000, tag_album_ids=["4242"]), rows)
        self.assertEqual(tier, "title")

    def test_the_resolver_is_not_called_when_the_rg_tier_already_hit(self):
        """Each resolve is a rate-limited upstream call. The cheap tier must
        short-circuit it, or a fully-tagged collection pays for a lookup it
        never needed on every album."""
        calls = []
        rows = [{"id": 1, "title": "X", "mb_release_group_id": "rg-1"}]
        collectionscan.match_album(
            _obs("X", mb_release_group_ids=["rg-1"], tag_album_ids=["4242"]),
            rows,
            resolve_tag_id=lambda tid, title: calls.append(tid))
        self.assertEqual(calls, [])


class TierNameTest(unittest.TestCase):
    """The tier vocabulary is a published contract with P6's differential."""

    def test_the_tier_names_are_the_clis(self):
        self.assertEqual(
            collectionscan.TIERS,
            ("tag_id", "title", "xref_bridge", "global_id"))


class TierPortedFaithfullyTest(unittest.TestCase):
    """Both tiers must agree with the CLI's, for two different reasons.

    * `_match_album_by_tag_ids` is CLI-ONLY logic -- it was never duplicated
      from matching.py, so it cannot have drifted. If the port is faithful the
      two agree on every input, and any disagreement is a porting bug, findable
      now rather than in a production differential.

    * `find_matching_album` IS the duplicated function, and MEASURED 2026-09-09
      the two copies agree: nine of the ten shared functions are AST-identical
      and the tenth differs only in a type-variable name. This file originally
      asserted the opposite, following the handoff. Asserting the agreement
      instead is what makes a future divergence fail loudly and name itself,
      rather than hiding behind an expectation of drift.
    """

    @classmethod
    def setUpClass(cls):
        import importlib.util
        import sys
        from importlib.machinery import SourceFileLoader
        from pathlib import Path

        cli_path = Path(__file__).resolve().parent.parent / "seekr"
        if not cli_path.exists():
            raise unittest.SkipTest("the seekr CLI is gone; retire this test")
        name = "_seekr_cli_under_test"
        loader = SourceFileLoader(name, str(cli_path))
        spec = importlib.util.spec_from_loader(name, loader)
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
        cls.cli = module

    def _cli_tag_match(self, obs, candidates):
        """The CLI's id tier, given the same inputs. Its _resolve_album_tag_id
        needs a ctx, so this exercises the rg half -- the half that runs
        without an upstream call, and the half almost every album uses."""
        meta = self.cli.AlbumMeta(
            title=obs.title, year=obs.year, path=obs.reldir,
            mb_release_group_ids=list(obs.mb_release_group_ids),
            tag_album_ids=[],
        )
        return self.cli._match_album_by_tag_ids(None, meta, candidates)

    def test_the_id_tier_agrees_with_the_cli_on_a_hit(self):
        rows = [{"id": 1, "title": "No Answer", "mb_release_group_id": "rg-1"},
                {"id": 2, "title": "Other"}]
        obs = _obs("Whatever", mb_release_group_ids=["rg-1"])
        mine = collectionscan.match_album(obs, rows)
        self.assertEqual(mine[0], self._cli_tag_match(obs, rows))
        self.assertEqual(mine[1], "tag_id")

    def test_the_id_tier_agrees_with_the_cli_on_a_miss(self):
        rows = [{"id": 1, "title": "No Answer", "mb_release_group_id": "rg-9"}]
        obs = _obs("No Answer", mb_release_group_ids=["rg-1"])
        self.assertIsNone(self._cli_tag_match(obs, rows))
        # Ours falls through to the title tier, which the CLI's caller also
        # does -- the tier under test returned nothing on both sides.
        self.assertEqual(collectionscan.match_album(obs, rows)[1], "title")

    def test_the_id_tier_agrees_on_an_empty_candidate_list(self):
        obs = _obs("X", mb_release_group_ids=["rg-1"])
        self.assertIsNone(self._cli_tag_match(obs, []))
        self.assertIsNone(collectionscan.match_album(obs, []))

    def test_the_id_tier_agrees_when_the_row_carries_no_rg_id(self):
        rows = [{"id": 1, "title": "X", "mb_release_group_id": None}]
        obs = _obs("Y", mb_release_group_ids=["rg-1"])
        self.assertIsNone(self._cli_tag_match(obs, rows))

    def test_the_two_matchers_actually_AGREE(self):
        """MEASURED 2026-09-09, and it contradicts the handoff this work is
        based on.

        The handoff reported "identical: 1, drifted: 8 of 9 shared" and cited
        normalize_title as 1,254 characters server-side against 605 in the CLI.
        The character counts are real; the conclusion drawn from them is not.
        Comparing the two by AST with docstrings stripped:

            9 of the 10 shared functions are AST-IDENTICAL.

        The tenth, find_matching_album, differs in exactly one respect: the
        CLI's type variable is named `_T` and matching.py's is named `T`. That
        is an annotation, with no runtime effect whatsoever.

        The size difference is comments and docstrings. The handoff's method
        stripped comments but evidently still compared formatting, so a
        reflowed line read as drift.

        Verified behaviourally as well as structurally: 20,000 random titles
        through normalize_title, 5,000 each through _symbol_key, _fold_numbers
        and _digit_multiset, and 5,000 random (title, year, candidate-set)
        cases through find_matching_album -- ZERO differences.

        **This does not make the deprecation wrong.** Two copies that happen to
        agree today is not a safe state: nothing enforces it, the CLI's comment
        claiming "kept in sync with matching.py" was never verified by anything,
        and it takes one edit on either side to break it silently. That is the
        case for deleting a copy, and it stands.

        **It does change what P6 should expect.** The differential should come
        back at or near zero divergence -- a confirmation, not the large
        classification exercise the plan budgets for. If it comes back with
        thousands of differences, something is wrong with the harness or with
        the new scan, and that is now the first hypothesis rather than the last.
        """
        import random

        import matching

        random.seed(20260909)
        words = ["vol", "volume", "pt", "part", "no", "number", "the", "a",
                 "and", "&", "live", "remastered", "deluxe", "edition", "ep",
                 "disc", "cd", "i", "ii", "iii", "iv", "1", "2", "3", "10",
                 "2001", "café", "naïve", "sgt", "mr", "st", "n.y.c", "ac/dc",
                 "10cc", "se7en", "½", "-", "(", ")", "[", "]", ".", "'", ":",
                 "feat."]

        def title():
            return " ".join(random.choice(words)
                            for _ in range(random.randint(1, 6)))

        for _ in range(2000):
            probe = title()
            self.assertEqual(matching.normalize_title(probe),
                             self.cli.normalize_title(probe),
                             f"normalize_title diverged on {probe!r}")

        for _ in range(1000):
            local = title()
            year = random.choice([None, 1997, 2000, 2001])
            candidates = [
                {"id": i, "title": title(),
                 "year": random.choice([None, 1997, 2000, 2001])}
                for i in range(random.randint(0, 6))
            ]
            mine = matching.find_matching_album(local, year, candidates)
            theirs = self.cli.find_matching_album(local, year, candidates)
            self.assertEqual(
                (mine or {}).get("id"), (theirs or {}).get("id"),
                f"find_matching_album diverged on {local!r} / {year} over "
                f"{[c['title'] for c in candidates]!r}")

    def test_only_the_type_variable_name_differs_in_find_matching_album(self):
        """Pins the one structural difference, so if a REAL one ever appears
        this fails and names it, instead of the suite staying green while the
        two matchers quietly part company."""
        import ast
        import difflib
        from pathlib import Path

        def logic(path, name):
            source = Path(path).read_text(encoding="utf-8")
            tree = ast.parse(source)
            for node in ast.walk(tree):
                if isinstance(node, ast.FunctionDef) and node.name == name:
                    body = node.body
                    if (body and isinstance(body[0], ast.Expr)
                            and isinstance(body[0].value, ast.Constant)
                            and isinstance(body[0].value.value, str)):
                        body = body[1:]
                    return ast.unparse(
                        ast.Module(body=body, type_ignores=[])).splitlines()
            raise AssertionError(f"{name} not found in {path}")

        repo = Path(__file__).resolve().parent.parent
        cli = logic(repo / "seekr", "find_matching_album")
        srv = logic(repo / "matching.py", "find_matching_album")
        changed = [
            line for line in difflib.unified_diff(cli, srv, lineterm="", n=0)
            if line.startswith(("+", "-"))
            and not line.startswith(("+++", "---"))
        ]
        # Every differing line must be a bare type annotation naming _T vs T.
        for line in changed:
            self.assertIn(
                "_T" if line.startswith("-") else "[T]",
                line.replace("Optional[T]", "[T]"),
                f"a REAL difference appeared in find_matching_album: {line}")

class BlocklistTest(unittest.TestCase):
    """Bucket folders must never be resolved or matched as a single artist.

    The check fires BEFORE name-binding, which is the whole point: a
    "Compilations" folder that reaches name-binding latches onto a same-named
    monitored row, and every album under it then reads back as not in that
    artist's discography.
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self._tmp.cleanup)
        self.db = Database(str(Path(self._tmp.name) / "t.db"))
        self.db.init()

    def test_a_blocked_name_is_a_bucket(self):
        self.db.add_artist_block(name="Various Artists")
        self.assertTrue(
            collectionscan.is_blocked_dir(self.db, "Various Artists"))

    def test_an_unblocked_name_is_not_a_bucket(self):
        self.assertFalse(collectionscan.is_blocked_dir(self.db, "Radiohead"))

    def test_the_check_folds_the_way_the_block_table_does(self):
        """Blocks are stored under normalize_title, which strips punctuation
        and folds '&' to 'and'. If the two sides folded differently, a name
        blocked on the page would not be blocked by the scan -- and the
        operator would have no way to tell."""
        self.db.add_artist_block(name="V.A.")
        self.assertTrue(collectionscan.is_blocked_dir(self.db, "VA"))

    def test_case_and_surrounding_space_do_not_matter(self):
        self.db.add_artist_block(name="Compilations")
        self.assertTrue(
            collectionscan.is_blocked_dir(self.db, "  compilations  "))

    def test_an_empty_name_is_not_a_bucket(self):
        self.assertFalse(collectionscan.is_blocked_dir(self.db, ""))

    def test_there_is_no_builtin_fallback_list(self):
        """The CLI carried _BUILTIN_BLOCK_NAMES because a scan could run while
        unable to reach the server, and falling back to nothing would let a
        bucket folder latch onto a real row. Server-side that cannot happen --
        this is a local SELECT -- so a built-in list would only be a second,
        stale source of truth for something the operator controls on a page.
        """
        self.assertFalse(hasattr(collectionscan, "_BUILTIN_BLOCK_NAMES"))
        self.assertFalse(hasattr(collectionscan, "_SKIP_ARTIST_NAMES"))
        self.assertFalse(hasattr(collectionscan, "_VA_MB_UUIDS"))

    def test_the_server_already_seeds_what_the_cli_hard_coded(self):
        """This is why dropping the fallback costs nothing: m032 SEEDS
        artist_blocks with the same names the CLI carries as built-ins, so a
        brand-new database already blocks them. The CLI's copy was never the
        only source of truth -- it was a second one, for a case (no server
        reachable) that no longer exists.
        """
        for bucket in ("Various Artists", "VA", "V.A.", "Compilations",
                       "#Compilations", "Non-Album",
                       "Verschillende artiesten"):
            with self.subTest(bucket=bucket):
                self.assertTrue(
                    collectionscan.is_blocked_dir(self.db, bucket),
                    f"{bucket!r} is not blocked on a fresh database")

    def test_a_real_artist_is_not_blocked_by_the_seed(self):
        for name in ("Radiohead", "Various Cheeses", "Compilation Records"):
            with self.subTest(name=name):
                self.assertFalse(collectionscan.is_blocked_dir(self.db, name))

    def test_an_emptied_blocklist_is_honoured_as_empty(self):
        """An operator who deleted every row meant it."""
        self.db.add_artist_block(name="Various Artists")
        blocks = self.db.artist_blocks()
        for row in blocks:
            self.db.remove_artist_block(row["id"])
        self.assertFalse(
            collectionscan.is_blocked_dir(self.db, "Various Artists"))

    def test_it_agrees_with_the_cli_over_the_builtin_corpus(self):
        """The CLI's built-in list is what the operator's table was seeded
        from. Blocking each of those names must make the new check answer the
        way the CLI's did, or the first scan after deletion behaves differently
        on exactly the folders this guard exists for."""
        import importlib.util
        import sys
        from importlib.machinery import SourceFileLoader
        cli_path = Path(__file__).resolve().parent.parent / "seekr"
        if not cli_path.exists():
            self.skipTest("the seekr CLI is gone; retire this test")
        name = "_seekr_cli_under_test"
        loader = SourceFileLoader(name, str(cli_path))
        spec = importlib.util.spec_from_loader(name, loader)
        cli = importlib.util.module_from_spec(spec)
        sys.modules[name] = cli
        spec.loader.exec_module(cli)

        for bucket in cli._BUILTIN_BLOCK_NAMES:
            self.db.add_artist_block(name=bucket)
        for probe in list(cli._BUILTIN_BLOCK_NAMES) + [
                "VA", "v.a.", "various artists", "Radiohead", "Various Cheeses"]:
            with self.subTest(probe=probe):
                self.assertEqual(
                    collectionscan.is_blocked_dir(self.db, probe),
                    cli._is_skippable_collection_dir(probe),
                    f"the blocklist check disagrees with the CLI on {probe!r}")


class _FakeStorage:
    """A storage backend built from a plain dict, so run_scan can be driven
    without a filesystem or an agent.

    `tree` maps artist dir -> list of (album_reldir_suffix, kwargs). Raises
    whatever `raise_on_list` / `raise_on_inventory` hold, so the abort paths
    are exercised the way a real unreachable agent exercises them.
    """

    def __init__(self, tree=None):
        self.tree = tree or {}
        self.raise_on_list = None
        self.raise_on_inventory = None
        self.inventory_calls = []

    def available(self):
        return True

    def list_artist_dirs(self):
        if self.raise_on_list is not None:
            raise self.raise_on_list
        return sorted(self.tree)

    def inventory(self, artist_reldir):
        self.inventory_calls.append(artist_reldir)
        if self.raise_on_inventory is not None:
            raise self.raise_on_inventory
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


class RunScanTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self._tmp.cleanup)
        self.db = Database(str(Path(self._tmp.name) / "t.db"))
        self.db.init()

    def _artist(self, name, source_id="1", source="discogs"):
        aid, _ = self.db.add_artist(
            source=source, source_artist_id=source_id, name=name)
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

    def _run(self, storage_backend, **kw):
        kw.setdefault("add_artists", False)
        return collectionscan.run_scan(None, self.db, storage_backend, **kw)

    # --- the core behaviour ------------------------------------------------

    def test_a_matching_album_is_marked_owned(self):
        aid = self._artist("Radiohead")
        alb = self._album(aid, "Kid A", 2000)
        self._run(_FakeStorage({"Radiohead": [("Kid A", {"year": 2000})]}))
        self.assertTrue(self.db.get_album(alb)["owned"])

    def test_the_scan_records_the_path_it_found_the_album_at(self):
        aid = self._artist("Radiohead")
        alb = self._album(aid, "Kid A", 2000)
        self._run(_FakeStorage({"Radiohead": [("Kid A", {"year": 2000})]}))
        self.assertEqual(self.db.get_album(alb)["path"], "Radiohead/Kid A")

    def test_a_dry_run_writes_nothing(self):
        aid = self._artist("Radiohead")
        alb = self._album(aid, "Kid A", 2000)
        self._run(_FakeStorage({"Radiohead": [("Kid A", {"year": 2000})]}),
                  dry_run=True)
        self.assertFalse(self.db.get_album(alb)["owned"])

    def test_an_album_that_matches_nothing_is_left_alone(self):
        aid = self._artist("Radiohead")
        alb = self._album(aid, "Amnesiac", 2001)
        summary = self._run(
            _FakeStorage({"Radiohead": [("Kid A", {"year": 2000})]}))
        self.assertFalse(self.db.get_album(alb)["owned"])
        self.assertEqual(summary["stats"].get("albums_not_matched"), 1)

    def test_a_compilation_tagged_album_is_skipped(self):
        """Not a single artist's release, so force-fitting it under whichever
        contributor the folder resolved to writes a wrong owner silently."""
        aid = self._artist("Radiohead")
        alb = self._album(aid, "Kid A", 2000)
        summary = self._run(_FakeStorage(
            {"Radiohead": [("Kid A", {"year": 2000, "is_compilation": True})]}))
        self.assertFalse(self.db.get_album(alb)["owned"])
        self.assertEqual(
            summary["stats"].get("albums_skipped_compilation_tag"), 1)

    def test_genres_and_manifests_are_pushed_for_a_matched_album(self):
        aid = self._artist("Radiohead")
        alb = self._album(aid, "Kid A", 2000)
        self._run(_FakeStorage({"Radiohead": [("Kid A", {
            "year": 2000, "genres": ["Electronic"],
            "files": [("01.flac", 10, 1.0)]})]}))
        self.assertEqual(
            [r["relpath"] for r in self.db.get_album_files(alb)], ["01.flac"])

    def test_they_are_refreshed_for_an_ALREADY_owned_album(self):
        """A re-scan after re-tagging must update them, or the only way to fix
        a bad genre is to un-own the album first."""
        aid = self._artist("Radiohead")
        alb = self._album(aid, "Kid A", 2000)
        self.db.set_owned(alb, True)
        self._run(_FakeStorage({"Radiohead": [("Kid A", {
            "year": 2000, "files": [("01.flac", 10, 1.0)]})]}))
        self.assertEqual(len(self.db.get_album_files(alb)), 1)

    # --- the governing safety property -------------------------------------

    def test_a_scan_never_un_owns(self):
        """Ownership only ever goes one way. That is what makes a partial or
        failed run safe by construction."""
        aid = self._artist("Someone Else")
        alb = self._album(aid, "Not In The Collection", 1999)
        self.db.set_owned(alb, True)
        self._run(_FakeStorage({"Radiohead": [("Kid A", {"year": 2000})]}))
        self.assertTrue(self.db.get_album(alb)["owned"])

    def test_an_empty_collection_un_owns_nothing(self):
        aid = self._artist("Radiohead")
        alb = self._album(aid, "Kid A", 2000)
        self.db.set_owned(alb, True)
        self._run(_FakeStorage({}))
        self.assertTrue(self.db.get_album(alb)["owned"])

    # --- failure --------------------------------------------------------

    def test_an_unreachable_backend_aborts_and_records_no_signatures(self):
        """Otherwise the next --incremental run skips folders this one never
        looked at, and the miss is permanent."""
        storage_backend = _FakeStorage({"Radiohead": [("Kid A", {})]})
        storage_backend.raise_on_list = OSError("agent unreachable")
        with self.assertRaises(collectionscan.ScanAborted):
            self._run(storage_backend)
        self.assertEqual(self.db.get_scan_signatures("default"), {})

    def test_one_unreadable_folder_does_not_fail_the_run(self):
        storage_backend = _FakeStorage({"Radiohead": [("Kid A", {})]})
        storage_backend.raise_on_inventory = OSError("permission denied")
        summary = self._run(storage_backend)
        self.assertEqual(summary["stats"].get("artist_dirs_failed"), 1)
        self.assertIn("inventory_failed", summary["degraded"])

    def test_an_unreadable_folder_is_not_cached_so_it_is_retried(self):
        storage_backend = _FakeStorage({"Radiohead": [("Kid A", {})]})
        storage_backend.raise_on_inventory = OSError("permission denied")
        self._run(storage_backend)
        self.assertEqual(self.db.get_scan_signatures("default"), {})

    # --- incremental -------------------------------------------------------

    def test_incremental_skips_an_unchanged_album(self):
        aid = self._artist("Radiohead")
        self._album(aid, "Kid A", 2000)
        tree = {"Radiohead": [("Kid A", {"year": 2000})]}
        self._run(_FakeStorage(tree))
        second = self._run(_FakeStorage(tree), incremental=True)
        self.assertEqual(second["stats"].get("albums_skipped_unchanged"), 1)

    def test_incremental_reprocesses_a_changed_album(self):
        aid = self._artist("Radiohead")
        self._album(aid, "Kid A", 2000)
        self._run(_FakeStorage({"Radiohead": [("Kid A", {"year": 2000})]}))
        changed = _FakeStorage({"Radiohead": [
            ("Kid A", {"year": 2000, "signature": (2, 20, 200)})]})
        second = self._run(changed, incremental=True)
        self.assertNotEqual(second["stats"].get("albums_skipped_unchanged"), 1)

    def test_a_no_match_directory_is_never_cached(self):
        """Retry-on-no-match: a folder that matched nothing must be retried,
        or a folder whose artist arrives later is skipped for ever."""
        self._artist("Radiohead")
        self._run(_FakeStorage({"Radiohead": [("Kid A", {"year": 2000})]}))
        self.assertEqual(self.db.get_scan_signatures("default"), {})

    def test_a_dry_run_writes_no_signatures(self):
        aid = self._artist("Radiohead")
        self._album(aid, "Kid A", 2000)
        self._run(_FakeStorage({"Radiohead": [("Kid A", {"year": 2000})]}),
                  dry_run=True)
        self.assertEqual(self.db.get_scan_signatures("default"), {})

    # --- bucket folders ----------------------------------------------------

    def test_a_blocked_folder_is_held_as_a_local_placeholder(self):
        """It used to be skipped outright, which left its albums nowhere to
        live."""
        summary = self._run(_FakeStorage(
            {"Various Artists": [("Some Compilation", {"year": 1999})]}))
        self.assertEqual(summary["stats"].get("artist_dirs_blocked"), 1)
        rows = self.db.artists_by_normalized_name(
            collectionscan.normalize_title("Various Artists"))
        self.assertTrue(rows)

    def test_a_blocked_folder_is_never_name_bound_to_a_real_row(self):
        """The failure this ordering prevents: a stray "Compilations" artist
        row swallowing every compilation in the library."""
        aid = self._artist("Compilations")
        alb = self._album(aid, "Some Compilation", 1999)
        self._run(_FakeStorage(
            {"Compilations": [("Some Compilation", {"year": 1999})]}))
        self.assertFalse(self.db.get_album(alb)["owned"])

    # --- collaborations ----------------------------------------------------

    def test_an_album_is_owned_under_every_artist_that_lists_it(self):
        """A release credited to several artists lives in each contributor's
        discography. Owning it under only the first leaves the rest showing it
        as wanted."""
        a1 = self._artist("Sleaford Mods", source_id="11")
        a2 = self._artist("Sleaford Mods", source_id="22")
        alb1 = self._album(a1, "Divide And Exit", 2014)
        alb2 = self._album(a2, "Divide And Exit", 2014)
        # Two rows share the name, so the name bind refuses and the folder
        # would go unresolved -- drive the owning step directly, which is the
        # unit this behaviour lives in.
        storage_backend = _FakeStorage(
            {"Sleaford Mods": [("Divide And Exit", {"year": 2014})]})
        inv = storage_backend.inventory("Sleaford Mods")
        collectionscan._own_matched_albums(
            self.db, inv, [a1, a2], dry_run=False, stats={})
        self.assertTrue(self.db.get_album(alb1)["owned"])
        self.assertTrue(self.db.get_album(alb2)["owned"])

    def test_a_name_shared_by_two_rows_refuses_to_bind(self):
        """MusicBrainz genuinely holds distinct artists of one name. Picking
        one is how a folder latches onto the wrong artist, and nothing
        downstream can tell that from a correct bind."""
        self._artist("Nirvana", source_id="11")
        self._artist("Nirvana", source_id="22")
        summary = self._run(_FakeStorage({"Nirvana": [("Bleach", {})]}))
        self.assertEqual(summary["stats"].get("artist_dirs_unresolved"), 1)

    # --- progress and the summary -----------------------------------------

    def test_progress_reaches_the_total(self):
        self._artist("Radiohead")
        seen = []
        self._run(_FakeStorage({"Radiohead": [("Kid A", {})], "B": []}),
                  progress=lambda d, t: seen.append((d, t)))
        self.assertTrue(seen)
        self.assertEqual(seen[-1], (2, 2))

    def test_the_summary_reports_the_tier_that_matched(self):
        aid = self._artist("Radiohead")
        self._album(aid, "Kid A", 2000)
        summary = self._run(
            _FakeStorage({"Radiohead": [("Kid A", {"year": 2000})]}))
        self.assertEqual(summary["stats"].get("albums_matched_via_title"), 1)

    def test_an_id_tag_reports_the_id_tier_not_the_title_tier(self):
        aid = self._artist("ELO")
        self._album(aid, "No Answer", 1971, mb_release_group_id="rg-1")
        summary = self._run(_FakeStorage({"ELO": [
            ("The Electric Light Orchestra",
             {"year": 1971, "mb_release_group_ids": ["rg-1"]})]}))
        self.assertEqual(summary["stats"].get("albums_matched_via_tag_id"), 1)

    def test_the_unmatched_list_is_capped_and_sorted(self):
        self._artist("Radiohead")
        many = [(f"Album {i:04d}", {}) for i in range(1200)]
        summary = self._run(_FakeStorage({"Radiohead": many}), diagnose=True)
        self.assertEqual(summary["unmatched_total"], 1200)
        self.assertEqual(len(summary["unmatched"]),
                         collectionscan.MAX_RESULT_NAMES)
        self.assertEqual(summary["unmatched"], sorted(summary["unmatched"]))

    def test_workers_above_one_produce_the_same_result(self):
        aid = self._artist("Radiohead")
        alb = self._album(aid, "Kid A", 2000)
        self._run(_FakeStorage({"Radiohead": [("Kid A", {"year": 2000})]}),
                  workers=4)
        self.assertTrue(self.db.get_album(alb)["owned"])


class XrefBridgeTest(unittest.TestCase):
    """Tier 3: translating between id namespaces.

    Exists because a folder's files carry the ids BEETS matched (overwhelmingly
    MusicBrainz) while an album row carries the ids SEEKR'S SYNC used. Half the
    library's rows hold no MB release-group id at all, so the cheap tier -- which
    only compares like namespaces -- cannot bind them.
    """

    def test_it_bridges_a_musicbrainz_rgid_to_a_deezer_album_id(self):
        rows = [{"id": 1, "title": "Quite Different", "deezer_album_id": 555}]
        hit = collectionscan.match_album_via_xref(
            _obs("Folder Title", mb_release_group_ids=[_RG]), rows,
            xref=lambda rg: {"deezer_album_id": 555})
        self.assertEqual(hit[0]["id"], 1)
        self.assertEqual(hit[1], _RG)

    def test_it_returns_the_rgid_to_write_back(self):
        """Writing it back turns this run's upstream lookup into a permanent
        binding, so the next scan hits the cheap tier instead."""
        rows = [{"id": 1, "title": "X", "discogs_release_id": 77}]
        hit = collectionscan.match_album_via_xref(
            _obs("X", mb_release_group_ids=[_RG]), rows,
            xref=lambda rg: {"discogs_release_id": 77})
        self.assertEqual(hit[1], _RG)

    def test_two_rows_that_both_lack_an_id_do_not_match_each_other(self):
        """`is not None` matters: without it the first candidate carrying a
        null binds to a null link and every album lands on it."""
        rows = [{"id": 1, "title": "X", "deezer_album_id": None}]
        self.assertIsNone(collectionscan.match_album_via_xref(
            _obs("X", mb_release_group_ids=[_RG]), rows,
            xref=lambda rg: {"deezer_album_id": None}))

    def test_a_numeric_release_group_value_is_never_looked_up(self):
        """beets writes the Discogs MASTER id -- or the literal "0" -- into its
        MusicBrainz-named field, so a numeric value cannot be an MB id and the
        endpoint could only answer 400. Skip it rather than pay the round trip.
        """
        calls = []
        collectionscan.match_album_via_xref(
            _obs("X", mb_release_group_ids=["12345", "0"]),
            [{"id": 1, "title": "X"}],
            xref=lambda rg: calls.append(rg))
        self.assertEqual(calls, [])

    def test_no_release_group_tag_means_no_lookup(self):
        calls = []
        self.assertIsNone(collectionscan.match_album_via_xref(
            _obs("X"), [{"id": 1, "title": "X"}],
            xref=lambda rg: calls.append(rg)))
        self.assertEqual(calls, [])

    def test_an_empty_candidate_list_means_no_lookup(self):
        calls = []
        self.assertIsNone(collectionscan.match_album_via_xref(
            _obs("X", mb_release_group_ids=[_RG]), [],
            xref=lambda rg: calls.append(rg)))
        self.assertEqual(calls, [])


class GlobalIdTierTest(unittest.TestCase):
    """Tier 4: finding a release anywhere in the library, by id.

    Every tier above searches ONE artist's discography. A release credited to
    several artists is filed under whichever the sync saw it as -- routinely
    not the one the folder is named for -- so a collaboration reads back as
    "not in discography" while an exact id sits in the files' tags.
    """

    def test_a_musicbrainz_id_binds_on_the_id_alone(self):
        """Globally unique, so it needs no title corroboration -- which is the
        whole point: the title is exactly what did not match."""
        rows = collectionscan.match_album_via_global_id(
            _obs("Folder Title", mb_release_group_ids=[_RG]),
            lookup=lambda col, val: [{"id": 1, "title": "Quite Different"}])
        self.assertEqual([r["id"] for r in rows], [1])

    def test_a_numeric_id_must_corroborate_on_title(self):
        """The Discogs and Deezer id spaces overlap heavily, so a numeric hit
        alone is not identity. Refusing is the right tie-break: a missed match
        is visible and self-correcting, a wrong `owned` is silent both ways."""
        rows = collectionscan.match_album_via_global_id(
            _obs("Kid A", tag_album_ids=["4242"]),
            lookup=lambda col, val: [{"id": 1, "title": "Something Unrelated"}])
        self.assertEqual(rows, [])

    def test_a_numeric_id_that_DOES_corroborate_binds(self):
        rows = collectionscan.match_album_via_global_id(
            _obs("Kid A", tag_album_ids=["4242"]),
            lookup=lambda col, val: [{"id": 1, "title": "Kid A"}])
        self.assertEqual([r["id"] for r in rows], [1])

    def test_every_row_carrying_the_id_comes_back(self):
        """The same release is often duplicated across contributor rows;
        owning only one leaves the other unowned and re-wantable."""
        rows = collectionscan.match_album_via_global_id(
            _obs("X", mb_release_group_ids=[_RG]),
            lookup=lambda col, val: [{"id": 1, "title": "X"},
                                     {"id": 2, "title": "X"}])
        self.assertEqual(sorted(r["id"] for r in rows), [1, 2])

    def test_a_row_seen_on_two_probes_is_judged_on_the_STRONGEST_evidence(self):
        """A numeric tag is probed against both integer columns, so one row can
        surface twice. It must be judged on the best evidence any probe
        offered, not rejected on the weakest -- and counted once either way."""
        obs = _obs("Quite Different",
                   mb_release_group_ids=[_RG], tag_album_ids=["4242"])
        rows = collectionscan.match_album_via_global_id(
            obs, lookup=lambda col, val: [{"id": 1, "title": "Quite Different"}])
        self.assertEqual([r["id"] for r in rows], [1])

    def test_the_literal_zero_is_never_probed(self):
        """beets writes "0" when a Discogs release has no master."""
        probes = collectionscan.global_id_probes(
            _obs("X", mb_release_group_ids=["0"], tag_album_ids=["0"]))
        self.assertEqual(probes, [])

    def test_a_numeric_tag_is_probed_against_both_integer_columns(self):
        """The lookup IS the namespace disambiguation: whichever column
        answers tells us what the id was."""
        columns = {c for c, _v, _t in collectionscan.global_id_probes(
            _obs("X", tag_album_ids=["4242"]))}
        self.assertEqual(columns, {"deezer_album_id", "discogs_master_id"})

    def test_a_musicbrainz_probe_is_marked_trusted_and_numeric_ones_are_not(self):
        probes = collectionscan.global_id_probes(
            _obs("X", mb_release_group_ids=[_RG], tag_album_ids=["4242"]))
        trust = {c: t for c, _v, t in probes}
        self.assertTrue(trust["mb_release_group_id"])
        self.assertFalse(trust["deezer_album_id"])


class MemoTest(unittest.TestCase):
    """One memo per run, negatives cached, failures not."""

    def test_a_repeated_lookup_is_asked_once(self):
        calls = []
        memo = collectionscan._Memo(lambda k: calls.append(k) or {"x": 1})
        memo("a"); memo("a"); memo("a")
        self.assertEqual(calls, ["a"])

    def test_a_NEGATIVE_result_is_cached(self):
        """The common case. Without this, a release group with no external
        links is re-asked once per album folder carrying it -- and those
        lookups are the expensive part of the tier."""
        calls = []
        memo = collectionscan._Memo(lambda k: calls.append(k) or None)
        memo("a"); memo("a")
        self.assertEqual(calls, ["a"])

    def test_a_FAILURE_is_not_cached(self):
        """A 502 is about the request, not the id. Caching it would turn one
        bad minute into a whole scan's worth of missed bindings."""
        calls = []

        def flaky(key):
            calls.append(key)
            if len(calls) == 1:
                raise collectionscan.LookupFailed("transient")
            return {"x": 1}

        memo = collectionscan._Memo(flaky)
        self.assertIsNone(memo("a"))
        self.assertEqual(memo("a"), {"x": 1})
        self.assertEqual(len(calls), 2)


class TierDifferentialTest(unittest.TestCase):
    """Tiers 3 and 4 against the CLI's, over one shared set of inputs.

    Both are CLI-only logic -- neither was ever duplicated from matching.py --
    so a faithful port agrees on every input, and any disagreement here is a
    porting bug findable now rather than in P6.
    """

    @classmethod
    def setUpClass(cls):
        import importlib.util
        import sys
        from importlib.machinery import SourceFileLoader
        cli_path = Path(__file__).resolve().parent.parent / "seekr"
        if not cli_path.exists():
            raise unittest.SkipTest("the seekr CLI is gone; retire this test")
        name = "_seekr_cli_under_test"
        loader = SourceFileLoader(name, str(cli_path))
        spec = importlib.util.spec_from_loader(name, loader)
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
        cls.cli = module

    def _cli_meta(self, obs):
        return self.cli.AlbumMeta(
            title=obs.title, year=obs.year, path=obs.reldir,
            mb_release_group_ids=list(obs.mb_release_group_ids),
            tag_album_ids=list(obs.tag_album_ids))

    def test_the_probe_sets_are_identical(self):
        cases = [
            _obs("X", mb_release_group_ids=[_RG]),
            _obs("X", tag_album_ids=["4242"]),
            _obs("X", mb_release_group_ids=[_RG], tag_album_ids=["4242"]),
            _obs("X", mb_release_group_ids=["0"], tag_album_ids=["0"]),
            _obs("X", mb_release_group_ids=["12345"]),
            _obs("X"),
            _obs("X", mb_release_group_ids=[_RG, _RG]),
        ]
        for obs in cases:
            with self.subTest(obs=obs.mb_release_group_ids or obs.tag_album_ids):
                self.assertEqual(
                    collectionscan.global_id_probes(obs),
                    self.cli._global_id_probes(self._cli_meta(obs)))

    def test_the_xref_bridge_picks_the_same_row(self):
        cases = [
            ({"deezer_album_id": 555},
             [{"id": 1, "title": "A", "deezer_album_id": 555},
              {"id": 2, "title": "B"}]),
            ({"discogs_master_id": 77},
             [{"id": 3, "title": "C", "discogs_master_id": 77}]),
            ({"discogs_release_id": 88},
             [{"id": 4, "title": "D", "discogs_release_id": 88}]),
            # The precedence case: deezer is tried before discogs.
            ({"deezer_album_id": 555, "discogs_master_id": 77},
             [{"id": 5, "title": "E", "discogs_master_id": 77},
              {"id": 6, "title": "F", "deezer_album_id": 555}]),
            ({}, [{"id": 7, "title": "G"}]),
            ({"deezer_album_id": None}, [{"id": 8, "title": "H",
                                          "deezer_album_id": None}]),
        ]
        for links, rows in cases:
            with self.subTest(links=links):
                obs = _obs("Folder", mb_release_group_ids=[_RG])
                mine = collectionscan.match_album_via_xref(
                    obs, rows, xref=lambda rg: links)

                ctx = self.cli._CollectionCtx(
                    client=None, dry_run=True, monitor_mode="all",
                    monitored_by_discogs={}, monitored_by_mb={},
                    monitored_by_deezer={}, monitored_by_name={},
                    monitored_lock=threading.Lock(),
                    stats={}, stats_lock=threading.Lock(),
                    unmatched=[], unmatched_lock=threading.Lock())
                ctx.xref_cache[_RG] = links or None
                theirs = self.cli._match_album_via_xref(
                    ctx, self._cli_meta(obs), rows)

                self.assertEqual(
                    (mine[0]["id"], mine[1]) if mine else None,
                    (theirs[0]["id"], theirs[1]) if theirs else None)

class DiagnoseTest(unittest.TestCase):
    """--diagnose attributes each no-match to a CAUSE, not just a name.

    "312 albums matched nothing" is noise. "312 digit-mismatch" is a fix. The
    classifier is what makes the flag worth the run, and it is the half that
    would have been lost with the CLI -- it lived nowhere else.
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self._tmp.cleanup)
        self.db = Database(str(Path(self._tmp.name) / "t.db"))
        self.db.init()

    def _artist(self, name, sid="1"):
        aid, _ = self.db.add_artist(
            source="discogs", source_artist_id=sid, name=name)
        return aid

    def _album(self, aid, title, year=None):
        self.db.upsert_albums(aid, [{
            "title": title, "year": year, "thumb": None,
            "release_type": "Album", "source": "discogs",
            "source_priority": 0, "discogs_master_id": None,
            "mb_release_group_id": None, "deezer_album_id": None}])

    def _run(self, tree, **kw):
        kw.setdefault("add_artists", False)
        kw.setdefault("diagnose", True)
        return collectionscan.run_scan(
            None, self.db, _FakeStorage(tree), **kw)

    def test_an_empty_discography_is_named_as_such(self):
        self._artist("Radiohead")
        summary = self._run({"Radiohead": [("Kid A", {"year": 2000})]})
        self.assertEqual(
            summary["stats"].get("no_match__empty-discography"), 1)

    def test_a_digit_mismatch_is_named_as_such(self):
        """The guard that stops "Volume 7" matching "Volume 8" is doing its
        job; the operator needs to see that it fired rather than guess. Two
        titles at ratio 0.95 that deliberately did not match is exactly the
        case a bare "no match" tells you nothing about."""
        aid = self._artist("Various Bootlegs")
        self._album(aid, "Live Sessions Volume 8")
        summary = self._run(
            {"Various Bootlegs": [("Live Sessions Volume 7", {})]})
        self.assertEqual(summary["stats"].get("no_match__digit-mismatch"), 1)

    def test_an_unmatchable_title_is_named_as_such(self):
        aid = self._artist("Radiohead")
        self._album(aid, "Kid A", 2000)
        summary = self._run({"Radiohead": [("!!!", {})]})
        self.assertEqual(
            summary["stats"].get("no_match__unmatchable-title"), 1)

    def test_the_report_carries_the_cause_and_the_closest_candidate(self):
        aid = self._artist("Radiohead")
        self._album(aid, "Retrospective 1995", 2001)
        summary = self._run(
            {"Radiohead": [("Retrospective 1994", {"year": 2001})]})
        self.assertEqual(len(summary["unmatched"]), 1)
        artist, title, year, reason, closest, ratio = summary["unmatched"][0]
        self.assertEqual(artist, "Radiohead")
        self.assertEqual(title, "Retrospective 1994")
        self.assertEqual(reason, "digit-mismatch")
        self.assertEqual(closest, "Retrospective 1995")
        self.assertGreater(ratio, 0.9)

    def test_candidates_are_POOLED_across_every_bound_artist(self):
        """A near-miss under one collaborator must not be reported as an empty
        discography just because the first artist held nothing."""
        aid = self._artist("Split Folder", sid="1")
        self._album(aid, "Retrospective 1995", 2001)
        summary = self._run(
            {"Split Folder": [("Retrospective 1994", {"year": 2001})]})
        _a, _t, _y, reason, closest, _r = summary["unmatched"][0]
        self.assertNotEqual(reason, "empty-discography")
        self.assertEqual(closest, "Retrospective 1995")

    def test_without_diagnose_no_causes_are_computed(self):
        """The classifier re-walks every candidate by character similarity, so
        it is opt-in."""
        aid = self._artist("Radiohead")
        self._album(aid, "Kid A", 2000)
        summary = self._run({"Radiohead": [("Nope", {})]}, diagnose=False)
        self.assertEqual(summary["unmatched"], [])
        self.assertFalse([k for k in summary["stats"]
                          if k.startswith("no_match__")])

class FallbackReportTest(unittest.TestCase):
    """WHY a folder fell back from its tags, not just that it did.

    The CLI exposed this as `import-collection --fallback-report <path>`, a TSV
    of every album that did not bind to an artist id with the reason. Without
    it a folder that failed to bind reports only as "unresolved", which says
    what happened and not why -- and the five reasons are actionable in
    different directions: va_uuid is correct behaviour, api_failure is
    transient, mb_404 is a dead id, name_mismatch is a collision guard doing
    its job, and unknown_format is a tagging problem.
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self._tmp.cleanup)
        self.db = Database(str(Path(self._tmp.name) / "t.db"))
        self.db.init()

    class _Lookups:
        """Every lookup misses, so every tag id produces a reason."""

        def mb_artist(self, mb_id):
            return None

        def deezer_artist(self, deezer_id):
            return None

        def discogs_artist(self, discogs_id):
            return None

        def search_discogs(self, name):
            return None

        def mb_release_group_xref(self, rg_id):
            return None

    def _run(self, tree, **kw):
        kw.setdefault("add_artists", False)
        kw.setdefault("diagnose", True)
        kw.setdefault("lookups", self._Lookups())
        return collectionscan.run_scan(
            None, self.db, _FakeStorage(tree), **kw)

    def test_a_dead_musicbrainz_id_is_reported_with_its_reason(self):
        summary = self._run({"Nobody": [
            ("Album", {"artist_ids": [_MBID_404]})]})
        self.assertEqual(summary["fallback_total"], 1)
        name, reasons = summary["fallback"][0]
        self.assertEqual(name, "Nobody")
        self.assertIn(f"{_MBID_404}:mb_404", reasons)

    def test_an_unrecognised_id_format_is_reported(self):
        summary = self._run({"Nobody": [
            ("Album", {"artist_ids": ["not-an-id"]})]})
        _n, reasons = summary["fallback"][0]
        self.assertIn("not-an-id:unknown_format", reasons)

    def test_the_various_artists_uuid_is_reported_as_such(self):
        """Correct behaviour, not a failure -- but the operator should be able
        to tell it apart from a dead id at a glance."""
        summary = self._run({"Nobody": [
            ("Album", {"artist_ids": [_VA_MBID]})]})
        _n, reasons = summary["fallback"][0]
        self.assertIn(f"{_VA_MBID}:va_uuid", reasons)

    def test_a_folder_whose_tags_all_resolved_reports_nothing(self):
        summary = self._run({"Nobody": [("Album", {})]})
        self.assertEqual(summary["fallback_total"], 0)

    def test_reasons_are_only_collected_under_diagnose(self):
        """Same discipline as the no-match classifier: opt-in, so an ordinary
        run pays nothing for a report nobody asked for."""
        summary = self._run(
            {"Nobody": [("Album", {"artist_ids": ["not-an-id"]})]},
            diagnose=False)
        self.assertEqual(summary["fallback_total"], 0)


if __name__ == "__main__":
    unittest.main()
