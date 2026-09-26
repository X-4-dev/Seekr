"""Tests for argument parsing, config loading, settings loading and the entry point."""
import logging
import configparser
import os
import shutil
import subprocess
import sys
from types import SimpleNamespace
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

    def test_resume_flag(self, s, monkeypatch):
        monkeypatch.setattr(sys, "argv", ["soularr.py", "--resume"])
        monkeypatch.setattr(s, "is_docker", lambda: False)
        assert s.parse_args().resume is True

    def test_resume_defaults_off(self, s, monkeypatch):
        monkeypatch.setattr(sys, "argv", ["soularr.py"])
        monkeypatch.setattr(s, "is_docker", lambda: False)
        assert s.parse_args().resume is False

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
        assert s.log_file_path == os.path.join("/var", "soularr.log")
        assert s.failure_file_path == os.path.join("/var", "failure_list.txt")
        assert s.denylist_file_path == os.path.join("/var", "search_denylist.json")
        assert s.rejected_users_path == os.path.join("/var", "rejected_users.txt")
        assert s.rejections_path == os.path.join("/var", "rejections.json")
        assert s.folder_cache_path == os.path.join("/var", "folder_cache.json")
        assert s.grab_list_file_path == os.path.join("/var", "grab_list.json")
        assert s.status_file_path == os.path.join("/var", "status.json")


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
# maybe_reload_config (daemon hot reload / mtime watch)
# --------------------------------------------------------------------------- #
class TestMaybeReloadConfig:
    _MINIMAL = (
        "[Slskd]\napi_key = k\ndownload_dir = /dl\nhost_url = http://slskd\n"
        "[Seekr]\nhost_url = http://seekr\n"
        "[Search Settings]\nminimum_filename_match_ratio = {ratio}\n"
    )

    def test_no_reload_when_mtime_unchanged(self, s, monkeypatch, tmp_path):
        cfg_file = tmp_path / "config.ini"
        cfg_file.write_text(self._MINIMAL.format(ratio="0.5"))
        s.config_file_path = str(cfg_file)
        monkeypatch.setattr(s, "_config_mtime", os.path.getmtime(str(cfg_file)))
        called = []
        monkeypatch.setattr(s, "load_settings", lambda cfg: called.append(1))
        assert s.maybe_reload_config() is False
        assert called == []   # file unchanged -> settings not re-applied

    def test_reapplies_settings_when_mtime_advances(self, s, monkeypatch, tmp_path):
        monkeypatch.setattr(s, "load_rejected_users", lambda p, decay_hours=0: {})
        cfg_file = tmp_path / "config.ini"
        cfg_file.write_text(self._MINIMAL.format(ratio="0.9"))
        s.config_file_path = str(cfg_file)
        monkeypatch.setattr(s, "_config_mtime", 0)   # force a perceived change
        assert s.maybe_reload_config() is True
        assert s.minimum_match_ratio == 0.9          # real load_settings ran
        assert s._config_mtime == os.path.getmtime(str(cfg_file))

    def test_parse_error_keeps_settings_and_mtime(self, s, monkeypatch, tmp_path):
        # A half-written file missing a required section ([Slskd]): the required-key
        # pre-flight rejects it before load_settings runs. The reload must be
        # swallowed and _config_mtime left unadvanced so the next tick retries once
        # the edit settles.
        cfg_file = tmp_path / "config.ini"
        cfg_file.write_text("[Seekr]\nhost_url = http://seekr\n")  # no [Slskd]
        s.config_file_path = str(cfg_file)
        monkeypatch.setattr(s, "_config_mtime", 0)
        s.minimum_match_ratio = 0.42
        assert s.maybe_reload_config() is False
        assert s.minimum_match_ratio == 0.42   # unchanged
        assert s._config_mtime == 0            # not advanced -> retried next tick

    def test_partial_write_does_not_half_apply_settings(self, s, monkeypatch, tmp_path):
        # The dangerous partial write: [Slskd] is present with an early required key
        # (api_key) but truncated before a later one (host_url). load_settings is NOT
        # atomic — it reassigns globals top-to-bottom and would set slskd_api_key
        # before raising on host_url, leaving the daemon running a mix of new + old
        # values. The required-key pre-flight must reject the file before ANY global
        # is touched, so settings are kept fully intact and the tick is retried.
        cfg_file = tmp_path / "config.ini"
        cfg_file.write_text(
            "[Slskd]\napi_key = NEWKEY\ndownload_dir = /dl\n"  # truncated: no host_url
            "[Seekr]\nhost_url = http://seekr\n"
        )
        s.config_file_path = str(cfg_file)
        monkeypatch.setattr(s, "_config_mtime", 0)
        s.slskd_api_key = "OLDKEY"
        called = []
        # If the pre-flight works, load_settings is never entered.
        orig_load = s.load_settings
        monkeypatch.setattr(s, "load_settings", lambda cfg: called.append(1) or orig_load(cfg))
        assert s.maybe_reload_config() is False
        assert called == []                 # never reached load_settings
        assert s.slskd_api_key == "OLDKEY"  # not half-applied
        assert s._config_mtime == 0         # not advanced -> retried next tick

    def test_missing_file_is_noop(self, s, monkeypatch, tmp_path):
        # File momentarily absent (e.g. editor truncate+rename): getmtime raises
        # OSError, which must be swallowed without advancing the mtime.
        s.config_file_path = str(tmp_path / "does-not-exist.ini")
        monkeypatch.setattr(s, "_config_mtime", 123)
        called = []
        monkeypatch.setattr(s, "load_settings", lambda cfg: called.append(1))
        assert s.maybe_reload_config() is False
        assert called == []
        assert s._config_mtime == 123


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
        cfg["Seekr"] = {"host_url": "http://seekr"}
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
        monkeypatch.setattr(s, "load_rejected_users", lambda p, decay_hours=0: {})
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
        monkeypatch.setattr(s, "load_rejected_users", lambda p, decay_hours=0: {"charlie": "t", "alice": "t"})
        s.load_settings(self._full_config())
        assert set(s.ignored_users) == {"alice", "bob", "charlie"}
        assert "" not in s.ignored_users

    def test_ignored_users_entries_stripped(self, s, monkeypatch):
        # "alice, bob" must yield "bob", not " bob" (which would never match a
        # peer's username, silently disabling the ignore).
        monkeypatch.setattr(s, "load_rejected_users", lambda p, decay_hours=0: {})
        cfg = self._full_config()
        cfg["Search Settings"]["ignored_users"] = "alice, bob , charlie"
        s.load_settings(cfg)
        assert set(s.ignored_users) == {"alice", "bob", "charlie"}

    def test_expired_ban_not_loaded_into_ignored_users(self, s):
        # An auto-ban past its decay window must not be reapplied at startup.
        from test_persistence import _ts
        s.save_rejected_users(s.rejected_users_path, {"stale": _ts(hours_ago=800)})
        cfg = self._full_config()
        cfg["Search Settings"]["ignored_users"] = ""
        cfg["Search Settings"]["rejection_ban_decay_hours"] = "720"
        s.load_settings(cfg)
        assert "stale" not in s.ignored_users


    def test_search_workers_clamped_to_one(self, s, monkeypatch):
        monkeypatch.setattr(s, "load_rejected_users", lambda p, decay_hours=0: {})
        cfg = self._full_config()
        cfg["Search Settings"]["search_workers"] = "0"
        s.load_settings(cfg)
        assert s.search_workers == 1

    def test_daemon_poll_interval_floored_to_one(self, s, monkeypatch):
        # A 0 poll interval would busy-loop an idle daemon (hammering Seekr every
        # iteration since the interruptible sleep never waits for <= 0). Floor to 1.
        monkeypatch.setattr(s, "load_rejected_users", lambda p, decay_hours=0: {})
        cfg = self._full_config()
        cfg["Daemon"] = {"daemon_poll_interval": "0"}
        s.load_settings(cfg)
        assert s.daemon_poll_interval == 1

    def test_processed_dir_unset_is_none(self, s, monkeypatch):
        # Absent key -> None so the move-to-processed step stays a no-op (original
        # behaviour: finished albums remain in download_dir).
        monkeypatch.setattr(s, "load_rejected_users", lambda p, decay_hours=0: {})
        s.load_settings(self._full_config())
        assert s.processed_dir is None

    def test_processed_dir_loaded_when_set(self, s, monkeypatch):
        monkeypatch.setattr(s, "load_rejected_users", lambda p, decay_hours=0: {})
        cfg = self._full_config()
        cfg["Slskd"]["processed_dir"] = "  /processed  "  # whitespace is stripped
        s.load_settings(cfg)
        assert s.processed_dir == "/processed"

    def test_incomplete_dir_unset_is_none(self, s, monkeypatch):
        # The shipped default. slskd's incomplete dir is a separate volume that
        # is not mounted into Soularr unless the operator adds it, so an absent
        # key must leave the sweep a no-op rather than name a path that is not
        # there — or, worse, one that is there and belongs to something else.
        monkeypatch.setattr(s, "load_rejected_users", lambda p, decay_hours=0: {})
        s.load_settings(self._full_config())
        assert s.slskd_incomplete_dir is None

    def test_incomplete_dir_loaded_when_set(self, s, monkeypatch):
        monkeypatch.setattr(s, "load_rejected_users", lambda p, decay_hours=0: {})
        cfg = self._full_config()
        cfg["Slskd"]["incomplete_dir"] = "  /incomplete  "
        s.load_settings(cfg)
        assert s.slskd_incomplete_dir == "/incomplete"

    def test_incomplete_dir_blank_is_none(self, s, monkeypatch):
        monkeypatch.setattr(s, "load_rejected_users", lambda p, decay_hours=0: {})
        cfg = self._full_config()
        cfg["Slskd"]["incomplete_dir"] = "   "
        s.load_settings(cfg)
        assert s.slskd_incomplete_dir is None

    def test_processed_dir_blank_is_none(self, s, monkeypatch):
        # An empty/whitespace value is treated the same as unset.
        monkeypatch.setattr(s, "load_rejected_users", lambda p, decay_hours=0: {})
        cfg = self._full_config()
        cfg["Slskd"]["processed_dir"] = "   "
        s.load_settings(cfg)
        assert s.processed_dir is None

    # --- [Import] beets backend ------------------------------------------- #
    def test_import_defaults_when_section_absent(self, s, monkeypatch):
        # No [Import] section at all (existing users upgrading) must not crash and
        # must leave beets off with the documented defaults.
        monkeypatch.setattr(s, "load_rejected_users", lambda p, decay_hours=0: {})
        s.load_settings(self._full_config())
        assert s.use_beets is False
        assert s.needs_review_dir is None
        assert s.beets_config_dir == "/data/beets"

    def test_beets_enabled_with_both_dirs(self, s, monkeypatch):
        monkeypatch.setattr(s, "load_rejected_users", lambda p, decay_hours=0: {})
        cfg = self._full_config()
        cfg["Slskd"]["processed_dir"] = "/processed"
        cfg["Import"] = {
            "use_beets": "True",
            "needs_review_dir": "  /needs_review  ",  # whitespace is stripped
            "beets_config_dir": "/custom/beets",
        }
        s.load_settings(cfg)
        assert s.use_beets is True
        assert s.needs_review_dir == "/needs_review"
        assert s.beets_config_dir == "/custom/beets"

    def test_duplicates_dir_loaded_when_set(self, s, monkeypatch):
        monkeypatch.setattr(s, "load_rejected_users", lambda p, decay_hours=0: {})
        cfg = self._full_config()
        cfg["Slskd"]["processed_dir"] = "/processed"
        cfg["Import"] = {
            "use_beets": "True",
            "needs_review_dir": "/needs_review",
            "duplicates_dir": "  /dupes  ",
        }
        s.load_settings(cfg)
        assert s.duplicates_dir == "/dupes"

    def test_duplicates_dir_unset_is_none_and_keeps_beets_on(self, s, monkeypatch):
        # Optional, unlike the other two beets dirs: an install that predates the
        # key must keep importing, with duplicates falling back to the review dir.
        monkeypatch.setattr(s, "load_rejected_users", lambda p, decay_hours=0: {})
        cfg = self._full_config()
        cfg["Slskd"]["processed_dir"] = "/processed"
        cfg["Import"] = {"use_beets": "True", "needs_review_dir": "/needs_review"}
        s.load_settings(cfg)
        assert s.duplicates_dir is None
        assert s.use_beets is True

    def test_delete_duplicates_defaults_on(self, s, monkeypatch):
        monkeypatch.setattr(s, "load_rejected_users", lambda p, decay_hours=0: {})
        s.delete_duplicates = False  # so passing requires the loader to write it
        cfg = self._full_config()
        cfg["Slskd"]["processed_dir"] = "/processed"
        cfg["Import"] = {"use_beets": "True", "needs_review_dir": "/needs_review"}
        s.load_settings(cfg)
        assert s.delete_duplicates is True

    def test_delete_duplicates_can_be_turned_off(self, s, monkeypatch):
        monkeypatch.setattr(s, "load_rejected_users", lambda p, decay_hours=0: {})
        cfg = self._full_config()
        cfg["Slskd"]["processed_dir"] = "/processed"
        cfg["Import"] = {"use_beets": "True", "needs_review_dir": "/needs_review",
                         "delete_duplicates": "False"}
        s.load_settings(cfg)
        assert s.delete_duplicates is False

    def test_reaper_settings_default_to_six_hours_and_a_day(self, s, monkeypatch):
        monkeypatch.setattr(s, "load_rejected_users", lambda p, decay_hours=0: {})
        s.reap_interval = s.reap_min_age = -1  # neither is a plausible default
        s.load_settings(self._full_config())
        assert s.reap_interval == 21600
        assert s.reap_min_age == 86400

    def test_reaper_settings_are_loaded_from_the_maintenance_section(
            self, s, monkeypatch):
        monkeypatch.setattr(s, "load_rejected_users", lambda p, decay_hours=0: {})
        cfg = self._full_config()
        cfg["Maintenance"] = {"reap_interval": "3600", "reap_min_age": "172800"}
        s.load_settings(cfg)
        assert s.reap_interval == 3600
        assert s.reap_min_age == 172800

    def test_a_zero_reap_interval_disables_the_reaper(self, s, monkeypatch):
        monkeypatch.setattr(s, "load_rejected_users", lambda p, decay_hours=0: {})
        s.reap_interval = 21600
        cfg = self._full_config()
        cfg["Maintenance"] = {"reap_interval": "0"}
        s.load_settings(cfg)
        assert s.reap_interval == 0

    def test_a_negative_reap_interval_is_floored_to_off(self, s, monkeypatch):
        monkeypatch.setattr(s, "load_rejected_users", lambda p, decay_hours=0: {})
        s.reap_interval = 21600
        cfg = self._full_config()
        cfg["Maintenance"] = {"reap_interval": "-1"}
        s.load_settings(cfg)
        assert s.reap_interval == 0

    def test_a_negative_reap_min_age_is_floored_to_zero(self, s, monkeypatch):
        # A negative retention window would put the cutoff in the FUTURE, i.e.
        # delete everything the moment it is filed. Floor it rather than trust it.
        monkeypatch.setattr(s, "load_rejected_users", lambda p, decay_hours=0: {})
        cfg = self._full_config()
        cfg["Maintenance"] = {"reap_min_age": "-3600"}
        s.load_settings(cfg)
        assert s.reap_min_age == 0

    def test_beets_falls_back_without_processed_dir(self, s, monkeypatch):
        # use_beets on but no processed_dir -> beets would have nowhere to file
        # matches, so it must fall back to the legacy tagger (use_beets forced off).
        monkeypatch.setattr(s, "load_rejected_users", lambda p, decay_hours=0: {})
        cfg = self._full_config()  # no processed_dir
        cfg["Import"] = {"use_beets": "True", "needs_review_dir": "/needs_review"}
        s.load_settings(cfg)
        assert s.use_beets is False

    def test_beets_falls_back_without_needs_review_dir(self, s, monkeypatch):
        # use_beets on but no needs_review_dir -> unmatched albums would be lost, so
        # it must fall back to the legacy tagger (use_beets forced off).
        monkeypatch.setattr(s, "load_rejected_users", lambda p, decay_hours=0: {})
        cfg = self._full_config()
        cfg["Slskd"]["processed_dir"] = "/processed"
        cfg["Import"] = {"use_beets": "True"}  # needs_review_dir missing
        s.load_settings(cfg)
        assert s.use_beets is False

    def test_beets_needs_review_blank_is_none_and_falls_back(self, s, monkeypatch):
        # A blank needs_review_dir is treated as unset (same as processed_dir), so an
        # otherwise-enabled beets config still falls back rather than parking albums
        # into an empty path.
        monkeypatch.setattr(s, "load_rejected_users", lambda p, decay_hours=0: {})
        cfg = self._full_config()
        cfg["Slskd"]["processed_dir"] = "/processed"
        cfg["Import"] = {"use_beets": "True", "needs_review_dir": "   "}
        s.load_settings(cfg)
        assert s.needs_review_dir is None
        assert s.use_beets is False

    def _with_import(self, **keys):
        cfg = self._full_config()
        cfg["Import"] = {k: str(v) for k, v in keys.items()}
        return cfg

    def test_validate_audio_defaults_to_log(self, s, monkeypatch):
        monkeypatch.setattr(s, "load_rejected_users", lambda p, decay_hours=0: {})
        s.load_settings(self._full_config())
        assert s.validate_audio == "log"
        assert s.validate_audio_workers == 1
        assert s.validate_audio_timeout == 120

    @pytest.mark.parametrize("value", ["off", "log", "enforce", " Enforce "])
    def test_validate_audio_accepts_modes(self, s, monkeypatch, value):
        monkeypatch.setattr(s, "load_rejected_users", lambda p, decay_hours=0: {})
        s.load_settings(self._with_import(validate_audio=value))
        assert s.validate_audio == value.strip().lower()

    def test_invalid_mode_falls_back_to_log_loudly(self, s, monkeypatch, caplog):
        # A typo of "enforce" must not silently switch checking off.
        monkeypatch.setattr(s, "load_rejected_users", lambda p, decay_hours=0: {})
        s.load_settings(self._with_import(validate_audio="enforec"))
        assert s.validate_audio == "log"
        assert any("validate_audio" in r.message and r.levelname == "ERROR"
                   for r in caplog.records)

    def test_workers_and_timeout_clamped(self, s, monkeypatch):
        monkeypatch.setattr(s, "load_rejected_users", lambda p, decay_hours=0: {})
        seen = []
        monkeypatch.setattr(s.audio_check, "configure", seen.append)
        s.load_settings(self._with_import(validate_audio_workers=99, validate_audio_timeout=1))
        assert s.validate_audio_workers == 8
        assert s.validate_audio_timeout == 10
        assert seen == [8]

    def test_preflight_logs_missing_decoders(self, s, monkeypatch, caplog):
        monkeypatch.setattr(s, "load_rejected_users", lambda p, decay_hours=0: {})
        monkeypatch.setattr(s.audio_check, "preflight", lambda: {"flac": False, "mp3val": True})
        s.load_settings(self._full_config())
        errors = [r.message for r in caplog.records if r.levelname == "ERROR"]
        assert any("flac" in m and "header-only" in m for m in errors)

    def test_preflight_skipped_when_off(self, s, monkeypatch):
        monkeypatch.setattr(s, "load_rejected_users", lambda p, decay_hours=0: {})
        monkeypatch.setattr(s.audio_check, "preflight",
                            lambda: pytest.fail("preflight must not run when off"))
        s.load_settings(self._with_import(validate_audio="off"))


