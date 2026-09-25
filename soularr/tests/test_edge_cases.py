"""Targeted tests for error-handling branches and rarely-hit edge cases."""
import configparser
import sys
import threading
from unittest.mock import MagicMock

import pytest


# --------------------------------------------------------------------------- #
# cancel_and_delete: os.remove failure is swallowed
# --------------------------------------------------------------------------- #
def test_cancel_and_delete_remove_failure_swallowed(s, mock_slskd, tmp_path, monkeypatch):
    s.slskd_download_dir = str(tmp_path)
    album_dir = tmp_path / "AlbumFolder"
    album_dir.mkdir()
    (album_dir / "song.flac").write_text("data")
    monkeypatch.setattr(s.os, "remove", MagicMock(side_effect=OSError("locked")))
    files = [{
        "username": "u", "id": "1",
        "filename": "remote\\AlbumFolder\\song.flac",
        "file_dir": "remote\\AlbumFolder",
    }]
    # Must not raise even though os.remove fails.
    s.cancel_and_delete(files)


# --------------------------------------------------------------------------- #
# check_for_match: count matches but album_match fails -> continue
# --------------------------------------------------------------------------- #
def test_check_for_match_count_ok_but_names_mismatch(s, mock_slskd):
    s.allowed_filetypes = ["flac"]
    s.minimum_match_ratio = 0.99
    # Correct number of flac files, but names don't match the wanted tracks.
    mock_slskd.users.directory.return_value = [{"files": [{"filename": "zzzzzz.flac"}]}]
    found, _, _ = s.check_for_match(
        [{"title": "Totally Different Track"}], "flac", ["d"], "u", "Album"
    )
    assert found is False


# --------------------------------------------------------------------------- #
# slskd_do_enqueue: get_downloads transient failure then success
# --------------------------------------------------------------------------- #
def test_enqueue_get_downloads_transient_then_success(s, mock_slskd):
    mock_slskd.transfers.enqueue.return_value = True
    good = {"directories": [{
        "directory": "dir",
        "files": [{"filename": "dir\\song.flac", "id": "id1", "size": 10}],
    }]}
    mock_slskd.transfers.get_downloads.side_effect = [Exception("blip"), good]
    result = s.slskd_do_enqueue("u", [{"filename": "dir\\song.flac", "size": 10}], "dir")
    assert result is not None and result[0]["id"] == "id1"


def test_enqueue_cancel_unrequested_failure_swallowed(s, mock_slskd):
    mock_slskd.transfers.enqueue.return_value = True
    mock_slskd.transfers.get_downloads.return_value = {"directories": [{
        "directory": "dir",
        "files": [
            {"filename": "dir\\song.flac", "id": "wanted", "size": 10},
            {"filename": "dir\\junk.nfo", "id": "junk", "size": 1},
        ],
    }]}
    mock_slskd.transfers.cancel_download.side_effect = Exception("cant cancel")
    result = s.slskd_do_enqueue("u", [{"filename": "dir\\song.flac", "size": 10}], "dir")
    # Wanted file still tracked despite cancel failure on the junk file.
    assert len(result) == 1


# --------------------------------------------------------------------------- #
# try_multi_enqueue: ignored user / missing filetype are skipped
# --------------------------------------------------------------------------- #
def test_try_multi_skips_ignored_and_missing_filetype(s, monkeypatch):
    s.ignored_users = ["ignored"]
    album = {
        "id": 1, "title": "Album", "artistName": "Artist",
        "media": [{"mediumNumber": 1, "tracks": [{"title": "t"}]}],
    }
    seen = []
    monkeypatch.setattr(s, "check_for_match",
                        lambda tracks, ft, dirs, user, title: seen.append(user) or (False, {}, ""))
    results = {
        "ignored": {"flac": ["d"]},   # skipped: ignored user
        "nomp3": {"mp3": ["d"]},       # skipped: no flac key
    }
    ok, _ = s.try_multi_enqueue(album, results, "flac")
    assert ok is False
    assert seen == []  # neither user reached check_for_match


