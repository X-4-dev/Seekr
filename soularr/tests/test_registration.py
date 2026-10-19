"""Fleet membership: identity, check-in, check-out, the unjoined gate.

Design D7-D10, D13, D16.
"""
import os
import threading
import time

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

    def test_the_legacy_WebUI_key_is_read_when_API_is_blank(self):
        # api.resolve_control_config accepts [WebUI] api_key as the old name
        # "so existing configs don't silently lose auth". Reading only [API]
        # here LOST IT BY ANOTHER ROUTE: the stack registers the env value or
        # an empty string while the API server enforces the [WebUI] one, and
        # every fan-out queue and command call 403s -- which reads as a network
        # fault, not a config one.
        cfg, config_loader = self._load(api_key="")
        cfg["WebUI"] = {"api_key": "legacy-key"}
        config_loader.load_settings(cfg)
        assert soularr.fanout_api_key == "legacy-key"

    def test_API_still_WINS_over_the_legacy_name(self):
        # Same precedence as resolve_control_config: [API] beats [WebUI].
        # Reversing it would hand Seekr a stale key on any config that still
        # carries both sections.
        cfg, config_loader = self._load(api_key="current-key")
        cfg["WebUI"] = {"api_key": "legacy-key"}
        config_loader.load_settings(cfg)
        assert soularr.fanout_api_key == "current-key"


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
        # A check-out is only sent by a stack that actually JOINED, so every
        # test below that expects one has to say this stack did. Set here
        # rather than in each test so the two that assert the OPPOSITE have to
        # override it explicitly and are visible as doing so.
        registration._state["joined"] = True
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

    def test_a_stack_that_never_JOINED_sends_nothing(self, fleet_cfg,
                                                     monkeypatch):
        # Seekr was unreachable at startup, so the D8 gate kept this process
        # completely idle -- it claimed nothing and downloaded nothing. It has
        # no departure to announce.
        #
        # It cannot be allowed to announce one either: Seekr treats a stored
        # instance_id of '' as UNHELD (that blank is the adoption sentinel), so
        # this would have departed a row created by an operator PUT or
        # predating m039 -- retiring a registration this process never made and
        # handing that host to PN's drain path.
        rec = self._post(monkeypatch, _Recorder(_FakeResponse(200)))
        registration._state["joined"] = False
        registration.check_out()
        assert rec.calls == []


class TestWaitUntilJoined:
    """The run-once gate. The daemon must never call this."""

    def test_it_returns_at_once_for_a_stack_that_does_not_participate(
            self, fleet_cfg, monkeypatch):
        monkeypatch.setattr(soularr, "advertise_url", "")
        assert registration.wait_until_joined(30) is True

    def test_it_returns_true_once_joined(self, fleet_cfg):
        registration._state["joined"] = True
        assert registration.wait_until_joined(30) is True

    def test_it_returns_FALSE_on_a_refusal_without_waiting_out_the_timeout(
            self, fleet_cfg):
        # A refused stack is never going to join, and a run-once invocation
        # must not spend its whole timeout discovering that. This is also how
        # the run-once path gets the fatal check the daemon branch does.
        registration._state["joined"] = False
        registration._state["fatal"] = registration.RegistrationRefused(
            409, "held by another instance")
        started = time.monotonic()
        assert registration.wait_until_joined(30) is False
        assert time.monotonic() - started < 5

    def test_it_returns_FALSE_when_the_timeout_expires(self, fleet_cfg):
        registration._state["joined"] = False
        registration._state["fatal"] = None
        assert registration.wait_until_joined(0) is False


