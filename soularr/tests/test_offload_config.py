"""[Offload] loading. Overflow offload spec section 3.1 defaults, verbatim."""
import configparser
import os


def _config(**offload):
    cfg = configparser.ConfigParser(interpolation=None)
    cfg["Slskd"] = {"api_key": "key", "download_dir": "/dl", "host_url": "http://slskd",
                    "url_base": "/", "delete_searches": "False",
                    "stalled_speed_threshold": "200", "stalled_speed_polls": "5"}
    cfg["Seekr"] = {"host_url": "http://seekr"}
    cfg["Search Settings"] = {"ignored_users": ""}
    cfg["Download Settings"] = {}
    if offload:
        cfg["Offload"] = offload
    return cfg


def _load(s, monkeypatch, cfg):
    monkeypatch.setattr(s, "load_rejected_users", lambda p, decay_hours=0: {})
    s.load_settings(cfg)


def test_defaults_are_the_specs(s, monkeypatch):
    _load(s, monkeypatch, _config())
    assert s.offload_enabled is False
    assert s.offload_sftp_host is None
    assert s.offload_sftp_port == 22
    assert s.offload_margin_gb == 10.0
    assert s.offload_max_gb_per_pass == 25.0
    assert s.offload_remote_min_free_gb == 50.0
    assert s.offload_retry_interval == 600


def test_every_key_reaches_its_global(s, monkeypatch):
    _load(s, monkeypatch, _config(
        enabled="true", sftp_host="box.example.net", sftp_port="23",
        sftp_user="u123", sftp_key_file="/keys/box", known_hosts_file="/keys/kh",
        host_key_fingerprint="ssh-ed25519 255 SHA256:AAAA", path="/home/overflow",
        margin_gb="5", max_gb_per_pass="30", remote_min_free_gb="100",
        retry_interval="300"))
    assert s.offload_enabled is True
    assert s.offload_sftp_host == "box.example.net"
    assert s.offload_sftp_port == 23
    assert s.offload_sftp_user == "u123"
    assert s.offload_sftp_key_file == "/keys/box"
    assert s.offload_known_hosts_file == "/keys/kh"
    assert s.offload_host_key_fingerprint == "ssh-ed25519 255 SHA256:AAAA"
    assert s.offload_path == "/home/overflow"
    assert (s.offload_margin_gb, s.offload_max_gb_per_pass,
            s.offload_remote_min_free_gb, s.offload_retry_interval) == (5.0, 30.0, 100.0, 300)


def test_nonsense_numbers_are_floored(s, monkeypatch):
    # A zero cap would spin a pass that can never move anything; a retry interval
    # under a minute would ssh to the box every daemon poll.
    _load(s, monkeypatch, _config(margin_gb="-1", max_gb_per_pass="0",
                                  remote_min_free_gb="-5", retry_interval="1"))
    assert s.offload_margin_gb == 0.0
    assert s.offload_max_gb_per_pass == 1.0
    assert s.offload_remote_min_free_gb == 0.0
    assert s.offload_retry_interval == 60


def test_the_shipped_config_ini_loads_with_offload_off(s, monkeypatch):
    here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    cfg = configparser.ConfigParser(interpolation=None)
    cfg.read(os.path.join(here, "config.ini"), encoding="utf-8")
    assert cfg.has_section("Offload")
    _load(s, monkeypatch, cfg)
    assert s.offload_enabled is False
    assert s.offload_sftp_host is None


def test_mode_defaults_to_pn(s, monkeypatch):
    _load(s, monkeypatch, _config())
    assert s.offload_mode == "pn"


def test_mode_is_read_case_and_space_insensitively(s, monkeypatch):
    _load(s, monkeypatch, _config(mode="  Rclone "))
    assert s.offload_mode == "rclone"
