"""Two discs of ONE album must not share a local download folder either.

The cross-album guard (test_folder_collision_guard.py) deliberately lets an album
reclaim its own folders, so it cannot see this. And `claimed_sources`, the
per-album guard that has always been there, keys on (peer, file_dir) -- so disc 1
from peer A at "...\\CD1" and disc 2 from peer B at "...\\CD1" are two different
keys but ONE local folder.

slskd downloads into <download_dir>/<leaf>, so both discs land in the same
directory. Where their track filenames overlap -- and two discs of one release
routinely both start at "01 ..." -- slskd renames rather than overwrites, leaving
"<stem>_<ticks><ext>" surplus that parks the whole album in needs-review.

This is the intra-album half of H4. The cross-peer case is what makes it
reachable: one peer serving both discs from folders with the same name is already
refused by claimed_sources.
"""
import pytest

import soularr


DIRECTORY = {"files": [{"filename": "song.flac"}]}


def _disks(specs):
    """specs: [[(user, folder, speed, free), ...], ...] — one list per disc."""
    return [{"disk_no": n, "disk_count": len(specs),
             "tracks": [{"title": f"d{n}t1"}],
             "candidates": [(user, DIRECTORY, folder, 1.0, speed, free)
                            for user, folder, speed, free in cands]}
            for n, cands in enumerate(specs, start=1)]


def _album():
    return {"id": 1, "title": "Album", "artistName": "Artist"}


@pytest.fixture
def enqueued(s, monkeypatch):
    monkeypatch.setattr(s, "download_filter", lambda ft, d: d)
    calls = []

    def fake_enqueue(username, files, file_dir, album_id=None):
        calls.append((username, file_dir))
        return [{"filename": "x", "id": str(len(calls))}]

    monkeypatch.setattr(s, "slskd_do_enqueue", fake_enqueue)
    s.user_load = {}
    return calls


class TestEnqueueMulti:
    def test_a_second_disc_will_not_take_a_leaf_the_first_disc_holds(
            self, s, enqueued):
        # Disc 2's only free-slot candidate is peer v, whose folder LEAF matches
        # disc 1's despite a different full path and a different peer. Taking it
        # would put both discs in <download_dir>/CD1.
        disks = _disks([
            [("u", "music\\Artist\\CD1", 100, True)],
            [("v", "other\\path\\CD1", 100, True),
             ("w", "other\\path\\CD2", 90, True)],
        ])

        ok, _d, _r = s._enqueue_multi(_album(), disks, "flac", {})

        assert ok is True
        assert enqueued == [("u", "music\\Artist\\CD1"), ("w", "other\\path\\CD2")]

    def test_the_album_fails_rather_than_colliding_when_there_is_no_alternative(
            self, s, enqueued):
        # No disc-2 candidate has a distinct leaf. Failing sends the album back to
        # be re-searched; colliding would hand beets a folder with one disc's
        # tracks renamed over the other's and park it.
        disks = _disks([
            [("u", "music\\Artist\\CD1", 100, True)],
            [("v", "other\\path\\CD1", 100, True)],
        ])

        ok, downloads, reserved = s._enqueue_multi(_album(), disks, "flac", {})

        assert ok is False
        assert downloads is None
        # The disc-1 reservation must not leak.
        assert s.user_load.get("u", 0) == 0
        assert reserved == []

    def test_distinct_leaves_are_unaffected(self, s, enqueued):
        # The ordinary case must not regress: different leaves, one peer, fine.
        disks = _disks([
            [("u", "music\\Artist\\CD1", 100, True)],
            [("u", "music\\Artist\\CD2", 100, True)],
        ])

        ok, _d, _r = s._enqueue_multi(_album(), disks, "flac", {})

        assert ok is True
        assert enqueued == [("u", "music\\Artist\\CD1"), ("u", "music\\Artist\\CD2")]

    def test_leaf_comparison_ignores_case(self, s, enqueued):
        # One filesystem path: on a case-insensitive mount 'cd1' and 'CD1' are the
        # same directory.
        disks = _disks([
            [("u", "music\\Artist\\CD1", 100, True)],
            [("v", "other\\path\\cd1", 100, True),
             ("w", "other\\path\\CD2", 90, True)],
        ])

        ok, _d, _r = s._enqueue_multi(_album(), disks, "flac", {})

        assert ok is True
        assert enqueued[1] == ("w", "other\\path\\CD2")


class TestTryMultiEnqueue:
    """The same hole in the non-plan path, which carries its own copy of the loop."""

    def test_a_second_disc_will_not_take_a_leaf_the_first_disc_holds(
            self, s, enqueued, monkeypatch):
        # try_multi_enqueue builds its disks straight from album["media"].
        album = dict(_album(), media=[
            {"mediumNumber": 1, "tracks": [{"title": "d1t1"}]},
            {"mediumNumber": 2, "tracks": [{"title": "d2t1"}]},
        ])
        per_disk = {
            1: [("u", DIRECTORY, "music\\Artist\\CD1", 1.0)],
            2: [("v", DIRECTORY, "other\\path\\CD1", 1.0),
                ("w", DIRECTORY, "other\\path\\CD2", 1.0)],
        }
        monkeypatch.setattr(
            s, "_collect_candidates",
            lambda album, tracks, results, ft, pf: per_disk[
                1 if tracks[0]["title"] == "d1t1" else 2])
        results = {u: {"flac": ["d"], "hasFreeUploadSlot": True, "uploadSpeed": 100}
                   for u in ("u", "v", "w")}

        ok, _d = s.try_multi_enqueue(album, results, "flac")

        assert ok is True
        assert enqueued == [("u", "music\\Artist\\CD1"), ("w", "other\\path\\CD2")]
