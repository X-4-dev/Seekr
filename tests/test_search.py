"""Tests for the search, candidate selection and enqueue pipeline."""
import configparser

import pytest


def _make_config(**search_settings):
    cfg = configparser.ConfigParser()
    cfg["Search Settings"] = {
        "album_prepend_artist": "False",
        "search_timeout": "5000",
        "maximum_peer_queue": "50",
        "minimum_peer_upload_speed": "0",
        **{k: str(v) for k, v in search_settings.items()},
    }
    return cfg


# --------------------------------------------------------------------------- #
# search_for_album
# --------------------------------------------------------------------------- #
class TestSearchForAlbum:
    def _album(self):
        return {"id": 1, "title": "Album", "artistName": "Artist"}

    def test_successful_search_populates_cache(self, s, mock_slskd):
        s.config = _make_config()
        s.allowed_filetypes = ["flac"]
        mock_slskd.searches.search_text.return_value = {"id": "sid"}
        mock_slskd.searches.state.return_value = {"state": "Completed, TimedOut"}
        mock_slskd.searches.search_responses.return_value = [{
            "username": "u",
            "uploadSpeed": 500,
            "hasFreeUploadSlot": True,
            "files": [{"filename": "remote\\dir\\song.flac"}],
        }]
        result = s.search_for_album(self._album())
        assert result is True
        assert 1 in s.search_cache
        assert s.search_cache[1]["u"]["uploadSpeed"] == 500
        assert "remote\\dir" in s.search_cache[1]["u"]["flac"]

    def test_no_results_returns_false(self, s, mock_slskd):
        s.config = _make_config()
        mock_slskd.searches.search_text.return_value = {"id": "sid"}
        mock_slskd.searches.state.return_value = {"state": "Completed, TimedOut"}
        mock_slskd.searches.search_responses.return_value = []
        assert s.search_for_album(self._album()) is False

    def test_search_text_exception_returns_false(self, s, mock_slskd):
        s.config = _make_config()
        mock_slskd.searches.search_text.side_effect = Exception("boom")
        assert s.search_for_album(self._album()) is False

    def test_blacklist_strips_words_from_query(self, s, mock_slskd):
        s.config = _make_config()
        s.search_blacklist = ["Deluxe"]
        mock_slskd.searches.search_text.return_value = {"id": "sid"}
        mock_slskd.searches.state.return_value = {"state": "Completed, TimedOut"}
        mock_slskd.searches.search_responses.return_value = []
        album = {"id": 1, "title": "Album Deluxe", "artistName": "Artist"}
        s.search_for_album(album)
        called_query = mock_slskd.searches.search_text.call_args.kwargs["searchText"]
        assert "Deluxe" not in called_query
        assert called_query == "Album"

    def test_prepend_artist_setting(self, s, mock_slskd):
        s.config = _make_config(album_prepend_artist="True")
        mock_slskd.searches.search_text.return_value = {"id": "sid"}
        mock_slskd.searches.state.return_value = {"state": "Completed, TimedOut"}
        mock_slskd.searches.search_responses.return_value = []
        s.search_for_album(self._album())
        q = mock_slskd.searches.search_text.call_args.kwargs["searchText"]
        assert q == "Artist Album"

    def test_single_char_title_always_prepends_artist(self, s, mock_slskd):
        s.config = _make_config(album_prepend_artist="False")
        mock_slskd.searches.search_text.return_value = {"id": "sid"}
        mock_slskd.searches.state.return_value = {"state": "Completed, TimedOut"}
        mock_slskd.searches.search_responses.return_value = []
        album = {"id": 1, "title": "4", "artistName": "Artist"}
        s.search_for_album(album)
        q = mock_slskd.searches.search_text.call_args.kwargs["searchText"]
        assert q == "Artist 4"

    def test_transient_state_read_failure_keeps_polling(self, s, mock_slskd):
        s.config = _make_config()
        mock_slskd.searches.search_text.return_value = {"id": "sid"}
        # First state read raises (treated as InProgress), then completes.
        states = [Exception("not registered"), {"state": "Completed, TimedOut"}]

        def state_side_effect(*a, **k):
            val = states.pop(0)
            if isinstance(val, Exception):
                raise val
            return val

        mock_slskd.searches.state.side_effect = state_side_effect
        mock_slskd.searches.search_responses.return_value = []
        assert s.search_for_album(self._album()) is False

    def test_queued_state_defers_then_completes(self, s, mock_slskd):
        s.config = _make_config()
        mock_slskd.searches.search_text.return_value = {"id": "sid"}
        # Queued (not InProgress, not Completed) defers the deadline, then completes.
        states = [{"state": "Queued"}, {"state": "Completed, TimedOut"}]
        mock_slskd.searches.state.side_effect = lambda *a, **k: states.pop(0)
        mock_slskd.searches.search_responses.return_value = []
        assert s.search_for_album(self._album()) is False

    def test_delete_failure_after_success_swallowed(self, s, mock_slskd):
        s.config = _make_config()
        s.delete_searches = True
        s.allowed_filetypes = ["flac"]
        mock_slskd.searches.search_text.return_value = {"id": "sid"}
        mock_slskd.searches.state.return_value = {"state": "Completed, TimedOut"}
        mock_slskd.searches.search_responses.return_value = [{
            "username": "u", "files": [{"filename": "d\\song.flac"}],
        }]
        mock_slskd.searches.delete.side_effect = Exception("delete failed")
        # Delete failure must not break a successful search.
        assert s.search_for_album(self._album()) is True

    def test_timeout_returns_false_and_deletes(self, s, mock_slskd, monkeypatch):
        s.config = _make_config()
        s.delete_searches = True
        mock_slskd.searches.search_text.return_value = {"id": "sid"}
        # Never completes.
        mock_slskd.searches.state.return_value = {"state": "InProgress"}
        # Force time past poll_deadline immediately.
        times = iter([0, 0, 100000, 100000, 100000])
        monkeypatch.setattr(s.time, "time", lambda: next(times, 100000))
        assert s.search_for_album(self._album()) is False
        mock_slskd.searches.delete.assert_called()


