"""
All discs of one release should come from one peer where possible.

Each disc of a multi-disc release is matched and reserved independently, and the
reservation increments that peer's user_load DURING the album's own enqueue loop.
The least-loaded sort term then ranked the peer that had just taken disc 1 behind
its rivals for disc 2 — so a release one peer held in full was still split across
peers. That term exists to balance load across ALBUMS; within a single album it
worked against itself.

One peer's discs come from one rip, so they agree on encoder, tagging and quality,
and the release has a single peer to fail rather than one per disc. The preference
must stay a preference: a peer that lacks a disc, or holds it in a folder an
earlier disc already claimed, is skipped as before.
"""

class TestDiscPeerAffinity:
    def _album(self, discs=3):
        return {
            "id": 1, "title": "Album", "artistName": "Artist",
            "media": [{"mediumNumber": n, "tracks": [{"title": f"d{n}t1"}]}
                      for n in range(1, discs + 1)],
        }

    def _setup(self, s, monkeypatch, folder_for_disc=None):
        """Each peer offers a disc only if that disc's folder is in its listing.

        check_for_match is probed once per (disc, peer), so the folder must be
        derived from the disc rather than handed out from a fixed sequence.
        """
        directory = {"files": [{"filename": "song.flac"}]}

        def fake_match(tracks, filetype, file_dirs, username, title,
                       prefilter=False, match_out=None, known_lengths=None):
            # Track titles are "d<disc>t1"; the folder is that disc's name unless
            # the test maps every disc onto one shared folder.
            disc = tracks[0]["title"].split("t")[0]
            folder = folder_for_disc(disc) if folder_for_disc else disc
            if folder not in file_dirs:
                return False, None, None
            if match_out is not None:
                match_out["ratio"] = 1.0
            return True, directory, folder

        monkeypatch.setattr(s, "check_for_match", fake_match)
        monkeypatch.setattr(s, "download_filter", lambda ft, d: d)
        enqueued = []

        def fake_enqueue(username, files, file_dir, album_id=None):
            enqueued.append((username, file_dir))
            return [{"filename": "x", "id": str(len(enqueued))}]

        monkeypatch.setattr(s, "slskd_do_enqueue", fake_enqueue)
        return enqueued

    def test_one_peer_serves_every_disc(self, s, monkeypatch):
        # Both peers hold all three discs. Previously the load term ping-ponged
        # the release across them (u, v, u); it must now stay on one peer.
        enqueued = self._setup(s, monkeypatch)
        s.user_load = {}
        results = {
            "u": {"flac": ["d1", "d2", "d3"], "hasFreeUploadSlot": True,
                  "uploadSpeed": 100},
            "v": {"flac": ["d1", "d2", "d3"], "hasFreeUploadSlot": True,
                  "uploadSpeed": 100},
        }
        ok, _ = s.try_multi_enqueue(self._album(), results, "flac")
        assert ok is True
        assert len(enqueued) == 3
        assert len({user for user, _ in enqueued}) == 1, (
            f"all discs must come from one peer, got {enqueued}"
        )

    def test_the_reservation_counts_every_disc(self, s, monkeypatch):
        # The same peer now holds three of this album's slots, and user_load must
        # reflect that or cross-album balancing under-counts it.
        self._setup(s, monkeypatch)
        s.user_load = {}
        results = {"u": {"flac": ["d1", "d2", "d3"], "hasFreeUploadSlot": True,
                         "uploadSpeed": 100}}
        ok, _ = s.try_multi_enqueue(self._album(), results, "flac")
        assert ok is True
        assert s.user_load["u"] == 3

    def test_falls_back_when_the_peer_lacks_a_disc(self, s, monkeypatch):
        # Affinity is a preference, not a requirement: disc 2 is only at v, and
        # the release must still complete rather than fail.
        enqueued = self._setup(s, monkeypatch)
        s.user_load = {}
        results = {
            "u": {"flac": ["d1", "d3"], "hasFreeUploadSlot": True,
                  "uploadSpeed": 100},
            "v": {"flac": ["d2"], "hasFreeUploadSlot": True, "uploadSpeed": 90},
        }
        ok, _ = s.try_multi_enqueue(self._album(), results, "flac")
        assert ok is True
        assert dict(enqueued) == {"d1": "u", "d2": "v", "d3": "u"} or \
            [u for u, _ in enqueued] == ["u", "v", "u"], (
            f"disc 2 must fall through to the peer that has it, got {enqueued}"
        )

    def test_same_folder_for_two_discs_still_refused(self, s, monkeypatch):
        # Unchanged guard: affinity must not let one peer serve two discs out of
        # the SAME folder, which would enqueue the same files twice.
        enqueued = self._setup(s, monkeypatch, folder_for_disc=lambda d: "d")
        s.user_load = {}
        results = {"u": {"flac": ["d"], "hasFreeUploadSlot": True,
                         "uploadSpeed": 100}}
        ok, _ = s.try_multi_enqueue(self._album(discs=2), results, "flac")
        assert ok is False
        assert enqueued == []

    def test_a_free_slot_outranks_staying_on_one_peer(self, s, monkeypatch):
        # Consistency is worth having, but not worth queueing for: disc 1 goes to
        # u, and disc 2 leaves u for v because only v can start immediately.
        enqueued = self._setup(s, monkeypatch)
        s.user_load = {}
        results = {
            "u": {"flac": ["d1"], "hasFreeUploadSlot": True, "uploadSpeed": 100},
            "v": {"flac": ["d1", "d2"], "hasFreeUploadSlot": True,
                  "uploadSpeed": 90},
        }
        # u has a free slot for disc 1; for disc 2 only v has the disc at all.
        ok, _ = s.try_multi_enqueue(self._album(discs=2), results, "flac")
        assert ok is True
        assert [user for user, _ in enqueued] == ["u", "v"]

        # Now the real precedence case: both peers hold both discs, but the peer
        # that took disc 1 has no free slot left.
        enqueued2 = self._setup(s, monkeypatch)
        s.user_load = {}
        results = {
            "u": {"flac": ["d1", "d2"], "hasFreeUploadSlot": False,
                  "uploadSpeed": 100},
            "v": {"flac": ["d1", "d2"], "hasFreeUploadSlot": True,
                  "uploadSpeed": 90},
        }
        ok, _ = s.try_multi_enqueue(self._album(discs=2), results, "flac")
        assert ok is True
        assert {user for user, _ in enqueued2} == {"v"}, (
            "the peer with a free slot wins both discs"
        )

    def test_affinity_applies_among_peers_with_free_slots(self, s, monkeypatch):
        # When the free-slot term ties, affinity decides — this is the case the
        # reorder must NOT have broken.
        enqueued = self._setup(s, monkeypatch)
        s.user_load = {}
        results = {
            "u": {"flac": ["d1", "d2", "d3"], "hasFreeUploadSlot": True,
                  "uploadSpeed": 100},
            "v": {"flac": ["d1", "d2", "d3"], "hasFreeUploadSlot": True,
                  "uploadSpeed": 100},
        }
        ok, _ = s.try_multi_enqueue(self._album(), results, "flac")
        assert ok is True
        assert len({user for user, _ in enqueued}) == 1

    def test_a_free_slot_now_outranks_least_loaded(self, s, monkeypatch):
        # Side effect of the reorder, pinned deliberately. Affinity has to sit
        # above the load term to work at all, so putting the free-slot term above
        # affinity also puts it above load: a busy peer with a free slot is now
        # picked over an idle peer without one. Previously load won.
        enqueued = self._setup(s, monkeypatch)
        s.user_load = {"u": 9, "v": 0}
        results = {
            "u": {"flac": ["d1"], "hasFreeUploadSlot": True, "uploadSpeed": 100},
            "v": {"flac": ["d1"], "hasFreeUploadSlot": False, "uploadSpeed": 100},
        }
        ok, _ = s.try_multi_enqueue(self._album(discs=1), results, "flac")
        assert ok is True
        assert [user for user, _ in enqueued] == ["u"]

    def test_load_balancing_across_albums_is_preserved(self, s, monkeypatch):
        # Affinity only ranks peers already on THIS release. The first disc still
        # picks the least-loaded peer, so albums spread across peers as before.
        enqueued = self._setup(s, monkeypatch)
        s.user_load = {"u": 5, "v": 0}
        results = {
            "u": {"flac": ["d1", "d2"], "hasFreeUploadSlot": True,
                  "uploadSpeed": 100},
            "v": {"flac": ["d1", "d2"], "hasFreeUploadSlot": True,
                  "uploadSpeed": 100},
        }
        ok, _ = s.try_multi_enqueue(self._album(discs=2), results, "flac")
        assert ok is True
        assert {user for user, _ in enqueued} == {"v"}, (
            "the busy peer must still be passed over for the first disc"
        )