# --------------------------------------------------------------------------- #
# refresh_ignored_users
# --------------------------------------------------------------------------- #
class TestRefreshIgnoredUsers:
    def _config(self, ignored=""):
        import configparser
        cfg = configparser.ConfigParser()
        cfg["Search Settings"] = {"ignored_users": ignored}
        return cfg

    def test_releases_decayed_ban(self, s):
        # ignored_users is built once at startup, so a long-lived daemon needs
        # this to ever release a ban that has since decayed.
        from test_persistence import _ts
        s.config = self._config()
        s.rejection_ban_decay_hours = 720
        s.ignored_users = ["stale"]
        s.save_rejected_users(s.rejected_users_path, {"stale": _ts(hours_ago=800)})
        s.refresh_ignored_users()
        assert "stale" not in s.ignored_users

    def test_keeps_live_ban(self, s):
        from test_persistence import _ts
        s.config = self._config()
        s.rejection_ban_decay_hours = 720
        s.ignored_users = []
        s.save_rejected_users(s.rejected_users_path, {"fresh": _ts(hours_ago=1)})
        s.refresh_ignored_users()
        assert "fresh" in s.ignored_users

    def test_config_ignored_users_never_released(self, s):
        # A peer listed in config.ini is a deliberate manual block: only auto-bans
        # decay, so it must survive a refresh even with no persisted ban at all.
        s.config = self._config(ignored="manual")
        s.rejection_ban_decay_hours = 720
        s.ignored_users = []
        s.refresh_ignored_users()
        assert s.ignored_users == ["manual"]

    def test_never_raises_without_config(self, s):
        # Called from daemon maintenance ticks, so it must be self-guarding.
        s.config = None
        s.ignored_users = ["keep"]
        s.refresh_ignored_users()
        assert s.ignored_users == ["keep"]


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
        from test_persistence import _ts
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
        s.slskd_timeout = 300
        s.initialize_api_clients()
        # timeout is part of the contract, not an optional extra: it is the only
        # place a timeout can be set, because slskd_api's adapter discards any
        # passed per call. Without it every slskd request blocks forever.
        mock_slskd.configure.assert_called_once_with(
            host="http://h", api_key="k", url_base="/", timeout=300)

    def test_api_clients_never_configured_without_a_timeout(self, s, mock_slskd):
        # Even if load_settings never ran (a tool, a partial init), the client
        # must not be built unbounded — that is the failure this guards.
        if hasattr(s, "slskd_timeout"):
            del s.slskd_timeout
        s.slskd_host_url = "http://h"
        s.slskd_api_key = "k"
        s.slskd_url_base = "/"
        s.initialize_api_clients()
        kwargs = mock_slskd.configure.call_args.kwargs
        assert "timeout" in kwargs
        assert kwargs["timeout"] is not None


