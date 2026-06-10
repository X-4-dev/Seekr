"""Tests for argument parsing, config loading, settings loading and the entry point."""
import configparser
import os
import sys
from unittest.mock import MagicMock

import pytest


# --------------------------------------------------------------------------- #
# parse_args
# --------------------------------------------------------------------------- #
class TestParseArgs:
    def test_defaults(self, s, monkeypatch):
        monkeypatch.setattr(sys, "argv", ["soularr.py"])
        monkeypatch.setattr(s, "is_docker", lambda: False)
        args = s.parse_args()
        assert args.lock_file is True
        assert args.config_dir == os.getcwd()

    def test_no_lock_file_flag(self, s, monkeypatch):
        monkeypatch.setattr(sys, "argv", ["soularr.py", "--no-lock-file"])
        monkeypatch.setattr(s, "is_docker", lambda: False)
        args = s.parse_args()
        assert args.lock_file is False

    def test_config_dir_arg(self, s, monkeypatch):
        monkeypatch.setattr(sys, "argv", ["soularr.py", "-c", "/custom/dir"])
        monkeypatch.setattr(s, "is_docker", lambda: False)
        args = s.parse_args()
        assert args.config_dir == "/custom/dir"

    def test_docker_default_data_dir(self, s, monkeypatch):
        monkeypatch.setattr(sys, "argv", ["soularr.py"])
        monkeypatch.setattr(s, "is_docker", lambda: True)
        args = s.parse_args()
        assert args.config_dir == "/data"


# --------------------------------------------------------------------------- #
# setup_file_paths
# --------------------------------------------------------------------------- #
class TestSetupFilePaths:
    def test_sets_all_paths(self, s):
        args = MagicMock(var_dir="/var", config_dir="/cfg")
        s.setup_file_paths(args)
        assert s.lock_file_path == os.path.join("/var", ".soularr.lock")
        assert s.config_file_path == os.path.join("/cfg", "config.ini")
        assert s.failure_file_path == os.path.join("/var", "failure_list.txt")
        assert s.denylist_file_path == os.path.join("/var", "search_denylist.json")
        assert s.rejected_users_path == os.path.join("/var", "rejected_users.txt")
        assert s.rejections_path == os.path.join("/var", "rejections.json")
        assert s.folder_cache_path == os.path.join("/var", "folder_cache.json")
        assert s.grab_list_file_path == os.path.join("/var", "grab_list.json")


# --------------------------------------------------------------------------- #
# load_and_validate_config
# --------------------------------------------------------------------------- #
class TestLoadAndValidateConfig:
    def test_loads_existing(self, s, tmp_path):
        cfg_file = tmp_path / "config.ini"
        cfg_file.write_text("[Slskd]\napi_key = abc\n")
        s.config_file_path = str(cfg_file)
        cfg = s.load_and_validate_config()
        assert cfg["Slskd"]["api_key"] == "abc"

    def test_missing_config_exits_nonzero(self, s, tmp_path, monkeypatch):
        s.config_file_path = str(tmp_path / "nope.ini")
        monkeypatch.setattr(s, "is_docker", lambda: False)
        with pytest.raises(SystemExit) as exc:
            s.load_and_validate_config()
        # Non-zero so schedulers see the failure.
        assert exc.value.code == 1


