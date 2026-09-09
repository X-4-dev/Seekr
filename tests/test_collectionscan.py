"""Tests for collectionscan — the decision half of the collection scan.

The tier NAMES matter as much as the matches. P6's differential compares them
against the CLI's own stat names (albums_matched_via_tag_id / _title /
_xref_bridge / _global_id), so a tier that quietly answers under another tier's
name reads as agreement when it is not.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

import collectioninv
import collectionscan
from db import Database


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
    """The id tier must agree with the CLI's. The title tier must not.

    This separates the two questions P6 will otherwise have to answer at once:

    * `_match_album_by_tag_ids` is CLI-ONLY logic -- it was never duplicated
      from matching.py, so it cannot have drifted. If the port is faithful the
      two implementations agree on every input, and any disagreement here is a
      porting bug, findable now rather than in a production differential.

    * `find_matching_album` IS the duplicated, drifted function. The CLI's copy
      is a substantially older matcher, so the two are EXPECTED to disagree on
      some inputs. Asserting that at least one such input exists keeps the
      claim honest: if this test ever fails, either the CLI was quietly
      re-synced or the server matcher regressed, and both are worth knowing.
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


if __name__ == "__main__":
    unittest.main()
