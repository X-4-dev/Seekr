"""Tests for utility helpers: docker detection, version checking, logging setup, proxy, interpolation."""
import configparser
import logging
import os
from unittest.mock import MagicMock

import pytest


# --------------------------------------------------------------------------- #
# is_docker
# --------------------------------------------------------------------------- #
class TestIsDocker:
    def test_true_when_env_set(self, s, monkeypatch):
        monkeypatch.setenv("IN_DOCKER", "1")
        assert s.is_docker() is True

    def test_false_when_unset(self, s, monkeypatch):
        monkeypatch.delenv("IN_DOCKER", raising=False)
        assert s.is_docker() is False


# --------------------------------------------------------------------------- #
# trim_memory
# --------------------------------------------------------------------------- #
class TestTrimMemory:
    def test_never_raises(self, s):
        # glibc-only call; must be a silent no-op everywhere else (e.g. Windows
        # dev machines, musl images).
        s.trim_memory()


# --------------------------------------------------------------------------- #
# slskd_version_check
# --------------------------------------------------------------------------- #
class TestSlskdVersionCheck:
    @pytest.mark.parametrize("version,expected", [
        ("0.22.3", True),
        ("0.23.0", True),
        ("1.0.0", True),
        ("0.22.2", False),
        ("0.22.1", False),
        ("0.21.0", False),
    ])
    def test_comparison(self, s, version, expected):
        assert s.slskd_version_check(version) is expected

    def test_handles_suffixes(self, s):
        assert s.slskd_version_check("0.22.3-rc1") is True
        assert s.slskd_version_check("0.22.3+build5") is True

    def test_short_version_padded(self, s):
        assert s.slskd_version_check("0.23") is True

    def test_garbage_returns_false(self, s):
        assert s.slskd_version_check("not.a.version") is False

    def test_custom_target(self, s):
        assert s.slskd_version_check("1.0.0", target="2.0.0") is False


# --------------------------------------------------------------------------- #
# is_slskd_version_supported (memoized)
# --------------------------------------------------------------------------- #
class TestIsSlskdVersionSupported:
    def test_queries_once_and_memoizes(self, s, mock_slskd):
        s.slskd_version_supported = None
        mock_slskd.application.version.return_value = "0.23.0"
        assert s.is_slskd_version_supported() is True
        # Second call should not re-query.
        assert s.is_slskd_version_supported() is True
        mock_slskd.application.version.assert_called_once()

    def test_returns_cached_value_without_query(self, s, mock_slskd):
        s.slskd_version_supported = True
        assert s.is_slskd_version_supported() is True
        mock_slskd.application.version.assert_not_called()


