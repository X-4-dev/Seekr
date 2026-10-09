"""discogspacer (tools/beets-plugs/discogspacer.py): keep beets' Discogs calls inside
Discogs' rate limit instead of hitting it and backing off.

Discogs allows 60 requests per rolling minute per source IP (25 without a token).
Over the limit it answers 429, and discogs_client then sleeps a random 0..2^n seconds
and retries. On the music server (beettiming, 2026-09-26, 2,450 albums) that meant
2,400 429s and 59 minutes of backoff sleep: 30% of the import's wall time, with the
metadata lookup as the bottleneck.

The unit tests drive the pacer with a fake clock. The end-to-end tests run
discogs_client's own fetcher (and its backoff) against a local server that enforces
a rolling-window limit the way Discogs does, with and without the plugin.

Skipped where beets or discogs_client isn't installed. Run under the repo .venv.
"""
import http.server
import importlib.util
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

pytest.importorskip("beets", reason="needs an interpreter that has beets")
fetchers = pytest.importorskip("discogs_client.fetchers")

from requests.structures import CaseInsensitiveDict  # noqa: E402

REPO = Path(__file__).resolve().parent.parent
PLUGIN = REPO / "tools" / "beets-plugs" / "discogspacer.py"


def _load():
    spec = importlib.util.spec_from_file_location("beetsplug.discogspacer", PLUGIN)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def dp():
    return _load()


class FakeClock:
    def __init__(self):
        self.now = 1000.0
        self.slept = []

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.slept.append(seconds)
        self.now += seconds


def _pacer(dp, clock, **kw):
    return dp.Pacer(clock=clock, sleep=clock.sleep, **kw)


def _headers(used=None, limit=None):
    h = CaseInsensitiveDict()
    if used is not None:
        h["X-Discogs-Ratelimit-Used"] = str(used)
    if limit is not None:
        h["X-Discogs-Ratelimit"] = str(limit)
    return h


# --- the pacer -------------------------------------------------------------------

def test_budget_goes_out_without_waiting(dp):
    clock = FakeClock()
    pacer = _pacer(dp, clock, headroom=2)
    for _ in range(58):
        pacer.acquire()
    assert clock.slept == []


def test_request_over_budget_waits_for_the_oldest_to_leave_the_window(dp):
    clock = FakeClock()
    pacer = _pacer(dp, clock, headroom=2)
    start = clock.now
    for _ in range(58):
        pacer.acquire()
        clock.now += 0.1          # 58 requests spread over 5.8s
    pacer.acquire()
    # The 59th may only go once the first is a full window old.
    assert clock.now == pytest.approx(start + dp.WINDOW)


def test_window_runs_from_when_the_response_came_back(dp):
    """Discogs counts a request when it arrives, some unknown time after it was sent.
    The response can only come back after that, so its time is the safe one to count
    the minute from; a slow first request (connection setup) must not let the
    request a minute later in early."""
    clock = FakeClock()
    pacer = _pacer(dp, clock, headroom=2)
    sent = pacer.acquire()
    clock.now += 3.0                  # a slow request
    pacer.settle(sent)
    back = clock.now
    for _ in range(57):
        pacer.settle(pacer.acquire())
    pacer.acquire()
    assert clock.now == pytest.approx(back + dp.WINDOW)


def test_a_wait_behind_an_in_flight_request_counts_from_its_response(dp):
    """Another thread's request is still in flight when this one has to wait, so its
    stamp is the send time. If it comes back during the wait, the minute runs from
    then: waking at send + a minute would let this request in early, the same 429
    a send-time window drew for a slow request."""
    clock = FakeClock()
    pacer = _pacer(dp, clock, headroom=0, limit=1)
    in_flight = pacer.acquire()            # sent at 1000, not back yet
    sleep = clock.sleep

    def response_arrives_during_the_wait(seconds):
        clock.sleep = sleep
        clock.now += 5.0
        pacer.settle(in_flight)            # back at 1005
        sleep(seconds - 5.0)

    clock.sleep = response_arrives_during_the_wait
    pacer._sleep = lambda s: clock.sleep(s)
    pacer.acquire()
    assert clock.now == pytest.approx(1005.0 + dp.WINDOW)


