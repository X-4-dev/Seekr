"""Report endpoint reliability from the manager's persisted state.

Run on the host against ./state/rotator-state.json:

    python tools/ip-rotator/census.py
    python tools/ip-rotator/census.py --state path/to/rotator-state.json --csv out.csv

The point is to answer one question before trusting the pool in production:
how many endpoints are reliably usable, and is that comfortably more than
lane_count? A single probe cannot tell "dead" from "slow to handshake", so
classification is based on accumulated successes and failures across passes,
not on the most recent result alone.
"""
from __future__ import annotations

import argparse
import collections
import csv as csvmod
import io
import json
import os
import sys

# An endpoint needs this many attempts before its success rate means anything.
MIN_ATTEMPTS = 3
STABLE_RATE = 0.8
FLAKY_RATE = 0.3


def classify(rec: dict) -> str:
    ok = rec.get("success_count", 0)
    bad = rec.get("fail_count", 0)
    attempts = ok + bad

    if attempts == 0:
        return "UNPROBED"
    # Blocked is called out separately from dead even when the endpoint has
    # worked before: an upstream WAF block tends to persist far longer than a
    # flaky host is down, so it needs a different remedy.
    if rec.get("last_result") == "blocked":
        return "BLOCKED"
    # MIN_ATTEMPTS gates the zero-success path too. Calling an endpoint DEAD on
    # one failed probe is exactly the single-sample verdict this tool exists to
    # avoid, and it is not a harmless label: the summary counts it as decided,
    # so the pool looks smaller than it is and the VERDICT gate -- which keys on
    # PROVISIONAL -- stops withholding judgement while the evidence is one probe.
    if attempts < MIN_ATTEMPTS:
        return "PROVISIONAL"
    if ok == 0:
        return "DEAD"

    rate = ok / attempts
    if rate >= STABLE_RATE:
        return "STABLE"
    if rate >= FLAKY_RATE:
        return "FLAKY"
    return "MOSTLY-DEAD"


def load(path: str) -> dict:
    if not os.path.exists(path):
        sys.exit(f"no state file at {path}; has the manager run yet?")
    with io.open(path, encoding="utf-8") as fh:
        return json.load(fh)


def rows(state: dict) -> list[dict]:
    out = []
    for host, rec in sorted(state.get("endpoints", {}).items()):
        ok = rec.get("success_count", 0)
        bad = rec.get("fail_count", 0)
        attempts = ok + bad
        out.append({
            "host": host,
            "class": classify(rec),
            "ok": ok,
            "fail": bad,
            "rate": (ok / attempts) if attempts else 0.0,
            "latency_ms": rec.get("latency_ewma_ms"),
            "exit_ip": rec.get("exit_ip"),
            "penalty_level": rec.get("penalty_level", 0),
            "last_result": rec.get("last_result"),
            "last_probe_at": rec.get("last_probe_at"),
        })
    return out


def report(state: dict, lane_count: int) -> int:
    data = rows(state)
    counts = collections.Counter(r["class"] for r in data)

    print("ENDPOINT CENSUS")
    print("=" * 78)
    print(f"{'endpoint':<34}{'class':<13}{'ok/att':>8}{'rate':>7}{'lat ms':>8}{'pen':>5}")
    print("-" * 78)

    order = {"STABLE": 0, "PROVISIONAL": 1, "FLAKY": 2, "MOSTLY-DEAD": 3,
             "BLOCKED": 4, "DEAD": 5, "UNPROBED": 6}
    for r in sorted(data, key=lambda r: (order.get(r["class"], 9), -r["rate"],
                                         r["latency_ms"] or 9e9)):
        lat = f"{r['latency_ms']:.0f}" if r["latency_ms"] else "-"
        print(f"{r['host']:<34}{r['class']:<13}"
              f"{str(r['ok']) + '/' + str(r['ok'] + r['fail']):>8}"
              f"{r['rate'] * 100:>6.0f}%{lat:>8}{r['penalty_level']:>5}")

    print("-" * 78)
    for name in ("STABLE", "PROVISIONAL", "FLAKY", "MOSTLY-DEAD", "BLOCKED", "DEAD", "UNPROBED"):
        if counts.get(name):
            print(f"  {name:<13} {counts[name]}")

    usable = counts.get("STABLE", 0)
    plausible = usable + counts.get("PROVISIONAL", 0) + counts.get("FLAKY", 0)

    # Distinct egress addresses matter more than endpoint count: Discogs rate
    # limits per source IP, so two endpoints on one address are one lane's worth.
    ips = collections.Counter(
        r["exit_ip"] for r in data if r["exit_ip"] and r["class"] in ("STABLE", "FLAKY", "PROVISIONAL")
    )
    shared = {ip: n for ip, n in ips.items() if n > 1}

    print()
    print(f"  distinct exit IPs among usable endpoints : {len(ips)}")
    if shared:
        print(f"  exit IPs shared by >1 endpoint          : {len(shared)}")
        for ip, n in sorted(shared.items(), key=lambda kv: -kv[1]):
            hosts = [r["host"] for r in data if r["exit_ip"] == ip]
            print(f"      {ip}  x{n}  {', '.join(hosts)}")

    print()
    print(f"  lanes to fill                            : {lane_count}")
    print(f"  STABLE endpoints                         : {usable}")
    print(f"  STABLE + FLAKY + PROVISIONAL             : {plausible}")

    headroom = len(ips) - lane_count
    print()
    if counts.get("UNPROBED") or counts.get("PROVISIONAL"):
        print("  VERDICT: census incomplete -- some endpoints have too few attempts.")
        print("           Let the soak run longer before deciding.")
    elif headroom >= 3:
        print(f"  VERDICT: comfortable. {headroom} distinct IPs spare above lane_count.")
    elif headroom >= 0:
        print(f"  VERDICT: tight. Only {headroom} spare; expect churn when one drops.")
    else:
        print(f"  VERDICT: pool too small. {-headroom} short of lane_count;")
        print("           lower lane_count or the lanes will cycle constantly.")
    return 0


def main(argv=None) -> int:
    here = os.path.dirname(os.path.abspath(__file__))
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--state", default=os.path.join(here, "state", "rotator-state.json"))
    ap.add_argument("--lane-count", type=int, default=14)
    ap.add_argument("--csv", help="also write the per-endpoint rows to this CSV")
    args = ap.parse_args(argv)

    state = load(args.state)
    if args.csv:
        data = rows(state)
        with io.open(args.csv, "w", encoding="utf-8", newline="") as fh:
            w = csvmod.DictWriter(fh, fieldnames=list(data[0].keys()) if data else ["host"])
            w.writeheader()
            w.writerows(data)
        print(f"wrote {args.csv}\n")
    return report(state, args.lane_count)


if __name__ == "__main__":
    raise SystemExit(main())