# --------------------------------------------------------------------------- #
# load_settings
# --------------------------------------------------------------------------- #
class TestLoadSettings:
    def _full_config(self):
        cfg = configparser.ConfigParser(interpolation=None)
        cfg["Slskd"] = {
            "api_key": "key", "download_dir": "/dl", "host_url": "http://slskd",
            "url_base": "/", "delete_searches": "False",
            "stalled_speed_threshold": "200", "stalled_speed_polls": "5",
        }
        cfg["Discogsr"] = {"host_url": "http://discogsr"}
        cfg["Search Settings"] = {
            "ignored_users": "alice,bob,",
            "max_user_rejections": "5",
            "rejection_decay_hours": "72",
            "search_blacklist": "deluxe, remastered",
            "title_blacklist": "Live, Bootleg",
            "minimum_filename_match_ratio": "0.7",
            "max_albums_per_run": "10",
            "remove_wanted_on_failure": "False",
            "enable_search_denylist": "True",
            "max_search_failures": "4",
            "search_workers": "3",
            "allowed_filetypes": "flac, mp3 320",
        }
        cfg["Download Settings"] = {
            "download_filtering": "True",
            "use_extension_whitelist": "True",
            "extensions_whitelist": "lrc, nfo",
        }
        return cfg

    def test_loads_all_settings(self, s, monkeypatch):
        monkeypatch.setattr(s, "load_rejected_users", lambda p: [])
        s.load_settings(self._full_config())
        assert s.slskd_api_key == "key"
        assert s.delete_searches is False
        assert s.stalled_speed_threshold == 200
        assert s.max_user_rejections == 5
        assert s.rejection_decay_hours == 72
        assert s.search_blacklist == ["deluxe", "remastered"]
        assert s.title_blacklist == ["live", "bootleg"]  # lowercased
        assert s.minimum_match_ratio == 0.7
        assert s.max_albums_per_run == 10
        assert s.enable_search_denylist is True
        assert s.search_workers == 3
        assert s.allowed_filetypes == ["flac", "mp3 320"]
        assert s.download_filtering is True
        assert s.extensions_whitelist == ["lrc", "nfo"]

    def test_ignored_users_dedup_with_persisted(self, s, monkeypatch):
        monkeypatch.setattr(s, "load_rejected_users", lambda p: ["charlie", "alice"])
        s.load_settings(self._full_config())
        assert set(s.ignored_users) == {"alice", "bob", "charlie"}
        assert "" not in s.ignored_users

    def test_search_workers_clamped_to_one(self, s, monkeypatch):
        monkeypatch.setattr(s, "load_rejected_users", lambda p: [])
        cfg = self._full_config()
        cfg["Search Settings"]["search_workers"] = "0"
        s.load_settings(cfg)
        assert s.search_workers == 1


# --------------------------------------------------------------------------- #
# initialize_runtime_state / initialize_api_clients
# --------------------------------------------------------------------------- #
class TestInitialize:
    def test_runtime_state_reset(self, s, monkeypatch):
        s.search_cache = {"stale": 1}
        s.broken_user = ["x"]
        monkeypatch.setattr(s, "load_folder_cache", lambda p, ttl_hours, max_folders=5000: {"u": {}})
        cfg = configparser.ConfigParser()
        cfg["Slskd"] = {"folder_cache_ttl_hours": "12"}
        s.initialize_runtime_state(cfg)
        assert s.search_cache == {}
        assert s.broken_user == []
        assert s.folder_cache == {"u": {}}

    def test_runtime_state_loads_persisted_rejections(self, s, monkeypatch):
        from tests.test_persistence import _ts
        s.rejection_decay_hours = 168
        s.save_rejections(s.rejections_path, {"baduser": [_ts(hours_ago=1), _ts(hours_ago=2)]})
        monkeypatch.setattr(s, "load_folder_cache", lambda p, ttl_hours, max_folders=5000: {})
        cfg = configparser.ConfigParser()
        cfg["Slskd"] = {"folder_cache_ttl_hours": "12"}
        s.initialize_runtime_state(cfg)
        # Tally is loaded (not reset to {}) so it accumulates across runs.
        assert len(s.user_rejections["baduser"]) == 2

    def test_api_clients_configured(self, s, mock_slskd):
        s.slskd_host_url = "http://h"
        s.slskd_api_key = "k"
        s.slskd_url_base = "/"
        s.initialize_api_clients()
        mock_slskd.configure.assert_called_once_with(host="http://h", api_key="k", url_base="/")


