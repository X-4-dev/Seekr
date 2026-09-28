"""
A no-match whose candidate folders could not be READ is not a miss.

MEASURED on the test stack 2026-09-23: slskd returned HTTP 500 for most folder
browses in some hours (25% over the day, far more in the worst windows; 43-46%
on 2026-09-18 under the old matcher). "The Fat of the Land" returned 100 search
responses, nearly every folder fetch 500'd, and _match_album reported "No valid
match" -- charged as a search failure, 2 of the 3 that un-want an album. The
same folders, fetched a minute later one at a time, gave 35 matches.

A miss is only evidence when the folders were actually looked at. So a no-match
is established only if at least as many candidate folders were READ as could
not be; otherwise it is the new "unreadable" outcome, which -- like "abandoned"
and "stopped" -- records nothing and hands the claim back.
"""
import pytest


def _album(tracks=("One", "Two")):
    return {"id": 7, "title": "Album", "artistName": "Artist",
            "media": [{"mediumNumber": 1, "tracks": [{"title": t} for t in tracks]}]}


def _results(dirs_by_user):
    return {u: {"flac": tuple(dirs), "uploadSpeed": 1, "hasFreeUploadSlot": True}
            for u, dirs in dirs_by_user.items()}


@pytest.fixture
def world(s, monkeypatch):
    """A search index plus a directory fetcher whose answer per folder is set by
    the test: a dict of files (readable) or "skip"/"broken"."""
    s.minimum_match_ratio = 0.75
    monkeypatch.setattr(s, "allowed_filetypes", ["flac"])
    s.broken_user = []
    s.ignored_users = []
    listings = {}

    def fetch(username, file_dir):
        answer = listings[(username, file_dir)]
        if isinstance(answer, str):
            return answer, None
        return "ok", answer

    monkeypatch.setattr(s, "get_or_fetch_directory", fetch)
    accounted = []
    monkeypatch.setattr(s, "account_failed_album", lambda album: accounted.append(album["id"]))
    monkeypatch.setattr(s, "stats_record_wanted", lambda album, outcome: None)
    return listings, accounted


def _good():
    return {"files": [{"filename": "01 - One.flac"}, {"filename": "02 - Two.flac"}]}


def _wrong():
    return {"files": [{"filename": "01 - Zzz.flac"}, {"filename": "02 - Qqq.flac"}]}


class TestCheckForMatchCountsWhatItRead:
    def test_readable_and_unreadable_folders_are_counted(self, s, world):
        listings, _ = world
        listings[("u", "a")] = _wrong()
        listings[("u", "b")] = "skip"
        out = {}
        found, _d, _f = s.check_for_match([{"title": "One"}, {"title": "Two"}], "flac",
                                          ("a", "b"), "u", "Album", match_out=out)
        assert found is False
        assert (out["examined"], out["unreadable"]) == (1, 1)

    def test_a_broken_peer_leaves_its_folders_unread(self, s, world):
        listings, _ = world
        listings[("u", "a")] = "broken"
        out = {}
        s.check_for_match([{"title": "One"}], "flac", ("a", "b", "c"), "u", "Album", match_out=out)
        assert (out.get("examined", 0), out["unreadable"]) == (0, 3)

    def test_an_already_broken_peer_counts_every_folder(self, s, world):
        s.broken_user = ["u"]
        out = {}
        s.check_for_match([{"title": "One"}], "flac", ("a", "b"), "u", "Album", match_out=out)
        assert out["unreadable"] == 2

    def test_prefilter_skips_are_neither(self, s, world):
        out = {}
        s.check_for_match([{"title": "One"}], "flac", ("Other Record",), "u", "Album",
                          prefilter_dirs=True, match_out=out)
        assert (out.get("examined", 0), out.get("unreadable", 0)) == (0, 0)


