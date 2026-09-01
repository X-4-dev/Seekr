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
# Classes that count towards filling a lane.
USABLE = ("STABLE", "FLAKY", "PROVISIONAL")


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
            # The manager's own sticky verdict comes first: it sees evidence
            # this tool cannot, namely variation WITHIN a single probe, which is
            # the only signal a fixed exit can never produce.
            #
            # The A-record tell remains as the fallback for a state file written
            # before the manager recorded the flag. It is the same test the
            # manager applies: an endpoint whose measured exit is not one of its
            # own A records is a rotating pool, not a fixed exit. Measured live,
            # 40 of the 43 endpoints holding both an exit and A records match
            # their own record, and the 3 that do not are exactly the known
            # pools. Empty resolved_ips means nothing has resolved the host yet
            # -- absence of evidence, never enough to call an endpoint rotating.
            "rotating": bool(rec.get("rotating")) or bool(
                rec.get("exit_ip") and rec.get("resolved_ips")
                and rec["exit_ip"] not in rec["resolved_ips"]),
            "rotating_reason": rec.get("rotating_reason"),
            "ipv6_hits": rec.get("ipv6_hits", 0),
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

    # BLOCKED short-circuits MIN_ATTEMPTS by design -- a WAF block needs a
    # different remedy and outlasts a flaky host -- but it keys on the LAST
    # result alone, so one transient 429 relabels an endpoint with a long good
    # history and drops it from the usable count. That is the same single-sample
    # verdict MIN_ATTEMPTS exists to prevent, so these are both listed AND, below,
    # they hold the verdict open until re-probed.
    thin = [r for r in data
            if r["class"] == "BLOCKED" and r["ok"] + r["fail"] < MIN_ATTEMPTS]
    if thin:
        print()
        print(f"  NOTE: {len(thin)} endpoint(s) called BLOCKED on fewer than "
              f"{MIN_ATTEMPTS} attempts.")
        print("        The label stands -- a WAF block needs its own remedy -- but a")
        print("        transient 429 must not shrink the pool AND end the census, so")
        print("        the verdict is held open until these have been re-probed.")
        for r in thin:
            print(f"      {r['host']:<34}{r['ok']}/{r['ok'] + r['fail']}")

    # Distinct egress addresses matter more than endpoint count: Discogs rate
    # limits per source IP, so two endpoints on one address are one lane's worth.
    ips = collections.Counter(r["exit_ip"] for r in data
                              if r["exit_ip"] and r["class"] in USABLE)

    # Collisions are counted over EVERY endpoint that has resolved an exit IP,
    # not just the usable ones. Restricting it to usable classes hid the live
    # bel-01 / bel-stream pair on 203.0.113.10 -- bel-stream was MOSTLY-DEAD, so
    # the one collision the duplicate check exists to catch was the one the
    # census could not report. A shared address costs a lane whatever we make of
    # either half of the pair.
    by_ip: dict[str, list[dict]] = collections.defaultdict(list)
    for r in data:
        if r["exit_ip"]:
            by_ip[r["exit_ip"]].append(r)
    shared = {ip: rs for ip, rs in by_ip.items() if len(rs) > 1}

    # A rotating pool contributes ONE address to that count while actually
    # offering many, so the count understates the pool exactly where §6.1 reads
    # it. Classification is unchanged; the reader is simply told.
    rotating = [r for r in data if r["rotating"]]

    print()
    print(f"  distinct exit IPs among usable endpoints : {len(ips)}")
    if rotating:
        print(f"  exit pools, not fixed exits: {len(rotating)}")
        for r in rotating:
            why = r.get("rotating_reason") or "off-a-record"
            v6 = f", {r['ipv6_hits']} IPv6 sighting(s)" if r.get("ipv6_hits") else ""
            print(f"      {r['host']:<34}{r['class']:<13}ROTATING ({why}{v6})")
        print("      -- each supplies many addresses, so the distinct-IP figure")
        print("         above is a FLOOR for these endpoints, not a count.")
        print("      -- they are NOT assigned lanes while lanes are IPv4-only,")
        print("         and they are kept here deliberately: a provider may")
        print("         re-home one onto a fixed datacentre address.")
    if shared:
        print(f"  exit IPs shared by >1 endpoint           : {len(shared)}")
        # Count and host list come from the same grouping, so they cannot disagree.
        for ip, rs in sorted(shared.items(), key=lambda kv: -len(kv[1])):
            print(f"      {ip}  x{len(rs)}")
            for r in sorted(rs, key=lambda r: r["host"]):
                print(f"          {r['host']:<34}{r['class']}")

    print()
    print(f"  lanes to fill                            : {lane_count}")
    print(f"  STABLE endpoints                         : {usable}")
    print(f"  STABLE + FLAKY + PROVISIONAL             : {plausible}")

    headroom = len(ips) - lane_count

    def call_it(prefix: str) -> None:
        if headroom >= 3:
            print(f"{prefix} comfortable. {headroom} distinct IPs spare above lane_count.")
        elif headroom >= 0:
            print(f"{prefix} tight. Only {headroom} spare; expect churn when one drops.")
        else:
            print(f"{prefix} pool too small. {-headroom} short of lane_count;")
            print("           lower lane_count or the lanes will cycle constantly.")

    print()
    # `thin` joins the gate: BLOCKED short-circuits MIN_ATTEMPTS by design, but
    # that must not also let the tool CONCLUDE over an endpoint measured once.
    # The label stays BLOCKED -- a WAF block needs a different remedy -- while
    # the verdict waits for the evidence, which is what MIN_ATTEMPTS is for.
    # Rotating endpoints are excluded: they are DECIDED, just not by
    # reliability. A pool benched for serving IPv6 records neither a success nor
    # a failure -- an ipv6 verdict is deliberately not a failure -- so it sits
    # at zero attempts forever, and counting it as UNPROBED would make every
    # future census report "incomplete" over an endpoint that is already
    # settled. More evidence about it cannot change what happens to it.
    undecided = [r for r in data if not r["rotating"]]
    counts_undecided = collections.Counter(r["class"] for r in undecided)
    waiting = (counts_undecided.get("UNPROBED", 0)
               + counts_undecided.get("PROVISIONAL", 0)
               + len([r for r in thin if not r["rotating"]]))
    if waiting:
        print("  VERDICT: census incomplete -- some endpoints have too few attempts.")
        print(f"           {waiting} endpoint(s) still short of {MIN_ATTEMPTS} probes.")
        print("           Let the soak run longer before deciding.")
        # Show where it is heading anyway. Reading "incomplete" after an
        # overnight soak and learning nothing else wastes the whole night; the
        # provisional call says whether to keep waiting or rethink lane_count.
        print()
        print("           Provisional, on the evidence so far -- NOT a verdict,")
        print("           it can still move as the thin endpoints are measured:")
        call_it("             ")
    else:
        call_it("  VERDICT:")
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
