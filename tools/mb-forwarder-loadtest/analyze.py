"""Analyse a forwarder heavy-load collection (forwarder.log + samples.txt)."""
import re
import sys
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path

D = Path(sys.argv[1])
REQ = re.compile(r"^(\S+ \S+),\d+ INFO forwarder client=[^|]*\|(\S+)[^ ]* .*?shape=(\w+) "
                 r"route=(\w+) status=(\d+) ms=(\d+) path=(\S+)")
UP = re.compile(r"^(\S+ \S+),\d+ INFO forwarder.upstream upstream route=(\w+) status=(\d+) "
                r"attempts=(\d+) retried=(\S+) zone=(\S+) wait_ms=(\d+) fetch_ms=(\d+) "
                r"total_ms=(\d+) bytes=(\d+) error=(\S+)")


def pct(xs, p):
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(len(xs) * p))] if xs else 0


def ts(s):
    return datetime.strptime(s, "%Y-%m-%d %H:%M:%S")


reqs, ups, other = [], [], Counter()
for line in (D / "forwarder.log").read_text(errors="replace").splitlines():
    m = REQ.match(line)
    if m:
        t, client, shape, route, status, ms, path = m.groups()
        reqs.append((ts(t), client.split("/")[0], shape, route, int(status), int(ms), path))
        continue
    m = UP.match(line)
    if m:
        g = m.groups()
        ups.append(dict(t=ts(g[0]), route=g[1], status=int(g[2]), attempts=int(g[3]),
                        retried=g[4], zone=g[5], wait=int(g[6]), fetch=int(g[7]),
                        total=int(g[8]), bytes=int(g[9]), error=g[10]))
        continue
    for key in ("stuck fetch", "Traceback", "WARNING", "ERROR", "cache prune",
                "idle past socket timeout", "listening"):
        if key in line:
            other[key] += 1

t0, t1 = reqs[0][0], reqs[-1][0]
mins = (t1 - t0).total_seconds() / 60
print(f"window {t0:%H:%M:%S}-{t1:%H:%M:%S} UTC ({mins:.1f} min), {len(reqs)} requests "
      f"({len(reqs) / mins:.0f}/min), {len(ups)} upstream fetches")
print("log events:", dict(other) or "none")

print("\n== outcomes by client / shape / route / status")
for k, n in sorted(Counter(r[1:5] for r in reqs).items(), key=lambda kv: -kv[1]):
    print(f"  {n:6d}  {k[0]:<14} {k[1]:<7} {k[2]:<16} {k[3]}")

print("\n== latency ms by client / shape (all outcomes)")
lat = defaultdict(list)
for r in reqs:
    lat[(r[1], r[2])].append(r[5])
for k, xs in sorted(lat.items()):
    print(f"  {k[0]:<14} {k[1]:<7} n={len(xs):5d} p50={pct(xs, .5):6d} p90={pct(xs, .9):6d} "
          f"p99={pct(xs, .99):6d} max={max(xs):6d}")

print("\n== failure rate by client (search)")
for c in sorted({r[1] for r in reqs}):
    s = [r for r in reqs if r[1] == c and r[2] == "search"]
    bad = [r for r in s if r[4] not in (200, 404)]
    if s:
        print(f"  {c:<14} {len(bad)}/{len(s)} = {100 * len(bad) / len(s):.1f}%  "
              f"{dict(Counter(r[4] for r in bad))}")
for c in sorted({r[1] for r in reqs}):
    s = [r for r in reqs if r[1] == c and r[2] != "search"]
    bad = [r for r in s if r[4] not in (200, 404)]
    if s:
        print(f"  {c:<14} mirror-side non-200/404: {len(bad)}/{len(s)} {dict(Counter(r[4] for r in bad))}")