# --------------------------------------------------------------------------- #
# setup_logging
# --------------------------------------------------------------------------- #
class TestSetupLogging:
    def _capture(self, s, monkeypatch):
        """Capture the kwargs passed to basicConfig instead of reconfiguring the
        real root logger (which would leak handlers across tests)."""
        captured = {}
        monkeypatch.setattr(s.logging, "basicConfig", lambda **kw: captured.update(kw))
        return captured

    def test_uses_logging_section(self, s, monkeypatch):
        captured = self._capture(s, monkeypatch)
        cfg = configparser.ConfigParser(interpolation=None)
        cfg["Logging"] = {"level": "DEBUG", "format": "%(message)s"}
        s.setup_logging(cfg)
        assert captured["level"] == "DEBUG"

    def test_ignores_unknown_keys(self, s, monkeypatch):
        captured = self._capture(s, monkeypatch)
        cfg = configparser.ConfigParser()
        cfg["Logging"] = {"level": "INFO", "bogus": "x"}
        s.setup_logging(cfg)
        # Only level + handlers reach basicConfig now; unknown keys never do.
        assert "bogus" not in captured
        assert captured["level"] == "INFO"

    def test_falls_back_to_default_level(self, s, monkeypatch):
        captured = self._capture(s, monkeypatch)
        cfg = configparser.ConfigParser()  # no Logging section
        s.setup_logging(cfg)
        assert captured["level"] == s.DEFAULT_LOGGING_CONF["level"]

    def test_attaches_console_and_file_handlers(self, s, monkeypatch):
        captured = self._capture(s, monkeypatch)
        s.setup_logging(configparser.ConfigParser())
        handler_types = {type(h).__name__ for h in captured["handlers"]}
        assert "StreamHandler" in handler_types
        assert "RotatingFileHandler" in handler_types

    def test_persists_log_file_in_append_mode(self, s, tmp_path, monkeypatch):
        # Pre-seed the file so we can prove setup_logging appends rather than
        # truncating across the per-cycle process restarts run.sh performs.
        log_path = tmp_path / "soularr.log"
        log_path.write_text("previous run line\n", encoding="utf-8")
        monkeypatch.setattr(s, "log_file_path", str(log_path))
        try:
            s.setup_logging(configparser.ConfigParser())
            logging.getLogger("soularr").warning("new run line")
        finally:
            # Detach/flush the handlers we attached so the file is written and we
            # don't leak handles into other tests.
            root = logging.getLogger()
            for h in list(root.handlers):
                root.removeHandler(h)
                h.close()
        contents = log_path.read_text(encoding="utf-8")
        assert "previous run line" in contents
        assert "new run line" in contents

    def test_filemode_w_truncates(self, s, tmp_path, monkeypatch):
        """F-08 (config drive 2026-09-28): RotatingFileHandler forces mode "a"
        whenever maxBytes > 0, so the documented filemode = w did nothing."""
        log_path = tmp_path / "soularr.log"
        log_path.write_text("previous run line\n", encoding="utf-8")
        monkeypatch.setattr(s, "log_file_path", str(log_path))
        cfg = configparser.ConfigParser(interpolation=None)
        cfg["Logging"] = {"filemode": "w"}
        try:
            s.setup_logging(cfg)
            logging.getLogger("soularr").warning("new run line")
        finally:
            root = logging.getLogger()
            for h in list(root.handlers):
                root.removeHandler(h)
                h.close()
        contents = log_path.read_text(encoding="utf-8")
        assert "previous run line" not in contents
        assert "new run line" in contents

    @pytest.mark.parametrize("raw, expected", [
        ("debug", "DEBUG"), (" Warning ", "WARNING"), ("INFO", "INFO"),
        ("verbose", "INFO"),
    ])
    def test_level_is_case_insensitive_and_safe(self, s, monkeypatch, raw, expected):
        """F-09: `level = debug` raised ValueError in basicConfig at startup and
        the container restart-looped. Now it is upper-cased, and an unknown
        name falls back to INFO."""
        captured = self._capture(s, monkeypatch)
        cfg = configparser.ConfigParser(interpolation=None)
        cfg["Logging"] = {"level": raw}
        s.setup_logging(cfg)
        assert captured["level"] == expected

    def test_falls_back_to_console_when_file_unopenable(self, s, monkeypatch):
        captured = self._capture(s, monkeypatch)
        # Point the log at a path whose parent is a file, so the directory can't
        # be created and the file can't be opened.
        monkeypatch.setattr(s, "log_file_path", os.path.join(__file__, "soularr.log"))
        s.setup_logging(configparser.ConfigParser())
        handler_types = {type(h).__name__ for h in captured["handlers"]}
        assert handler_types == {"StreamHandler"}


# --------------------------------------------------------------------------- #
# EnvInterpolation
# --------------------------------------------------------------------------- #
class TestEnvInterpolation:
    def test_expands_env_vars(self, s, monkeypatch, tmp_path):
        monkeypatch.setenv("MY_SECRET", "supersecret")
        cfg_file = tmp_path / "config.ini"
        cfg_file.write_text("[Slskd]\napi_key = ${MY_SECRET}\n")
        cfg = configparser.ConfigParser(interpolation=s.EnvInterpolation())
        cfg.read(str(cfg_file))
        assert cfg["Slskd"]["api_key"] == "supersecret"


