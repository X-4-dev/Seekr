"""The download blocklist is shared between the monitor thread and import threads.

monitor.block_failing_peers (monitor thread) and importer._coverage_ok (an import
thread launched by that same loop) both read-modify-write soularr.download_blocklist
and then serialise it. Nothing coordinated them, while five other shared structures
in this codebase have locks — and threaded_import guards `failed_grab` in the very
function that starts the thread.

Two failures were demonstrated before the fix, with sys.setswitchinterval lowered
to make the interleavings frequent rather than rare:

  - 546 of 16,000 increments lost, so a peer's failure counter under-counts and it
    keeps being retried after it should have been blocked;
  - "RuntimeError: dictionary changed size during iteration" out of
    json.dump(blocklist, indent=2) — the exact call save_download_blocklist makes.
    indent=2 selects json's PURE-PYTHON encoder, which yields the GIL mid-iteration;
    the C encoder json.dumps() uses does not, which is why this only shows up in
    the real call. save_download_blocklist catches and logs it, so the save is
    silently dropped and the on-disk blocklist diverges from memory.
"""

import json
import os
import sys
import tempfile
import threading
import unittest

from soularr import persistence


class _Contended(unittest.TestCase):
    """Raise thread-switch frequency so the interleavings are reliably hit."""

    def setUp(self):
        self._interval = sys.getswitchinterval()
        sys.setswitchinterval(1e-6)

    def tearDown(self):
        sys.setswitchinterval(self._interval)


class BlockAlbumUserConcurrencyTest(_Contended):
    def test_no_increment_is_lost(self):
        blocklist = {}
        threads, each = 8, 2000

        def hammer():
            for _ in range(each):
                persistence.block_album_user(
                    blocklist, 1, "peer", threshold=10 ** 9)

        ts = [threading.Thread(target=hammer) for _ in range(threads)]
        for t in ts:
            t.start()
        for t in ts:
            t.join()
        key = next(iter(blocklist))
        self.assertEqual(blocklist[key]["failures"], threads * each)

    def test_distinct_peers_all_land(self):
        blocklist = {}

        def add(n):
            for i in range(200):
                persistence.block_album_user(blocklist, i, f"peer{n}")

        ts = [threading.Thread(target=add, args=(n,)) for n in range(6)]
        for t in ts:
            t.start()
        for t in ts:
            t.join()
        self.assertEqual(len(blocklist), 200 * 6)


class SaveDuringMutationTest(_Contended):
    def test_save_survives_a_concurrent_mutation(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = os.path.join(tmp.name, "blocklist.json")
        blocklist = {f"k{i}": {"failures": 1} for i in range(4000)}
        stop = threading.Event()
        failures = []

        def mutate():
            i = 10 ** 6
            while not stop.is_set():
                persistence.block_album_user(blocklist, i, "peer")
                i += 1

        def save():
            for _ in range(25):
                try:
                    persistence.save_download_blocklist(path, blocklist)
                except Exception as exc:            # pragma: no cover
                    failures.append(repr(exc))

        m = threading.Thread(target=mutate, daemon=True)
        m.start()
        s = threading.Thread(target=save)
        s.start()
        s.join()
        stop.set()
        m.join(timeout=5)

        self.assertEqual(failures, [])
        # The point is not merely "didn't raise" — save_download_blocklist
        # swallows exceptions — but that a complete file actually landed.
        with open(path) as fh:
            written = json.load(fh)
        self.assertGreaterEqual(len(written), 4000)


class CountBlockedPeersConcurrencyTest(_Contended):
    def test_counting_survives_a_concurrent_mutation(self):
        blocklist = {f"k{i}": {"album_id": 7, "username": f"u{i}", "failures": 5}
                     for i in range(3000)}
        stop = threading.Event()
        errors = []

        def mutate():
            i = 10 ** 6
            while not stop.is_set():
                persistence.block_album_user(blocklist, i, "peer")
                i += 1

        def count():
            for _ in range(200):
                try:
                    persistence.count_blocked_peers(blocklist, 7, threshold=1)
                except Exception as exc:
                    errors.append(repr(exc))

        m = threading.Thread(target=mutate, daemon=True)
        m.start()
        c = threading.Thread(target=count)
        c.start()
        c.join()
        stop.set()
        m.join(timeout=5)
        self.assertEqual(errors, [])


if __name__ == "__main__":
    unittest.main()
