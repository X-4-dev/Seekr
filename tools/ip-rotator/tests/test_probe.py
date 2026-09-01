import dataclasses
import logging

from manager.config import load_config
from manager.exitcheck import ProbeResult
from manager.probe import Prober, load_endpoints
from manager.state import LaneRecord, State
from manager.wgconf import endpoint_of, probe_conf_path

CFG_BASE = load_config(None, env={})
T0 = 1_756_000_000.0

TEMPLATE = """[Interface]
PrivateKey = k=
Address = 172.16.114.33/32
DNS = 10.8.8.8

[Peer]
PublicKey = p=
AllowedIPs = 0.0.0.0/0
Endpoint = grc.vpn-provider.example:51820"""


class FakeDocker:
    def __init__(self, running=True):
        self.restarted = []
        self.running = running

    def restart(self, name, timeout=10):
        self.restarted.append(name)

    def wait_running(self, name, timeout, poll=1.0):
        return self.running


def cfg_for(tmp_path):
    return dataclasses.replace(CFG_BASE, wg_dir=str(tmp_path), probe_settle_seconds=0)


def always_resolves(host):
    """Default resolver for tests that are not about DNS."""
    return ["203.0.113.250"]


def checker_returning(results):
    """results: host -> ProbeResult. Records which hosts were checked."""
    seen = []

    def checker(proxy_url, host, *, host_egress_ip, cfg, session=None, samples=None):
        seen.append(host)
        return results[host]

    checker.seen = seen
    return checker


class FakeClock:
    """Advances only on sleep, so retry budgets are exhausted instantly."""

    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += max(seconds, 1)


def make_prober(cfg, state, docker, checker, resolver=always_resolves):
    clock = FakeClock()
    return Prober(cfg, state, docker, TEMPLATE, checker=checker,
                  sleep=clock.sleep, resolver=resolver, clock=clock)


def test_load_endpoints_skips_blanks_and_comments(tmp_path):
    path = tmp_path / "endpoints.txt"
    path.write_text("a.example\n\n# comment\n  b.example  \n")
    assert load_endpoints(str(path)) == ["a.example", "b.example"]


def test_probe_rewrites_the_probe_conf_and_restarts(tmp_path):
    cfg = cfg_for(tmp_path)
    docker = FakeDocker()
    checker = checker_returning({"uk-01": ProbeResult("uk-01", "ok", "203.0.113.7", 90.0, 58)})
    prober = make_prober(cfg, State(), docker, checker)

    result = prober.probe("uk-01", T0)

    assert result.status == "ok"
    assert docker.restarted == [cfg.probe_container]
    written = open(probe_conf_path(cfg.wg_dir), encoding="utf-8").read()
    assert endpoint_of(written) == "uk-01"


def test_probe_records_resolved_ips(tmp_path):
    cfg = cfg_for(tmp_path)
    state = State()
    checker = checker_returning({"uk-01": ProbeResult("uk-01", "ok", "203.0.113.7", 90.0, 58)})
    prober = make_prober(cfg, state, FakeDocker(), checker,
                         resolver=lambda host: ["203.0.113.7"])

    prober.probe("uk-01", T0)

    assert state.endpoints["uk-01"].resolved_ips == ["203.0.113.7"]


def test_probe_that_cannot_resolve_is_dead_without_restarting(tmp_path):
    cfg = cfg_for(tmp_path)
    state = State()
    docker = FakeDocker()
    checker = checker_returning({})  # must not be called
    prober = make_prober(cfg, state, docker, checker, resolver=lambda host: [])

    result = prober.probe("nx.example", T0)

    assert result.status == "dead"
    assert docker.restarted == [], "an unresolvable endpoint must not cost a restart"
    assert state.endpoints["nx.example"].last_result == "dead"


def test_probe_records_into_state(tmp_path):
    cfg = cfg_for(tmp_path)
    state = State()
    checker = checker_returning({"uk-01": ProbeResult("uk-01", "ok", "203.0.113.7", 90.0, 58)})
    make_prober(cfg, state, FakeDocker(), checker).probe("uk-01", T0)

    rec = state.endpoints["uk-01"]
    assert rec.last_result == "ok" and rec.exit_ip == "203.0.113.7"
    assert rec.latency_ewma_ms == 90.0 and rec.discogs_remaining == 58


def test_probe_marks_dead_when_the_container_never_runs(tmp_path):
    cfg = cfg_for(tmp_path)
    state = State()
    checker = checker_returning({})  # must not be called
    prober = make_prober(cfg, state, FakeDocker(running=False), checker)

    result = prober.probe("uk-01", T0)

    assert result.status == "dead"
    assert checker.seen == []
    assert state.endpoints["uk-01"].last_result == "dead"


def test_sweep_never_probes_a_live_endpoint(tmp_path):
    cfg = cfg_for(tmp_path)
    state = State()
    state.lanes[1] = LaneRecord(endpoint="live.example", exit_ip="203.0.113.1")
    checker = checker_returning({
        "bench.example": ProbeResult("bench.example", "ok", "203.0.113.2", 80.0, 60),
    })
    prober = make_prober(cfg, state, FakeDocker(), checker)

    prober.sweep(T0, hosts=["live.example", "bench.example"])

    assert checker.seen == ["bench.example"]