# --------------------------------------------------------------------------- #
# In-flight resume (merged into the single grab cycle, no separate resume pass)
# --------------------------------------------------------------------------- #
class TestInFlightResume:
    def test_filter_list_excludes_in_flight_ids(self, s):
        # Albums already in flight from a previous run must be dropped so the new
        # search cycle never re-enqueues them (the duplicate-download source).
        s.enable_search_denylist = False
        s.title_blacklist = []
        albums = [
            {"id": 1, "title": "A", "artistName": "X"},
            {"id": 2, "title": "B", "artistName": "Y"},
        ]
        out = s.filter_list(albums, {1})
        assert [a["id"] for a in out] == [2]

    def test_grab_most_wanted_merges_in_flight(self, s, monkeypatch):
        # In-flight entries are merged into the grab list handed to the monitor,
        # so they're monitored alongside the freshly-queued albums.
        captured = {}
        monkeypatch.setattr(s, "search_and_queue", lambda albums: ({2: {"new": True}}, [], []))
        monkeypatch.setattr(s, "trim_memory", lambda: None)
        monkeypatch.setattr(s, "log_grab_summary", lambda g, f: None)
        monkeypatch.setattr(s, "monitor_downloads",
                            lambda grab, failed: captured.update(grab=dict(grab)))
        monkeypatch.setattr(s, "deduplicate_failed_grab", lambda f: f)
        monkeypatch.setattr(s, "log_failures", lambda fs, fg: None)
        s.enable_search_denylist = False
        s.remove_wanted_on_failure = False
        s.grab_most_wanted([{"id": 2}], {1: {"old": True}})
        assert captured["grab"] == {2: {"new": True}, 1: {"old": True}}


