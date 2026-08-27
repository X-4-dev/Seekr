#!/usr/bin/env python3
"""What is Discogs' rate-limit bucket keyed on -- the source IP, or the token?

**Why this exists.** The repo asserts both answers, in its own voice, in two
places:

  * `sources/discogs.py:70` and `README.md:213` -- "60 req/min PER SOURCE IP
    ... verified empirically by the rate-limit probe". No such probe is in the
    tree, so the claim is unfalsifiable as written.
  * `docs/superpowers/handoffs/2026-08-07-...-handoff.md:529` -- "Discogs'
    rate limit is per TOKEN, not per exit IP -- so the proxy rotator does not
    help it and more workers make it worse."

They cannot both be true, and the difference is worth a factor of
`PROXY_IP_COUNT` on every sync and import this project runs. This probe
settles it by measurement rather than by re-reading either sentence.

**The instrument.** Every Discogs response carries `X-Discogs-Ratelimit`,
`-Used` and `-Remaining`. `Used` is the bucket's occupancy *as counted for
this request*. So we never need to provoke a 429 to see which bucket a
request landed in -- the bucket tells us itself, on every response.

**The three arms.**

  baseline  One session (= one connection = one pinned exit IP), one token,
            N sequential requests. Instrument check: `Used` must climb by 1
            per request. If this arm is flat, every other arm is noise.

  ip        K sessions opened SIMULTANEOUSLY, each pinned to its own
            connection, all carrying the SAME token. `diagnose_proxy.py
            concurrent` establishes the premise that K simultaneous
            connections hold K distinct exit IPs.
              - per-IP  -> each session sees its own private 0,1,2,... run.
              - per-token -> all K sessions draw from one counter, so `Used`
                tracks the GLOBAL arrival order and each session sees jumps.

  token     ONE session -- so one connection, one exit IP, held fixed --
            alternating authenticated and unauthenticated requests. Varying
            only the credential while the IP is nailed down is the clean
            converse of the `ip` arm.
              - if the two interleaved streams advance independently, the
                bucket key includes the credential.

**How the verdict is computed, and why it needs no IP identification.** The
exit IP of a Discogs connection is not directly observable: an echo host like
ipify is a *different* host, so a session fetching it opens a second
connection and draws a second, unrelated IP. We therefore never ask which IP
a session had. Instead the `ip` arm fits the observed `Used` values against
the two models -- `used ~ global arrival rank` (per-token) versus `used ~
per-session rank` (per-IP) -- and reports the residual of each. The true
model has a residual of ~0; the false one's residual grows with K. This also
degrades gracefully: if two sessions happened to collide on one exit IP, that
shows up as a partial residual rather than a wrong verdict.

    ./.venv/Scripts/python.exe tools/probe_discogs_ratelimit_key.py --all

Read-only against Discogs (GETs a fixed public release). Costs roughly
`--k * --n` requests in the `ip` arm; sized to stay inside one 60-request
window unless the per-token model is true, in which case a 429 is itself part
of the evidence.
"""

from __future__ import annotations

import argparse
import json
import os
import statistics
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Optional

import requests
from requests.adapters import HTTPAdapter
from urllib3 import connectionpool as _cp

# A fixed, cheap, permanently-present public release. Same object every time,
# so response size and server work are constant across arms.
PROBE_URL = "https://api.discogs.com/releases/249504"

H_LIMIT = "X-Discogs-Ratelimit"
H_USED = "X-Discogs-Ratelimit-Used"
H_REMAIN = "X-Discogs-Ratelimit-Remaining"

#: Discogs' window is 60s. Arms must not contaminate each other, so we drain
#: between them. 65 buys margin against clock skew on the server side.
WINDOW_DRAIN = 65.0


# ---------------------------------------------------------------------------
# Connection instrumentation (same technique as diagnostics/diagnose_proxy.py)
# ---------------------------------------------------------------------------
#
# A session that silently reconnects mid-arm has silently changed exit IP,
# which would corrupt exactly the measurement we are making. Counting real
# connection creations is the only way to see that; IP-watching cannot,
# because a reconnect may draw the same IP back.