class TestEnqueueMultiAffinity:
    """
    _enqueue_multi is the pre-matched sibling of try_multi_enqueue, reached from
    the plan path (search.py:1028). It carries the same per-disk sort and the same
    fix, and had no test coverage of its own at all — so the affinity change there
    was shipping unverified.

    Candidates are supplied ready-made here, so this needs no match stubbing:
    (username, directory, file_dir, ratio, uploadSpeed, hasFreeUploadSlot).
    """

    def _disks(self, specs):
        directory = {"files": [{"filename": "song.flac"}]}
        return [{"disk_no": n, "disk_count": len(specs),
                 "tracks": [{"title": f"d{n}t1"}],
                 "candidates": [(user, directory, folder, 1.0, speed, free)
                                for user, folder, speed, free in cands]}
                for n, cands in enumerate(specs, start=1)]

    def _setup(self, s, monkeypatch):
        monkeypatch.setattr(s, "download_filter", lambda ft, d: d)
        enqueued = []

        def fake_enqueue(username, files, file_dir, album_id=None):
            enqueued.append((username, file_dir))
            return [{"filename": "x", "id": str(len(enqueued))}]

        monkeypatch.setattr(s, "slskd_do_enqueue", fake_enqueue)
        return enqueued

    def _album(self):
        return {"id": 1, "title": "Album", "artistName": "Artist"}

    def test_one_peer_serves_every_disc(self, s, monkeypatch):
        enqueued = self._setup(s, monkeypatch)
        s.user_load = {}
        disks = self._disks([
            [("u", "CD1", 100, True), ("v", "CD1", 100, True)],
            [("u", "CD2", 100, True), ("v", "CD2", 100, True)],
            [("u", "CD3", 100, True), ("v", "CD3", 100, True)],
        ])
        ok, downloads, reserved = s._enqueue_multi(self._album(), disks, "flac", {})
        assert ok is True
        assert len({user for user, _ in enqueued}) == 1, (
            f"all discs must come from one peer, got {enqueued}"
        )
        assert len(reserved) == 3

    def test_a_free_slot_still_outranks_affinity(self, s, monkeypatch):
        # The peer that takes disc 1 has no free slot, so disc 2 leaves it.
        enqueued = self._setup(s, monkeypatch)
        s.user_load = {}
        disks = self._disks([
            [("u", "CD1", 100, False), ("v", "CD1", 90, True)],
            [("u", "CD2", 100, False), ("v", "CD2", 90, True)],
        ])
        ok, _d, _r = s._enqueue_multi(self._album(), disks, "flac", {})
        assert ok is True
        assert {user for user, _ in enqueued} == {"v"}

    def test_falls_back_when_the_peer_lacks_a_disc(self, s, monkeypatch):
        enqueued = self._setup(s, monkeypatch)
        s.user_load = {}
        disks = self._disks([
            [("u", "CD1", 100, True)],
            [("v", "CD2", 90, True)],
            [("u", "CD3", 100, True), ("v", "CD3", 90, True)],
        ])
        ok, _d, _r = s._enqueue_multi(self._album(), disks, "flac", {})
        assert ok is True
        assert [user for user, _ in enqueued] == ["u", "v", "u"], (
            "affinity is a preference; disc 2 must still use the peer that has it"
        )

    def test_same_folder_for_two_discs_still_refused(self, s, monkeypatch):
        enqueued = self._setup(s, monkeypatch)
        s.user_load = {}
        disks = self._disks([
            [("u", "Album", 100, True)],
            [("u", "Album", 100, True)],
        ])
        ok, downloads, reserved = s._enqueue_multi(self._album(), disks, "flac", {})
        assert ok is False
        assert enqueued == []
        assert s.user_load.get("u", 0) == 0, "reservations must be released"