# --------------------------------------------------------------------------- #
# run_grab_cycle / report_final_results / collect_wanted_records
# --------------------------------------------------------------------------- #
class TestRunGrabCycle:
    def test_filtered_none_no_in_flight_returns_zero(self, s, monkeypatch):
        monkeypatch.setattr(s, "filter_list", lambda records, ids: None)
        assert s.run_grab_cycle([{"id": 1}]) == 0

    def test_filtered_none_with_in_flight_still_monitors(self, s, monkeypatch):
        # Every wanted record is already in flight: nothing new to search, but the
        # in-flight downloads still need monitoring to completion.
        monkeypatch.setattr(s, "filter_list", lambda records, ids: None)
        captured = {}
        monkeypatch.setattr(s, "grab_most_wanted",
                            lambda filtered, in_flight, continuous=False: captured.update(args=(filtered, in_flight)) or 0)
        assert s.run_grab_cycle([{"id": 1}], {1: {"x": 1}}) == 0
        assert captured["args"] == ([], {1: {"x": 1}})

    def test_runs_grab_most_wanted(self, s, monkeypatch):
        monkeypatch.setattr(s, "filter_list", lambda records, ids: records)
        captured = {}
        monkeypatch.setattr(s, "grab_most_wanted",
                            lambda filtered, in_flight, continuous=False: captured.update(in_flight=in_flight) or 3)
        assert s.run_grab_cycle([{"id": 1}], {9: {"y": 1}}) == 3
        # In-flight entries are threaded through to grab_most_wanted for merging.
        assert captured["in_flight"] == {9: {"y": 1}}

    def test_collect_wanted_records(self, s, monkeypatch):
        monkeypatch.setattr(s, "claim_records", lambda limit, **k: [{"id": 1}])
        assert s.collect_wanted_records() == [{"id": 1}]

    def test_collect_wanted_records_asks_for_the_window_capacity(
            self, s, monkeypatch):
        """The claim size IS the free admission capacity -- that is what makes
        dispatch work-conserving across stacks without anyone declaring which
        one is faster."""
        s.max_admitted_albums = 4
        s.max_transferring_albums = 0
        s.max_active_albums = 0
        s.max_albums_per_run = 0
        seen = {}
        monkeypatch.setattr(
            s, "claim_records",
            lambda limit, **k: seen.update(limit=limit) or [])
        s.collect_wanted_records()
        assert seen["limit"] == 4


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
        # PID is still written, for diagnostics only.
        assert lock.read_text() == str(os.getpid())

    def test_blocked_by_live_holder(self, s, tmp_path):
        # The lock is an OS advisory lock, not a PID comparison: it's "held" only
        # while some live file handle holds it. Acquire it (fd A), then simulate a
        # *second* instance that doesn't know about fd A by clearing the module
        # handle without closing the still-open, still-locked fd. The second
        # acquire must be refused by the kernel lock.
        lock = tmp_path / ".soularr.lock"
        s.lock_file_path = str(lock)
        assert s.acquire_lock_file() is True
        s.utils._lock_fd = None  # forget the handle but leave fd A open + locked
        assert s.acquire_lock_file() is False

    def test_stale_lock_reacquirable_after_holder_gone(self, s, tmp_path):
        # Models the production crash: a container is hard-killed, leaving the
        # lock FILE on the persisted volume. The kernel releases the advisory lock
        # when the holder dies (closing its fd here stands in for that), so the
        # next instance must acquire despite the leftover file (and its stale PID).
        lock = tmp_path / ".soularr.lock"
        s.lock_file_path = str(lock)
        assert s.acquire_lock_file() is True
        held = s.utils._lock_fd
        os.close(held)            # holder "dies" -> kernel drops the lock
        s.utils._lock_fd = None   # ...but the file (with the old PID) remains
        assert lock.exists()
        assert s.acquire_lock_file() is True
        assert lock.read_text() == str(os.getpid())

    def test_old_format_lock_not_blocking(self, s, tmp_path):
        # A leftover file with junk content (e.g. the pre-PID "locked" format) is
        # not a held OS lock, so it must not block a fresh acquire.
        lock = tmp_path / ".soularr.lock"
        lock.write_text("locked")
        s.lock_file_path = str(lock)
        assert s.acquire_lock_file() is True
        assert lock.read_text() == str(os.getpid())

    def test_release_unlocks_and_removes(self, s, tmp_path):
        lock = tmp_path / ".soularr.lock"
        s.lock_file_path = str(lock)
        assert s.acquire_lock_file() is True
        s.release_lock_file()
        assert not lock.exists()
        # Re-acquirable after release.
        assert s.acquire_lock_file() is True