print("\n== upstream fetches")
print("  outcomes:", dict(Counter((u["status"], u["attempts"]) for u in ups).most_common(10)))
print("  errors:", dict(Counter(u["error"] for u in ups if u["error"] != "-")))
print("  retried kinds:", dict(Counter(k for u in ups for k in u["retried"].split(",") if k != "-")))
print("  shed zones (final):", dict(Counter(u["zone"] for u in ups if u["zone"] != "-")))
for k in ("wait", "fetch", "total"):
    xs = [u[k] for u in ups]
    print(f"  {k}_ms p50={pct(xs, .5)} p90={pct(xs, .9)} p99={pct(xs, .99)} max={max(xs)}")
print("  first-attempt outcomes (no retry needed):",
      f"{sum(1 for u in ups if u['attempts'] == 1 and u['status'] == 200)}/{len(ups)}")

print("\n== per-minute timeline (req/min | search fails | beets search p90 | lookup p90 | lookup max)")
by_min = defaultdict(list)
for r in reqs:
    by_min[r[0].replace(second=0)].append(r)
for m in sorted(by_min):
    rs = by_min[m]
    fails = sum(1 for r in rs if r[2] == "search" and r[4] not in (200, 404))
    bs = [r[5] for r in rs if r[1] == "beets" and r[2] == "search"]
    lk = [r[5] for r in rs if r[2] in ("lookup", "browse")]
    print(f"  {m:%H:%M} {len(rs):4d} | {fails:2d} | {pct(bs, .9):6d} | {pct(lk, .9):6d} | "
          f"{max(lk) if lk else 0:6d}")

print("\n== longest gaps between consecutive requests, per client (hang detector)")
for c in sorted({r[1] for r in reqs}):
    ts_ = [r[0] for r in reqs if r[1] == c]
    gaps = sorted(((b - a).total_seconds(), a) for a, b in zip(ts_, ts_[1:]))[-5:]
    print(f"  {c:<14} n={len(ts_)} " + ", ".join(f"{g:.0f}s@{a:%H:%M:%S}" for g, a in reversed(gaps)))

print("\n== slowest 8 requests")
for r in sorted(reqs, key=lambda r: -r[5])[:8]:
    print(f"  {r[0]:%H:%M:%S} {r[1]:<14} {r[2]:<7} {r[3]:<16} {r[4]} {r[5]}ms {r[6]}")

print("\n== resource samples (min / max / last)")
series = defaultdict(list)
cpu = defaultdict(list)
for line in (D / "samples.txt").read_text(errors="replace").splitlines():
    m = re.match(r"^(threads|fds|client_conns|proxy_conns|proxy_nonempty_sendq|closewait) (\d+)", line)
    if m:
        series[m.group(1)].append(int(m.group(2)))
    m = re.match(r"^m (mbf_inflight|mbf_inflight_high_water|mbf_stuck_fetch) (\d+)", line)
    if m:
        series[m.group(1)].append(int(m.group(2)))
    m = re.match(r"^stats (\S+) cpu=([\d.]+)% mem=([\d.]+)(\w+)", line)
    if m:
        mem = float(m.group(3)) * (1024 if m.group(4).startswith("G") else 1)
        cpu[m.group(1)].append((float(m.group(2)), mem))
    m = re.match(r"^health (\d+) ([\d.]+)", line)
    if m:
        series["health_ms"].append(int(float(m.group(2)) * 1000))
        series["health_non200"].append(0 if m.group(1) == "200" else 1)
for k, xs in series.items():
    print(f"  {k:<22} n={len(xs):3d} min={min(xs)} max={max(xs)} last={xs[-1]}"
          + (f" sum={sum(xs)}" if k == "health_non200" else ""))
for name, xs in cpu.items():
    c = [x[0] for x in xs]
    mem = [x[1] for x in xs]
    print(f"  {name:<34} cpu% p50={pct(c, .5):.0f} p90={pct(c, .9):.0f} max={max(c):.0f} | "
          f"mem MiB first={mem[0]:.0f} max={max(mem):.0f} last={mem[-1]:.0f}")