class TestRetryLoop:
    """Two cadences, one thread. Design D8.

    Until joined: capped backoff FOR EVER, an ERROR every attempt naming the
    consequence and the delay. Once joined: a slow re-assert so an address
    change self-heals and D16's expiry never fires on a healthy stack.
    """

    def _fast(self, monkeypatch):
        # Real intervals are 5s..60s and 300s. The loop's SHAPE is what is
        # under test, not its clock.
        monkeypatch.setattr(registration, "_BACKOFF_START", 0.01)
        monkeypatch.setattr(registration, "_BACKOFF_CAP", 0.02)
        monkeypatch.setattr(registration, "REASSERT_INTERVAL_SECONDS", 0.01)

    def _wait(self, predicate, timeout=5.0):
        import time
        deadline = time.time() + timeout
        while time.time() < deadline:
            if predicate():
                return True
            time.sleep(0.01)
        return False

    def test_it_NEVER_exits_on_a_transient_failure(self, fleet_cfg,
                                                   monkeypatch):
        # Exiting here would crash-loop every stack in the fleet on one routine
        # Seekr restart, under restart: unless-stopped.
        import requests as _requests
        self._fast(monkeypatch)
        rec = _Recorder(raises=_requests.exceptions.ConnectionError("refused"))
        monkeypatch.setattr(registration.requests, "post", rec)
        registration.start()
        try:
            assert self._wait(lambda: len(rec.calls) >= 3)
            assert registration.has_joined() is False
            assert registration.fatal_error() is None
        finally:
            registration.stop()

    def test_it_joins_the_moment_seekr_returns(self, fleet_cfg, monkeypatch):
        import requests as _requests
        self._fast(monkeypatch)
        rec = _Recorder(raises=_requests.exceptions.ConnectionError("refused"))
        monkeypatch.setattr(registration.requests, "post", rec)
        registration.start()
        try:
            assert self._wait(lambda: len(rec.calls) >= 2)
            rec.raises = None
            rec.response = _FakeResponse(200, {"outcome": "created"})
            assert self._wait(registration.has_joined)
        finally:
            registration.stop()

    def test_every_failed_attempt_names_the_CONSEQUENCE_and_the_DELAY(
            self, fleet_cfg, monkeypatch, caplog):
        # A countdown is what turns a wall of identical lines into something an
        # operator can read progress from.
        import logging

        import requests as _requests
        self._fast(monkeypatch)
        caplog.set_level(logging.ERROR)
        rec = _Recorder(raises=_requests.exceptions.ConnectionError("refused"))
        monkeypatch.setattr(registration.requests, "post", rec)
        registration.start()
        try:
            assert self._wait(lambda: len(rec.calls) >= 2)
        finally:
            registration.stop()
        errors = " ".join(r.getMessage() for r in caplog.records
                          if r.levelno >= logging.ERROR).lower()
        assert "will not read or claim" in errors
        assert "retrying in" in errors

    def test_the_gate_does_NOT_re_close_when_a_later_re_assert_fails(
            self, fleet_cfg, monkeypatch):
        # Once joined, a later unreachable Seekr is the ORDINARY transient
        # case. claims.py already fences a stack that cannot renew; re-gating
        # on a blip would stop a healthy stack for no gain.
        import requests as _requests
        self._fast(monkeypatch)
        rec = _Recorder(_FakeResponse(200, {"outcome": "created"}))
        monkeypatch.setattr(registration.requests, "post", rec)
        registration.start()
        try:
            assert self._wait(registration.has_joined)
            rec.raises = _requests.exceptions.ConnectionError("gone")
            before = len(rec.calls)
            assert self._wait(lambda: len(rec.calls) >= before + 2)
            assert registration.has_joined() is True
        finally:
            registration.stop()

    def test_a_refusal_ARRIVING_WHILE_RUNNING_is_fatal(self, fleet_cfg,
                                                       monkeypatch):
        # Seekr was down at boot, came up, refused. A shared name is not
        # benign: two stacks under one name renew and release each other's
        # claims, so continuing actively damages the OTHER stack.
        self._fast(monkeypatch)
        rec = _Recorder(_FakeResponse(200, {"outcome": "created"}))
        monkeypatch.setattr(registration.requests, "post", rec)
        soularr.shutdown_event.clear()
        registration.start()
        try:
            assert self._wait(registration.has_joined)
            rec.response = _FakeResponse(409, {"detail": "held by another"})
            assert self._wait(lambda: registration.fatal_error() is not None)
            # AND IT ASKS THE DAEMON TO STOP. run_daemon honours
            # shutdown_event everywhere; cli.main then turns the recorded
            # fatal into a non-zero exit, which is what takes the container
            # down. Without this the stack would keep running, refused.
            assert soularr.shutdown_event.is_set()
        finally:
            registration.stop()
            soularr.shutdown_event.clear()

    def test_an_unconfigured_stack_starts_no_thread_and_is_not_gated(
            self, fleet_cfg, monkeypatch):
        monkeypatch.setattr(soularr, "advertise_url", "")
        rec = _Recorder(_FakeResponse(200))
        monkeypatch.setattr(registration.requests, "post", rec)
        registration.start()
        try:
            assert rec.calls == []
            assert registration.has_joined() is True
        finally:
            registration.stop()


