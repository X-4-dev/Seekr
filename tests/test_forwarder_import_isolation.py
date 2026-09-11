"""The two files the MusicBrainz forwarder image copies must stay standalone.

`forwarder/Dockerfile` copies ONLY `sources/__init__.py` and
`sources/_lanes.py` into its image, on the strength of a comment in each file
promising they import nothing of Seekr's. Nothing enforced that promise, and
it is exactly the kind that rots: both files are edited as part of ordinary
source-client work, where every sibling module is importable and the test
suite runs from the repo root with all of Seekr on the path.

Breaking it does not fail any test — it fails at `docker run`, on a container
that is not built in CI, with an ImportError naming a module the reader has no
reason to associate with the forwarder.

So: parse the two files and assert every import resolves to the standard
library, to a declared third-party dependency, or to the other file.
"""

from __future__ import annotations

import ast
import sys
import unittest
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent

#: Exactly the files `forwarder/Dockerfile` COPYs out of `sources/`.
COPIED = ("sources/__init__.py", "sources/_lanes.py")

#: The forwarder image installs only this (`pip install requests`, which
#: brings urllib3 with it).
THIRD_PARTY = {"requests", "urllib3"}

#: Modules the copied files may import from each other, by the names they use.
INTERNAL = {"sources", "sources._lanes", "_lanes"}


def _module_roots(path: Path):
    """Every module a file imports, as (module_name, lineno) pairs.

    Relative imports are reported with their leading dots stripped, which is
    all this test needs: a relative import inside `sources/` can only reach a
    sibling, and whether that sibling ships is the question being asked.
    """
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                yield alias.name, node.lineno
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                # `from . import X` names its targets in `names`, not `module`.
                yield (node.module or node.names[0].name), node.lineno
            elif node.module:
                yield node.module, node.lineno


class ForwarderImportIsolationTest(unittest.TestCase):
    def test_copied_files_import_only_stdlib_requests_and_each_other(self):
        allowed = set(sys.stdlib_module_names) | THIRD_PARTY | INTERNAL
        offenders = []
        for rel in COPIED:
            path = _ROOT / rel
            self.assertTrue(path.is_file(), f"{rel} is missing")
            for module, lineno in _module_roots(path):
                root = module.split(".")[0]
                if module in allowed or root in allowed:
                    continue
                offenders.append(f"{rel}:{lineno} imports {module!r}")
        self.assertEqual(
            offenders, [],
            "These imports are not in the forwarder image, so it will "
            "ImportError at startup. Either keep the import out of these two "
            "files, or add the module to forwarder/Dockerfile's COPY line and "
            "to this test: " + "; ".join(offenders),
        )

    def test_the_dockerfile_still_copies_exactly_these_files(self):
        """If the COPY line grows, this test's allowlist is out of date.

        The isolation rule is only as good as its idea of what ships, so a
        change to the image's contents has to come back through here.
        """
        text = (_ROOT / "forwarder" / "Dockerfile").read_text(encoding="utf-8")
        copy_line = next(
            (ln for ln in text.splitlines()
             if ln.startswith("COPY") and "sources/" in ln),
            None,
        )
        self.assertIsNotNone(copy_line, "no COPY line for sources/ found")
        for rel in COPIED:
            self.assertIn(
                rel, copy_line,
                f"{rel} is in this test's COPIED list but not in the image",
            )
        self.assertEqual(
            len([w for w in copy_line.split() if w.startswith("sources/")]),
            len(COPIED),
            f"forwarder/Dockerfile copies more from sources/ than this test "
            f"knows about; update COPIED. Line: {copy_line}",
        )


if __name__ == "__main__":
    unittest.main()
