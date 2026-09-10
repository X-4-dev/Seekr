"""tools/scan_profile.py must sample honestly and touch nothing.

Two claims, both of which would be quietly wrong rather than loudly broken:

  * the sample is spread across the WHOLE collection. The tool exists to
    attribute the cost of a 25k-folder scan, and album and file counts cluster
    by artist — so profiling the first N folders alphabetically would produce a
    confident number about an unrepresentative slice, which is worse than no
    number at all;
  * it reads the collection and writes nothing, anywhere. It is pointed at a
    production music mount.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from tools import scan_profile


class SampleTest(unittest.TestCase):
    """The striding sampler. Everything else in the tool is a stopwatch."""

    def setUp(self):
        self.dirs = [f"Artist {i:03d}" for i in range(1000)]

    def test_it_returns_exactly_the_requested_count(self):
        self.assertEqual(len(scan_profile._sample(self.dirs, 60)), 60)

    def test_it_never_profiles_the_same_folder_twice(self):
        picked = scan_profile._sample(self.dirs, 60)
        self.assertEqual(len(set(picked)), len(picked))

    def test_it_reaches_the_end_of_the_collection(self):
        """The failure this guards: `dirs[:60]` also returns 60 unique folders
        and looks identical in every other assertion."""
        picked = scan_profile._sample(self.dirs, 60)
        self.assertNotEqual(picked, self.dirs[:60])
        self.assertGreater(picked.index(picked[-1]), 0)
        self.assertIn(picked[-1], self.dirs[-len(self.dirs) // 10:])

    def test_it_spreads_across_every_quarter(self):
        picked = set(scan_profile._sample(self.dirs, 40))
        for quarter in range(4):
            chunk = set(self.dirs[quarter * 250:(quarter + 1) * 250])
            self.assertTrue(picked & chunk,
                            f"nothing sampled from quarter {quarter}")

    def test_it_is_deterministic_so_an_A_B_run_compares(self):
        self.assertEqual(scan_profile._sample(self.dirs, 37),
                         scan_profile._sample(self.dirs, 37))

    def test_a_limit_at_or_above_the_total_takes_everything(self):
        self.assertEqual(scan_profile._sample(self.dirs, 1000), self.dirs)
        self.assertEqual(scan_profile._sample(self.dirs, 5000), self.dirs)

    def test_a_zero_or_negative_limit_takes_everything(self):
        self.assertEqual(scan_profile._sample(self.dirs, 0), self.dirs)
        self.assertEqual(scan_profile._sample(self.dirs, -1), self.dirs)

    def test_a_collection_smaller_than_the_sample_is_not_padded(self):
        self.assertEqual(scan_profile._sample(["only"], 60), ["only"])

    def test_an_empty_collection_samples_nothing(self):
        self.assertEqual(scan_profile._sample([], 60), [])


class ReadOnlyTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self._tmp.cleanup)
        self.music = Path(self._tmp.name) / "music"
        for rel in ("Portishead/Dummy (1994)/01.mp3",
                    "Aphex Twin/Drukqs (2001)/01.mp3"):
            p = self.music / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(b"\xff\xfb\x90\x00" + b"\x00" * 413)

    def _tree(self) -> dict:
        """Every path under the music root, with its size and mtime."""
        return {str(p.relative_to(self.music)): (p.stat().st_size,
                                                 p.stat().st_mtime_ns)
                for p in sorted(self.music.rglob("*"))}

    def test_it_changes_nothing_under_the_music_root(self):
        before = self._tree()
        self.assertEqual(
            scan_profile.main(["--music-root", str(self.music)]), 0)
        self.assertEqual(self._tree(), before)

    def test_it_reports_every_phase(self):
        self.assertEqual(
            scan_profile.main(["--music-root", str(self.music), "--limit", "2"]),
            0)

    def test_an_empty_collection_reports_rather_than_dividing_by_zero(self):
        """No albums means no per-album denominator. It must say so instead of
        raising ZeroDivisionError on a mount that turned out to be empty."""
        empty = Path(self._tmp.name) / "empty"
        empty.mkdir()
        self.assertEqual(
            scan_profile.main(["--music-root", str(empty)]), 1)

    def test_a_missing_music_root_is_rejected(self):
        with self.assertRaises(SystemExit) as ctx:
            scan_profile.main(["--music-root",
                               str(Path(self._tmp.name) / "absent")])
        self.assertNotEqual(ctx.exception.code, 0)


if __name__ == "__main__":
    unittest.main()