class TestShutdownOrdering:
    """The check-out goes LAST, and no behavioural test can see it.

    "departed" is load-bearing for PN: it drains a departed stack and then
    RETIRES it on proof that its /completed is empty. Sent before the imports
    have finished landing files, it is a lie PN acts on -- PN can enumerate the
    directory in that window, find it empty, and retire a stack that was still
    writing to it. Those albums are then left on a disk nobody is watching.

    Mocking cli.main to observe call order would pass just as well with the
    call in the wrong place, because the mock does not know what "done writing"
    means. So this asserts the SOURCE ORDER of the shutdown sequence, which is
    the thing that is actually load-bearing.
    """

    def _finally_body(self):
        import inspect

        from soularr import cli

        src = inspect.getsource(cli.main)
        return src[src.rindex("\n    finally:"):]

    def test_check_out_comes_after_claims_are_released(self):
        body = self._finally_body()
        assert body.index("claims.release_all(") < \
            body.index("registration.check_out()")

    def test_check_out_comes_after_the_folder_cache_is_saved(self):
        # The last thing that writes to disk on this stack's behalf.
        body = self._finally_body()
        assert body.index("save_folder_cache") < \
            body.index("registration.check_out()")

    def test_check_out_is_the_LAST_statement_of_the_shutdown(self):
        # Anything added after it is, by definition, work happening on a stack
        # that has already told the fleet it finished.
        body = self._finally_body()
        tail = body[body.index("registration.check_out()"):]
        remaining = [line.strip() for line in tail.splitlines()[1:]
                     if line.strip() and not line.strip().startswith("#")]
        assert remaining == []

    def test_re_asserting_STOPS_before_the_check_out(self):
        # Otherwise the re-assert thread could register this stack a moment
        # after it announced it was leaving: departed_at cleared, and PN told
        # the host is present again while it shuts down.
        body = self._finally_body()
        assert body.index("registration.stop()") < \
            body.index("registration.check_out()")


class TestUnjoinedGate:
    """D8: a stack that has not joined the fleet does NO work.

    TWO GATE POINTS, and the second is the one that is easy to miss. Gating
    only _claim_limit() is the likely half-fix, and it is half a fix in the
    direction that LOOKS correct from outside: nothing is claimed, nothing is
    downloaded, and the stack still pulls the entire wanted list of a fleet it
    has not joined, on a timer, for ever.
    """

    def _unjoined(self, monkeypatch):
        monkeypatch.setattr(registration, "_state",
                            {"joined": False, "fatal": None})

    def _joined(self, monkeypatch):
        monkeypatch.setattr(registration, "_state",
                            {"joined": True, "fatal": None})

    def test_claim_limit_is_ZERO_while_unjoined(self, fleet_cfg, monkeypatch):
        from soularr import cli
        self._unjoined(monkeypatch)
        assert cli._claim_limit() == 0

    def test_claim_limit_is_positive_once_joined(self, fleet_cfg, monkeypatch):
        # The other half of the assertion above: without this, a _claim_limit
        # that returned 0 for an unrelated reason would look like a working
        # gate.
        from soularr import cli
        self._joined(monkeypatch)
        monkeypatch.setattr(soularr, "pause_event", threading.Event())
        monkeypatch.setattr(soularr, "disk_pause_event", threading.Event())
        assert cli._claim_limit() > 0

    def test_the_backlog_refresher_NEVER_READS_the_wanted_list_while_unjoined(
            self, fleet_cfg, monkeypatch):
        # THE HALF-FIX THIS EXISTS TO CATCH. _refresh_backlog_once calls
        # get_records(raise_on_error=True) AFTER its claim and
        # UNCONDITIONALLY, because that read is for EVICTION rather than for
        # work -- so the claim limit does not govern it at all.
        from soularr import backlog as backlog_mod
        self._unjoined(monkeypatch)

        calls = {"get_records": 0, "claim_records": 0}

        def _get_records(*a, **kw):
            calls["get_records"] += 1
            return []

        def _claim_records(*a, **kw):
            calls["claim_records"] += 1
            return []

        monkeypatch.setattr(soularr, "get_records", _get_records)
        monkeypatch.setattr(soularr, "claim_records", _claim_records)

        backlog_mod._refresh_backlog_once(
            _StubBacklog(), {}, set(), [])

        assert calls["get_records"] == 0, (
            "an unjoined stack pulled the wanted list -- gating _claim_limit() "
            "alone is the half-fix this test exists to catch")
        assert calls["claim_records"] == 0

    def test_the_backlog_refresher_DOES_read_once_joined(self, fleet_cfg,
                                                         monkeypatch):
        # Pins that the gate is the reason, not an unrelated early return.
        from soularr import backlog as backlog_mod
        self._joined(monkeypatch)

        calls = {"get_records": 0}

        def _get_records(*a, **kw):
            calls["get_records"] += 1
            return []

        monkeypatch.setattr(soularr, "get_records", _get_records)
        monkeypatch.setattr(soularr, "claim_records", lambda *a, **kw: [])
        monkeypatch.setattr(soularr, "_resolve_stale_failures",
                            lambda *a, **kw: None)
        monkeypatch.setattr(soularr, "pause_event", threading.Event())
        monkeypatch.setattr(soularr, "disk_pause_event", threading.Event())

        backlog_mod._refresh_backlog_once(_StubBacklog(), {}, set(), [])
        assert calls["get_records"] == 1

    def test_the_gate_is_NEVER_ARMED_without_advertise_url(self, fleet_cfg,
                                                           monkeypatch):
        # Back-compat: a stack that does not self-register must not be gated on
        # having self-registered. has_joined() short-circuits on
        # is_configured(), so a single-stack deployment is unaffected.
        from soularr import cli
        monkeypatch.setattr(soularr, "advertise_url", "")
        self._unjoined(monkeypatch)
        monkeypatch.setattr(soularr, "pause_event", threading.Event())
        monkeypatch.setattr(soularr, "disk_pause_event", threading.Event())
        assert registration.has_joined() is True
        assert cli._claim_limit() > 0


