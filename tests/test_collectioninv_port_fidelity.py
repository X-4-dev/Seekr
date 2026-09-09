"""collectioninv.py must be a VERBATIM port of the CLI functions it replaces.

This is a temporary guard with a known expiry: it exists only while `seekr` and
`collectioninv.py` both exist, and it is deleted along with the CLI. Until then
it enforces the one constraint the whole deprecation rests on.

Why it matters more than it looks: the CLI's copy of `matching.py` drifted
across nine functions because two test suites each validated their own copy and
nothing compared them. That is precisely the shape of failure this port could
repeat — a "tidy-up while moving" would leave both `test_cli_helpers.py` and
`test_collectioninv.py` green while the two implementations disagreed, and the
differential (P6) that is supposed to catch it would be comparing a scanner
against a subtly different one and calling the difference a finding.

Comparison is by AST with docstrings stripped, so a reworded docstring or a
changed comment is allowed and a changed expression is not. The CLI is parsed,
never imported: importing it executes module-level dataclass definitions that
need it registered in sys.modules first, and a guard should not need the thing
it guards to be runnable.
"""

from __future__ import annotations

import ast
import unittest
from pathlib import Path

_REPO = Path(__file__).resolve().parent.parent

#: (name in `seekr`, name in `collectioninv.py`). Every entry must stay until
#: the CLI is deleted; removing one to make this test pass defeats its purpose.
PORTED_FUNCTIONS = [
    # Filesystem primitives.
    ("_contains_audio_files", "contains_audio_files"),
    ("_first_audio_file", "first_audio_file"),
    ("_album_signature", "album_signature"),
    ("_read_album_files", "read_album_files"),
    # Tag readers: the Vorbis side.
    ("_split_multi_value", "_split_multi_value"),
    ("_flatten_vorbis_tags", "_flatten_vorbis_tags"),
    ("_artist_ids_from_flat", "_artist_ids_from_flat"),
    ("_album_ids_from_flat", "_album_ids_from_flat"),
    ("_is_compilation_from_flat", "_is_compilation_from_flat"),
    ("_genres_from_flat", "_genres_from_flat"),
    ("_release_keys_from_flat", "_release_keys_from_flat"),
    # Tag readers: the ID3 side.
    ("_open_id3", "_open_id3"),
    ("_artist_ids_from_id3", "_artist_ids_from_id3"),
    ("_album_ids_from_id3", "_album_ids_from_id3"),
    ("_is_compilation_from_id3", "_is_compilation_from_id3"),
    ("_genres_from_id3", "_genres_from_id3"),
    ("_release_keys_from_id3", "_release_keys_from_id3"),
    ("_sanitize_release_keys", "_sanitize_release_keys"),
    # The composites.
    ("_release_keys_with_fallback", "_release_keys_with_fallback"),
    ("_read_file_tags", "read_file_tags"),
    ("_read_track_signal", "read_track_signal"),
    ("_classify_id", "classify_id"),
]

#: `require_deps` is DELIBERATELY not on that list. The CLI's
#: `_require_collection_deps` ends in `error(...)`, which calls sys.exit — fine
#: for a one-shot command, fatal in a server process. It raises instead, and
#: returns None for tqdm rather than importing a terminal progress bar into a
#: tag reader. That divergence is intentional and documented at the function.
DELIBERATELY_NOT_PORTED_VERBATIM = {"_require_collection_deps": "require_deps"}

#: The folder<->credit name ladder, moved into matching.py rather than
#: collectioninv.py: it is a matching concern, matching.py is already in both
#: images, and diagnostics/diagnose_resolution.py already imported from it.
#: That file carried a THIRD copy of this ladder, every definition commented
#: "mirror of seekr's ...", and its own comment recorded that the mirror had
#: lagged the CLI once. It now imports these instead.
LADDER_FUNCTIONS = [
    ("artist_lookup_key", "artist_lookup_key"),
    ("artist_path_fold_key", "artist_path_fold_key"),
    ("_beets_pathsafe", "_beets_pathsafe"),
    ("_uninvert_article", "_uninvert_article"),
    ("_name_matches", "_name_matches"),
    ("_name_matches_bare", "_name_matches_bare"),
    ("_name_matches_credit", "_name_matches_credit"),
    ("_search_exactness_holds", "_search_exactness_holds"),
    # The no-match classifier, moved for the same reason: it was CLI-only, it
    # reads this module's own thresholds, and the file it lived in is being
    # deleted. Actively used -- `scan --diagnose` appears three times in the
    # operator's shell history on the collection host.
    ("_classify_no_match", "_classify_no_match"),
]