# --------------------------------------------------------------------------- #
# is_slskd_version_supported: unsupported version logs and returns False
# --------------------------------------------------------------------------- #
def test_version_supported_false_for_old(s, mock_slskd):
    s.slskd_version_supported = None
    mock_slskd.application.version.return_value = "0.20.0"
    assert s.is_slskd_version_supported() is False


# --------------------------------------------------------------------------- #
# grab_most_wanted: denylist + purge branches exercised
# --------------------------------------------------------------------------- #
def test_grab_most_wanted_denylist_and_purge(s, monkeypatch):
    # Blocklist off: a genuine download failure (appended during monitoring) feeds
    # the search denylist and is removed via the legacy purge.
    s.enable_search_denylist = True
    s.enable_download_blocklist = False
    s.remove_wanted_on_failure = True
    dl_album = {"id": 3, "title": "G", "artistName": "y"}
    monkeypatch.setattr(s, "search_and_queue", lambda albums: ({}, [], []))
    # A download failure surfaces during monitoring, not from the search phase.
    monkeypatch.setattr(s, "monitor_downloads", lambda g, f: f.append(dl_album))
    updated = []
    purged = []
    monkeypatch.setattr(s, "update_denylist_from_results",
                        lambda failed, grab: updated.append(failed))
    monkeypatch.setattr(s, "purge_failed_from_wanted", lambda f: purged.extend(f))
    count = s.grab_most_wanted([{"id": 3}])
    assert count == 1
    assert updated == [[dl_album]]
    assert purged == [dl_album]


def test_grab_most_wanted_blocklist_skips_denylist_and_purge(s, monkeypatch):
    # With the per-peer download blocklist on, a download failure must NOT feed
    # the album-level search denylist or remove the album from the wanted list —
    # the peer was blocked during monitoring and the album stays wanted.
    s.enable_search_denylist = True
    s.enable_download_blocklist = True
    s.remove_wanted_on_failure = True
    dl_album = {"id": 3, "title": "G", "artistName": "y"}
    monkeypatch.setattr(s, "search_and_queue", lambda albums: ({}, [], []))
    monkeypatch.setattr(s, "monitor_downloads", lambda g, f: f.append(dl_album))
    denylist_failures = []
    purged = []
    monkeypatch.setattr(s, "update_denylist_from_results",
                        lambda failed, grab: denylist_failures.append(failed))
    monkeypatch.setattr(s, "purge_failed_from_wanted", lambda f: purged.extend(f))
    count = s.grab_most_wanted([{"id": 3}])
    assert count == 1
    # update_denylist_from_results still called (to clear successes) but with no
    # download failures, and the legacy purge never runs.
    assert denylist_failures == [[]]
    assert purged == []


def test_grab_most_wanted_no_match_excluded_from_download_handling(s, monkeypatch):
    # A search-time no-match is in failed_grab BEFORE monitoring and is already
    # accounted for in find_download (account_failed_album). grab_most_wanted must
    # therefore NOT feed it to the download-failure handling (it has no failed peer
    # to block, and would be double-counted on the legacy denylist path).
    s.enable_search_denylist = True
    s.enable_download_blocklist = True
    s.remove_wanted_on_failure = True
    nm_album = {"id": 7, "title": "NM", "artistName": "z"}
    monkeypatch.setattr(s, "search_and_queue", lambda albums: ({}, [], [nm_album]))
    monkeypatch.setattr(s, "monitor_downloads", lambda g, f: None)
    denylist_failures = []
    exhausted = []
    monkeypatch.setattr(s, "update_denylist_from_results",
                        lambda failed, grab: denylist_failures.append(failed))
    monkeypatch.setattr(s, "purge_exhausted_download_albums", lambda f: exhausted.extend(f))
    count = s.grab_most_wanted([{"id": 7}])
    assert count == 1
    # No-match is not treated as a download failure.
    assert denylist_failures == [[]]
    assert exhausted == []