class _ConnTracker:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.count = 0
        self._origs: dict = {}

    def install(self) -> None:
        if self._origs:
            return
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
                return _orig(self_pool)

            cls._new_conn = _new_conn

    def reset(self) -> None:
        with self._lock:
            self.count = 0


_TRACKER = _ConnTracker()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _mask_proxy(url: str) -> str:
    if "@" not in url:
        return url
    scheme, _, rest = url.partition("://")
    creds, _, hostpart = rest.rpartition("@")
    if not scheme or not hostpart:
        return url
    user = creds.split(":", 1)[0] if creds else ""
    return f"{scheme}://{user}:***@{hostpart}" if user else f"{scheme}://***@{hostpart}"


def _make_session(proxy: Optional[str], user_agent: str) -> requests.Session:
    """One session, one connection, therefore one pinned exit IP.

    pool_maxsize=1 is what pins it: the pool can hold exactly one connection,
    so every request either reuses that connection or is visibly a reconnect
    in the tracker. Retries are OFF so a 429 surfaces as data instead of
    being silently absorbed.
    """
    s = requests.Session()
    adapter = HTTPAdapter(max_retries=0, pool_connections=1, pool_maxsize=1)
    s.mount("http://", adapter)
    s.mount("https://", adapter)
    if proxy:
        s.proxies = {"http": proxy, "https": proxy}
    s.headers["User-Agent"] = user_agent
    s.headers["Accept"] = "application/json"
    return s


def _hit(session: requests.Session, token: Optional[str]) -> dict:
    """One probe request. Returns what the bucket said, never raises."""
    headers = {}
    if token:
        headers["Authorization"] = f"Discogs token={token}"
    rec: dict = {"t": None, "status": None, "limit": None,
                 "used": None, "remaining": None, "error": None}
    t0 = time.monotonic()
    try:
        r = session.get(PROBE_URL, headers=headers, timeout=(10, 25))
        rec["status"] = r.status_code
        for key, hdr in (("limit", H_LIMIT), ("used", H_USED),
                         ("remaining", H_REMAIN)):
            raw = r.headers.get(hdr)
            if raw is not None:
                try:
                    rec[key] = int(raw)
                except ValueError:
                    rec[key] = None
    except Exception as exc:                              # noqa: BLE001
        rec["error"] = f"{type(exc).__name__}: {exc}"
    rec["t"] = t0
    return rec


def _drain(seconds: float, why: str) -> None:
    print(f"\n  ... draining the {seconds:.0f}s rate window before {why}")
    time.sleep(seconds)


# ---------------------------------------------------------------------------
# Arm 1 -- baseline / instrument check
# ---------------------------------------------------------------------------


def arm_baseline(proxy, token, ua, n) -> dict:
    print("=" * 72)
    print(f"ARM baseline: 1 session, 1 IP, 1 token, {n} sequential requests")
    print("  purpose: prove the Used counter moves and that we read it right")
    print("=" * 72)
    _TRACKER.reset()
    s = _make_session(proxy, ua)
    recs = []
    for i in range(n):
        rec = _hit(s, token)
        rec["seq"] = i
        recs.append(rec)
        print(f"  [{i:2d}] status={rec['status']} limit={rec['limit']} "
              f"used={rec['used']} remaining={rec['remaining']}"
              + (f" ERR {rec['error']}" if rec["error"] else ""))
    conns = _TRACKER.count
    s.close()

    used = [r["used"] for r in recs if r["used"] is not None]
    deltas = [b - a for a, b in zip(used, used[1:])]
    monotone = bool(deltas) and all(d == 1 for d in deltas)
    print(f"\n  connections opened: {conns} (1 = the IP never changed)")
    print(f"  used deltas: {deltas}")
    print(f"  VERDICT: instrument {'OK' if monotone else 'SUSPECT'} -- "
          f"Used {'increments by exactly 1 per request' if monotone else 'does NOT increment cleanly; treat later arms with care'}")
    return {"arm": "baseline", "connections": conns, "records": recs,
            "monotone": monotone}