class TestMatchAlbumUnreadable:
    def test_all_folders_unreadable_is_not_a_miss(self, s, world):
        listings, accounted = world
        listings[("u", "a")] = "skip"
        listings[("v", "b")] = "skip"
        s.search_cache[7] = _results({"u": ["a"], "v": ["b"]})
        assert s._match_album(_album()) is s.FOLDERS_UNREADABLE
        assert accounted == []

    def test_mostly_unreadable_is_not_a_miss(self, s, world):
        listings, accounted = world
        listings[("u", "a")] = _wrong()
        listings[("v", "b")] = "skip"
        listings[("w", "c")] = "skip"
        s.search_cache[7] = _results({"u": ["a"], "v": ["b"], "w": ["c"]})
        assert s._match_album(_album()) is s.FOLDERS_UNREADABLE
        assert accounted == []

    def test_mostly_read_and_no_match_is_still_a_miss(self, s, world):
        listings, accounted = world
        listings[("u", "a")] = _wrong()
        listings[("v", "b")] = _wrong()
        listings[("w", "c")] = "skip"
        s.search_cache[7] = _results({"u": ["a"], "v": ["b"], "w": ["c"]})
        assert s._match_album(_album()) is None
        assert accounted == [7]

    def test_nothing_unreadable_and_no_match_is_a_miss(self, s, world):
        listings, accounted = world
        listings[("u", "a")] = _wrong()
        s.search_cache[7] = _results({"u": ["a"]})
        assert s._match_album(_album()) is None
        assert accounted == [7]

    def test_a_match_is_a_match_whatever_else_failed(self, s, world):
        listings, accounted = world
        listings[("u", "a")] = _good()
        listings[("v", "b")] = "skip"
        listings[("w", "c")] = "skip"
        s.search_cache[7] = _results({"u": ["a"], "v": ["b"], "w": ["c"]})
        plan = s._match_album(_album())
        assert isinstance(plan, dict) and plan["album_id"] == 7
        assert accounted == []

    def test_counts_do_not_leak_between_attempts(self, s, world):
        listings, accounted = world
        listings[("u", "a")] = "skip"
        s.search_cache[7] = _results({"u": ["a"]})
        assert s._match_album(_album()) is s.FOLDERS_UNREADABLE
        listings[("u", "a")] = _wrong()
        # Now readable: one read, none unreadable -> a real miss, not diluted by
        # the previous attempt's failures.
        assert s._match_album(_album()) is None
        assert accounted == [7]


class TestFindDownloadUnreadable:
    def test_batch_path_does_not_account_unreadable(self, s, world):
        listings, accounted = world
        listings[("u", "a")] = "skip"
        s.search_cache[7] = _results({"u": ["a"]})
        assert s.find_download(_album(), {}) is False
        assert accounted == []

    def test_batch_path_still_accounts_a_real_miss(self, s, world):
        listings, accounted = world
        listings[("u", "a")] = _wrong()
        s.search_cache[7] = _results({"u": ["a"]})
        assert s.find_download(_album(), {}) is False
        assert accounted == [7]


class TestAdmitOutcome:
    def test_admit_reports_unreadable(self, s, monkeypatch):
        monkeypatch.setattr(s, "is_abandoned", lambda album_id: False)
        monkeypatch.setattr(s, "search_for_album", lambda album: True)
        monkeypatch.setattr(s, "_match_album", lambda album: s.FOLDERS_UNREADABLE)
        outcome, _ = s._admit_one(_album(), {}, [], {})
        assert outcome == "unreadable"

    def test_unreadable_accounts_nothing_and_releases_the_claim(self, s, monkeypatch):
        released = []
        monkeypatch.setattr(s.claims, "release_if_held", lambda ids: released.extend(ids))
        accounted = []
        monkeypatch.setattr(s, "account_failed_album", lambda album: accounted.append(album["id"]))
        failed_grab, failed_search, no_match_ids = [], [], set()
        assert s._record_admit_outcome("unreadable", _album(), failed_grab,
                                       failed_search, no_match_ids) == 0
        assert released == [7]
        assert (failed_grab, failed_search, accounted) == ([], [], [])
        # Excluded from this stack's re-claim until the next refresh (F-10,
        # 2026-09-28): it used to be claimed straight back every 1-2 minutes.
        assert no_match_ids == {7}