#: (name in `seekr`, name in `collectioninv.py`) for module-level constants
#: whose VALUE must match. Compared by literal value, not by source text.
PORTED_CONSTANTS = [
    ("MUSIC_EXTENSIONS", "MUSIC_EXTENSIONS"),
    # The ID3 TXXX descriptions and release-key descriptor sets. These decide
    # which frames the readers even look at, so a divergence here is a silent
    # "that tag isn't there" rather than a visible error.
    ("_ALBUM_ARTIST_ID_DESC", "_ALBUM_ARTIST_ID_DESC"),
    ("_TRACK_ARTIST_ID_DESC", "_TRACK_ARTIST_ID_DESC"),
    ("_ALBUM_RELEASE_GROUP_ID_DESC", "_ALBUM_RELEASE_GROUP_ID_DESC"),
    ("_ALBUM_ID_DESC", "_ALBUM_ID_DESC"),
    ("_BARCODE_DESCS", "_BARCODE_DESCS"),
    ("_CATNO_DESCS", "_CATNO_DESCS"),
    ("_LABEL_DESCS", "_LABEL_DESCS"),
    ("_SENTINEL_LABELS", "_SENTINEL_LABELS"),
    # Vorbis comment names for the MusicBrainz ids.
    ("_VORBIS_ALBUM_ARTIST_ID", "_VORBIS_ALBUM_ARTIST_ID"),
    ("_VORBIS_TRACK_ARTIST_ID", "_VORBIS_TRACK_ARTIST_ID"),
    ("_VORBIS_RELEASE_GROUP_ID", "_VORBIS_RELEASE_GROUP_ID"),
    ("_VORBIS_ALBUM_ID", "_VORBIS_ALBUM_ID"),
    ("_TRACK_SIGNAL_FILE_CAP", "TRACK_SIGNAL_FILE_CAP"),
]

#: Constants the no-match classifier reads. FUZZY_RATIO and MIN_FUZZY_LEN were
#: already in matching.py and were verified equal to the CLI's before the move;
#: NEAR_MISS_RATIO came with it.
LADDER_CONSTANTS = [
    ("NEAR_MISS_RATIO", "NEAR_MISS_RATIO"),
    ("FUZZY_RATIO", "FUZZY_RATIO"),
    ("MIN_FUZZY_LEN", "MIN_FUZZY_LEN"),
]


class _Rename(ast.NodeTransformer):
    """Apply the port's renames to the CLI side before comparing.

    Without this, `read_file_tags` reads as drift purely because its body
    constructs `FileTags` where the CLI constructed `_FileTags`. Renaming is
    the one edit the port is allowed to make, so the comparison has to know
    about it — otherwise the guard cries wolf and gets switched off, which is
    worse than not having it."""

    def __init__(self, mapping: dict):
        self._map = mapping

    def visit_Name(self, node):  # noqa: N802 - ast API
        return ast.copy_location(
            ast.Name(id=self._map.get(node.id, node.id), ctx=node.ctx), node)


def _strip_docstring(body: list) -> list:
    if (body and isinstance(body[0], ast.Expr)
            and isinstance(body[0].value, ast.Constant)
            and isinstance(body[0].value.value, str)):
        return body[1:]
    return body


def _function_bodies(path: Path, renames: dict | None = None) -> dict:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    out = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef):
            module = ast.Module(
                body=_strip_docstring(node.body), type_ignores=[])
            if renames:
                module = ast.fix_missing_locations(
                    _Rename(renames).visit(module))
            out[node.name] = ast.dump(module)
    return out