# ---------------------------------------------------------------------------
# Arm 2 -- the decisive one: same token, K simultaneous exit IPs
# ---------------------------------------------------------------------------


def arm_ip(proxy, token, ua, k, n) -> dict:
    print("=" * 72)
    print(f"ARM ip: {k} SIMULTANEOUS sessions (= {k} distinct exit IPs), "
          f"same token, {n} requests each")
    print("  per-IP hypothesis   -> each session sees its own 0,1,2,... run")
    print("  per-token hypothesis-> all sessions share one counter "
          f"(and {k * n} requests would breach the 60 cap)")
    print("=" * 72)
    _TRACKER.reset()
    sessions = [_make_session(proxy, ua) for _ in range(k)]
    ready = threading.Barrier(k)
    out: dict[int, list] = {i: [] for i in range(k)}

    def run(idx: int) -> None:
        s = sessions[idx]
        ready.wait()          # all K connections are opened together, so the
                              # proxy must hand out K distinct backends
        for i in range(n):
            rec = _hit(s, token)
            rec["seq"] = i
            rec["session"] = idx
            out[idx].append(rec)

    with ThreadPoolExecutor(max_workers=k) as pool:
        list(pool.map(run, range(k)))
    conns = _TRACKER.count
    for s in sessions:
        s.close()

    recs = [r for idx in sorted(out) for r in out[idx]]
    recs.sort(key=lambda r: r["t"])

    print(f"\n  connections opened: {conns} (expected {k}; more means a "
          f"session reconnected and changed IP mid-arm)")
    for idx in sorted(out):
        seq = [r["used"] for r in out[idx]]
        codes = sorted({r["status"] for r in out[idx]})
        print(f"  session {idx}: used={seq} status={codes}")

    return {"arm": "ip", "k": k, "n": n, "connections": conns,
            "records": recs}


def analyse_ip(res: dict) -> dict:
    """Fit the two models against the observed Used values.

    per-token predicts  used = global_arrival_rank + c
    per-IP    predicts  used = per_session_rank    + c

    The true model leaves a residual with ~zero spread; the false one's
    spread grows with the number of lanes. Using the SPREAD rather than the
    mean is what makes the constant `c` (the bucket's occupancy when the arm
    started) drop out.
    """
    ok = [r for r in res["records"]
          if r["used"] is not None and r["status"] == 200]
    if len(ok) < 4:
        return {"verdict": "INCONCLUSIVE", "reason":
                f"only {len(ok)} usable 200 responses"}

    per_session_rank: dict[int, int] = {}
    global_resid, session_resid = [], []
    for grank, r in enumerate(ok):
        srank = per_session_rank.get(r["session"], 0)
        per_session_rank[r["session"]] = srank + 1
        global_resid.append(r["used"] - grank)
        session_resid.append(r["used"] - srank)

    g_spread = statistics.pstdev(global_resid) if len(global_resid) > 1 else 0.0
    s_spread = statistics.pstdev(session_resid) if len(session_resid) > 1 else 0.0

    throttled = sum(1 for r in res["records"] if r["status"] == 429)
    max_used = max(r["used"] for r in ok)

    if g_spread < s_spread and g_spread <= 1.5:
        verdict = "PER-TOKEN"
    elif s_spread < g_spread and s_spread <= 1.5:
        verdict = "PER-IP"
    else:
        verdict = "INCONCLUSIVE"

    return {"verdict": verdict, "global_spread": g_spread,
            "session_spread": s_spread, "max_used": max_used,
            "n_429": throttled, "n_ok": len(ok)}


# ---------------------------------------------------------------------------
# Arm 3 -- converse control: one IP held fixed, credential varied
# ---------------------------------------------------------------------------


