"""Stopping the manager without being SIGKILLed.

The manager is PID 1 in its container, and the kernel does not apply default
signal dispositions to PID 1: an unhandled SIGTERM is discarded, not fatal. So
`docker compose stop` waited out its whole grace period and the daemon killed
the process -- measured 2026-08-30, the manager exited 137 on every stop while
all 15 lane containers exited 0.

Nothing was corrupted (save() is an atomic replace) but every stop threw away
the tick in progress and took the full timeout.
"""
import dataclasses
import logging
import signal
import threading

import pytest

from manager.__main__ import install_shutdown_handlers
from manager.config import load_config
from manager.exitcheck import ProbeResult
from manager.loop import RotatorLoop
from manager.probe import Prober
from manager.state import LaneRecord, State

CFG = load_config(None, env={})
T0 = 1_756_000_000.0


class FakeHaproxy:
    def server_status(self, server):
        return "UP"

    def server_sessions(self, server):
        return 0

    def set_server_state(self, server, state):
        pass


class FakeSwapper:
    def swap_lane(self, lane, candidate, reason, now):
        return True


class CountingProber:
    def __init__(self):
        self.sweeps = 0

    def sweep(self, now, hosts=None):
        self.sweeps += 1
        return []


def build(state, cfg=CFG, *, prober=None, checker=None, stop=None, sleep=None,
          clock=None):
    return RotatorLoop(cfg, state, FakeHaproxy(), docker=None,
                       prober=prober or CountingProber(), swapper=FakeSwapper(),
                       checker=checker or (lambda *a, **k: ProbeResult("a", "ok", "203.0.113.1", 5.0, 60)),
                       clock=clock or (lambda: T0), sleep=sleep,
                       resolver=lambda _h: [], stop=stop)


# ---- the loop stops ------------------------------------------------------


def test_run_forever_returns_once_stop_is_requested(tmp_path):
    """Without this the loop is `while True` and only SIGKILL ends it."""
    cfg = dataclasses.replace(CFG, state_path=str(tmp_path / "s.json"))
    loop = build(State(), cfg, sleep=lambda _s: None)
    loop.request_stop()

    loop.run_forever()  # must return rather than hang


def test_stop_during_the_sleep_ends_the_loop(tmp_path):
    """The poll sleep is where the loop spends nearly all of its time."""
    cfg = dataclasses.replace(CFG, state_path=str(tmp_path / "s.json"))
    loop = build(State(), cfg)
    slept = []

    def sleeper(seconds):
        slept.append(seconds)
        loop.request_stop()      # as a signal handler would, mid-sleep

    loop._sleep = sleeper
    loop.run_forever()

    assert slept == [cfg.fast_poll_seconds], "exactly one poll, then out"


def test_the_default_sleep_is_interruptible(tmp_path):
    """time.sleep would resume after the handler (PEP 475) and hold the stop.

    The loop must wake the moment the flag is set, not fast_poll_seconds later.
    """
    loop = build(State())
    assert loop._sleep == loop._stop.wait

    loop.request_stop()
    # A real time.sleep(30) here would block the test for 30 seconds.
    assert loop._sleep(30) is True


def test_shutdown_persists_the_tick_in_progress(tmp_path):
    """The point of stopping cleanly: the work already done is on disk."""
    path = tmp_path / "s.json"
    cfg = dataclasses.replace(CFG, state_path=str(path))
    state = State()
    loop = build(state, cfg, sleep=lambda _s: None)
    loop.request_stop()

    loop.run_forever()

    assert path.exists(), "run_forever must save on the way out"


def test_a_stop_mid_tick_does_not_start_another_phase(tmp_path):
    """A stop arriving during tick_fast must not enter the expensive phases.

    tick_verify is 14 exit checks and tick_sweep restarts a container; entering
    either after the stop is what pushes the exit past its grace period.
    """
    cfg = dataclasses.replace(CFG, state_path=str(tmp_path / "s.json"),
                              startup_grace_seconds=0)
    state = State()
    state.lanes[1] = LaneRecord(endpoint="a", exit_ip="203.0.113.1")
    prober = CountingProber()
    verified = []

    def checker(url, host, **kw):
        verified.append(host)
        return ProbeResult(host, "ok", "203.0.113.1", 5.0, 60)

    loop = build(state, cfg, prober=prober, checker=checker,
                 sleep=lambda _s: None)
    # Stop the moment the first phase has run.
    original = loop.tick_fast

    def tick_fast(now):
        original(now)
        loop.request_stop()

    loop.tick_fast = tick_fast
    loop.run_forever()

    assert verified == [], "tick_verify must not run after a stop"
    assert prober.sweeps == 0, "tick_sweep must not run after a stop"


def test_the_loop_still_runs_a_full_tick_when_nothing_stops_it(tmp_path):
    """Guard against the stop checks short-circuiting the normal path."""
    cfg = dataclasses.replace(CFG, state_path=str(tmp_path / "s.json"),
                              startup_grace_seconds=0)
    state = State()
    state.lanes[1] = LaneRecord(endpoint="a", exit_ip="203.0.113.1")
    prober = CountingProber()
    verified = []

    def checker(url, host, **kw):
        verified.append(host)
        return ProbeResult(host, "ok", "203.0.113.1", 5.0, 60)

    loop = build(state, cfg, prober=prober, checker=checker,
                 sleep=lambda _s: loop.request_stop())
    loop.run_forever()

    assert verified == ["a"], "the verify tick must still run normally"
    assert prober.sweeps == 1, "the sweep must still run normally"


