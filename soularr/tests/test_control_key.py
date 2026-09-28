"""
The key a stack DECLARES to Seekr must be the key its API sidecar ENFORCES.

Config drive 2026-09-28, F-04: the daemon read [API] api_key through
ExtendedInterpolation, the sidecar raw, so any `$` made them disagree --
`abc$$def` registered cleanly and then every fleet command 401ed, and
`${SOULARR_API_KEY}` with the variable unset (the form the shipped config
documents) stopped the daemon from starting.
"""
import configparser
import os

import pytest

from soularr import api, config_loader, control_key


def _declared(path):
    cfg = configparser.ConfigParser(interpolation=config_loader.EnvInterpolation())
    cfg.read(path)
    return control_key.control_key(cfg)


@pytest.mark.parametrize("raw, env, expected", [
    ("plainkey123", None, "plainkey123"),
    ("abc$def", None, "abc$def"),
    # expandvars folds "$$" on Windows and keeps it on posix; both processes
    # use it, so what matters is that they agree.
    ("abc$$def", None, os.path.expandvars("abc$$def")),
    ("pre%post", None, "pre%post"),
    ("${SOULARR_API_KEY}", "from-env", "from-env"),
    ("${SOULARR_API_KEY}", None, ""),          # unresolved -> unset, not literal
    ("${SOME_OTHER_UNSET}", None, ""),
])
def test_declared_equals_enforced(tmp_path, monkeypatch, raw, env, expected):
    monkeypatch.delenv("SOME_OTHER_UNSET", raising=False)
    if env is None:
        monkeypatch.delenv("SOULARR_API_KEY", raising=False)
    else:
        monkeypatch.setenv("SOULARR_API_KEY", env)
    (tmp_path / "config.ini").write_text(f"[API]\napi_key = {raw}\n", encoding="utf-8")
    declared = _declared(str(tmp_path / "config.ini"))
    enforced, _ = api.resolve_control_config(str(tmp_path))
    assert declared == expected
    assert (enforced or "") == declared


def test_webui_fallback_and_precedence(tmp_path, monkeypatch):
    monkeypatch.setenv("SOULARR_API_KEY", "env")
    (tmp_path / "config.ini").write_text(
        "[WebUI]\napi_key = legacy$1\n", encoding="utf-8")
    assert _declared(str(tmp_path / "config.ini")) == "legacy$1"
    assert api.resolve_control_config(str(tmp_path))[0] == "legacy$1"


def test_seekr_and_slskd_keys_with_dollar_load(s, monkeypatch, tmp_path):
    """load_settings reads them raw too, instead of raising on the `$`."""
    here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    text = open(os.path.join(here, "config.ini"), encoding="utf-8").read()
    raw = configparser.ConfigParser(interpolation=None)
    raw.read_string(text)
    raw.set("Slskd", "api_key", "sl$k")
    raw.set("Seekr", "api_key", "se$k")
    raw.set("API", "api_key", "ap$i")
    path = tmp_path / "config.ini"
    with open(path, "w", encoding="utf-8") as f:
        raw.write(f)
    cfg = configparser.ConfigParser(interpolation=config_loader.EnvInterpolation())
    cfg.read(str(path), encoding="utf-8")
    # load_settings writes these globals, and conftest's defaults do not reset
    # them: patched first so teardown restores them for the tests after this.
    for name in ("slskd_api_key", "fanout_api_key", "worker_name",
                 "advertise_url", "ssh_host_key_fingerprint"):
        monkeypatch.setattr(s, name, getattr(s, name, None))
    config_loader.load_settings(cfg)
    assert (s.slskd_api_key, s.seekr_api_key, s.fanout_api_key) == ("sl$k", "se$k", "ap$i")