def arm_token(proxy, token, ua, n) -> dict:
    print("=" * 72)
    print(f"ARM token: ONE session (one pinned exit IP), alternating "
          f"authenticated / unauthenticated, {n} pairs")
    print("  purpose: with the IP held constant, does changing the credential "
          "change the bucket?")
    print("=" * 72)
    _TRACKER.reset()
    s = _make_session(proxy, ua)
    recs = []
    for i in range(n):
        for label, tok in (("auth", token), ("anon", None)):
            rec = _hit(s, tok)
            rec["seq"] = i
            rec["cred"] = label
            recs.append(rec)
            print(f"  [{i:2d}] {label:4s} status={rec['status']} "
                  f"limit={rec['limit']} used={rec['used']} "
                  f"remaining={rec['remaining']}")
    conns = _TRACKER.count
    s.close()
    print(f"\n  connections opened: {conns} (1 = both credentials used the "
          f"SAME exit IP)")

    auth = [r["used"] for r in recs if r["cred"] == "auth" and r["used"] is not None]
    anon = [r["used"] for r in recs if r["cred"] == "anon" and r["used"] is not None]
    caps = {r["cred"]: r["limit"] for r in recs if r["limit"] is not None}
    print(f"  authenticated used : {auth}   (cap {caps.get('auth')})")
    print(f"  anonymous     used : {anon}   (cap {caps.get('anon')})")
    return {"arm": "token", "connections": conns, "records": recs,
            "auth_used": auth, "anon_used": anon, "caps": caps}


def analyse_token(res: dict) -> dict:
    auth, anon = res["auth_used"], res["anon_used"]
    if len(auth) < 2 or len(anon) < 2:
        return {"verdict": "INCONCLUSIVE"}
    # Independent buckets: each stream climbs by 1 per ITS OWN request.
    a_ok = all(b - a == 1 for a, b in zip(auth, auth[1:]))
    n_ok = all(b - a == 1 for a, b in zip(anon, anon[1:]))
    # Shared bucket: each stream would climb by 2, since the other
    # credential's interleaved request also consumed one slot.
    a_shared = all(b - a == 2 for a, b in zip(auth, auth[1:]))
    n_shared = all(b - a == 2 for a, b in zip(anon, anon[1:]))
    if a_ok and n_ok:
        verdict = "SEPARATE BUCKETS (bucket key includes the credential)"
    elif a_shared or n_shared:
        verdict = "SHARED BUCKET (bucket key is the IP alone)"
    else:
        verdict = "INCONCLUSIVE"
    return {"verdict": verdict, "auth_step1": a_ok, "anon_step1": n_ok,
            "auth_step2": a_shared, "anon_step2": n_shared}


# ---------------------------------------------------------------------------
# Arm 4 -- where is the ceiling actually enforced?
# ---------------------------------------------------------------------------


def arm_ceiling(proxy, token, ua, n) -> dict:
    """Counting and enforcing are two different things.

    The `ip` arm shows which counter a request lands in. It does not show
    that the 60 the `X-Discogs-Ratelimit` header advertises is the number
    actually enforced on that counter -- a header can be decorative. This arm
    drives ONE pinned IP past 60 in a single window and looks for the 429.

    That number is the one every capacity estimate in the project multiplies
    by `PROXY_IP_COUNT`, so it is worth one measurement rather than one
    assumption.
    """
    print("=" * 72)
    print(f"ARM ceiling: 1 session, 1 pinned IP, {n} requests as fast as "
          f"possible")
    print("  purpose: is the advertised 60/min actually ENFORCED on one IP?")
    print("=" * 72)
    _TRACKER.reset()
    s = _make_session(proxy, ua)
    recs = []
    first_429 = None
    t0 = time.monotonic()
    for i in range(n):
        rec = _hit(s, token)
        rec["seq"] = i
        rec["elapsed"] = time.monotonic() - t0
        recs.append(rec)
        if rec["status"] == 429 and first_429 is None:
            first_429 = rec
            print(f"  [{i:2d}] 429 at used={rec['used']} "
                  f"remaining={rec['remaining']} after {rec['elapsed']:.1f}s")
            break
        if i % 10 == 0 or rec["status"] != 200:
            print(f"  [{i:2d}] status={rec['status']} used={rec['used']} "
                  f"remaining={rec['remaining']} t={rec['elapsed']:.1f}s")
    conns = _TRACKER.count
    s.close()

    print(f"\n  connections opened: {conns} (1 = one IP throughout)")
    if first_429 is None:
        print(f"  no 429 in {len(recs)} requests over "
              f"{recs[-1]['elapsed']:.1f}s -- either the window rolled or the "
              f"cap is above {n}")
        verdict = f"NOT REACHED in {n} requests"
    else:
        verdict = (f"ENFORCED on one IP: 429 at request #{first_429['seq']} "
                   f"(used={first_429['used']})")
    print(f"  VERDICT: {verdict}")
    return {"arm": "ceiling", "connections": conns, "records": recs,
            "first_429_at": first_429["seq"] if first_429 else None,
            "verdict": verdict}


