"""Every module an image imports must be on that image's COPY line, by name.

Both Dockerfiles copy application code by explicit filename rather than with a
wildcard. That is deliberate — the server image's comment says so — but it has
a standing failure mode: a new top-level module passes every test on the host,
is committed, builds a green image, and then crashes the container on import,
because nothing connected "this file exists" to "this file ships".

That has bitten this project repeatedly. It is also exactly the class of bug a
test can own and a human cannot: the check is mechanical, and the moment it
matters is the moment nobody is looking.

The closure is computed from the entrypoints out, so it tracks real imports
rather than a hand-maintained second list that could rot the same way.
"""

from __future__ import annotations

import ast
import functools
import re
import unittest
from pathlib import Path

_REPO = Path(__file__).resolve().parent.parent

#: Modules each image actually starts from. The server's CMD is `python
#: serve.py`, which hands uvicorn `main:app` as a string (invisible to the
#: import walk, so main.py is listed too); the collection agent runs
#: `collection_agent:app`.
ENTRYPOINTS = {
    "server": ["serve.py", "main.py"],
    "agent": ["collection_agent.py"],
}

#: Top-level .py files that are NOT application modules and are never imported
#: by one. Kept explicit so a new file has to be classified rather than
#: silently assumed harmless.
NOT_SHIPPED = {
    "art_migrate.py",   # on the COPY line, but a tool rather than an import
}


def _local_modules() -> frozenset:
    """Top-level .py filenames in the repo root."""
    return frozenset(p.name for p in _REPO.glob("*.py"))


# Cached: parsing web.py, db.py and the rest of the server's closure cost
# ~0.7s, and every test here recomputed it. The files cannot change mid-run.
@functools.lru_cache(maxsize=None)
def _imports_of(path: Path, local: frozenset) -> set:
    """Local top-level modules imported by one file, at any nesting depth.

    Function-level imports count: `storage.py` imports `requests` lazily and
    `collectioninv` at module scope, but a module imported inside a function
    still has to be present in the image when that function runs — a lazy
    import that fails at request time is worse than one that fails at boot.
    """
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"))
    except (OSError, SyntaxError):
        return set()
    found = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                name = alias.name.split(".")[0] + ".py"
                if name in local:
                    found.add(name)
        elif isinstance(node, ast.ImportFrom):
            if node.level:      # relative import: not a top-level module
                continue
            if node.module:
                name = node.module.split(".")[0] + ".py"
                if name in local:
                    found.add(name)
    return found


def _closure(entrypoints: list, local: set) -> set:
    """Every local module reachable by import from the entrypoints."""
    seen = set()
    queue = list(entrypoints)
    while queue:
        current = queue.pop()
        if current in seen:
            continue
        seen.add(current)
        for name in _imports_of(_REPO / current, local):
            if name not in seen:
                queue.append(name)
    return seen


_COPY_RE = re.compile(r"^COPY\s+(?:--\S+\s+)*(?P<args>.+?)\s+\./\s*$", re.M)


def _copied_modules(dockerfile: Path) -> set:
    """Every .py filename copied to the image's WORKDIR by that Dockerfile."""
    text = dockerfile.read_text(encoding="utf-8")
    out = set()
    for match in _COPY_RE.finditer(text):
        for token in match.group("args").split():
            token = token.strip()
            if token.endswith(".py"):
                out.add(Path(token).name)
    return out


class ServerImageCopyListTest(unittest.TestCase):
    def setUp(self):
        self.local = _local_modules()
        self.needed = _closure(ENTRYPOINTS["server"], self.local) - NOT_SHIPPED
        self.copied = _copied_modules(_REPO / "Dockerfile")

    def test_every_module_the_server_imports_is_copied_into_the_image(self):
        missing = sorted(self.needed - self.copied)
        self.assertEqual(
            missing, [],
            f"{missing} are imported by the server but absent from the "
            f"Dockerfile COPY line. The image will build green and crash the "
            f"container on import. Add them by name to the COPY line.")

    def test_collectioninv_ships_with_the_server(self):
        """Named explicitly because it is the module this deprecation adds, and
        the server's LocalStorage parses the mount with it in-process."""
        self.assertIn("collectioninv.py", self.copied)


class AgentImageCopyListTest(unittest.TestCase):
    def setUp(self):
        self.local = _local_modules()
        self.needed = _closure(ENTRYPOINTS["agent"], self.local) - NOT_SHIPPED
        self.copied = _copied_modules(_REPO / "collection-agent" / "Dockerfile")

    def test_every_module_the_agent_imports_is_copied_into_the_image(self):
        missing = sorted(self.needed - self.copied)
        self.assertEqual(
            missing, [],
            f"{missing} are imported by the collection agent but absent from "
            f"collection-agent/Dockerfile. The agent will 500 on the endpoint "
            f"that needs them, or fail to start.")

    def test_collectioninv_ships_with_the_agent(self):
        """The agent's /inventory is the whole reason the module exists, and
        the server parses what it returns — so the two copies must be one
        file, copied twice, never hand-synced."""
        self.assertIn("collectioninv.py", self.copied)

    def test_the_agent_does_not_carry_the_server_matcher_by_accident(self):
        """matching.py IS in the agent image, for seekr-diag. That is
        deliberate and documented in the Dockerfile. This test exists so the
        day it stops being deliberate, someone has to edit this line and read
        the reason."""
        self.assertIn("matching.py", self.copied)


class ClosureSanityTest(unittest.TestCase):
    """The closure computation itself, because a guard that silently computes
    an empty set passes forever while protecting nothing."""

    def test_the_server_closure_is_not_trivially_empty(self):
        needed = _closure(ENTRYPOINTS["server"], _local_modules())
        self.assertIn("db.py", needed)
        self.assertIn("sync.py", needed)
        self.assertIn("storage.py", needed)
        self.assertGreater(len(needed), 10)

    def test_the_agent_closure_is_not_trivially_empty(self):
        needed = _closure(ENTRYPOINTS["agent"], _local_modules())
        self.assertIn("collection_agent.py", needed)
        self.assertIn("pathsafe.py", needed)

    def test_the_copy_parser_actually_finds_the_copy_lines(self):
        self.assertGreater(len(_copied_modules(_REPO / "Dockerfile")), 10)
        self.assertGreater(
            len(_copied_modules(_REPO / "collection-agent" / "Dockerfile")), 1)


if __name__ == "__main__":
    unittest.main()