# --------------------------------------------------------------------------- #
# _release_reservations
# --------------------------------------------------------------------------- #
class TestReleaseReservations:
    def test_decrements_load(self, s):
        s.user_load = {"u": 2}
        s._release_reservations(["u"])
        assert s.user_load["u"] == 1

    def test_floors_at_zero(self, s):
        s.user_load = {"u": 0}
        s._release_reservations(["u"])
        assert s.user_load["u"] == 0

    def test_empty_noop(self, s):
        s.user_load = {"u": 1}
        s._release_reservations([])
        assert s.user_load == {"u": 1}


# --------------------------------------------------------------------------- #
# try_enqueue
# --------------------------------------------------------------------------- #
class TestTryEnqueue:
    def _album(self):
        return {"id": 1, "title": "Album", "artistName": "Artist"}

    def test_no_candidates_returns_false(self, s, monkeypatch):
        monkeypatch.setattr(s, "check_for_match", lambda *a, **k: (False, {}, ""))
        results = {"u": {"flac": ["dir"]}}
        ok, downloads = s.try_enqueue(self._album(), [{"title": "t"}], results, "flac")
        assert ok is False
        assert downloads is None

    def test_ignored_user_skipped(self, s, monkeypatch):
        s.ignored_users = ["u"]
        called = []
        monkeypatch.setattr(s, "check_for_match",
                            lambda *a, **k: called.append(1) or (True, {"files": []}, "d"))
        results = {"u": {"flac": ["dir"]}}
        ok, _ = s.try_enqueue(self._album(), [{"title": "t"}], results, "flac")
        assert ok is False
        assert called == []  # ignored user never reaches check_for_match

    def test_successful_enqueue(self, s, monkeypatch):
        directory = {"files": [{"filename": "song.flac"}]}
        monkeypatch.setattr(s, "check_for_match", lambda *a, **k: (True, directory, "remote\\dir"))
        monkeypatch.setattr(s, "download_filter", lambda ft, d: d)
        monkeypatch.setattr(s, "slskd_do_enqueue",
                            lambda username, files, file_dir: [{"filename": "x", "id": "1"}])
        results = {"u": {"flac": ["dir"], "hasFreeUploadSlot": True, "uploadSpeed": 100}}
        ok, downloads = s.try_enqueue(self._album(), [{"title": "t"}], results, "flac")
        assert ok is True
        assert s.user_load["u"] == 1

    def test_failed_enqueue_releases_reservation(self, s, monkeypatch):
        directory = {"files": [{"filename": "song.flac"}]}
        monkeypatch.setattr(s, "check_for_match", lambda *a, **k: (True, directory, "remote\\dir"))
        monkeypatch.setattr(s, "download_filter", lambda ft, d: d)
        monkeypatch.setattr(s, "slskd_do_enqueue", lambda **k: None)
        results = {"u": {"flac": ["dir"]}}
        ok, _ = s.try_enqueue(self._album(), [{"title": "t"}], results, "flac")
        assert ok is False
        assert s.user_load.get("u", 0) == 0  # reservation released

    def test_least_loaded_user_selected_first(self, s, monkeypatch):
        directory = {"files": [{"filename": "song.flac"}]}
        monkeypatch.setattr(s, "check_for_match", lambda *a, **k: (True, directory, "d"))
        monkeypatch.setattr(s, "download_filter", lambda ft, d: d)
        chosen = []

        def fake_enqueue(username, files, file_dir):
            chosen.append(username)
            return [{"filename": "x", "id": "1"}]

        monkeypatch.setattr(s, "slskd_do_enqueue", fake_enqueue)
        s.user_load = {"busy": 5, "free": 0}
        results = {
            "busy": {"flac": ["d"]},
            "free": {"flac": ["d"]},
        }
        ok, _ = s.try_enqueue(self._album(), [{"title": "t"}], results, "flac")
        assert ok is True
        assert chosen[0] == "free"

    def test_filetype_not_in_results_skipped(self, s, monkeypatch):
        monkeypatch.setattr(s, "check_for_match", lambda *a, **k: (True, {}, "d"))
        results = {"u": {"mp3": ["d"]}}  # no flac key
        ok, _ = s.try_enqueue(self._album(), [{"title": "t"}], results, "flac")
        assert ok is False

    def test_enqueue_does_not_mutate_source_directory(self, s, monkeypatch):
        # check_for_match may hand back the folder_cache's own directory
        # object; the remote-path prefixing must happen on copies or repeat
        # enqueues from the cache would double-prefix filenames.
        directory = {"files": [{"filename": "song.flac"}]}
        monkeypatch.setattr(s, "check_for_match", lambda *a, **k: (True, directory, "remote\\dir"))
        sent = {}

        def fake_enqueue(username, files, file_dir):
            sent["files"] = files
            return [{"filename": files[0]["filename"], "id": "1"}]

        monkeypatch.setattr(s, "slskd_do_enqueue", fake_enqueue)
        results = {"u": {"flac": ["dir"]}}
        ok, _ = s.try_enqueue(self._album(), [{"title": "t"}], results, "flac")
        assert ok is True
        # Enqueued with the full remote path...
        assert sent["files"][0]["filename"] == "remote\\dir\\song.flac"
        # ...while the source directory object is untouched.
        assert directory["files"][0]["filename"] == "song.flac"