# --------------------------------------------------------------------------- #
# resume_in_progress_downloads
# --------------------------------------------------------------------------- #
class TestResume:
    def test_no_grab_list_returns_early(self, s, monkeypatch):
        monkeypatch.setattr(s, "load_grab_list", lambda p: {})
        called = []
        monkeypatch.setattr(s, "monitor_downloads", lambda g, f: called.append(1))
        s.resume_in_progress_downloads()
        assert called == []

    def test_resumes_and_cleans_up(self, s, monkeypatch, tmp_path):
        grab_file = tmp_path / "grab_list.json"
        grab_file.write_text("{}")
        s.grab_list_file_path = str(grab_file)
        monkeypatch.setattr(s, "load_grab_list", lambda p: {1: {"id": 1}})
        monkeypatch.setattr(s, "monitor_downloads", lambda g, f: None)
        s.enable_search_denylist = False
        s.remove_wanted_on_failure = False
        s.resume_in_progress_downloads()
        # grab_list file removed after resume.
        assert not grab_file.exists()

    def test_resume_failures_recorded(self, s, monkeypatch, tmp_path):
        grab_file = tmp_path / "grab_list.json"
        grab_file.write_text("{}")
        s.grab_list_file_path = str(grab_file)
        s.enable_search_denylist = True
        s.remove_wanted_on_failure = True
        monkeypatch.setattr(s, "load_grab_list", lambda p: {1: {"id": 1}})

        # monitor_downloads reports a failure via the failed list.
        def fake_monitor(grab, failed):
            failed.append({"id": 7, "title": "T", "artistName": "A"})

        monkeypatch.setattr(s, "monitor_downloads", fake_monitor)
        purged = []
        monkeypatch.setattr(s, "purge_failed_from_wanted", lambda f: purged.extend(f))
        s.resume_in_progress_downloads()
        # Denylist updated for the failure.
        dl = s.load_search_denylist(s.denylist_file_path)
        assert "7" in dl
        assert purged


# --------------------------------------------------------------------------- #
# run_grab_cycle / report_final_results / collect_wanted_records
# --------------------------------------------------------------------------- #
class TestRunGrabCycle:
    def test_filtered_none_returns_zero(self, s, monkeypatch):
        monkeypatch.setattr(s, "filter_list", lambda records: None)
        assert s.run_grab_cycle([{"id": 1}]) == 0

    def test_runs_grab_most_wanted(self, s, monkeypatch):
        monkeypatch.setattr(s, "filter_list", lambda records: records)
        monkeypatch.setattr(s, "grab_most_wanted", lambda filtered: 3)
        assert s.run_grab_cycle([{"id": 1}]) == 3

    def test_collect_wanted_records(self, s, monkeypatch):
        monkeypatch.setattr(s, "get_records", lambda: [{"id": 1}])
        assert s.collect_wanted_records() == [{"id": 1}]


class TestReportFinalResults:
    def test_zero_failures(self, s):
        s.report_final_results(0)  # smoke

    def test_failures_with_removal(self, s):
        s.remove_wanted_on_failure = True
        s.report_final_results(5)

    def test_failures_without_removal(self, s):
        s.remove_wanted_on_failure = False
        s.report_final_results(5)


