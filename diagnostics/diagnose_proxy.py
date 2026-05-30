"""
diagnose_proxy.py — Phase 0 diagnostic for the session-reuse plan.

Verifies how the outbound proxy behaves with persistent (keep-alive)
connections BEFORE any app code is changed, so the proxy can be tuned
against real measurements. Targets the connection-bound stickiness model:
one live TCP connection holds one exit IP until an idle timeout or an RST
tears it down; a fresh connection draws a fresh IP.

Subcommands:

  sticky
      One session, N sequential requests on (ideally) one kept-alive
      connection. Confirms the exit IP stays pinned and that only ONE
      physical connection was opened — i.e. the proxy honours keep-alive
      rather than forcing a close per request.

  rotate
      M *fresh* sessions, one request each. Shows how many distinct exit
      IPs new connections cycle through (compare against PROXY_IP_COUNT).

  concurrent
      N sessions opened simultaneously (barrier-synchronised), each holding
      its own connection. Measures how many distinct exit IPs are reachable
      AT THE SAME TIME — the per-lane model in Phase 2 depends on this.

  idle
      Hold one connection, idle for a ladder of durations, then reuse it.
      Reveals the proxy's idle timeout (largest idle that survives vs.
      smallest that drops) and whether teardown is graceful (transparent
      reconnect) or an RST (surfaced as an error).

  all
      Runs sticky + rotate + concurrent (not idle — it's slow; run it
      separately to map the timeout).

Config: PROXY_URL (or --proxy) is required — the whole point is to exercise
the proxy. PROXY_IP_COUNT (env) seeds the default counts for rotate/
concurrent. The echo endpoint defaults to api.ipify.org and is overridable
with --echo-url; point it at any host you trust to report the caller's IP.

NOTE: the exit IP is observed via the echo host's own connection. Under a
forward CONNECT proxy the backend/IP is assigned per connection independent
of destination, so this faithfully reflects what a Discogs/MB/Deezer
connection would get — UNLESS your proxy routes by destination host. If in
doubt, re-run with --echo-url pointing at a host on the same routing path.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Optional

import requests
import urllib3.connectionpool as _cp
from requests.adapters import HTTPAdapter


# ---------------------------------------------------------------------------
# Connection instrumentation
# ---------------------------------------------------------------------------
#
# IP-watching alone cannot tell reuse from reconnect: a torn-down connection
# may be reassigned the SAME backend IP, and a kept-alive connection always
# keeps its IP. To distinguish them we count physical connection creations by
# wrapping the pool's _new_conn factory — it fires once per new TCP/TLS
# connection (including each CONNECT tunnel through the proxy). A request that
# reuses a pooled connection opens zero new ones.


class _ConnTracker:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.count = 0
        self.events: list[tuple[float, str]] = []  # (monotonic_ts, host)
        self._origs: dict[type, object] = {}

    def install(self) -> None:
        """Monkeypatch _new_conn on the pool classes (idempotent)."""
        if self._origs:
            return
        # HTTPSConnectionPool inherits _new_conn from HTTPConnectionPool in
        # urllib3 2.x, but patch any class that defines its own copy too, so
        # this keeps working if that ever changes.
        classes = [_cp.HTTPConnectionPool]
        if "_new_conn" in _cp.HTTPSConnectionPool.__dict__:
            classes.append(_cp.HTTPSConnectionPool)
        tracker = self
        for cls in classes:
            orig = cls._new_conn
            tracker._origs[cls] = orig

            def _new_conn(self_pool, _orig=orig):  # noqa: ANN001
                with tracker._lock:
                    tracker.count += 1
                    tracker.events.append(
                        (time.monotonic(), getattr(self_pool, "host", "?"))
                    )
                return _orig(self_pool)

            cls._new_conn = _new_conn

    def reset(self) -> None:
        with self._lock:
            self.count = 0
            self.events.clear()


_TRACKER = _ConnTracker()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _resolve_proxy(args: argparse.Namespace) -> str:
    proxy = (getattr(args, "proxy", None) or os.environ.get("PROXY_URL") or "").strip()
    if not proxy:
        print(
            "error: no proxy configured. Set PROXY_URL or pass --proxy "
            "http://[user:pass@]host:port",
            file=sys.stderr,
        )
        sys.exit(2)
    return proxy


def _mask_proxy(url: str) -> str:
    """Hide credentials in a proxy URL so output is safe to paste."""
    if "@" not in url:
        return url
    scheme, _, rest = url.partition("://")
    creds, _, hostpart = rest.rpartition("@")
    if not scheme or not hostpart:
        return url
    user = creds.split(":", 1)[0] if creds else ""
    return f"{scheme}://{user}:***@{hostpart}" if user else f"{scheme}://***@{hostpart}"


def _ip_count_default(fallback: int) -> int:
    raw = os.environ.get("PROXY_IP_COUNT", "").strip()
    if raw:
        try:
            return max(1, int(raw))
        except ValueError:
            pass
    return fallback


def _make_session(proxy: str, *, pool_size: int = 1, retries: int = 0) -> requests.Session:
    """A session wired like the app's, but with retries OFF by default so the
    raw proxy behaviour (RST/close) is visible rather than masked. pool_size=1
    means a single session pins to a single connection → a single exit IP."""
    s = requests.Session()
    adapter = HTTPAdapter(
        max_retries=retries,
        pool_connections=pool_size,
        pool_maxsize=pool_size,
    )
    s.mount("http://", adapter)
    s.mount("https://", adapter)
    s.proxies = {"http": proxy, "https": proxy}
    s.headers["User-Agent"] = os.environ.get("USER_AGENT", "seekr-proxy-diag/1.0")
    s.headers["Accept"] = "application/json, text/plain, */*"
    return s


def _parse_ip(text: str) -> Optional[str]:
    text = (text or "").strip()
    if not text:
        return None
    # JSON shapes: ipify {"ip":...}, httpbin {"origin":...}, ip-api {"query":...}
    try:
        data = json.loads(text)
        if isinstance(data, str):
            return data.strip()
        if isinstance(data, dict):
            for k in ("ip", "origin", "address", "query", "ip_addr"):
                if data.get(k):
                    return str(data[k]).strip()
    except (ValueError, TypeError):
        pass
    # Plain text: first non-empty line (e.g. ifconfig.me/ip, checkip.aws).
    return text.splitlines()[0].strip()


def _timed_fetch(
    session: requests.Session, url: str, timeout: tuple[float, float]
) -> tuple[Optional[str], Optional[str], int, float]:
    """Return (ip, error, new_connections_opened, elapsed_seconds)."""
    before = _TRACKER.count
    t0 = time.monotonic()
    try:
        resp = session.get(url, timeout=timeout)
        elapsed = time.monotonic() - t0
        if resp.status_code == 200:
            ip, err = _parse_ip(resp.text), None
        else:
            ip, err = None, f"HTTP {resp.status_code}"
    except Exception as exc:  # noqa: BLE001 — surface every transport failure
        elapsed = time.monotonic() - t0
        ip, err = None, f"{type(exc).__name__}: {exc}"
    opened = _TRACKER.count - before
    return ip, err, opened, elapsed


def _banner(title: str, proxy: str, echo_url: str) -> None:
    print("=" * 72)
    print(title)
    print(f"  proxy    = {_mask_proxy(proxy)}")
    print(f"  echo-url = {echo_url}")
    print("=" * 72)


# ---------------------------------------------------------------------------
# sticky
# ---------------------------------------------------------------------------


def cmd_sticky(args: argparse.Namespace) -> int:
    proxy = _resolve_proxy(args)
    timeout = (10, args.timeout)
    n = max(2, args.count or 10)

    _banner(f"sticky: {n} sequential requests on one session", proxy, args.echo_url)

    _TRACKER.reset()
    session = _make_session(proxy, pool_size=1, retries=args.retries)
    ips: list[str] = []
    latencies: list[float] = []
    errors = 0
    try:
        for i in range(1, n + 1):
            ip, err, opened, elapsed = _timed_fetch(session, args.echo_url, timeout)
            latencies.append(elapsed)
            tag = "NEW CONN" if opened else "reused  "
            if err:
                errors += 1
                print(f"  [{i:>2}] {tag}  {elapsed*1000:7.0f}ms  ERROR  {err}")
            else:
                ips.append(ip or "?")
                print(f"  [{i:>2}] {tag}  {elapsed*1000:7.0f}ms  ip={ip}")
            if args.delay:
                time.sleep(args.delay)
    finally:
        session.close()

    distinct = sorted(set(ips))
    new_conns = _TRACKER.count
    print("\n  ---- summary ----")
    print(f"  requests:          {n}  ({errors} error(s))")
    print(f"  new connections:   {new_conns}")
    print(f"  distinct exit IPs: {len(distinct)}  {distinct}")
    if latencies:
        first = latencies[0] * 1000
        rest = latencies[1:] or latencies
        med = sorted(rest)[len(rest) // 2] * 1000
        print(f"  latency:           first={first:.0f}ms  median(rest)={med:.0f}ms")

    print("\n  ---- verdict ----")
    if new_conns <= 1 and len(distinct) == 1 and errors == 0:
        print("  PASS: connection reused across all requests and the exit IP")
        print("        stayed pinned — connection-bound stickiness is working.")
        if latencies and latencies[0] > 1.5 * (sorted(latencies[1:])[len(latencies[1:]) // 2] if len(latencies) > 1 else latencies[0]):
            print("        First request paid the handshake; the rest were faster —")
            print("        that latency gap is the throughput you'll bank in Phase 2.")
    elif new_conns >= n - 1 and errors == 0:
        print("  FAIL: a new connection was opened for (nearly) every request.")
        print("        The proxy is still closing connections per request — keep-")
        print("        alive is not being honoured yet. This is the per-request")
        print("        rotation mode; persistence is not enabled on the proxy.")
    elif len(distinct) > 1:
        print("  WARN: the exit IP changed mid-session. Either a connection was")
        print("        torn down and re-opened (see 'new connections' > 1), or the")
        print("        echo host sits behind its own load balancer. Re-run with a")
        print("        different --echo-url to rule the latter out.")
    else:
        print("  MIXED: see counts above — partial reuse / intermittent teardown.")
    return 0


# ---------------------------------------------------------------------------
# rotate
# ---------------------------------------------------------------------------


def cmd_rotate(args: argparse.Namespace) -> int:
    proxy = _resolve_proxy(args)
    timeout = (10, args.timeout)
    m = args.count or _ip_count_default(8)

    _banner(f"rotate: {m} fresh sessions, one request each", proxy, args.echo_url)

    seen: list[str] = []
    for i in range(1, m + 1):
        _TRACKER.reset()
        session = _make_session(proxy, pool_size=1, retries=args.retries)
        try:
            ip, err, opened, elapsed = _timed_fetch(session, args.echo_url, timeout)
        finally:
            session.close()
        if err:
            print(f"  [{i:>2}] {elapsed*1000:7.0f}ms  ERROR  {err}")
        else:
            seen.append(ip or "?")
            print(f"  [{i:>2}] {elapsed*1000:7.0f}ms  ip={ip}")

    distinct = sorted(set(seen))
    print("\n  ---- summary ----")
    print(f"  fresh connections opened: {m}")
    print(f"  distinct exit IPs:        {len(distinct)}")
    for ip in distinct:
        print(f"    {ip}  (x{seen.count(ip)})")
    ipc = _ip_count_default(0)
    print("\n  ---- verdict ----")
    print(f"  New connections cycled through {len(distinct)} distinct exit IP(s).")
    if ipc:
        print(f"  PROXY_IP_COUNT is set to {ipc}.")
        if len(distinct) < ipc:
            print("  NOTE: fewer IPs than configured — sequential connections may not")
            print("        exercise the whole pool (HAProxy may favour one backend when")
            print("        only one connection is live). Use 'concurrent' for the true")
            print("        simultaneous-diversity measurement.")
    return 0


# ---------------------------------------------------------------------------
# concurrent
# ---------------------------------------------------------------------------


def cmd_concurrent(args: argparse.Namespace) -> int:
    proxy = _resolve_proxy(args)
    timeout = (10, args.timeout)
    n = args.count or _ip_count_default(6)

    _banner(f"concurrent: {n} simultaneous sessions", proxy, args.echo_url)

    _TRACKER.reset()
    barrier = threading.Barrier(n)
    results: list[tuple[int, Optional[str], Optional[str]]] = []
    results_lock = threading.Lock()

    def worker(idx: int) -> None:
        session = _make_session(proxy, pool_size=1, retries=args.retries)
        try:
            # Align connection-open across all workers so HAProxy sees N live
            # connections at once and must spread them across backends.
            try:
                barrier.wait(timeout=30)
            except threading.BrokenBarrierError:
                pass
            ip, err, _opened, _elapsed = _timed_fetch(session, args.echo_url, timeout)
        finally:
            session.close()
        with results_lock:
            results.append((idx, ip, err))

    with ThreadPoolExecutor(max_workers=n, thread_name_prefix="diag") as ex:
        list(ex.map(worker, range(n)))

    results.sort()
    for idx, ip, err in results:
        if err:
            print(f"  [{idx:>2}] ERROR  {err}")
        else:
            print(f"  [{idx:>2}] ip={ip}")

    ips = [ip for _, ip, err in results if not err and ip]
    distinct = sorted(set(ips))
    print("\n  ---- summary ----")
    print(f"  sessions:                 {n}")
    print(f"  total connections opened: {_TRACKER.count}")
    print(f"  distinct exit IPs:        {len(distinct)}")
    for ip in distinct:
        print(f"    {ip}  (x{ips.count(ip)})")

    print("\n  ---- verdict ----")
    if len(distinct) >= n:
        print(f"  PASS: {n} simultaneous connections each got a distinct exit IP.")
        print("        The per-lane model can run one pinned IP per lane.")
    elif len(distinct) <= 1:
        print("  FAIL: all concurrent connections shared one exit IP — the proxy is")
        print("        not spreading simultaneous connections across the pool. Phase 2")
        print("        would funnel every lane onto one IP. Check the HAProxy balance")
        print("        algorithm (want round-robin / leastconn across backends).")
    else:
        print(f"  PARTIAL: {len(distinct)} distinct IP(s) for {n} connections. The")
        print("           usable concurrent IP count caps your effective lane count;")
        print("           size PROXY_IP_COUNT / workers to this number, not higher.")
    return 0


# ---------------------------------------------------------------------------
# idle
# ---------------------------------------------------------------------------


def _parse_steps(raw: str) -> list[int]:
    steps = []
    for tok in raw.split(","):
        tok = tok.strip()
        if not tok:
            continue
        steps.append(int(tok))
    if not steps:
        raise ValueError("no idle steps parsed")
    return steps


def _teardown_kind(err: str) -> str:
    """Classify how an idle connection died. A graceful close (FIN) is the
    benign case — with retries ON the app reconnects transparently on a fresh
    IP. An RST is abrupt and may surface mid-flight even with retries."""
    low = err.lower()
    if "remotedisconnected" in low or "without response" in low or "aborted" in low:
        return "graceful close (FIN) — retried transparently when retries are on"
    if "reset" in low or "rst" in low or "connectionreseterror" in low:
        return "RST teardown (abrupt)"
    return "teardown"


def cmd_idle(args: argparse.Namespace) -> int:
    proxy = _resolve_proxy(args)
    timeout = (10, args.timeout)
    try:
        steps = _parse_steps(args.idle_steps)
    except ValueError as exc:
        print(f"error: bad --idle-steps {args.idle_steps!r}: {exc}", file=sys.stderr)
        return 2

    total = sum(steps)
    _banner(f"idle: probe survival across {steps} (~{total}s total)", proxy, args.echo_url)

    _TRACKER.reset()
    session = _make_session(proxy, pool_size=1, retries=args.retries)
    survived: list[int] = []
    dropped: list[int] = []
    try:
        # Warm the connection so a known IP/connection is in the pool.
        ip0, err0, _opened0, _el0 = _timed_fetch(session, args.echo_url, timeout)
        if err0:
            print(f"  warm-up FAILED: {err0}")
            return 1
        print(f"  warm-up: ip={ip0}")
        prev_ip = ip0

        for d in steps:
            base = _TRACKER.count
            print(f"  idling {d}s ...", flush=True)
            time.sleep(d)
            ip, err, opened, elapsed = _timed_fetch(session, args.echo_url, timeout)
            if err:
                # The connection died during idle. Distinguish a graceful
                # close (benign — retries reconnect transparently) from an RST.
                dropped.append(d)
                print(f"    after {d:>4}s: dropped — {_teardown_kind(err)}")
                print(f"             ({err})")
            elif opened > 0:
                dropped.append(d)
                changed = "" if ip == prev_ip else f"  (IP changed {prev_ip} -> {ip})"
                print(f"    after {d:>4}s: reconnected ({elapsed*1000:.0f}ms){changed}")
                prev_ip = ip
            else:
                survived.append(d)
                print(f"    after {d:>4}s: SURVIVED (reused, {elapsed*1000:.0f}ms, ip={ip})")
    finally:
        session.close()

    print("\n  ---- summary ----")
    print(f"  survived idle: {survived or '(none)'}")
    print(f"  dropped after: {dropped or '(none)'}")
    print("\n  ---- verdict ----")
    if survived and dropped:
        print(f"  Idle timeout is between {max(survived)}s (survived) and "
              f"{min(dropped)}s (dropped).")
        print(f"  Set the proxy idle timeout comfortably above your slowest per-IP")
        print(f"  request gap so warm connections aren't culled between requests.")
    elif survived and not dropped:
        print(f"  Connection survived every tested idle (up to {max(survived)}s).")
        print(f"  Extend --idle-steps to find the upper bound if you need it.")
    elif dropped and not survived:
        print(f"  Connection dropped even after the shortest idle ({min(dropped)}s).")
        print(f"  The idle timeout is very low (or keep-alive isn't honoured at all).")
    else:
        print("  No conclusive data — check the errors above.")
    return 0


# ---------------------------------------------------------------------------
# all
# ---------------------------------------------------------------------------


def cmd_all(args: argparse.Namespace) -> int:
    rc = 0
    rc |= cmd_sticky(args)
    print()
    rc |= cmd_rotate(args)
    print()
    rc |= cmd_concurrent(args)
    print("\n(skipped 'idle' — run it separately to map the idle timeout:")
    print(" python diagnose_proxy.py idle --idle-steps 10,30,60,120,300)")
    return rc


# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------


def _add_common(sp: argparse.ArgumentParser) -> None:
    sp.add_argument("--proxy", default=None, help="override PROXY_URL")
    sp.add_argument(
        "--echo-url", default="https://api.ipify.org?format=json",
        help="endpoint that echoes the caller's IP (default: api.ipify.org)",
    )
    sp.add_argument("--timeout", type=float, default=30, help="read timeout (s)")
    sp.add_argument(
        "--retries", type=int, default=0,
        help="urllib3 retries (default 0, so raw proxy behaviour is visible)",
    )


def main(argv: Optional[list[str]] = None) -> int:
    _TRACKER.install()
    p = argparse.ArgumentParser(description=__doc__.splitlines()[1] if __doc__ else "")
    sub = p.add_subparsers(dest="cmd", required=True)

    ps = sub.add_parser("sticky", help="one session, N requests — is the connection reused?")
    _add_common(ps)
    ps.add_argument("-n", "--count", type=int, default=10, help="requests (default 10)")
    ps.add_argument("--delay", type=float, default=0.0, help="sleep between requests (s)")

    pr = sub.add_parser("rotate", help="M fresh sessions — how many distinct exit IPs?")
    _add_common(pr)
    pr.add_argument("-n", "--count", type=int, default=0,
                    help="connections (default: PROXY_IP_COUNT or 8)")

    pc = sub.add_parser("concurrent", help="N simultaneous sessions — distinct IPs at once?")
    _add_common(pc)
    pc.add_argument("-n", "--count", type=int, default=0,
                    help="sessions (default: PROXY_IP_COUNT or 6)")

    pi = sub.add_parser("idle", help="hold a connection idle — find the timeout")
    _add_common(pi)
    pi.add_argument("--idle-steps", default="10,30,60,120",
                    help="comma-separated idle durations in seconds")

    pall = sub.add_parser("all", help="sticky + rotate + concurrent")
    _add_common(pall)
    pall.add_argument("-n", "--count", type=int, default=0, help="count for rotate/concurrent")
    pall.add_argument("--delay", type=float, default=0.0)

    args = p.parse_args(argv)
    dispatch = {
        "sticky": cmd_sticky,
        "rotate": cmd_rotate,
        "concurrent": cmd_concurrent,
        "idle": cmd_idle,
        "all": cmd_all,
    }
    return dispatch[args.cmd](args)


if __name__ == "__main__":
    raise SystemExit(main())