# --------------------------------------------------------------------------- #
# main
# --------------------------------------------------------------------------- #
class TestMain:
    def test_already_running_exits(self, s, monkeypatch, tmp_path):
        # Lock already held by another live instance (acquire returns False)
        # -> refuse to start, and leave the other instance's lock untouched.
        lock = tmp_path / ".soularr.lock"
        lock.write_text("other-instance")
        monkeypatch.setattr(sys, "argv", ["soularr.py"])
        monkeypatch.setattr(s, "is_docker", lambda: False)
        monkeypatch.setattr(s, "acquire_lock_file", lambda: False)

        def fake_setup_file_paths(args):
            s.lock_file_path = str(lock)

        monkeypatch.setattr(s, "setup_file_paths", fake_setup_file_paths)
        with pytest.raises(SystemExit) as exc:
            s.main()
        assert exc.value.code == 1
        # The other instance's lock must be left in place.
        assert lock.exists()
        assert lock.read_text() == "other-instance"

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
        monkeypatch.setattr(s, "load_grab_list", lambda p: {})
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
        monkeypatch.setattr(s, "load_grab_list", lambda p: {})
        monkeypatch.setattr(s, "collect_wanted_records", lambda: [{"id": 1}])
        ran = []
        monkeypatch.setattr(s, "run_grab_cycle", lambda recs, in_flight: ran.append(recs) or 0)
        monkeypatch.setattr(s, "report_final_results", lambda c: None)
        monkeypatch.setattr(s, "save_folder_cache", lambda p, c, max_folders=5000: None)
        s.main()
        assert ran == [[{"id": 1}]]