# --------------------------------------------------------------------------- #
# lock file acquisition
# --------------------------------------------------------------------------- #
class TestAcquireLockFile:
    def test_acquires_when_absent(self, s, tmp_path):
        lock = tmp_path / ".soularr.lock"
        s.lock_file_path = str(lock)
        assert s.acquire_lock_file() is True
        assert lock.read_text() == str(os.getpid())

    def test_blocked_by_live_pid(self, s, tmp_path):
        # This test process's own PID is guaranteed alive.
        lock = tmp_path / ".soularr.lock"
        lock.write_text(str(os.getpid()))
        s.lock_file_path = str(lock)
        assert s.acquire_lock_file() is False

    def test_stale_dead_pid_replaced(self, s, tmp_path):
        import subprocess
        # Spawn a short-lived process; once it has exited its PID is dead.
        proc = subprocess.Popen([sys.executable, "-c", "pass"])
        proc.wait()
        lock = tmp_path / ".soularr.lock"
        lock.write_text(str(proc.pid))
        s.lock_file_path = str(lock)
        assert s.acquire_lock_file() is True
        assert lock.read_text() == str(os.getpid())

    def test_old_format_lock_treated_stale(self, s, tmp_path):
        # Pre-PID versions wrote the literal string "locked"; a leftover lock
        # in that format can't be checked for liveness, so it's replaced.
        lock = tmp_path / ".soularr.lock"
        lock.write_text("locked")
        s.lock_file_path = str(lock)
        assert s.acquire_lock_file() is True
        assert lock.read_text() == str(os.getpid())


# --------------------------------------------------------------------------- #
# main
# --------------------------------------------------------------------------- #
class TestMain:
    def test_already_running_exits(self, s, monkeypatch, tmp_path):
        # Lock held by a live process (this test process) -> refuse to start.
        lock = tmp_path / ".soularr.lock"
        lock.write_text(str(os.getpid()))
        monkeypatch.setattr(sys, "argv", ["soularr.py"])
        monkeypatch.setattr(s, "is_docker", lambda: False)

        def fake_setup_file_paths(args):
            s.lock_file_path = str(lock)

        monkeypatch.setattr(s, "setup_file_paths", fake_setup_file_paths)
        with pytest.raises(SystemExit) as exc:
            s.main()
        assert exc.value.code == 1
        # The other instance's lock must be left in place.
        assert lock.exists()
        assert lock.read_text() == str(os.getpid())

    def test_happy_path_no_records(self, s, monkeypatch, tmp_path):
        monkeypatch.setattr(sys, "argv", ["soularr.py"])
        monkeypatch.setattr(s, "is_docker", lambda: False)
        lock = tmp_path / ".soularr.lock"

        def fake_setup_file_paths(args):
            s.lock_file_path = str(lock)
            s.folder_cache_path = str(tmp_path / "fc.json")

        monkeypatch.setattr(s, "setup_file_paths", fake_setup_file_paths)
        monkeypatch.setattr(s, "load_and_validate_config", lambda: configparser.ConfigParser())
        monkeypatch.setattr(s, "setup_logging", lambda cfg: None)
        monkeypatch.setattr(s, "load_settings", lambda cfg: None)
        monkeypatch.setattr(s, "initialize_runtime_state", lambda cfg: None)
        monkeypatch.setattr(s, "initialize_api_clients", lambda: None)
        monkeypatch.setattr(s, "reset_failure_list", lambda: None)
        monkeypatch.setattr(s, "resume_in_progress_downloads", lambda: None)
        monkeypatch.setattr(s, "collect_wanted_records", lambda: [])
        monkeypatch.setattr(s, "save_folder_cache", lambda p, c, max_folders=5000: None)
        s.main()
        # Lock file cleaned up on exit.
        assert not lock.exists()

    # (Fatal-error exit code is covered by test_edge_cases.test_main_fatal_error_exits_nonzero.)

    def test_runs_cycle_when_records_present(self, s, monkeypatch, tmp_path):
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
        monkeypatch.setattr(s, "resume_in_progress_downloads", lambda: None)
        monkeypatch.setattr(s, "collect_wanted_records", lambda: [{"id": 1}])
        ran = []
        monkeypatch.setattr(s, "run_grab_cycle", lambda recs: ran.append(recs) or 0)
        monkeypatch.setattr(s, "report_final_results", lambda c: None)
        monkeypatch.setattr(s, "save_folder_cache", lambda p, c, max_folders=5000: None)
        s.main()
        assert ran == [[{"id": 1}]]