class _StubBacklog:
    """The minimum _refresh_backlog_once touches before its first Seekr call."""

    def snapshot_ids(self):
        return set()

    def merge(self, *a, **kw):
        return 0

    def retain_ids(self, *a, **kw):
        return 0

    def __len__(self):
        return 0


class TestOverflowDeclaration:
    """Overflow offload spec section 4: the stack declares its storage box at
    check-in, and offloads only once Seekr has said it stored it."""

    def _post(self, monkeypatch, response):
        rec = _Recorder(response)
        monkeypatch.setattr(registration.requests, "post", rec)
        return rec

    def _box(self, monkeypatch):
        monkeypatch.setattr(soularr, "offload_sftp_host", "box.example.net")
        monkeypatch.setattr(soularr, "offload_sftp_user", "u123")
        monkeypatch.setattr(soularr, "offload_path", "/home/overflow")
        monkeypatch.setattr(soularr, "offload_host_key_fingerprint",
                            "ssh-ed25519 255 SHA256:BBBB")

    def test_the_box_is_declared_even_while_offloading_is_disabled(self, fleet_cfg, monkeypatch):
        self._box(monkeypatch)
        monkeypatch.setattr(soularr, "offload_enabled", False)
        rec = self._post(monkeypatch, _FakeResponse(200, {"overflow_registered": True}))
        registration.check_in()
        assert rec.calls[0]["json"]["overflow"]["host"] == "box.example.net"

    def test_no_box_is_declared_as_none(self, fleet_cfg, monkeypatch):
        rec = self._post(monkeypatch, _FakeResponse(200, {}))
        registration.check_in()
        assert rec.calls[0]["json"]["overflow"] is None
        assert registration.overflow_acknowledged() is False

    def test_the_ack_is_recorded(self, fleet_cfg, monkeypatch):
        self._box(monkeypatch)
        self._post(monkeypatch, _FakeResponse(200, {"overflow_registered": True}))
        registration.check_in()
        assert registration.overflow_acknowledged() is True

    def test_an_old_seekr_that_says_nothing_is_NOT_an_ack(self, fleet_cfg, monkeypatch):
        self._box(monkeypatch)
        self._post(monkeypatch, _FakeResponse(200, {"status": "ok"}))
        registration.check_in()
        assert registration.overflow_acknowledged() is False


class TestOffloadModeDeclaration:
    """PN does not gather from a stack in [Offload] mode = rclone, so check-in
    says which mode this stack runs."""

    def _mode_sent(self, monkeypatch, mode):
        monkeypatch.setattr(soularr, "offload_mode", mode)
        rec = _Recorder(_FakeResponse(200, {"outcome": "created"}))
        monkeypatch.setattr(registration.requests, "post", rec)
        registration.check_in()
        return rec.calls[0]["json"]["offload_mode"]

    def test_rclone_is_declared(self, fleet_cfg, monkeypatch):
        assert self._mode_sent(monkeypatch, "rclone") == "rclone"

    def test_the_default_is_pn(self, fleet_cfg, monkeypatch):
        assert self._mode_sent(monkeypatch, "pn") == "pn"

    def test_an_unknown_mode_is_sent_as_pn(self, fleet_cfg, monkeypatch):
        # Seekr answers anything but pn/rclone with a 422, which registration
        # treats as FATAL: a typo in [Offload] mode must not stop the stack.
        # As pn, PN goes on gathering from it, which is what it did before.
        assert self._mode_sent(monkeypatch, "rclon") == "pn"

    def test_the_mode_seekr_stored_is_recorded(self, fleet_cfg, monkeypatch):
        monkeypatch.setattr(soularr, "offload_mode", "rclone")
        monkeypatch.setattr(registration.requests, "post",
                            _Recorder(_FakeResponse(200, {"offload_mode": "rclone"})))
        registration.check_in()
        assert registration.offload_mode_acknowledged() == "rclone"

    def test_an_old_seekr_that_says_nothing_acknowledges_no_mode(self, fleet_cfg, monkeypatch):
        monkeypatch.setattr(soularr, "offload_mode", "rclone")
        monkeypatch.setattr(registration.requests, "post",
                            _Recorder(_FakeResponse(200, {"status": "ok"})))
        registration.check_in()
        assert registration.offload_mode_acknowledged() == ""
