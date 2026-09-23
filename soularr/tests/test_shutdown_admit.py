"""
An admit in flight when the process is told to shut down must not enqueue.

Found in production on store5, 2026-09-23 (capture
soularr-capture-store5-20260923-111458). SIGTERM arrived at 12:47:42 while
several admits were mid-search. The searches ran on for up to 70s, and four of
them (Radikal Guru - Kali, Good Ganja, Stay Calm, 10 Ton Dub) enqueued their
downloads in slskd between 12:48:14 and 12:48:33 -- after shutdown had been
requested. The container's stop grace ran out at ~12:48:42 and the process was
killed before the shutdown path persisted grab_list.json, so the restarted
daemon resumed 18 albums and knew nothing of these four. slskd downloaded them
anyway: whole folders in the download dir that no album owned, surfacing in
import-missing and left for the reaper.

The operator's STOP already had exactly this guard (test_stop.py
TestAdmitGivesUpOnStop). Process shutdown did not.
"""


_ALBUM = {"id": 5, "title": "T", "artistName": "A"}


class TestAdmitGivesUpOnShutdown:

    def test_it_does_not_search_after_shutdown(self, s, monkeypatch):
        searched = []
        monkeypatch.setattr(s, "search_for_album", lambda a: searched.append(a) or True)
        s.shutdown_event.set()
        assert s._admit_one(dict(_ALBUM), {}, [], {})[0] == "stopped"
        assert searched == []

    def test_it_does_not_enqueue_a_search_that_finished_after_shutdown(
            self, s, monkeypatch):
        # The production shape: the signal lands DURING the search.
        enqueued = []
        monkeypatch.setattr(s, "search_for_album",
                            lambda a: s.shutdown_event.set() or True)
        monkeypatch.setattr(s, "_match_album", lambda a: {"album": a})
        monkeypatch.setattr(s, "enqueue_plan",
                            lambda p, g, f: enqueued.append(p) or True)
        assert s._admit_one(dict(_ALBUM), {}, [], {})[0] == "stopped"
        assert enqueued == []

    def test_without_shutdown_it_still_enqueues(self, s, monkeypatch):
        # The control: the guard must not fire on a healthy run.
        monkeypatch.setattr(s, "search_for_album", lambda a: True)
        monkeypatch.setattr(s, "_match_album", lambda a: {"album": a})
        monkeypatch.setattr(s, "enqueue_plan", lambda p, g, f: True)
        assert s._admit_one(dict(_ALBUM), {}, [], {})[0] == "queued"


class TestEnqueuedAlbumIsJournaledAtOnce:
    """
    The second half of the same incident. An admit that finishes enqueueing is
    only in memory until the driver drains its future and saves -- at the next
    poll, or in the shutdown path's finally. A kill (stop grace expiring, OOM,
    crash) inside that gap leaves live slskd transfers that no journal names.
    The write belongs next to the insert.
    """

    def test_enqueue_plan_persists_the_new_entry(self, s, monkeypatch):
        saved = []
        monkeypatch.setattr(
            s, "save_grab_list_locked",
            lambda path, gl: saved.append(sorted(gl)))
        downloads = [{"filename": "d\\01.flac", "id": "x", "username": "u",
                      "file_dir": "d", "size": 1}]
        monkeypatch.setattr(
            s, "_enqueue_single",
            lambda album, cands, ft, info: (True, downloads, ["u"]))
        plan = {"album": dict(_ALBUM, releaseDate="2010"), "album_id": 5,
                "track_count": 1,
                "filetypes": [{"filetype": "flac", "single": [], "multi": []}]}
        grab_list = {}
        assert s.enqueue_plan(plan, grab_list, []) is True
        assert 5 in grab_list
        assert saved and 5 in saved[-1]
