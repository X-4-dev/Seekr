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
    ("_contains_audio_files", "contains_audio_files"),
    ("_first_audio_file", "first_audio_file"),
    ("_album_signature", "album_signature"),
    ("_read_album_files", "read_album_files"),
]

#: (name in `seekr`, name in `collectioninv.py`) for module-level constants
#: whose VALUE must match. Compared by literal value, not by source text.
PORTED_CONSTANTS = [
    ("MUSIC_EXTENSIONS", "MUSIC_EXTENSIONS"),
]


def _strip_docstring(body: list) -> list:
    if (body and isinstance(body[0], ast.Expr)
            and isinstance(body[0].value, ast.Constant)
            and isinstance(body[0].value.value, str)):
        return body[1:]
    return body


def _function_bodies(path: Path) -> dict:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    out = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef):
            out[node.name] = ast.dump(
                ast.Module(body=_strip_docstring(node.body), type_ignores=[]))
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
        cls.cli = _function_bodies(cls.cli_path)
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
                self.assertEqual(
                    set(self.cli_const[old]), set(self.new_const[new]),
                    f"{old} and {new} have diverged. An extension in one and "
                    f"not the other changes which folders count as albums.")

    def test_the_port_list_is_not_silently_shrinking(self):
        """An allowlist nobody prunes hides the drift it was written to catch;
        an allowlist someone SHRINKS to get to green does worse. Pin the count
        so removing an entry is a deliberate edit to this line."""
        self.assertEqual(len(PORTED_FUNCTIONS), 4)
        self.assertEqual(len(PORTED_CONSTANTS), 1)


if __name__ == "__main__":
    unittest.main()
