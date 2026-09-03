"""Fleet membership: identity, check-in, check-out, the unjoined gate.

Design D7-D10, D13, D16.
"""
import os

import pytest

import soularr
from soularr import registration


class TestInstanceId:
    def test_it_is_created_once_and_is_stable(self, tmp_path):
        path = str(tmp_path / "instance_id")
        first = registration.instance_id(path)
        second = registration.instance_id(path)
        assert first == second
        assert len(first) == 36

    def test_it_survives_a_restart(self, tmp_path):
        # A fresh process reads the same file. This is the whole point: without
        # it, every restart looks to Seekr like a DIFFERENT installation taking
        # the name, and D9's collision rule refuses the stack's own row.
        path = str(tmp_path / "instance_id")
        first = registration.instance_id(path)
        assert registration.instance_id(path) == first

    def test_it_is_written_to_the_given_path(self, tmp_path):
        path = str(tmp_path / "instance_id")
        registration.instance_id(path)
        assert os.path.exists(path)

    def test_a_blank_file_is_regenerated(self, tmp_path):
        # A truncated write must not yield an empty instance id: '' is the
        # ADOPTABLE sentinel in Seekr's column, so presenting it would let this
        # stack adopt any row it named -- the collision rule exactly inverted.
        path = tmp_path / "instance_id"
        path.write_text("   ")
        value = registration.instance_id(str(path))
        assert value.strip()
        assert len(value) == 36

    def test_it_is_written_atomically(self, tmp_path):
        # Uses persistence._atomic_write, so no reader ever sees a partial id.
        # Asserted by leaving no temp file behind rather than by mocking, which
        # would only prove the call was made.
        path = tmp_path / "instance_id"
        registration.instance_id(str(path))
        leftovers = [p.name for p in tmp_path.iterdir() if ".tmp" in p.name]
        assert leftovers == []


class TestConfigPlumbing:
    """The three new config values reach their globals.

    Worth testing rather than assuming: two of them are easy to swap for each
    other, and the failure mode of getting it wrong is a stack that registers
    cleanly and then 403s every control command.
    """

    def _load(self, seekr_extra=None, api_key="own-key"):
        """The SHIPPED config.ini, overlaid.

        Built from the real file rather than a minimal literal: load_settings
        reads dozens of keys, and a hand-rolled stub drifts from the shipped
        shape the moment anyone adds one. This also means the test fails if
        config.ini itself stops being loadable.
        """
        import configparser
        import os

        from soularr import config_loader

        here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        # interpolation=None: the shipped file contains a value with a bare
        # '%' in it, and the real loader's EnvInterpolation would try to expand
        # it. Nothing here depends on interpolation -- every value this test
        # asserts on is set explicitly below.
        cfg = configparser.ConfigParser(interpolation=None)
        cfg.read(os.path.join(here, "config.ini"), encoding="utf-8")
        cfg["Seekr"]["api_key"] = "seekrs-key"
        cfg["Seekr"]["worker_name"] = "stack1"
        for key, value in (seekr_extra or {}).items():
            cfg["Seekr"][key] = value
        cfg["API"]["api_key"] = api_key
        return cfg, config_loader

    def test_advertise_url_and_host_key_reach_their_globals(self):
        cfg, config_loader = self._load(seekr_extra={
            "advertise_url": "http://100.64.10.12:8265",
            "ssh_host_key_fingerprint": "ssh-ed25519 255 SHA256:x"})
        config_loader.load_settings(cfg)
        assert soularr.advertise_url == "http://100.64.10.12:8265"
        assert soularr.ssh_host_key_fingerprint == "ssh-ed25519 255 SHA256:x"

    def test_the_fanout_key_is_the_API_key_not_SEEKRS(self):
        # THE SWAP THAT LOOKS LIKE A NETWORK FAULT. fanout_api_key is handed to
        # Seekr so it can call BACK to this stack; seekr_api_key is Seekr's own
        # and travels as a header. Getting them the wrong way round registers
        # cleanly and then 403s every run/pause/import command.
        cfg, config_loader = self._load()
        config_loader.load_settings(cfg)
        assert soularr.fanout_api_key == "own-key"
        assert soularr.seekr_api_key == "seekrs-key"
        assert soularr.fanout_api_key != soularr.seekr_api_key

    def test_an_absent_advertise_url_leaves_it_falsy(self):
        # Back-compat: no advertise_url means this stack does not participate
        # and is not gated on participating.
        cfg, config_loader = self._load()
        config_loader.load_settings(cfg)
        assert not soularr.advertise_url