# --------------------------------------------------------------------------- #
# _SlskdClientProxy
# --------------------------------------------------------------------------- #
class TestSlskdClientProxy:
    def test_raises_before_configure(self, s):
        proxy = s._SlskdClientProxy()
        with pytest.raises(RuntimeError):
            proxy.searches  # noqa: B018

    def test_forwards_attribute_to_client(self, s, monkeypatch):
        fake_client = MagicMock()
        fake_client.searches = "SEARCHES_API"
        monkeypatch.setattr(s.slskd_api, "SlskdClient", lambda **kw: fake_client)
        proxy = s._SlskdClientProxy()
        proxy.configure(host="h", api_key="k", url_base="/")
        assert proxy.searches == "SEARCHES_API"

    def test_client_built_once_per_thread(self, s, monkeypatch):
        built = []
        monkeypatch.setattr(s.slskd_api, "SlskdClient",
                            lambda **kw: built.append(1) or MagicMock())
        proxy = s._SlskdClientProxy()
        proxy.configure(host="h", api_key="k", url_base="/")
        proxy.searches  # noqa: B018
        proxy.users  # noqa: B018
        # Same thread reuses the one client.
        assert len(built) == 1

    def test_configure_resets_clients(self, s, monkeypatch):
        built = []
        monkeypatch.setattr(s.slskd_api, "SlskdClient",
                            lambda **kw: built.append(1) or MagicMock())
        proxy = s._SlskdClientProxy()
        proxy.configure(host="h", api_key="k", url_base="/")
        proxy.searches  # noqa: B018
        proxy.configure(host="h2", api_key="k2", url_base="/")
        proxy.searches  # noqa: B018
        assert len(built) == 2


# --------------------------------------------------------------------------- #
# parse_slskd_version
#
# slskd_version_check answers a yes/no comparison, so "older than the target" and
# "unparseable" both come back False. The caller has to tell them apart: one means
# "your slskd is old", the other means "I guessed, and a wrong guess makes every
# directory listing this run parse with the wrong shape".
# --------------------------------------------------------------------------- #
class TestParseSlskdVersion:
    def test_parses_normal_versions(self, s):
        assert s.parse_slskd_version("0.22.2") == (0, 22, 2)
        assert s.parse_slskd_version("1.2.3") == (1, 2, 3)

    def test_pads_short_versions(self, s):
        assert s.parse_slskd_version("0.22") == (0, 22, 0)
        assert s.parse_slskd_version("3") == (3, 0, 0)

    def test_strips_trailing_junk(self, s):
        assert s.parse_slskd_version("0.22.3-rc1") == (0, 22, 3)
        assert s.parse_slskd_version("0.22.3+build5") == (0, 22, 3)

    def test_ignores_components_past_the_third(self, s):
        assert s.parse_slskd_version("1.2.3.4") == (1, 2, 3)

    def test_unparseable_is_none_not_a_zero_version(self, s):
        # The whole point: (0, 0, 0) would be indistinguishable from a real 0.0.0
        # and would read as "an old slskd" rather than "I could not tell".
        assert s.parse_slskd_version("not.a.version") is None
        assert s.parse_slskd_version("") is None

    def test_non_strings_are_none(self, s):
        # slskd_api returns response.json() unvalidated, so a changed endpoint
        # could hand back a dict or None instead of a version string.
        assert s.parse_slskd_version(None) is None
        assert s.parse_slskd_version({"version": "0.23"}) is None
        assert s.parse_slskd_version(23) is None

    def test_a_partly_numeric_version_still_parses(self, s):
        assert s.parse_slskd_version("v0.22.2") == (0, 22, 2) or \
               s.parse_slskd_version("0.x.2") == (0, 0, 2)

    def test_version_check_contract_is_unchanged(self, s):
        assert s.slskd_version_check("0.22.3") is True
        assert s.slskd_version_check("0.22.2") is False
        assert s.slskd_version_check("not.a.version") is False
        assert s.slskd_version_check(None) is False