# ---------------------------------------------------------------------------


def main() -> int:
    p = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--proxy", default=os.environ.get("PROXY_URL", ""))
    p.add_argument("--token", default=os.environ.get("DISCOGS_TOKEN", ""))
    p.add_argument("--user-agent", default=os.environ.get(
        "USER_AGENT", "seekr-ratelimit-probe/1.0 ( you@example.com )"))
    p.add_argument("--k", type=int, default=6, help="lanes in the ip arm")
    p.add_argument("--n", type=int, default=12, help="requests per lane")
    p.add_argument("--baseline-n", type=int, default=5)
    p.add_argument("--token-pairs", type=int, default=5)
    p.add_argument("--ceiling-n", type=int, default=75)
    p.add_argument("--arm", choices=["baseline", "ip", "token", "ceiling"],
                   action="append")
    p.add_argument("--all", action="store_true")
    p.add_argument("--out", default="import-diagnostics/discogs-ratelimit-key.json")
    args = p.parse_args()

    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:                                     # noqa: BLE001
        pass

    if not args.token:
        print("error: no DISCOGS_TOKEN", file=sys.stderr)
        return 2
    arms = (["baseline", "ip", "token", "ceiling"]
            if (args.all or not args.arm) else args.arm)

    _TRACKER.install()
    print(f"proxy = {_mask_proxy(args.proxy) if args.proxy else '(none)'}")
    print(f"token = ...{args.token[-4:]}  ({len(args.token)} chars)")
    print(f"arms  = {arms}\n")

    results = {}
    for i, arm in enumerate(arms):
        if i:
            _drain(WINDOW_DRAIN, f"the '{arm}' arm")
        if arm == "baseline":
            results["baseline"] = arm_baseline(
                args.proxy, args.token, args.user_agent, args.baseline_n)
        elif arm == "ip":
            res = arm_ip(args.proxy, args.token, args.user_agent, args.k, args.n)
            res["analysis"] = analyse_ip(res)
            a = res["analysis"]
            print(f"\n  residual spread if per-TOKEN (used ~ global rank): "
                  f"{a.get('global_spread', float('nan')):.2f}")
            print(f"  residual spread if per-IP    (used ~ lane rank)  : "
                  f"{a.get('session_spread', float('nan')):.2f}")
            print(f"  max Used seen: {a.get('max_used')}   429s: {a.get('n_429')}")
            print(f"  VERDICT: Discogs' bucket is {a['verdict']}")
            results["ip"] = res
        elif arm == "ceiling":
            results["ceiling"] = arm_ceiling(
                args.proxy, args.token, args.user_agent, args.ceiling_n)
        elif arm == "token":
            res = arm_token(args.proxy, args.token, args.user_agent,
                            args.token_pairs)
            res["analysis"] = analyse_token(res)
            print(f"  VERDICT: {res['analysis']['verdict']}")
            results["token"] = res
        print()

    os.makedirs(os.path.dirname(args.out) or ".", exist_ok=True)
    with open(args.out, "w", encoding="utf-8") as fh:
        json.dump(results, fh, indent=2, default=str)
    print(f"raw: {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