# --------------------------------------------------------------------------- #
# The daemon's recorded argv (run.sh) -> the exec'd tools' config/var dirs
# --------------------------------------------------------------------------- #
def _working_posix_shell():
    """A POSIX shell that actually RUNS, not merely one that is on PATH.

    shutil.which("bash") finds C:\\WINDOWS\\system32\\bash.EXE on a Windows box
    with the WSL stub but no distro installed; it resolves, and every invocation
    then fails with "execvpe(/bin/bash) failed". Probing turns that into a skip
    instead of a failure, and finds Git for Windows' bash, which works.
    """
    candidates = [shutil.which("sh"), shutil.which("bash"),
                  r"C:\Program Files\Git\bin\bash.exe"]
    for shell in candidates:
        if not shell or not os.path.exists(shell):
            continue
        try:
            probe = subprocess.run([shell, "-c", "echo ok"], capture_output=True,
                                   text=True, timeout=20)
        except Exception:
            continue
        if probe.returncode == 0 and "ok" in (probe.stdout or ""):
            return shell
    return None


class TestDaemonArgv:
    """`docker exec` tools must resolve the dirs the DAEMON resolved.

    run.sh forwards the container's own arguments to the daemon; `import-missing`
    and `force-import` forward only what the operator typed and otherwise fall back
    to a hardcoded /data. They agreed only because the container is launched with no
    arguments -- a coincidence of the launch, not an invariant. Start it with
    `--config-dir /config` and the reviewer reads /data/config.ini silently (a
    config.ini at either path loads without complaint) while force-import writes a
    control command the daemon never reads, and still reports success.
    """

    def test_reads_the_nul_separated_argv_run_sh_records(self, s, tmp_path):
        p = tmp_path / "soularr.argv"
        p.write_bytes(b"--config-dir\x00/config\x00-v\x00/var\x00")
        assert s.read_daemon_argv(str(p)) == ["--config-dir", "/config", "-v", "/var"]

    def test_no_recording_file_is_not_an_error(self, s, tmp_path):
        assert s.read_daemon_argv(str(tmp_path / "absent")) == []

    def test_resolves_the_dirs_with_the_daemon_s_own_parser(self, s, tmp_path, monkeypatch):
        # Parsed by parse_args itself, not by a hand-rolled scan: the whole defect
        # class here is two code paths disagreeing about the same arguments.
        monkeypatch.setattr(s, "is_docker", lambda: False)
        p = tmp_path / "soularr.argv"
        p.write_bytes(b"--config-dir=/config\x00-v\x00/var\x00")
        assert s.daemon_dirs(str(p)) == ("/config", "/var")

    def test_a_container_launched_with_no_arguments_resolves_nothing(self, s, tmp_path):
        # The normal case: nothing recorded, so both sides keep their shared default
        # and there is nothing to adopt.
        p = tmp_path / "soularr.argv"
        p.write_bytes(b"")
        assert s.daemon_dirs(str(p)) == (None, None)

    def test_unparseable_recorded_argv_resolves_nothing(self, s, tmp_path, monkeypatch):
        # argparse exits the process on a bad argument; a tool must not die because
        # of what it read out of a file.
        monkeypatch.setattr(s, "is_docker", lambda: False)
        p = tmp_path / "soularr.argv"
        p.write_bytes(b"--not-a-real-flag\x00")
        assert s.daemon_dirs(str(p)) == (None, None)

    def test_adopts_both_dirs_when_the_operator_named_neither(self, s, tmp_path, monkeypatch):
        monkeypatch.setattr(s, "is_docker", lambda: False)
        p = tmp_path / "soularr.argv"
        p.write_bytes(b"-c\x00/config\x00-v\x00/var\x00")
        args = SimpleNamespace(config_dir="/data", var_dir="/data")
        changed = s.adopt_daemon_dirs(args, argv=[], path=str(p))
        assert (args.config_dir, args.var_dir) == ("/config", "/var")
        assert len(changed) == 2

    def test_an_explicit_flag_wins_over_the_daemon_s(self, s, tmp_path, monkeypatch):
        # A deliberate one-off (`import-missing -c /somewhere`) must still work.
        monkeypatch.setattr(s, "is_docker", lambda: False)
        p = tmp_path / "soularr.argv"
        p.write_bytes(b"-c\x00/config\x00-v\x00/var\x00")
        args = SimpleNamespace(config_dir="/somewhere", var_dir="/data")
        changed = s.adopt_daemon_dirs(args, argv=["-c", "/somewhere"], path=str(p))
        assert args.config_dir == "/somewhere"      # untouched
        assert args.var_dir == "/var"               # not named, so adopted
        assert [c[0] for c in changed] == ["var_dir"]

    def test_an_explicit_long_flag_with_equals_also_wins(self, s, tmp_path, monkeypatch):
        monkeypatch.setattr(s, "is_docker", lambda: False)
        p = tmp_path / "soularr.argv"
        p.write_bytes(b"-c\x00/config\x00")
        args = SimpleNamespace(config_dir="/somewhere", var_dir="/data")
        s.adopt_daemon_dirs(args, argv=["--config-dir=/somewhere"], path=str(p))
        assert args.config_dir == "/somewhere"

    def test_the_api_supervisor_survives_the_run_now_signal(self, s, tmp_path):
        """SIGUSR1 is the documented low-latency "run now" wake for the daemon, but
        `tini -g` delivers it to the WHOLE process group -- including run.sh's API
        supervisor subshell and the `soularr.api` server it watches. Neither
        handles USR1, so the default disposition killed both: the supervisor died
        with the server, so nothing logged "soularr.api exited" and nothing ever
        restarted it. One documented run-now silently removed the API Seekr polls
        for the life of the container.

        MEASURED on the test environment 2026-09-01, before the fix: :8266
        answered 200, `docker kill -s USR1 soularr2` -> 000, zero restart lines.

        Runs the ACTUAL subshell body out of run.sh with the server stood in for by
        `sleep`, so deleting the guard breaks this."""
        shell = _working_posix_shell()
        if shell is None:
            pytest.skip("no working POSIX shell to run run.sh's supervisor block")
        body = self._run_sh_api_supervisor_body(s).replace(
            'python -u -m soularr.api "$@"', "sleep 300")
        marker = tmp_path / "alive"
        script = f"""
        ( {body} ) &
        sup=$!
        sleep 1
        # Emulate tini -g: the signal reaches the supervisor AND its child.
        kill -USR1 "$sup" 2>/dev/null
        for c in $(pgrep -P "$sup" 2>/dev/null); do kill -USR1 "$c" 2>/dev/null; done
        sleep 2
        kill -0 "$sup" 2>/dev/null && echo alive > "{str(marker).replace(os.sep, '/')}"
        kill -TERM "$sup" 2>/dev/null
        """
        subprocess.run([shell, "-c", script], timeout=60)
        assert marker.exists(), (
            "run.sh's API supervisor did not survive a group-delivered SIGUSR1; "
            "the sidecar would stay dead for the life of the container")

    def _run_sh_api_supervisor_body(self, s):
        """The ACTUAL supervisor subshell body out of run.sh."""
        here = os.path.dirname(os.path.dirname(os.path.abspath(s.__file__)))
        with open(os.path.join(here, "run.sh"), encoding="utf-8") as f:
            text = f.read()
        open_at = text.index("        (\n")
        close_at = text.index("        ) &", open_at)
        body = text[open_at + len("        (\n"):close_at]
        assert "soularr.api" in body, body
        return body

    def _run_sh_recording_line(self, s):
        here = os.path.dirname(os.path.dirname(os.path.abspath(s.__file__)))
        with open(os.path.join(here, "run.sh"), encoding="utf-8") as f:
            lines = [ln for ln in f.read().splitlines()
                     if ln.startswith("printf") and "soularr.argv" in ln]
        assert len(lines) == 1, lines
        return lines[0]

    def test_the_line_run_sh_writes_is_the_framing_the_reader_parses(self, s, tmp_path):
        # The writer is shell and the reader is Python; nothing else proves they agree
        # on the NUL framing, and a mismatch would silently record nothing. Runs the
        # ACTUAL line out of run.sh, so editing it breaks this.
        shell = _working_posix_shell()
        if shell is None:
            pytest.skip("no working POSIX shell to run run.sh's line")
        out = tmp_path / "argv"
        script = self._run_sh_recording_line(s).replace(
            s.DAEMON_ARGV_PATH, str(out).replace(os.sep, "/"))
        subprocess.run([shell, "-c", script, "_", "--config-dir", "/config", "-v",
                        "/var with space"], check=True)
        assert s.read_daemon_argv(str(out)) == [
            "--config-dir", "/config", "-v", "/var with space"]

    def test_a_container_launched_with_no_arguments_records_nothing_readable(
            self, s, tmp_path):
        # printf with no operands still writes one empty field; it must not become a
        # phantom argument that argparse then rejects.
        shell = _working_posix_shell()
        if shell is None:
            pytest.skip("no working POSIX shell to run run.sh's line")
        out = tmp_path / "argv"
        script = self._run_sh_recording_line(s).replace(
            s.DAEMON_ARGV_PATH, str(out).replace(os.sep, "/"))
        subprocess.run([shell, "-c", script, "_"], check=True)
        assert s.read_daemon_argv(str(out)) == []

    def test_run_sh_records_to_the_path_the_reader_reads(self, s):
        # The shell writer and the Python reader are the two halves that must agree;
        # nothing else pins them together, and a typo in either is silent.
        here = os.path.dirname(os.path.dirname(os.path.abspath(s.__file__)))
        with open(os.path.join(here, "run.sh"), encoding="utf-8") as f:
            run_sh = f.read()
        assert s.DAEMON_ARGV_PATH in run_sh


