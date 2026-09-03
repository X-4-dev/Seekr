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


class _FakeResponse:
    def __init__(self, status_code, payload=None):
        self.status_code = status_code
        self._payload = payload if payload is not None else {}
        self.text = str(self._payload)

    def json(self):
        return self._payload


@pytest.fixture
def fleet_cfg(tmp_path, monkeypatch):
    """A stack configured to participate, with its identity on disk."""
    monkeypatch.setattr(soularr, "seekr_host_url", "http://100.64.10.10:8001")
    monkeypatch.setattr(soularr, "seekr_api_key", "seekrs-key")
    monkeypatch.setattr(soularr, "worker_name", "stack1")
    monkeypatch.setattr(soularr, "advertise_url", "http://100.64.10.12:8265")
    monkeypatch.setattr(soularr, "ssh_host_key_fingerprint",
                        "ssh-ed25519 255 SHA256:x")
    monkeypatch.setattr(soularr, "fanout_api_key", "own-key")
    monkeypatch.setattr(soularr, "instance_id_path",
                        str(tmp_path / "instance_id"))
    return tmp_path


class _Recorder:
    """Records what registration posted, and answers however the test says."""

    def __init__(self, response=None, raises=None):
        self.calls = []
        self.response = response
        self.raises = raises

    def __call__(self, url, **kwargs):
        self.calls.append({"url": url, "json": kwargs.get("json"),
                           "headers": kwargs.get("headers"),
                           "timeout": kwargs.get("timeout")})
        if self.raises is not None:
            raise self.raises
        return self.response


class TestCheckInClassification:
    """The fatal/transient split, which is the whole of this task.

    Getting it backwards is dangerous in BOTH directions: exiting on an
    unreachable Seekr crash-loops the entire fleet on one routine Seekr
    restart (run.sh already records that lesson about slskd), while continuing
    after a REFUSAL means running under a name another stack holds -- and two
    stacks under one name renew and release each other's claims.
    """

    def _post(self, monkeypatch, recorder):
        monkeypatch.setattr(registration.requests, "post", recorder)
        return recorder

    @pytest.mark.parametrize("status", [400, 401, 403, 409, 422])
    def test_a_4xx_is_FATAL(self, status, fleet_cfg, monkeypatch):
        self._post(monkeypatch,
                   _Recorder(_FakeResponse(status, {"detail": "nope"})))
        with pytest.raises(registration.RegistrationRefused) as caught:
            registration.check_in()
        assert caught.value.status == status
        assert caught.value.detail == "nope"

    @pytest.mark.parametrize("status", [500, 502, 503, 504])
    def test_a_5xx_is_TRANSIENT(self, status, fleet_cfg, monkeypatch):
        self._post(monkeypatch, _Recorder(_FakeResponse(status)))
        assert registration.check_in() is False

    def test_a_timeout_is_TRANSIENT(self, fleet_cfg, monkeypatch):
        import requests as _requests
        self._post(monkeypatch,
                   _Recorder(raises=_requests.exceptions.Timeout("slow")))
        assert registration.check_in() is False

    def test_a_connection_error_is_TRANSIENT(self, fleet_cfg, monkeypatch):
        import requests as _requests
        self._post(
            monkeypatch,
            _Recorder(raises=_requests.exceptions.ConnectionError("refused")))
        assert registration.check_in() is False

    def test_a_200_joins(self, fleet_cfg, monkeypatch):
        self._post(monkeypatch,
                   _Recorder(_FakeResponse(200, {"outcome": "created"})))
        assert registration.check_in() is True

    def test_the_payload_carries_all_four_facts(self, fleet_cfg, monkeypatch):
        rec = self._post(monkeypatch,
                         _Recorder(_FakeResponse(200, {"outcome": "created"})))
        registration.check_in()
        body = rec.calls[0]["json"]
        assert body["instance_id"]
        assert body["base_url"] == "http://100.64.10.12:8265"
        assert body["host_key"] == "ssh-ed25519 255 SHA256:x"
        # THE SWAP THAT LOOKS LIKE A NETWORK FAULT: this must be this stack's
        # OWN key, because Seekr calls back with it on the fan-out.
        assert body["api_key"] == "own-key"
        assert body["api_key"] != soularr.seekr_api_key

    def test_seekrs_key_goes_in_the_HEADER_not_the_body(self, fleet_cfg,
                                                        monkeypatch):
        rec = self._post(monkeypatch,
                         _Recorder(_FakeResponse(200, {"outcome": "created"})))
        registration.check_in()
        assert rec.calls[0]["headers"]["X-API-Key"] == "seekrs-key"
        assert "seekrs-key" not in str(rec.calls[0]["json"])

    def test_the_request_is_BOUNDED(self, fleet_cfg, monkeypatch):
        # requests has no default timeout. This runs on the daemon's startup
        # path and then on a timer for the life of the process.
        rec = self._post(monkeypatch,
                         _Recorder(_FakeResponse(200, {"outcome": "created"})))
        registration.check_in()
        assert rec.calls[0]["timeout"]

    def test_it_posts_to_the_checkin_route_for_THIS_worker(self, fleet_cfg,
                                                           monkeypatch):
        rec = self._post(monkeypatch,
                         _Recorder(_FakeResponse(200, {"outcome": "created"})))
        registration.check_in()
        assert rec.calls[0]["url"].endswith(
            "/downloader/workers/stack1/checkin")