class TestEnqueuePlanDispatch:
    """
    The package re-export must be the dispatch point, not just reachability.

    soularr/__init__ re-exports a module's private helpers so tests can reach
    them, but a module-local caller invoking the bare name ignores anything
    patched onto the soularr namespace — the patch appears to work, the real
    function runs, and the test passes for the wrong reason. enqueue_plan calls
    both halves qualified so that cannot happen here.
    """

    def _plan(self):
        album = {"id": 1, "title": "Album", "artistName": "Artist",
                 "releaseDate": "2020-01-01"}
        return {"album": album, "album_id": 1, "track_count": 1,
                "filetypes": [{"filetype": "flac", "single": [], "multi": [{}]}]}

    def test_patching_the_single_half_intercepts(self, s, monkeypatch):
        called = []
        monkeypatch.setattr(s, "_enqueue_single",
                            lambda *a, **k: called.append("single") or (False, None, []))
        monkeypatch.setattr(s, "_enqueue_multi",
                            lambda *a, **k: called.append("multi") or (False, None, []))
        s.enqueue_plan(self._plan(), {}, [], record_no_match=False)
        assert called == ["single", "multi"], (
            "both halves must dispatch through the soularr namespace"
        )

    def test_a_successful_single_skips_multi(self, s, monkeypatch):
        called = []
        monkeypatch.setattr(s, "_enqueue_single",
                            lambda *a, **k: called.append("single")
                            or (True, [{"filename": "x", "id": "1"}], ["u"]))
        monkeypatch.setattr(s, "_enqueue_multi",
                            lambda *a, **k: called.append("multi") or (False, None, []))
        monkeypatch.setattr(s, "save_grab_list", lambda p, g: None)
        s.enqueue_plan(self._plan(), {}, [], record_no_match=False)
        assert called == ["single"]
