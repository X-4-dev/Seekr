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


def _config(worker, advertise="http://a:8265", host="http://seekr:8000"):
    here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    base = open(os.path.join(here, "config.ini"), encoding="utf-8").read()
    import configparser
    cfg = configparser.ConfigParser(interpolation=None)
    cfg.read_string(base)
    cfg["Seekr"]["worker_name"] = worker
    cfg["Seekr"]["advertise_url"] = advertise
    cfg["Seekr"]["host_url"] = host
    import io
    buf = io.StringIO()
    cfg.write(buf)
    return buf.getvalue()


def test_hot_identity_change_is_kept_back(s, monkeypatch, tmp_path, caplog):
    path = tmp_path / "config.ini"
    monkeypatch.setattr(s, "config_file_path", str(path))
    _write(path, _config("stack2"), 1000)
    monkeypatch.setattr(s, "_config_mtime", 0)
    for name in ("worker_name", "advertise_url", "seekr_host_url"):
        monkeypatch.setattr(s, name, None)
    assert config_loader.maybe_reload_config()
    assert s.worker_name == "stack2"

    caplog.set_level(logging.WARNING, logger="soularr")
    _write(path, _config("stack2b", "http://b:8265", "http://seekr2:8000"), 2000)
    assert config_loader.maybe_reload_config()
    assert (s.worker_name, s.advertise_url, s.seekr_host_url) == \
        ("stack2", "http://a:8265", "http://seekr:8000")
    assert sum("needs a restart" in r.getMessage() for r in caplog.records) == 3


def test_other_keys_still_reload(s, monkeypatch, tmp_path):
    path = tmp_path / "config.ini"
    monkeypatch.setattr(s, "config_file_path", str(path))
    _write(path, _config("stack2"), 1000)
    monkeypatch.setattr(s, "_config_mtime", 0)
    for name in ("worker_name", "advertise_url", "seekr_host_url"):
        monkeypatch.setattr(s, name, None)
    config_loader.maybe_reload_config()
    text = _config("stack2").replace("max_search_failures = 3", "max_search_failures = 7")
    _write(path, text, 2000)
    config_loader.maybe_reload_config()
    assert s.max_search_failures == 7