def test_grab_most_wanted_blocklist_gives_up_at_threshold(s, monkeypatch):
    # An album that has failed downloads from >= max_download_failures distinct
    # peers is removed from the wanted list by the album-level give-up backstop.
    s.enable_search_denylist = False
    s.enable_download_blocklist = True
    s.remove_wanted_on_failure = True
    s.max_download_failures = 2
    s.download_blocklist = {
        "3|a": {"album_id": 3, "username": "a", "blocked_at": "x"},
        "3|b": {"album_id": 3, "username": "b", "blocked_at": "x"},
    }
    dl_album = {"id": 3, "title": "G", "artistName": "y"}
    monkeypatch.setattr(s, "search_and_queue", lambda albums: ({}, [], []))
    monkeypatch.setattr(s, "monitor_downloads", lambda g, f: f.append(dl_album))
    deleted = []
    monkeypatch.setattr(s, "delete_from_wanted", lambda aid, reason=None: deleted.append(aid) or True)
    s.grab_most_wanted([{"id": 3}])
    assert deleted == [3]


# --------------------------------------------------------------------------- #
# Persistence IOError branches
# --------------------------------------------------------------------------- #
def test_save_grab_list_ioerror_swallowed(s, monkeypatch):
    monkeypatch.setattr("builtins.open", MagicMock(side_effect=IOError("no disk")))
    # Must not raise.
    s.save_grab_list("/whatever", {1: {}})


def test_save_search_denylist_ioerror_swallowed(s, monkeypatch):
    monkeypatch.setattr("builtins.open", MagicMock(side_effect=IOError("no disk")))
    s.save_search_denylist("/whatever", {})


def test_save_folder_cache_ioerror_swallowed(s, monkeypatch):
    monkeypatch.setattr("builtins.open", MagicMock(side_effect=IOError("no disk")))
    s.save_folder_cache("/whatever", {})


def test_save_rejected_users_ioerror_swallowed(s, monkeypatch):
    monkeypatch.setattr("builtins.open", MagicMock(side_effect=IOError("no disk")))
    s.save_rejected_users("/whatever", ["u"])


def test_load_rejected_users_ioerror_returns_empty(s, monkeypatch, tmp_path):
    path = tmp_path / "ru.txt"
    path.write_text("u")
    monkeypatch.setattr("builtins.open", MagicMock(side_effect=IOError("locked")))
    assert s.load_rejected_users(str(path)) == {}


# --------------------------------------------------------------------------- #
# monitor_downloads: remove_completed_downloads failure swallowed after import
# --------------------------------------------------------------------------- #
def test_monitor_remove_completed_failure_swallowed(s, mock_slskd, monkeypatch):
    monkeypatch.setattr(s, "process_completed_album", lambda data, failed, **_: None)
    monkeypatch.setattr(s, "save_grab_list", lambda p, g: None)
    mock_slskd.transfers.get_download.return_value = {
        "state": "Completed, Succeeded", "bytesTransferred": 10, "averageSpeed": 0}
    mock_slskd.transfers.remove_completed_downloads.side_effect = Exception("api down")
    grab_list = {1: {
        "title": "T", "artist": "A",
        "files": [{"username": "u", "id": "1", "filename": "f",
                   "status": {"state": "Completed, Succeeded",
                              "bytesTransferred": 10, "averageSpeed": 0}}],
    }}
    # Should complete without raising despite the cleanup API failing.
    s.monitor_downloads(grab_list, [])


