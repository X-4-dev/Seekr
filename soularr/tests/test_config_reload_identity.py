"""
F-15 (config drive 2026-09-28): a hot change to [Seekr] worker_name renewed
every held claim under the new name; Seekr said the worker held none of them,
and the stack abandoned everything in flight. Fleet identity is restart-only.
"""
import logging
import os

from soularr import config_loader


def _write(path, text, when):
    path.write_text(text, encoding="utf-8")
    os.utime(path, (when, when))


def _config(worker, advertise="http://a:8265", host="http://seekr:8000",
            api_key="stack-key"):
    here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    base = open(os.path.join(here, "config.ini"), encoding="utf-8").read()
    import configparser
    cfg = configparser.ConfigParser(interpolation=None)
    cfg.read_string(base)
    cfg["Seekr"]["worker_name"] = worker
    cfg["Seekr"]["advertise_url"] = advertise
    cfg["Seekr"]["host_url"] = host
    cfg["API"]["api_key"] = api_key
    import io
    buf = io.StringIO()
    cfg.write(buf)
    return buf.getvalue()


_IDENTITY = ("worker_name", "advertise_url", "seekr_host_url", "fanout_api_key")


def test_hot_identity_change_is_kept_back(s, monkeypatch, tmp_path, caplog):
    path = tmp_path / "config.ini"
    monkeypatch.setattr(s, "config_file_path", str(path))
    _write(path, _config("stack2"), 1000)
    monkeypatch.setattr(s, "_config_mtime", 0)
    for name in _IDENTITY:
        monkeypatch.setattr(s, name, None)
    assert config_loader.maybe_reload_config()
    assert s.worker_name == "stack2"

    caplog.set_level(logging.WARNING, logger="soularr")
    _write(path, _config("stack2b", "http://b:8265", "http://seekr2:8000"), 2000)
    assert config_loader.maybe_reload_config()
    assert (s.worker_name, s.advertise_url, s.seekr_host_url) == \
        ("stack2", "http://a:8265", "http://seekr:8000")
    assert sum("needs a restart" in r.getMessage() for r in caplog.records) == 3


def test_hot_control_key_change_is_kept_back_and_not_logged(
        s, monkeypatch, tmp_path, caplog):
    """The API sidecar enforces the key it read at its own start. A hot change
    re-declared to Seekr at the next check-in made every fan-out call 401 until
    a restart, so the declared key is restart-only too -- and a key never goes
    into the log."""
    monkeypatch.delenv("SOULARR_API_KEY", raising=False)
    path = tmp_path / "config.ini"
    monkeypatch.setattr(s, "config_file_path", str(path))
    _write(path, _config("stack2", api_key="old-secret"), 1000)
    monkeypatch.setattr(s, "_config_mtime", 0)
    for name in _IDENTITY:
        monkeypatch.setattr(s, name, None)
    assert config_loader.maybe_reload_config()
    assert s.fanout_api_key == "old-secret"

    caplog.set_level(logging.WARNING, logger="soularr")
    _write(path, _config("stack2", api_key="new-secret"), 2000)
    assert config_loader.maybe_reload_config()
    assert s.fanout_api_key == "old-secret"
    messages = [r.getMessage() for r in caplog.records]
    assert sum("[API] api_key" in m and "needs a restart" in m for m in messages) == 1
    assert not any("secret" in m for m in messages)


def test_other_keys_still_reload(s, monkeypatch, tmp_path):
    path = tmp_path / "config.ini"
    monkeypatch.setattr(s, "config_file_path", str(path))
    _write(path, _config("stack2"), 1000)
    monkeypatch.setattr(s, "_config_mtime", 0)
    for name in _IDENTITY:
        monkeypatch.setattr(s, name, None)
    config_loader.maybe_reload_config()
    text = _config("stack2").replace("max_search_failures = 3", "max_search_failures = 7")
    _write(path, text, 2000)
    config_loader.maybe_reload_config()
    assert s.max_search_failures == 7