class TestIsConfigured:
    def test_without_advertise_url_this_stack_does_not_participate(
            self, fleet_cfg, monkeypatch):
        monkeypatch.setattr(soularr, "advertise_url", "")
        assert registration.is_configured() is False

    def test_without_a_host_key_it_STILL_participates(self, fleet_cfg,
                                                      monkeypatch):
        # The host key is PN's concern. A fleet with no PN pipeline is a
        # legitimate deployment, and Seekr's 422 is where that decision is
        # made -- loudly, in this stack's startup log. Declining to register
        # here would say it silently.
        monkeypatch.setattr(soularr, "ssh_host_key_fingerprint", "")
        assert registration.is_configured() is True


class TestCheckOut:
    """The exact INVERSE of registration's posture, and deliberately so."""

    def _post(self, monkeypatch, recorder):
        monkeypatch.setattr(registration.requests, "post", recorder)
        return recorder

    def test_it_posts_to_the_checkout_route(self, fleet_cfg, monkeypatch):
        rec = self._post(monkeypatch,
                         _Recorder(_FakeResponse(200, {"outcome": "departed"})))
        registration.check_out()
        assert rec.calls[0]["url"].endswith(
            "/downloader/workers/stack1/checkout")
        assert rec.calls[0]["json"] == {
            "instance_id": registration.instance_id(soularr.instance_id_path)}

    @pytest.mark.parametrize("status", [404, 409, 422, 500])
    def test_it_never_raises_whatever_seekr_says(self, status, fleet_cfg,
                                                 monkeypatch):
        # A failed check-out costs nothing already uncovered: D16's expiry and
        # stale_workers both catch a stack that went quiet, whatever the
        # reason. Blocking a shutdown on a courtesy message would be a NEW way
        # for Seekr to break the stacks.
        self._post(monkeypatch, _Recorder(_FakeResponse(status)))
        registration.check_out()

    def test_it_never_raises_on_a_timeout(self, fleet_cfg, monkeypatch):
        import requests as _requests
        self._post(monkeypatch,
                   _Recorder(raises=_requests.exceptions.Timeout("slow")))
        registration.check_out()

    def test_it_makes_exactly_ONE_attempt(self, fleet_cfg, monkeypatch):
        # It must never delay a shutdown. Retrying a departure announcement is
        # spending the operator's shutdown time on a courtesy.
        import requests as _requests
        rec = self._post(monkeypatch,
                         _Recorder(raises=_requests.exceptions.Timeout("slow")))
        registration.check_out()
        assert len(rec.calls) == 1

    def test_an_unconfigured_stack_sends_nothing(self, fleet_cfg, monkeypatch):
        monkeypatch.setattr(soularr, "advertise_url", "")
        rec = self._post(monkeypatch, _Recorder(_FakeResponse(200)))
        registration.check_out()
        assert rec.calls == []