# ---- the sweep stops -----------------------------------------------------


class NeverProbes:
    def restart(self, name, timeout=10):
        raise AssertionError("a stopped sweep must not restart a container")

    def wait_running(self, name, timeout, poll=1.0):
        return True


def test_sweep_takes_no_new_host_once_stopping(tmp_path):
    """One probe is a container restart plus up to probe_verify_seconds.

    Sitting through the rest of a batch is exactly the grace-period budget a
    clean shutdown needs.
    """
    cfg = dataclasses.replace(CFG, wg_dir=str(tmp_path))
    prober = Prober(cfg, State(), NeverProbes(), "template",
                    checker=lambda *a, **k: ProbeResult("x", "ok"),
                    resolver=lambda _h: ["203.0.113.1"],
                    should_stop=lambda: True)

    assert prober.sweep(T0, hosts=["a.example", "b.example"]) == []


def test_sweep_is_unaffected_when_not_stopping(tmp_path):
    """The stop check must not change ordinary sweep behaviour."""
    cfg = dataclasses.replace(CFG, wg_dir=str(tmp_path), probe_settle_seconds=0)
    seen = []

    class Docker:
        def restart(self, name, timeout=10):
            pass

        def wait_running(self, name, timeout, poll=1.0):
            return True

    def checker(proxy_url, host, *, host_egress_ip, cfg, session=None, samples=None):
        seen.append(host)
        return ProbeResult(host, "ok", "203.0.113.1", 5.0, 60)

    prober = Prober(cfg, State(), Docker(), "Endpoint = x:51820",
                    checker=checker, sleep=lambda _s: None,
                    resolver=lambda _h: ["203.0.113.1"],
                    should_stop=lambda: False)
    prober.sweep(T0, hosts=["a.example", "b.example"])

    assert seen == ["a.example", "b.example"]


# ---- the handler itself --------------------------------------------------


def test_install_registers_sigterm_and_sigint():
    registered = {}
    stop = threading.Event()

    install_shutdown_handlers(stop, handler=lambda sig, fn: registered.__setitem__(sig, fn))

    assert set(registered) == {signal.SIGTERM, signal.SIGINT}


@pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGINT])
def test_the_handler_sets_the_flag(sig, caplog):
    registered = {}
    stop = threading.Event()
    install_shutdown_handlers(stop, handler=lambda s, fn: registered.__setitem__(s, fn))

    caplog.set_level(logging.INFO, logger="rotator")
    assert not stop.is_set()
    registered[sig](sig, None)

    assert stop.is_set(), "the handler's whole job is to set the flag"
    assert sig.name in caplog.text, "a stop must say why it is stopping"


def test_the_flag_the_handler_sets_is_the_one_the_loop_watches():
    """The wiring bug this guards: two Events, and SIGTERM stops nothing."""
    stop = threading.Event()
    loop = build(State(), stop=stop)
    registered = {}
    install_shutdown_handlers(stop, handler=lambda s, fn: registered.__setitem__(s, fn))

    registered[signal.SIGTERM](signal.SIGTERM, None)

    assert loop._stop.is_set()


def test_a_stop_inside_the_verify_pass_abandons_it(tmp_path):
    """A whole verify pass costs 86s measured -- far past any grace period.

    Refusing to enter the phase is not enough; a stop landing inside it has to
    end it, or the process is SIGKILLed exactly as before.
    """
    cfg = dataclasses.replace(CFG, state_path=str(tmp_path / "s.json"),
                              startup_grace_seconds=0)
    state = State()
    for lane in (1, 2, 3):
        state.lanes[lane] = LaneRecord(endpoint=f"e{lane}", exit_ip=f"203.0.113.{lane}")

    checked = []
    loop = None

    def checker(url, host, **kw):
        checked.append(host)
        loop.request_stop()          # arrives while the pass is running
        return ProbeResult(host, "ok", f"203.0.113.{len(checked)}", 5.0, 60)

    loop = build(state, cfg, checker=checker, sleep=lambda _s: None)
    loop.tick_verify(T0)

    assert checked == ["e1"], "the pass must stop after the lane in flight"


def test_an_abandoned_verify_pass_does_not_judge_duplicates(tmp_path):
    """Half a pass is a partial view: acting on it could move the wrong lane."""
    cfg = dataclasses.replace(CFG, state_path=str(tmp_path / "s.json"),
                              startup_grace_seconds=0)
    state = State()
    for lane in (1, 2):
        state.lanes[lane] = LaneRecord(endpoint=f"e{lane}", exit_ip="203.0.113.9")

    swaps = []

    class RecordingSwapper:
        def swap_lane(self, lane, candidate, reason, now):
            swaps.append((lane, reason))
            return True

    loop = build(state, cfg, sleep=lambda _s: None)
    loop.swapper = RecordingSwapper()
    loop.request_stop()
    loop.tick_verify(T0)

    assert swaps == [], "a stopped pass must not start a swap"