# --------------------------------------------------------------------------- #
# try_multi_enqueue
# --------------------------------------------------------------------------- #
class TestTryMultiEnqueue:
    def _album(self):
        return {
            "id": 1, "title": "Album", "artistName": "Artist",
            "media": [
                {"mediumNumber": 1, "tracks": [{"title": "d1t1"}]},
                {"mediumNumber": 2, "tracks": [{"title": "d2t1"}]},
            ],
        }

    def test_all_disks_enqueued(self, s, monkeypatch):
        directory = {"files": [{"filename": "song.flac"}]}
        monkeypatch.setattr(s, "check_for_match", lambda *a, **k: (True, directory, "d"))
        monkeypatch.setattr(s, "download_filter", lambda ft, d: d)
        monkeypatch.setattr(s, "slskd_do_enqueue",
                            lambda username, files, file_dir: [{"filename": "x", "id": "1"}])
        results = {"u": {"flac": ["d"]}}
        ok, downloads = s.try_multi_enqueue(self._album(), results, "flac")
        assert ok is True
        # Each download tagged with disk number/count.
        assert all("disk_no" in d for d in downloads)

    def test_disk_without_candidate_fails(self, s, monkeypatch):
        # No candidate for any disk.
        monkeypatch.setattr(s, "check_for_match", lambda *a, **k: (False, {}, ""))
        results = {"u": {"flac": ["d"]}}
        ok, downloads = s.try_multi_enqueue(self._album(), results, "flac")
        assert ok is False
        assert downloads is None

    def test_enqueue_failure_rolls_back(self, s, monkeypatch):
        directory = {"files": [{"filename": "song.flac"}]}
        monkeypatch.setattr(s, "check_for_match", lambda *a, **k: (True, directory, "d"))
        monkeypatch.setattr(s, "download_filter", lambda ft, d: d)
        cancel_called = []
        monkeypatch.setattr(s, "cancel_and_delete", lambda files: cancel_called.append(files))

        # First disk enqueues, second fails -> rollback.
        calls = {"n": 0}

        def fake_enqueue(username, files, file_dir):
            calls["n"] += 1
            return [{"filename": "x", "id": "1"}] if calls["n"] == 1 else None

        monkeypatch.setattr(s, "slskd_do_enqueue", fake_enqueue)
        results = {"u": {"flac": ["d"]}}
        ok, _ = s.try_multi_enqueue(self._album(), results, "flac")
        assert ok is False
        assert cancel_called  # rolled back the first disk's download
        assert s.user_load.get("u", 0) == 0  # reservations released

    def test_enqueue_exception_rolls_back(self, s, monkeypatch):
        directory = {"files": [{"filename": "song.flac"}]}
        monkeypatch.setattr(s, "check_for_match", lambda *a, **k: (True, directory, "d"))
        monkeypatch.setattr(s, "download_filter", lambda ft, d: d)
        cancel_called = []
        monkeypatch.setattr(s, "cancel_and_delete", lambda files: cancel_called.append(files))

        calls = {"n": 0}

        def fake_enqueue(username, files, file_dir):
            calls["n"] += 1
            if calls["n"] == 1:
                return [{"filename": "x", "id": "1"}]
            raise Exception("network blip")

        monkeypatch.setattr(s, "slskd_do_enqueue", fake_enqueue)
        results = {"u": {"flac": ["d"]}}
        ok, _ = s.try_multi_enqueue(self._album(), results, "flac")
        assert ok is False
        assert cancel_called
        assert s.user_load.get("u", 0) == 0