def test_steady_state_never_exceeds_budget_in_any_window(dp):
    clock = FakeClock()
    pacer = _pacer(dp, clock, headroom=2)
    sent = []
    for _ in range(500):
        pacer.acquire()
        sent.append(clock.now)
        clock.now += 0.05         # the caller is faster than the limit allows
    for i, t in enumerate(sent):
        in_window = sum(1 for s in sent[: i + 1] if s > t - dp.WINDOW)
        assert in_window <= 58
    # ...and it is not over-throttled: ~58 per minute.
    minutes = (sent[-1] - sent[0]) / dp.WINDOW
    assert 500 / minutes > 55


def test_quiet_period_restores_the_full_burst(dp):
    clock = FakeClock()
    pacer = _pacer(dp, clock, headroom=2)
    for _ in range(58):
        pacer.acquire()
    clock.now += dp.WINDOW + 1
    clock.slept.clear()
    for _ in range(58):
        pacer.acquire()
    assert clock.slept == []


def test_server_count_above_ours_is_respected(dp):
    """Requests we didn't send (a beet run that just ended, another process on the
    same IP) are in Discogs' count; the pacer adopts the higher figure."""
    clock = FakeClock()
    pacer = _pacer(dp, clock, headroom=2)
    pacer.acquire()
    pacer.observe(_headers(used=50, limit=60))
    for _ in range(8):             # 50 + 8 = 58: still inside the budget
        pacer.acquire()
    assert clock.slept == []
    pacer.acquire()
    assert clock.slept


def test_server_count_below_ours_does_not_loosen_the_pacer(dp):
    clock = FakeClock()
    pacer = _pacer(dp, clock, headroom=2)
    for _ in range(58):
        pacer.acquire()
    pacer.observe(_headers(used=3, limit=60))
    pacer.acquire()
    assert clock.slept


def test_advertised_limit_sets_the_budget(dp):
    """Without a token Discogs allows 25 a minute, and says so in a header."""
    clock = FakeClock()
    pacer = _pacer(dp, clock, headroom=2)
    pacer.acquire()
    pacer.observe(_headers(used=1, limit=25))
    for _ in range(22):
        pacer.acquire()
    assert clock.slept == []
    pacer.acquire()
    assert clock.slept


def test_unparseable_headers_are_ignored(dp):
    clock = FakeClock()
    pacer = _pacer(dp, clock, headroom=2)
    h = CaseInsensitiveDict({"X-Discogs-Ratelimit-Used": "lots", "X-Discogs-Ratelimit": ""})
    pacer.observe(h)
    pacer.observe(CaseInsensitiveDict())
    for _ in range(58):
        pacer.acquire()
    assert clock.slept == []


def test_concurrent_callers_share_one_budget(dp, monkeypatch):
    """beets runs the metadata sources on a thread pool; a slot is checked and taken
    under one lock, so threads can't both take the last one."""
    monkeypatch.setattr(dp, "WINDOW", 0.6)
    pacer = dp.Pacer(headroom=0, limit=5)
    sent = []
    lock = threading.Lock()

    def worker():
        for _ in range(5):
            pacer.acquire()
            with lock:
                sent.append(time.monotonic())

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    sent.sort()
    assert len(sent) == 20
    for i, t in enumerate(sent):
        assert sum(1 for s in sent[: i + 1] if s > t - dp.WINDOW + 0.02) <= 5


# --- against a server that limits like Discogs -------------------------------------