class TestUnsupportedVersionLogging:
    def test_an_old_but_readable_version_is_not_reported_as_an_error(
            self, s, mock_slskd, caplog):
        s.slskd_version_supported = None
        mock_slskd.application.version.return_value = "0.22.1"
        with caplog.at_level("INFO"):
            assert s.is_slskd_version_supported() is False
        assert "Could not parse" not in caplog.text
        assert "0.22.1" in caplog.text

    def test_an_unreadable_version_warns_about_the_consequence(
            self, s, mock_slskd, caplog):
        s.slskd_version_supported = None
        mock_slskd.application.version.return_value = {"unexpected": "shape"}
        with caplog.at_level("INFO"):
            assert s.is_slskd_version_supported() is False
        assert "Could not parse" in caplog.text


# --------------------------------------------------------------------------- #
# _safe_to_delete — the guard every automated deletion goes through
# --------------------------------------------------------------------------- #
class TestSafeToDelete:
    """
    The only code in Soularr that removes audio without an operator asking. A
    wrong answer here empties a configured directory, so it refuses anything it
    cannot positively identify as a disposable entry INSIDE one of them.
    """

    def test_an_ordinary_album_folder_is_deletable(self, s, tmp_path):
        s.slskd_download_dir = str(tmp_path)
        folder = tmp_path / "Artist - Album"
        folder.mkdir()
        assert s._safe_to_delete(str(folder)) is True

    def test_an_empty_path_is_refused(self, s):
        assert s._safe_to_delete("") is False
        assert s._safe_to_delete(None) is False

    def test_the_filesystem_root_is_refused(self, s):
        assert s._safe_to_delete(os.path.abspath(os.sep)) is False

    def test_a_configured_directory_is_refused(self, s, tmp_path):
        # Every one of these is a directory the pipeline files albums INTO.
        # Deleting the directory itself destroys the queue, not one album.
        for name in ("slskd_download_dir", "slskd_incomplete_dir",
                     "processed_dir", "needs_review_dir",
                     "duplicates_dir", "dupe_quarantine_dir", "beets_staging_dir",
                     "beets_config_dir"):
            target = tmp_path / name
            target.mkdir()
            setattr(s, name, str(target))
            assert s._safe_to_delete(str(target)) is False, name

    def test_a_parent_of_a_configured_directory_is_refused(self, s, tmp_path):
        # download_dir/processed_dir/needs_review_dir share one parent mount by
        # design, so a target one level up takes all three with it.
        s.processed_dir = str(tmp_path / "media" / "processed")
        os.makedirs(s.processed_dir)
        assert s._safe_to_delete(str(tmp_path / "media")) is False

    def test_the_staging_subdir_is_refused(self, s, tmp_path):
        # .staging holds albums a live import is midway through.
        s.slskd_download_dir = str(tmp_path)
        staging = tmp_path / s.importer.STAGING_SUBDIR
        staging.mkdir()
        assert s._safe_to_delete(str(staging)) is False

    def test_a_mount_point_is_refused(self, s, tmp_path, monkeypatch):
        # A stray bind mount inside the download dir is somebody else's volume.
        s.slskd_download_dir = str(tmp_path)
        folder = tmp_path / "Artist - Album"
        folder.mkdir()
        monkeypatch.setattr(s.os.path, "ismount", lambda p: True)
        assert s._safe_to_delete(str(folder)) is False

    def test_an_unset_configured_directory_protects_nothing(self, s, tmp_path):
        # duplicates_dir is optional; None must not be normalised into a path
        # that then matches (or refuses) some unrelated target.
        s.duplicates_dir = None
        s.slskd_download_dir = str(tmp_path)
        folder = tmp_path / "Artist - Album"
        folder.mkdir()
        assert s._safe_to_delete(str(folder)) is True
