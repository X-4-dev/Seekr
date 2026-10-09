#!/usr/bin/env python3
#
# probe-genius-exit.py - will Genius serve lyrics through this exit?
#
# Usage: probe-genius-exit.py [--proxy URL] [--count N] [--interval S]
#
# Asks genius.com the two things the lyrics fork asks per track - a search
# (genius.com/api/search/multi) and the lyrics page it found - through PROXY
# (direct without it) and says which of Genius's limits, if any, answered:
#
#   ok          both served: this exit works
#   challenge   403 + cf-mitigated: challenge - Cloudflare distrusts this IP;
#               the fork cannot pass it (no browser), so the exit is useless
#   banned      429 from Cloudflare (error 1015): this IP sent too much and is
#               shut out for an hour (Retry-After)
#   other       anything else: status and server are printed
#
# --count N repeats the check N times (at most 10), --interval S apart (at
# least 5s), on a NEW connection each time: through the rotator each one may
# land on a different exit; a dedicated IP should pass every time. It never
# sends more than 2 requests per check - do not loop this script to "load
# test" an IP: ~20 requests/s gets an IP banned for an hour (measured
# 2026-09-19).
#
# Run it on the host that will make the requests (the music server), with the
# beets venv's python (it needs requests).

import argparse
import platform
import sys
import time

import requests

SEARCH = "https://genius.com/api/search/multi"
QUERY = "Radiohead Karma Police"
# The User-Agent lyricsgenius sends, so Cloudflare judges what the run sends.
UA = f"{platform.system()} {platform.release()}; Python {platform.python_version()}"


def verdict(resp):
    cf = resp.headers.get("cf-mitigated", "")
    server = resp.headers.get("server", "")
    if resp.status_code == 403 and cf == "challenge":
        return "challenge"
    if resp.status_code == 429 and "cloudflare" in server.lower():
        return f"banned (Retry-After {resp.headers.get('retry-after', '?')}s)"
    if resp.ok:
        return "ok"
    return f"other ({resp.status_code}, server {server or '?'})"


def check(proxy):
    with requests.Session() as s:
        s.headers["User-Agent"] = UA
        if proxy:
            s.proxies = {"http": proxy, "https": proxy}
        t0 = time.monotonic()
        try:
            r = s.get(SEARCH, params={"per_page": 1, "q": QUERY}, timeout=20)
        except requests.RequestException as exc:
            return f"error (search: {exc})", None
        v = verdict(r)
        if v != "ok":
            return f"search {v}", r
        try:
            sections = r.json()["response"]["sections"]
            url = next(
                hit["result"]["url"]
                for sec in sections for hit in sec.get("hits", [])
                if hit.get("type") == "song"
            )
        except (ValueError, KeyError, StopIteration):
            return "other (search answered, but not with a song)", r
        try:
            page = s.get(url, timeout=20)
        except requests.RequestException as exc:
            return f"error (lyrics page: {exc})", None
        v = verdict(page)
        took = time.monotonic() - t0
        if v == "ok" and "Lyrics" not in page.text:
            v = "other (page served without lyrics)"
        return (f"ok ({took:.1f}s for both)" if v == "ok"
                else f"lyrics page {v}"), page


def main(argv=None):
    p = argparse.ArgumentParser(prog="probe-genius-exit.py")
    p.add_argument("--proxy", help="http://[user:pass@]host:port; omit for direct")
    p.add_argument("--count", type=int, default=1)
    p.add_argument("--interval", type=float, default=10.0)
    args = p.parse_args(argv)
    count = max(1, min(args.count, 10))
    interval = max(args.interval, 5.0)

    passed = 0
    for n in range(count):
        if n:
            time.sleep(interval)
        result, resp = check(args.proxy)
        ray = resp.headers.get("cf-ray", "") if resp is not None else ""
        print(f"[{n + 1}/{count}] {result}" + (f"  cf-ray {ray}" if ray else ""))
        passed += result.startswith("ok")
        if "banned" in result:
            print("Banned for now - stopping; try again in an hour.")
            break
    print(f"{passed}/{count} passed")
    return 0 if passed == count else 1


if __name__ == "__main__":
    sys.exit(main())