def _constants(path: Path) -> dict:
    """Module-level `NAME = <literal>` assignments, evaluated.

    `ast.literal_eval` handles the set/frozenset forms both sides use and
    refuses anything with a call or a name in it, so this cannot execute code
    out of either file."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    out = {}
    for node in tree.body:
        if not isinstance(node, ast.Assign) or len(node.targets) != 1:
            continue
        target = node.targets[0]
        if not isinstance(target, ast.Name):
            continue
        value = node.value
        # frozenset({...}) is a Call; unwrap it to the literal it wraps.
        if (isinstance(value, ast.Call) and isinstance(value.func, ast.Name)
                and value.func.id in ("frozenset", "set") and value.args):
            value = value.args[0]
        try:
            out[target.id] = ast.literal_eval(value)
        except (ValueError, TypeError, SyntaxError):
            continue
    return out


class PortFidelityTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.cli_path = _REPO / "seekr"
        if not cls.cli_path.exists():
            raise unittest.SkipTest(
                "the seekr CLI is gone — delete this guard with it")
        # Renames the port is allowed to make, applied to the CLI side so a
        # rename does not read as drift. Built from PORTED_FUNCTIONS itself, so
        # it can never fall out of step with the list it serves.
        renames = {old: new for old, new in PORTED_FUNCTIONS if old != new}
        renames["_FileTags"] = "FileTags"
        renames["_TRACK_SIGNAL_FILE_CAP"] = "TRACK_SIGNAL_FILE_CAP"
        cls.cli = _function_bodies(cls.cli_path, renames)
        cls.new = _function_bodies(_REPO / "collectioninv.py")
        cls.cli_const = _constants(cls.cli_path)
        cls.new_const = _constants(_REPO / "collectioninv.py")

    def test_every_ported_function_is_logically_identical(self):
        for old, new in PORTED_FUNCTIONS:
            with self.subTest(function=old):
                self.assertIn(old, self.cli, f"{old} vanished from the CLI")
                self.assertIn(new, self.new, f"{new} missing from collectioninv")
                self.assertEqual(
                    self.cli[old], self.new[new],
                    f"{old} -> {new} is no longer a verbatim port. Either "
                    f"revert the change, or make the SAME change on both sides "
                    f"and say so in the commit message.")

    def test_every_ported_constant_has_the_same_value(self):
        for old, new in PORTED_CONSTANTS:
            with self.subTest(constant=old):
                self.assertIn(old, self.cli_const)
                self.assertIn(new, self.new_const)
                cli_value = self.cli_const[old]
                new_value = self.new_const[new]
                # Order is not meaningful for the collection constants (both
                # sides spell some as sets, some as tuples) but IS the whole
                # content of the scalar ones, so compare each on its own terms.
                if isinstance(cli_value, (set, frozenset, list, tuple)):
                    cli_value, new_value = set(cli_value), set(new_value)
                self.assertEqual(
                    cli_value, new_value,
                    f"{old} and {new} have diverged. These decide which tags "
                    f"the readers even look at, so a divergence is a silent "
                    f"'that tag isn't there' rather than a visible error.")

    def test_the_port_list_is_not_silently_shrinking(self):
        """An allowlist nobody prunes hides the drift it was written to catch;
        an allowlist someone SHRINKS to get to green does worse. Pin the count
        so removing an entry is a deliberate edit to this line."""
        self.assertEqual(len(PORTED_FUNCTIONS), 22)
        self.assertEqual(len(PORTED_CONSTANTS), 14)

    def test_the_deliberate_divergence_is_still_the_only_one(self):
        """`require_deps` is exempt because the CLI's version calls sys.exit.
        If a second exemption ever appears, it needs the same written
        justification — an undocumented "it had to change" is how the matcher
        drifted in the first place."""
        self.assertEqual(DELIBERATELY_NOT_PORTED_VERBATIM,
                         {"_require_collection_deps": "require_deps"})

    def test_the_exempt_function_really_does_diverge(self):
        """Guards the exemption from the other direction: if require_deps were
        quietly made verbatim, this entry would be stale documentation
        claiming a difference nobody can find."""
        self.assertIn("_require_collection_deps", self.cli)
        self.assertIn("require_deps", self.new)
        self.assertNotEqual(self.cli["_require_collection_deps"],
                            self.new["require_deps"])


if __name__ == "__main__":
    unittest.main()


class BehaviouralEquivalenceTest(unittest.TestCase):
    """The two implementations must AGREE on real files, not merely look alike.

    AST equality proves the source matches; it cannot prove the port picked up
    every module-level constant the code reads. That failure mode is real and
    already happened once here: the first extraction pass missed eight ID3
    descriptor sets, and the functions were byte-identical while raising
    NameError. This test is what would have caught it without the test suite
    having to.
    """

    @classmethod
    def setUpClass(cls):
        import importlib.util
        import sys
        from importlib.machinery import SourceFileLoader

        cli_path = _REPO / "seekr"
        if not cli_path.exists():
            raise unittest.SkipTest(
                "the seekr CLI is gone — delete this guard with it")
        # Registered in sys.modules BEFORE exec: the CLI defines
        # @dataclass(slots=True) classes at module scope, and dataclasses
        # resolves cls.__module__ through sys.modules while building them.
        # conftest's _no_leaked_cli_http_client keys on this exact name.
        name = "_seekr_cli_under_test"
        loader = SourceFileLoader(name, str(cli_path))
        spec = importlib.util.spec_from_loader(name, loader)
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
        cls.cli_mod = module

    def setUp(self):
        import tempfile
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)
        import collectioninv
        self.inv = collectioninv
        self.ID3, self.NoHeader, _t, self.MutagenFile = \
            collectioninv.require_deps()

    def _flac(self, **tags) -> Path:
        from mutagen.flac import FLAC
        from tests.test_collectioninv import _minimal_flac_bytes
        p = self.root / "01 Track.flac"
        p.write_bytes(_minimal_flac_bytes())
        handle = FLAC(str(p))
        for k, v in tags.items():
            handle[k] = v
        handle.save()
        return p

    def _both(self, path):
        mine = self.inv.read_file_tags(
            path, self.ID3, self.NoHeader, self.MutagenFile)
        theirs = self.cli_mod._read_file_tags(
            path, self.ID3, self.NoHeader, self.MutagenFile)
        return mine, theirs

    def _assert_agree(self, path):
        mine, theirs = self._both(path)
        for field in ("artist_ids", "mb_release_group_ids", "tag_album_ids",
                      "genres", "is_compilation", "release_keys"):
            with self.subTest(field=field):
                self.assertEqual(getattr(mine, field), getattr(theirs, field))

    def test_they_agree_on_a_beets_shaped_flac(self):
        self._assert_agree(self._flac(
            barcode=["0123456789012"],
            catalognumber=["CAT-001"],
            label=["Warp"],
            isrc=["GBDUW0000059"],
            genre=["Dance, Électronique"],
            compilation=["0"],
            musicbrainz_albumartistid=["11111111-2222-3333-4444-555555555555"],
            musicbrainz_releasegroupid=["66666666-7777-8888-9999-000000000000"],
        ))

    def test_they_agree_on_beets_empty_string_fields(self):
        self._assert_agree(self._flac(
            barcode=[""], catalognumber=[""], label=[""], isrc=[""]))

    def test_they_agree_on_an_untagged_file(self):
        self._assert_agree(self._flac())

    def test_they_agree_on_a_compilation(self):
        self._assert_agree(self._flac(compilation=["1"]))

    def test_they_agree_on_multi_value_genres(self):
        self._assert_agree(self._flac(genre=["Rock;Post-Punk"]))

    def test_they_agree_on_the_signature_of_a_real_directory(self):
        (self.root / "Album").mkdir()
        self._flac()
        (self.root / "Album" / "01.flac").write_bytes(b"abcd")
        self.assertEqual(
            self.inv.album_signature(self.root / "Album"),
            self.cli_mod._album_signature(self.root / "Album"))

    def test_they_agree_on_the_file_manifest_of_a_real_directory(self):
        (self.root / "Album" / "CD1").mkdir(parents=True)
        (self.root / "Album" / "CD1" / "01.flac").write_bytes(b"abcd")
        (self.root / "Album" / "cover.jpg").write_bytes(b"jpg")
        self.assertEqual(
            self.inv.read_album_files(self.root / "Album"),
            self.cli_mod._read_album_files(self.root / "Album"))


class LadderPortFidelityTest(unittest.TestCase):
    """The folder<->credit ladder moved into matching.py must be verbatim.

    It is a COLLISION GUARD, not a name nicety: it is what stops a numeric tag
    id or a name-search hit binding a folder to the wrong artist row, silently.
    Its measured cost when wrong is real -- the folder-artist-matcher-ladder
    note records an entire residue traced to it.
    """

    @classmethod
    def setUpClass(cls):
        cls.cli_path = _REPO / "seekr"
        if not cls.cli_path.exists():
            raise unittest.SkipTest(
                "the seekr CLI is gone -- delete this guard with it")
        # `_T` is the CLI's type variable; matching.py's is `T`. It appears in
        # a body annotation (`best: Optional[_T] = None`), not only in
        # signatures, so the comparison has to know about it. Both are type
        # variables, so this can never mask a real difference.
        renames = {"_strip_disambiguation": "strip_disambiguation",
                   "_T": "T"}
        cls.cli = _function_bodies(cls.cli_path, renames)
        cls.new = _function_bodies(_REPO / "matching.py")

    def test_every_ladder_function_is_logically_identical(self):
        for old, new in LADDER_FUNCTIONS:
            with self.subTest(function=old):
                self.assertIn(old, self.cli)
                self.assertIn(new, self.new)
                self.assertEqual(
                    self.cli[old], self.new[new],
                    f"{old} -> matching.{new} is no longer a verbatim port")

    def test_the_ladder_agrees_with_the_cli_on_real_names(self):
        """Structural equality is not enough here: the ladder reads eight
        module-level constants, and a missed one raises NameError while the
        function bodies match perfectly. That happened during this port."""
        import importlib.util
        import sys
        from importlib.machinery import SourceFileLoader

        import matching

        name = "_seekr_cli_under_test"
        loader = SourceFileLoader(name, str(self.cli_path))
        spec = importlib.util.spec_from_loader(name, loader)
        cli = importlib.util.module_from_spec(spec)
        sys.modules[name] = cli
        spec.loader.exec_module(cli)

        names = [
            "Motörhead", "Motorhead", "AC/DC", "ACDC", "Ray Charles",
            "Ray Charles & Milt Jackson", "Simon & Garfunkel",
            "Simon and Garfunkel", "Stereo MCs", "Stereo MC's", "The Beatles",
            "Beatles, The", "Captain Hook, Freedom Fighters", "Sound Era",
            "Café Tacvba", "Cafe Tacvba", "Guns N' Roses", "Guns N Roses",
            "Blink-182", "Blink 182", "3OH!3", "3OH3", "X", "The X",
            "A Tribe Called Quest", "Tribe Called Quest, A",
        ]
        for fn in ("artist_lookup_key", "artist_path_fold_key",
                   "_beets_pathsafe", "_uninvert_article"):
            for probe in names:
                with self.subTest(fn=fn, probe=probe):
                    self.assertEqual(getattr(matching, fn)(probe),
                                     getattr(cli, fn)(probe))
        for fn in ("_name_matches", "_name_matches_bare",
                   "_name_matches_credit", "_search_exactness_holds"):
            for a in names:
                for b in names:
                    if getattr(matching, fn)(a, b) != getattr(cli, fn)(a, b):
                        self.fail(f"matching.{fn}({a!r}, {b!r}) disagrees "
                                  f"with the CLI")

    def test_the_classifier_constants_match(self):
        for old, new in LADDER_CONSTANTS:
            with self.subTest(constant=old):
                self.assertEqual(_constants(self.cli_path)[old],
                                 _constants(_REPO / "matching.py")[new])

    def test_the_classifier_agrees_with_the_cli_on_real_inputs(self):
        """Structural equality is not enough: the classifier reads three
        thresholds and returns a NamedTuple, and a missed constant would give
        byte-identical source and different verdicts."""
        import importlib.util
        import random
        import sys
        from importlib.machinery import SourceFileLoader

        import matching

        name = "_seekr_cli_under_test"
        loader = SourceFileLoader(name, str(self.cli_path))
        spec = importlib.util.spec_from_loader(name, loader)
        cli = importlib.util.module_from_spec(spec)
        sys.modules[name] = cli
        spec.loader.exec_module(cli)

        random.seed(99)
        words = ["demos", "vol", "volume", "1", "2", "7", "8", "live", "!!!",
                 "northwest", "nortwes", "greatest", "hits", "untitled",
                 "sessions", "abcdefg", "abcdefx", "retrospective", "1994"]

        def title():
            return " ".join(random.choice(words)
                            for _ in range(random.randint(1, 4))).strip()

        for _ in range(600):
            local = title()
            year = random.choice([None, 1997, 2000])
            candidates = [{"title": title(),
                           "year": random.choice([None, 1997, 2000])}
                          for _ in range(random.randint(0, 5))]
            failed = random.random() < 0.2
            mine = matching._classify_no_match(
                local, year, candidates, fetch_failed=failed)
            theirs = cli._classify_no_match(
                local, year, candidates, fetch_failed=failed)
            self.assertEqual(
                (mine.reason, mine.closest, round(mine.ratio, 6)),
                (theirs.reason, theirs.closest, round(theirs.ratio, 6)),
                f"diverged on {local!r} over "
                f"{[c['title'] for c in candidates]!r}")

    def test_the_ladder_list_is_not_silently_shrinking(self):
        self.assertEqual(len(LADDER_FUNCTIONS), 9)