# --------------------------------------------------------------------------- #
# _remove_album_downloads: per-album transfer removal as imports finish
# --------------------------------------------------------------------------- #
def test_remove_album_downloads_scoped_to_album_files(s, mock_slskd):
    # Removes ONLY this album's own transfers (by id), never a global sweep that
    # would wipe the succeeded tracks of an album still downloading its rest.
    files = [
        {"username": "u1", "id": "1", "filename": "a.flac"},
        {"username": "u2", "id": "2", "filename": "b.flac"},
    ]
    s._remove_album_downloads(files)
    assert mock_slskd.transfers.cancel_download.call_count == 2
    mock_slskd.transfers.cancel_download.assert_any_call(username="u1", id="1", remove=True)
    mock_slskd.transfers.cancel_download.assert_any_call(username="u2", id="2", remove=True)
    # The blunt global sweep must NOT be used here.
    assert mock_slskd.transfers.remove_completed_downloads.call_count == 0


def test_remove_album_downloads_swallows_per_file_failure(s, mock_slskd):
    # A failed removal of one transfer must not strand the others (or raise).
    mock_slskd.transfers.cancel_download.side_effect = [Exception("api down"), True]
    files = [
        {"username": "u1", "id": "1", "filename": "a.flac"},
        {"username": "u2", "id": "2", "filename": "b.flac"},
    ]
    s._remove_album_downloads(files)
    assert mock_slskd.transfers.cancel_download.call_count == 2


# --------------------------------------------------------------------------- #
# _remove_completed_downloads: the global sweep guard against in-flight albums
# --------------------------------------------------------------------------- #
def test_remove_completed_downloads_skips_global_sweep_when_albums_in_flight(s, mock_slskd):
    # An album still in grab_list (a deferred/not-started or still-downloading one)
    # may already have succeeded tracks in slskd; the blunt global sweep would wipe
    # them, so it must be skipped while anything remains in flight.
    from soularr.monitor import _remove_completed_downloads
    _remove_completed_downloads(grab_list={1: {"title": "T"}})
    assert mock_slskd.transfers.remove_completed_downloads.call_count == 0


def test_remove_completed_downloads_runs_global_sweep_when_fully_drained(s, mock_slskd):
    # No album left in flight: it's safe to mop up any leftover cancelled/errored
    # transfers with the global sweep.
    from soularr.monitor import _remove_completed_downloads
    _remove_completed_downloads(grab_list={})
    assert mock_slskd.transfers.remove_completed_downloads.call_count == 1


def test_remove_completed_downloads_sweeps_even_when_nothing_imported(s, mock_slskd):
    # SUPERSEDES an `imports_ran` guard, which skipped the sweep on a run that
    # imported nothing, reasoning that such a run "has no finished transfers of
    # its own to mop up".
    #
    # It gates on the wrong thing. Every failure path already removes its own
    # transfers as it goes -- delete_album and the not-started reclaim go through
    # cancel_and_delete, a requeue drops the failed transfer first, and a finished
    # album is cleared by _remove_album_downloads -- all with remove=True. So the
    # residue this blunt sweep exists to catch is the removals that FAILED, and
    # whether one failed has nothing to do with whether an import ran. A run that
    # failed every album is a zero-import run, and it is exactly the run most
    # likely to have left something behind.
    #
    # An empty grab_list is the whole safety condition, and it still holds.
    from soularr.monitor import _remove_completed_downloads
    _remove_completed_downloads(grab_list={})
    assert mock_slskd.transfers.remove_completed_downloads.call_count == 1


def test_remove_completed_downloads_does_not_claim_completion_with_albums_in_flight(
        s, mock_slskd, caplog):
    # "All downloads complete." used to be logged unconditionally, ABOVE the guard
    # -- so a shutdown that left albums mid-download printed it too, at exactly the
    # moment an operator reads the log to find out what was still running.
    from soularr.monitor import _remove_completed_downloads
    with caplog.at_level("INFO", logger="soularr"):
        _remove_completed_downloads(grab_list={1: {"title": "T"}})
    messages = [r.message for r in caplog.records]
    assert not any("All downloads complete" in m for m in messages)
    assert any("still in flight" in m for m in messages)


def test_remove_completed_downloads_reports_completion_when_drained(
        s, mock_slskd, caplog):
    from soularr.monitor import _remove_completed_downloads
    with caplog.at_level("INFO", logger="soularr"):
        _remove_completed_downloads(grab_list={})
    assert any("All downloads complete" in r.message for r in caplog.records)