def test_sweep_never_probes_a_cooling_endpoint(tmp_path):
    cfg = cfg_for(tmp_path)
    state = State()
    state.start_cooloff("cooling.example", T0, cfg)
    checker = checker_returning({
        "bench.example": ProbeResult("bench.example", "ok", "203.0.113.2", 80.0, 60),
    })
    prober = make_prober(cfg, state, FakeDocker(), checker)

    prober.sweep(T0 + 10, hosts=["cooling.example", "bench.example"])

    assert checker.seen == ["bench.example"]


def test_sweep_skips_penalised_endpoints(tmp_path):
    cfg = cfg_for(tmp_path)
    state = State()
    state.record_probe("bad.example", "dead", None, None, None, T0, cfg)
    checker = checker_returning({
        "bench.example": ProbeResult("bench.example", "ok", "203.0.113.2", 80.0, 60),
    })
    prober = make_prober(cfg, state, FakeDocker(), checker)

    prober.sweep(T0 + 10, hosts=["bad.example", "bench.example"])

    assert checker.seen == ["bench.example"]


def test_sweep_returns_every_result(tmp_path):
    cfg = cfg_for(tmp_path)
    checker = checker_returning({
        "a.example": ProbeResult("a.example", "ok", "203.0.113.1", 80.0, 60),
        "b.example": ProbeResult("b.example", "dead", None, None, None),
    })
    prober = make_prober(cfg, State(), FakeDocker(), checker)

    results = prober.sweep(T0, hosts=["a.example", "b.example"])

    assert [r.status for r in results] == ["ok", "dead"]


def test_sweep_checkpoints_after_every_probe(tmp_path):
    """A full sweep is minutes of container restarts; a restart mid-sweep used
    to discard all of it, because state was only saved after all three ticks."""
    cfg = cfg_for(tmp_path)
    saves = []
    checker = checker_returning({
        "a.example": ProbeResult("a.example", "ok", "203.0.113.1", 80.0, 60),
        "b.example": ProbeResult("b.example", "dead", None, None, None),
    })
    clock = FakeClock()
    prober = Prober(cfg, State(), FakeDocker(), TEMPLATE, checker=checker,
                    sleep=clock.sleep, resolver=always_resolves, clock=clock,
                    checkpoint=lambda: saves.append(1))

    prober.sweep(T0, hosts=["a.example", "b.example"])

    assert len(saves) == 2, "one checkpoint per probe, including failures"


def test_sweep_without_a_checkpoint_still_works(tmp_path):
    cfg = cfg_for(tmp_path)
    checker = checker_returning({"a.example": ProbeResult("a.example", "ok", "203.0.113.1", 80.0, 60)})
    clock = FakeClock()
    prober = Prober(cfg, State(), FakeDocker(), TEMPLATE, checker=checker,
                    sleep=clock.sleep, resolver=always_resolves, clock=clock)
    assert len(prober.sweep(T0, hosts=["a.example"])) == 1


def test_sweep_probe_logs_its_context_and_detail(tmp_path, caplog):
    """A probe must be attributable to the path that ran it.

    "dead" from a sweep and "dead" from a lane verification mean different
    things -- the first is a candidate being screened, the second is a live
    lane failing under traffic -- and after the fact the log is the only place
    that distinction survives.
    """
    cfg = cfg_for(tmp_path)
    checker = checker_returning({
        "uk-01": ProbeResult("uk-01", "dead", detail="trace returned 502"),
    })
    prober = make_prober(cfg, State(), FakeDocker(), checker)

    caplog.set_level(logging.INFO, logger="rotator.state")
    prober.probe("uk-01", T0)

    fields = probe_fields(caplog)
    assert fields["context"] == "sweep"
    assert fields["detail"] == "trace returned 502"
    assert fields["lane"] is None, "a sweep probe belongs to no lane"


def test_unresolvable_probe_logs_with_its_context_too(tmp_path, caplog):
    """The early bail records a probe, so it must carry the same context."""
    cfg = cfg_for(tmp_path)
    prober = make_prober(cfg, State(), FakeDocker(), checker_returning({}),
                         resolver=lambda host: [])

    caplog.set_level(logging.INFO, logger="rotator.state")
    prober.probe("uk-01", T0)

    fields = probe_fields(caplog)
    assert fields["context"] == "sweep"
    assert fields["detail"] == "hostname did not resolve"


def probe_fields(caplog):
    """The one probe line, ignoring anything else the root handler collected.

    caplog captures from the root logger, so an ambient INFO level pulls in
    records from other loggers and records[0] stops being the probe.
    """
    probes = [r for r in caplog.records
              if getattr(r, "fields", {}).get("event") == "probe"]
    assert len(probes) == 1, f"expected one probe line, got {len(probes)}"
    return probes[0].fields
