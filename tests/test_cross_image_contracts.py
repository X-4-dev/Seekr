"""Constants that two images agree on by hand, checked mechanically.

Seekr and Soularr ship as separate images and cannot share a module, so a value
both sides must agree on gets written down twice. Nothing about that is wrong —
but nothing connects the two copies either, and both halves keep passing their
own tests while the pair silently stops meaning what it says.

This file owns those pairs. It reads the constants out of the source with `ast`
rather than importing across the boundary: importing Soularr pulls in beets and
its whole dependency tree, which the Seekr venv deliberately does not have, and
a test that only runs in one environment is a test that stops running.

Same idea as test_dockerfile_copy_lists.py: the check is mechanical, and the
moment it matters is the moment nobody is looking.
"""

from __future__ import annotations

import ast
import unittest
from pathlib import Path

_REPO = Path(__file__).resolve().parent.parent


def _module_constant(relative_path: str, name: str):
    """A module-level literal assignment, read without importing the module."""
    source = (_REPO / relative_path).read_text(encoding="utf-8")
    for node in ast.parse(source).body:
        if not isinstance(node, ast.Assign):
            continue
        for target in node.targets:
            if isinstance(target, ast.Name) and target.id == name:
                return ast.literal_eval(node.value)
    raise AssertionError(f"{relative_path} has no module-level {name}")


class ImportActivityDepthTest(unittest.TestCase):
    """Seekr asks /api/stats for _ACTIVITY_DEPTH rows to page through, and
    Soularr clamps any ?limit= to RECENT_LIMIT_MAX. Seekr asking for more than
    Soularr will serve is not an error anywhere: the request succeeds, the rows
    come back short, and Seekr pages exactly what it got. The Import activity
    page just quietly gets shallower than the number in web.py claims — no log
    line, no failing test, nothing to notice.
    """

    def test_seekr_asks_for_exactly_what_soularr_will_serve(self):
        asked = _module_constant("web.py", "_ACTIVITY_DEPTH")
        served = _module_constant("soularr/soularr/stats.py", "RECENT_LIMIT_MAX")
        self.assertEqual(
            asked, served,
            "web._ACTIVITY_DEPTH and soularr.stats.RECENT_LIMIT_MAX have "
            "drifted. Change both, or the Import activity page pages a "
            "different depth than web.py says it does.",
        )

    def test_the_page_size_divides_the_depth(self):
        # Not a correctness requirement — _activity_page handles a short last
        # page — but the depth was chosen as a whole number of pages, and a
        # ragged last page is the tell that someone changed one and not both.
        depth = _module_constant("web.py", "_ACTIVITY_DEPTH")
        page_size = _module_constant("web.py", "_ACTIVITY_PAGE_SIZE")
        self.assertEqual(depth % page_size, 0,
                         f"{depth} rows is not a whole number of "
                         f"{page_size}-row pages")


if __name__ == "__main__":
    unittest.main()