# --------------------------------------------------------------------------- #
# ImportThreads: pruning finished workers
# --------------------------------------------------------------------------- #
def test_import_threads_prunes_finished_workers(s):
    # A continuous daemon appends one worker per completed album and never exits,
    # so the list has to be pruned or it holds a Thread object per album for the
    # process's whole life. It also once carried a `launched` counter, because the
    # end-of-run slskd sweep asked "did this run import anything" off the same list
    # and pruning would have silently disabled it; that guard is gone (an empty
    # grab_list is the sweep's only condition now) and the counter with it.
    import threading

    tracker = s.ImportThreads()
    assert len(tracker) == 0

    done = threading.Event()
    finished = threading.Thread(target=done.wait)
    blocked = threading.Thread(target=done.wait)
    for t in (finished, blocked):
        tracker.append(t)
        t.start()
    assert tracker.prune_and_any_alive() is True
    assert len(tracker) == 2

    done.set()
    for t in (finished, blocked):
        t.join(timeout=5)
    assert tracker.prune_and_any_alive() is False
    assert len(tracker) == 0


def test_windowed_run_still_sweeps_slskd_after_its_imports_are_pruned(s, mock_slskd, monkeypatch):
    # End-to-end guard for the above: the driver prunes finished import workers
    # every poll, so by the time it exits the list is empty. The global sweep must
    # still run — before ImportThreads it read the list and would have silently
    # stopped firing.
    from collections import deque

    s.max_active_albums = 2
    launched = []

    def fake_poll(grab_list, failed_grab, import_threads, lock):
        # Mimic _poll_cycle launching (and instantly finishing) one import.
        if not launched:
            t = threading.Thread(target=lambda: None)
            t.start()
            t.join()
            import_threads.append(t)
            launched.append(t)
        return (False, set(), {})

    monkeypatch.setattr(s, "_poll_cycle", fake_poll)
    monkeypatch.setattr(s, "_apply_not_started_grace", lambda *a, **k: None)
    monkeypatch.setattr(s, "save_grab_list", lambda p, g: None)

    s.monitor_downloads_windowed({}, deque(), [], [], set(), {})
    assert mock_slskd.transfers.remove_completed_downloads.call_count == 1


# --------------------------------------------------------------------------- #
# main: fatal error in the inner block exits non-zero so schedulers
# (cron/systemd/healthchecks) see the failure
# --------------------------------------------------------------------------- #
def test_main_fatal_error_exits_nonzero(s, monkeypatch, tmp_path):
    monkeypatch.setattr(sys, "argv", ["soularr.py", "--no-lock-file"])
    monkeypatch.setattr(s, "is_docker", lambda: False)

    def fake_setup_file_paths(args):
        s.folder_cache_path = str(tmp_path / "fc.json")
        s.lock_file_path = str(tmp_path / ".lock")

    monkeypatch.setattr(s, "setup_file_paths", fake_setup_file_paths)
    monkeypatch.setattr(s, "load_and_validate_config", lambda: configparser.ConfigParser())
    monkeypatch.setattr(s, "setup_logging", lambda cfg: None)
    monkeypatch.setattr(s, "load_settings", lambda cfg: None)
    monkeypatch.setattr(s, "initialize_runtime_state", lambda cfg: None)
    monkeypatch.setattr(s, "initialize_api_clients", lambda: None)
    monkeypatch.setattr(s, "reset_failure_list", lambda: None)
    monkeypatch.setattr(s, "load_grab_list", lambda p: {})
    monkeypatch.setattr(s, "collect_wanted_records",
                        MagicMock(side_effect=RuntimeError("boom")))
    monkeypatch.setattr(s, "save_folder_cache", lambda p, c, max_folders=5000: None)
    with pytest.raises(SystemExit) as exc:
        s.main()
    assert exc.value.code == 1