# --------------------------------------------------------------------------- #
# [Import] discard-weak-match configuration
# --------------------------------------------------------------------------- #
class TestDiscardWeakConfig:
    # The sections load_settings requires, same shape as
    # TestMaybeReloadConfig._MINIMAL above, plus the [Import] block under test.
    _BASE = (
        "[Slskd]\napi_key = k\ndownload_dir = /dl\nhost_url = http://slskd\n"
        "[Seekr]\nhost_url = http://seekr\n"
        "[Search Settings]\nminimum_filename_match_ratio = 0.5\n"
    )

    def _load(self, s, monkeypatch, import_section=""):
        monkeypatch.setattr(s, "load_rejected_users", lambda p, decay_hours=0: {})
        cfg = configparser.ConfigParser()
        cfg.read_string(self._BASE + import_section)
        s.load_settings(cfg)

    def test_defaults_are_off(self, s, monkeypatch):
        self._load(s, monkeypatch, "[Import]\nuse_beets = False\n")
        assert s.discard_weak_matches is False
        assert s.discard_dir is None
        assert s.delete_discards is False
        assert s.discard_max_distance == 0.85
        assert s.discard_track_count is True
        assert s.discard_no_candidates is False
        assert s.discard_dry_run is False
        assert s.discard_retention_days == 14
        assert s.discard_path_check is False
        # On by default: an existing config.ini that only adds
        # discard_path_check = True must preview before it deletes.
        assert s.discard_path_check_dry_run is True
        assert s.discard_path_min_similarity == 0.8

    def test_path_check_keys_are_read(self, s, monkeypatch):
        self._load(s, monkeypatch, (
            "[Import]\ndiscard_weak_matches = True\ndelete_discards = True\n"
            "discard_path_check = True\ndiscard_path_check_dry_run = False\n"
            "discard_path_min_similarity = 0.9\n"
        ))
        assert s.discard_path_check is True
        assert s.discard_path_check_dry_run is False
        assert s.discard_path_min_similarity == 0.9

    def test_path_min_similarity_is_clamped(self, s, monkeypatch):
        """Above 1.0 nothing agrees, so every parked album with a candidate
        would be discarded; below 0.0 every title agrees."""
        self._load(s, monkeypatch, (
            "[Import]\ndiscard_path_min_similarity = 7\n"))
        assert s.discard_path_min_similarity == 1.0
        self._load(s, monkeypatch, (
            "[Import]\ndiscard_path_min_similarity = -1\n"))
        assert s.discard_path_min_similarity == 0.0

    def test_enabling_without_a_dir_is_refused(self, s, monkeypatch, caplog):
        # delete_discards off + no discard_dir would mean "move to nowhere",
        # which the plugin's dispose() reads as "delete outright". Refuse.
        with caplog.at_level(logging.ERROR):
            self._load(s, monkeypatch, (
                "[Import]\ndiscard_weak_matches = True\n"
                "delete_discards = False\ndiscard_dir =\n"
            ))
        assert s.discard_weak_matches is False
        assert "discard_dir" in caplog.text

    def test_enabling_with_delete_discards_needs_no_dir(self, s, monkeypatch):
        self._load(s, monkeypatch, (
            "[Import]\ndiscard_weak_matches = True\n"
            "delete_discards = True\ndiscard_dir =\n"
        ))
        assert s.discard_weak_matches is True

    def test_enabling_with_a_dir_is_allowed(self, s, monkeypatch):
        self._load(s, monkeypatch, (
            "[Import]\ndiscard_weak_matches = True\n"
            "delete_discards = False\ndiscard_dir = /discarded\n"
        ))
        assert s.discard_weak_matches is True
        assert s.discard_dir == "/discarded"

    def test_no_candidates_on_warns_about_the_outage_cascade(
            self, s, monkeypatch, caplog):
        with caplog.at_level(logging.WARNING):
            self._load(s, monkeypatch, (
                "[Import]\ndiscard_weak_matches = True\ndelete_discards = True\n"
                "discard_no_candidates = True\n"
            ))
        assert s.discard_no_candidates is True
        assert "MusicBrainz" in caplog.text

    def test_negative_retention_floors_at_zero(self, s, monkeypatch):
        self._load(s, monkeypatch, (
            "[Import]\ndiscard_weak_matches = True\ndelete_discards = True\n"
            "discard_retention_days = -5\n"
        ))
        assert s.discard_retention_days == 0

    def test_discard_dir_is_protected_from_sweeps(self, s):
        s.discard_dir = "/discarded"
        assert s._path_key("/discarded") in s.protected_dirs()
