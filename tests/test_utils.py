"""Tests for utility helpers: docker detection, version checking, logging setup, proxy, interpolation."""
import configparser
import logging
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
    def test_uses_logging_section(self, s, monkeypatch):
        captured = {}
        monkeypatch.setattr(s.logging, "basicConfig", lambda **kw: captured.update(kw))
        cfg = configparser.ConfigParser(interpolation=None)
        cfg["Logging"] = {"level": "DEBUG", "format": "%(message)s"}
        s.setup_logging(cfg)
        assert captured["level"] == "DEBUG"

    def test_ignores_unknown_keys(self, s, monkeypatch):
        captured = {}
        monkeypatch.setattr(s.logging, "basicConfig", lambda **kw: captured.update(kw))
        cfg = configparser.ConfigParser()
        cfg["Logging"] = {"level": "INFO", "bogus": "x"}
        s.setup_logging(cfg)
        assert "bogus" not in captured

    def test_falls_back_to_default_conf(self, s, monkeypatch):
        captured = {}
        monkeypatch.setattr(s.logging, "basicConfig", lambda **kw: captured.update(kw))
        cfg = configparser.ConfigParser()  # no Logging section
        s.setup_logging(cfg)
        assert captured == s.DEFAULT_LOGGING_CONF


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