class _Limiter(http.server.BaseHTTPRequestHandler):
    limit = 5
    window = 0.6
    arrivals = []
    statuses = []
    lock = threading.Lock()
    first_delay = 0.0

    def do_GET(self):
        with self.lock:
            delay, _Limiter.first_delay = _Limiter.first_delay, 0.0
        # Counted late: as a slow first request (connection setup) reaches Discogs.
        time.sleep(delay)
        now = time.monotonic()
        with self.lock:
            recent = [t for t in self.arrivals if t > now - self.window]
            if len(recent) >= self.limit:
                status = 429
            else:
                status = 200
                self.arrivals.append(now)
                recent.append(now)
            self.statuses.append(status)
            used = len(recent)
        body = b'{"id": 1}' if status == 200 else b'{"message": "You are making requests too quickly."}'
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Discogs-Ratelimit", str(self.limit))
        self.send_header("X-Discogs-Ratelimit-Used", str(used))
        self.send_header("X-Discogs-Ratelimit-Remaining", str(max(0, self.limit - used)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


@pytest.fixture
def server():
    _Limiter.arrivals = []
    _Limiter.statuses = []
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Limiter)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()
    srv.server_close()


@pytest.fixture
def restore_request(monkeypatch):
    monkeypatch.setattr(fetchers, "request", fetchers.request)


def _run(url, n):
    fetcher = fetchers.UserTokenRequestsFetcher("token")
    for i in range(n):
        content, status = fetcher.fetch(None, "GET", f"{url}/releases/{i}")
        assert status == 200


def test_without_the_plugin_the_limit_is_hit(server, restore_request):
    """Control: discogs_client alone runs into the limit and backs off."""
    _run(server, 12)
    assert 429 in _Limiter.statuses


def test_plugin_keeps_discogs_client_under_the_limit(server, restore_request, dp, monkeypatch):
    monkeypatch.setattr(dp, "WINDOW", _Limiter.window)
    monkeypatch.setattr(_Limiter, "first_delay", 0.25)
    dp.install(headroom=0)
    _run(server, 12)
    assert _Limiter.statuses.count(200) == 12
    assert 429 not in _Limiter.statuses


def test_install_is_idempotent(restore_request, dp):
    dp.install(headroom=2)
    first = fetchers.request
    dp.install(headroom=2)
    assert fetchers.request is first


def test_beets_loads_it_from_a_pluginpath(tmp_path):
    """As deployed: the file in a `pluginpath` directory, its name in `plugins:`."""
    config = tmp_path / "config.yaml"
    config.write_text(
        f"library: {json.dumps(str(tmp_path / 'library.db'))}\n"
        f"directory: {json.dumps(str(tmp_path / 'music'))}\n"
        f"pluginpath: [{json.dumps(str(PLUGIN.parent))}]\n"
        "plugins: discogspacer\n",
        encoding="utf-8",
    )
    env = {**os.environ, "BEETSDIR": str(tmp_path), "PYTHONIOENCODING": "utf-8"}
    out = subprocess.run(
        [sys.executable, "-B", "-m", "beets", "-c", str(config), "version"],
        capture_output=True, text=True, env=env, timeout=120,
    )
    assert out.returncode == 0, out.stderr
    assert "discogspacer" in out.stdout
    assert "not pacing" not in out.stderr + out.stdout


def test_beets_plugin_installs_the_pacer(restore_request, dp):
    from beets import config

    assert dp.installed_pacer() is None
    config["discogspacer"].set({"headroom": 3})
    try:
        dp.DiscogsPacer()
        assert dp.installed_pacer().headroom == 3
    finally:
        config["discogspacer"].set({})


# --- lanes over the proxy rotator --------------------------------------------------


class _Resp:
    def __init__(self, status=200, headers=None):
        self.status_code = status
        self.headers = CaseInsensitiveDict(headers or {})


def _pool(dp, clock, n, limit=3):
    lanes = [dp.Lane(f"l{i}", None, dp.Pacer(headroom=0, limit=limit, clock=clock,
                                             sleep=clock.sleep))
             for i in range(n)]
    return dp.LanePool(lanes, clock=clock, sleep=clock.sleep)


def test_lanes_add_up_their_budgets(dp):
    clock = FakeClock()
    pool = _pool(dp, clock, n=2, limit=3)
    used = []
    for _ in range(6):
        lane, slot = pool.borrow()
        used.append(lane.name)
        pool.give_back(lane, slot, _Resp())
    assert clock.slept == []                     # 2 lanes x 3: no waiting
    assert sorted(used) == ["l0"] * 3 + ["l1"] * 3
    lane, slot = pool.borrow()                   # the 7th waits for a window
    assert clock.slept and abs(sum(clock.slept) - dp.WINDOW) < 1e-6
    pool.give_back(lane, slot, _Resp())


def test_a_borrowed_lane_is_not_lent_twice(dp):
    clock = FakeClock()
    pool = _pool(dp, clock, n=2, limit=10)
    first, s1 = pool.borrow()
    second, s2 = pool.borrow()
    assert first is not second
    pool.give_back(first, s1)
    pool.give_back(second, s2)


def test_all_lanes_busy_waits_for_one_back(dp):
    pool = dp.LanePool([dp.Lane("only", None, dp.Pacer(headroom=0, limit=100))])
    lane, slot = pool.borrow()
    got = []
    t = threading.Thread(target=lambda: got.append(pool.borrow()))
    t.start()
    time.sleep(0.2)
    assert not got                               # still waiting
    pool.give_back(lane, slot, _Resp())
    t.join(timeout=5)
    assert got and got[0][0] is lane


def test_ip_and_user_agent_429_parks_every_lane(dp):
    clock = FakeClock()
    pool = _pool(dp, clock, n=3, limit=60)
    lane, slot = pool.borrow()
    # Discogs' second limiter: Retry-After, no ratelimit headers.
    pool.give_back(lane, slot, _Resp(429, {"Retry-After": "392"}))
    lane, slot = pool.borrow()
    assert sum(clock.slept) == pytest.approx(392)
    pool.give_back(lane, slot, _Resp())


def test_a_per_ip_429_fills_that_lane_only(dp):
    clock = FakeClock()
    pool = _pool(dp, clock, n=2, limit=5)
    lane, slot = pool.borrow()
    pool.give_back(lane, slot, _Resp(429, {"X-Discogs-Ratelimit": "5",
                                           "X-Discogs-Ratelimit-Used": "5",
                                           "Retry-After": "60"}))
    assert pool.parked_until == 0.0
    other, slot = pool.borrow()
    assert other is not lane and clock.slept == []
    pool.give_back(other, slot, _Resp())


@pytest.mark.parametrize("value, expected", [
    (None, 60.0), ("abc", 60.0), ("0", 1.0), ("392", 392.0), ("100000", 900.0),
])
def test_retry_after_is_bounded(dp, value, expected):
    headers = CaseInsensitiveDict({"Retry-After": value} if value is not None else {})
    assert dp._retry_after(headers) == expected


class _Exits(http.server.BaseHTTPRequestHandler):
    """Discogs behind a sticky rotator, in one: requests arrive as a proxy gets
    them (absolute URL), and each client connection is its own exit IP with its
    own rolling budget."""
    protocol_version = "HTTP/1.1"
    limit = 4
    window = 0.6
    log = []
    arrivals = {}
    lock = threading.Lock()

    def do_GET(self):
        exit_ip = self.client_address
        now = time.monotonic()
        with self.lock:
            recent = [t for t in self.arrivals.get(exit_ip, []) if t > now - self.window]
            status = 429 if len(recent) >= self.limit else 200
            if status == 200:
                recent.append(now)
            self.arrivals[exit_ip] = recent
            self.log.append((exit_ip, status, self.path, self.headers.get("User-Agent")))
        body = b'{"id": 1}'
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Discogs-Ratelimit", str(self.limit))
        self.send_header("X-Discogs-Ratelimit-Used", str(len(recent)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


@pytest.fixture
def exits():
    _Exits.log = []
    _Exits.arrivals = {}
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Exits)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()
    srv.server_close()


def test_lanes_spread_discogs_client_over_the_exits(exits, restore_request, dp, monkeypatch):
    monkeypatch.setattr(dp, "WINDOW", _Exits.window)
    pool = dp.install_lanes(exits, lanes=3, direct=False, headroom=0,
                            user_agent="seekr-beets-test/1.0")
    for lane in pool.lanes:
        lane.pacer.limit = _Exits.limit
    t0 = time.monotonic()
    # 12 = 3 exits x 4: inside one window, with no 429 and no waiting.
    _run("http://discogs.invalid", 12)
    assert time.monotonic() - t0 < _Exits.window
    assert [s for _, s, _, _ in _Exits.log] == [200] * 12
    # One kept-alive connection (one exit) per lane, each used to its budget.
    per_exit = {}
    for exit_ip, _s, path, _ua in _Exits.log:
        per_exit[exit_ip] = per_exit.get(exit_ip, 0) + 1
        assert path.startswith("http://discogs.invalid/releases/")   # via the proxy
    assert sorted(per_exit.values()) == [4, 4, 4]
    assert {ua for *_, ua in _Exits.log} == {"seekr-beets-test/1.0"}
    assert dp.installed_pool() is pool and dp.install_lanes(exits, 5) is pool


def test_beets_plugin_installs_lanes_when_a_proxy_is_set(restore_request, dp):
    from beets import config

    config["discogspacer"].set({"proxy": "http://127.0.0.1:9", "lanes": 2,
                                "direct_lane": True})
    try:
        dp.DiscogsPacer()
        pool = dp.installed_pool()
        assert [lane.name for lane in pool.lanes] == ["direct", "proxy-1", "proxy-2"]
        assert pool.lanes[0].session.proxies == {}
        assert pool.lanes[1].session.proxies["https"] == "http://127.0.0.1:9"
        assert dp.installed_pacer() is None
    finally:
        config["discogspacer"].set({})


def test_no_lanes_at_all_falls_back_to_pacing_one_ip(restore_request, dp):
    from beets import config

    config["discogspacer"].set({"proxy": "http://127.0.0.1:9", "lanes": 0,
                                "direct_lane": False})
    try:
        dp.DiscogsPacer()
        assert dp.installed_pool() is None and dp.installed_pacer() is not None
    finally:
        config["discogspacer"].set({})


def test_a_benched_lane_is_lent_only_when_nothing_else_is_left(dp):
    clock = FakeClock()
    pool = _pool(dp, clock, n=2, limit=60)
    pool.bench(pool.lanes[0], 60)
    for _ in range(3):
        lane, slot = pool.borrow()
        assert lane is pool.lanes[1]
        pool.give_back(lane, slot, _Resp())
    # Avoiding the healthy one leaves only the benched lane: it is lent.
    lane, slot = pool.borrow(avoid=[pool.lanes[1]])
    assert lane is pool.lanes[0]
    pool.give_back(lane, slot, _Resp())
    clock.now += 61                               # the bench is over
    lane, slot = pool.borrow()
    assert lane is pool.lanes[0]
    pool.give_back(lane, slot, _Resp())


def test_a_dead_proxy_falls_back_to_a_working_lane(exits, restore_request, dp, monkeypatch):
    # The rotator down: its lanes can't connect. Every request must still be
    # answered (by the direct lane), not lost as a missing candidate.
    monkeypatch.setattr(dp, "WINDOW", _Exits.window)
    pool = dp.install_lanes("http://127.0.0.1:9", lanes=2, direct=True, headroom=0)
    for lane in pool.lanes:
        lane.pacer.limit = _Exits.limit
    _run(exits, 8)                                # 2 windows' worth on one IP
    assert [s for _, s, _, _ in _Exits.log] == [200] * 8
    dead = [lane for lane in pool.lanes if lane.name != "direct"]
    # (A refused connect takes ~2s on Windows, so the direct lane may refill
    # before the second dead lane is ever tried.)
    assert any(lane.benched_until > 0 for lane in dead)
    assert not any(lane.busy for lane in pool.lanes)


def test_a_request_that_may_have_reached_discogs_is_not_resent(dp):
    import requests
    from urllib3.exceptions import NewConnectionError, ProtocolError

    assert dp._never_sent(requests.exceptions.ProxyError("proxy down"))
    assert dp._never_sent(requests.exceptions.ConnectTimeout("no handshake"))
    refused = requests.exceptions.ConnectionError(
        type("E", (), {"reason": NewConnectionError(None, "refused")})())
    assert dp._never_sent(refused)
    assert not dp._never_sent(requests.exceptions.ReadTimeout("sent, no answer"))
    assert not dp._never_sent(requests.exceptions.ConnectionError(
        ProtocolError("connection reset mid-response")))


def test_a_shorter_retry_after_never_cuts_a_park_short(dp):
    clock = FakeClock()
    pool = _pool(dp, clock, n=1, limit=60)
    pool.park(300)
    pool.park(10)
    assert pool.parked_until == clock.now + 300


def test_an_environment_proxy_does_not_take_the_lanes_over(exits, restore_request, dp,
                                                           monkeypatch):
    # Review finding: requests ranks HTTP(S)_PROXY above session.proxies, so a
    # proxy in beets' environment would carry every lane through one IP.
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9")
    monkeypatch.setenv("http_proxy", "http://127.0.0.1:9")
    monkeypatch.setattr(dp, "WINDOW", _Exits.window)
    pool = dp.install_lanes(exits, lanes=2, direct=False, headroom=0)
    for lane in pool.lanes:
        lane.pacer.limit = _Exits.limit
    _run("http://discogs.invalid", 4)
    assert [s for _, s, _, _ in _Exits.log] == [200] * 4
    assert not any(lane.benched_until for lane in pool.lanes)