# --------------------------------------------------------------------------- #
# find_download
# --------------------------------------------------------------------------- #
class TestFindDownload:
    def _album(self, media=None):
        return {
            "id": 1, "title": "Album", "artistName": "Artist",
            "releaseDate": "2020-01-01",
            "media": media or [{"mediumNumber": 1, "tracks": [{"title": "t1"}]}],
        }

    def test_single_album_success(self, s, monkeypatch):
        s.allowed_filetypes = ["flac"]
        s.search_cache = {1: {"u": {"flac": ["d"]}}}
        monkeypatch.setattr(s, "try_enqueue",
                            lambda *a, **k: (True, [{"filename": "x"}]))
        grab = {}
        assert s.find_download(self._album(), grab) is True
        assert grab[1]["title"] == "Album"
        assert grab[1]["year"] == "2020"

    def test_falls_back_to_multi_for_multi_disk(self, s, monkeypatch):
        s.allowed_filetypes = ["flac"]
        s.search_cache = {1: {"u": {"flac": ["d"]}}}
        media = [
            {"mediumNumber": 1, "tracks": [{"title": "a"}]},
            {"mediumNumber": 2, "tracks": [{"title": "b"}]},
        ]
        monkeypatch.setattr(s, "try_enqueue", lambda *a, **k: (False, None))
        multi_called = []
        monkeypatch.setattr(s, "try_multi_enqueue",
                            lambda *a, **k: multi_called.append(1) or (True, [{"f": 1}]))
        grab = {}
        assert s.find_download(self._album(media), grab) is True
        assert multi_called

    def test_no_match_returns_false(self, s, monkeypatch):
        s.allowed_filetypes = ["flac"]
        s.search_cache = {1: {"u": {"flac": ["d"]}}}
        monkeypatch.setattr(s, "try_enqueue", lambda *a, **k: (False, None))
        assert s.find_download(self._album(), {}) is False

    def test_missing_releasedate_yields_empty_year(self, s, monkeypatch):
        s.allowed_filetypes = ["flac"]
        s.search_cache = {1: {"u": {"flac": ["d"]}}}
        monkeypatch.setattr(s, "try_enqueue", lambda *a, **k: (True, [{"f": 1}]))
        album = self._album()
        del album["releaseDate"]
        grab = {}
        s.find_download(album, grab)
        assert grab[1]["year"] == ""

    def test_null_releasedate_yields_empty_year(self, s, monkeypatch):
        s.allowed_filetypes = ["flac"]
        s.search_cache = {1: {"u": {"flac": ["d"]}}}
        monkeypatch.setattr(s, "try_enqueue", lambda *a, **k: (True, [{"f": 1}]))
        album = self._album()
        album["releaseDate"] = None
        grab = {}
        s.find_download(album, grab)
        assert grab[1]["year"] == ""


# --------------------------------------------------------------------------- #
# search_and_queue
# --------------------------------------------------------------------------- #
class TestSearchAndQueue:
    def _album(self, aid):
        return {"id": aid, "title": f"T{aid}", "artistName": "A"}

    def test_sequential_success(self, s, monkeypatch):
        s.search_workers = 1
        monkeypatch.setattr(s, "search_for_album", lambda a: True)
        monkeypatch.setattr(s, "find_download",
                            lambda a, grab: grab.update({a["id"]: {"x": 1}}) or True)
        grab, failed_search, failed_grab = s.search_and_queue([self._album(1)])
        assert 1 in grab
        assert failed_search == []
        assert failed_grab == []

    def test_sequential_search_failure(self, s, monkeypatch):
        s.search_workers = 1
        monkeypatch.setattr(s, "search_for_album", lambda a: False)
        monkeypatch.setattr(s, "handle_search_failure", lambda a: None)
        grab, failed_search, failed_grab = s.search_and_queue([self._album(1)])
        assert len(failed_search) == 1

    def test_sequential_grab_failure(self, s, monkeypatch):
        s.search_workers = 1
        monkeypatch.setattr(s, "search_for_album", lambda a: True)
        monkeypatch.setattr(s, "find_download", lambda a, grab: False)
        grab, failed_search, failed_grab = s.search_and_queue([self._album(1)])
        assert len(failed_grab) == 1

    def test_parallel_path(self, s, monkeypatch):
        s.search_workers = 3
        monkeypatch.setattr(s, "search_for_album", lambda a: a["id"] != 2)
        monkeypatch.setattr(s, "handle_search_failure", lambda a: None)
        monkeypatch.setattr(s, "find_download",
                            lambda a, grab: grab.update({a["id"]: {"x": 1}}) or True)
        albums = [self._album(1), self._album(2), self._album(3)]
        grab, failed_search, failed_grab = s.search_and_queue(albums)
        assert set(grab.keys()) == {1, 3}
        assert [a["id"] for a in failed_search] == [2]

    def test_parallel_worker_crash_recorded_as_failed_grab(self, s, monkeypatch):
        s.search_workers = 2

        def boom(a):
            raise RuntimeError("crash")

        monkeypatch.setattr(s, "search_for_album", boom)
        grab, failed_search, failed_grab = s.search_and_queue([self._album(1)])
        assert len(failed_grab) == 1
