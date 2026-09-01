#!/usr/bin/env python3
"""Live fleet probes against the running two-stack test environment.

Each subcommand answers ONE question about the fleet and exits non-zero if the
answer is wrong. They are deliberately separate: `disjoint` needs real claims in
flight, `guard` needs a crafted fixture, and `expiry` needs a wait, so bundling
them would make the cheap one cost the expensive one's time.

Run from the repo root with the repo venv:
    ./.venv/Scripts/python.exe test-environment/e2e-harness/probe_fleet.py workers
"""
from __future__ import annotations

import json
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

SEEKR = "http://127.0.0.1:8000"
KEY = "example-seekr-api-key"
TESTENV = Path(__file__).resolve().parent.parent          # test-environment/

# Every stack in the test fleet, and the URL Seekr reaches it on over
# profile-net -- NOT the host loopback publish, which Seekr cannot see.
STACKS = {"soularr": "http://soularr:8265", "soularr2": "http://soularr2:8265"}

FIXTURE_NAME = "ZZZ Probe Collision Artist"

# main.ClaimRequest bounds limit with Field(ge=1, le=500); anything larger is a
# 422, not a bigger claim. The fixture artists are given priority 0 so they sort
# to the HEAD of the wanted order and one claim of this size always reaches them,
# however long the queue is.
CLAIM_LIMIT_MAX = 500

# EXPLICIT UTF-8, never the locale codec. subprocess's text=True decodes with
# the Windows ANSI codepage (cp1252 here), and album titles are full of things
# it cannot represent -- a Japanese title in a `docker compose logs` line made
# the reader thread die with UnicodeDecodeError, and subprocess then handed back
# stdout=None, so the probe crashed on the one command whose job is to read
# every stack's log.
_TEXT = {"text": True, "encoding": "utf-8", "errors": "replace"}


def api(path: str, method: str = "GET", body: dict | None = None):
    """One JSON call. Returns whatever the endpoint returns.

    NOT annotated `-> dict`, because the endpoints disagree and the
    disagreement is load-bearing: GET /wanted returns a BARE LIST of albums,
    while POST /wanted/claim returns {"albums": [...], "ttl_seconds": N}.
    Assuming one shape for both is a mistake this file makes cheaply and
    silently.
    """
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        SEEKR + path, data=data, method=method,
        headers={"X-API-Key": KEY, "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=120) as resp:
        raw = resp.read().decode()
    return json.loads(raw) if raw else {}


def forget_probe_workers(*names: str) -> None:
    """Remove the registry rows a probe's fake workers left behind.

    EVERY claim endpoint calls db.touch_worker, so claiming as `probeA` CREATES
    a `probeA` row -- enabled, with an empty base_url. fleet.stale_workers
    reports any ENABLED row silent for 30 minutes and does not care whether it
    has a base_url, so a probe that does not clean up puts a permanent "stack
    has stopped taking work" warning on the operator's panel. An alert that
    fires for something nobody deployed is how people learn to ignore the
    alert -- and worker-down alerting is the whole of spec phase 5.
    """
    for name in names:
        try:
            api(f"/downloader/workers/{name}", "DELETE")
        except urllib.error.HTTPError as exc:
            if exc.code != 404:
                raise


def sql(query: str) -> str:
    """Read the container's DB THROUGH the container.

    Never from the host: opening /db/seekr.db from Windows leaves it unreadable
    to every other process until a restart. The `sh -c` wrapper stops Git Bash
    rewriting the leading-slash path into a Windows one.
    """
    out = subprocess.run(
        ["docker", "exec", "seekr", "sh", "-c",
         f'sqlite3 "$SEEKR_DB_PATH" {json.dumps(query)}'],
        capture_output=True, check=True, **_TEXT)
    return out.stdout.strip()


def claims_of(worker: str) -> list[int]:
    return [int(x) for x in sql(
        f"SELECT album_id FROM album_claims WHERE worker = '{worker}';"
    ).splitlines() if x.strip()]


# ---------------------------------------------------------------------------


def cmd_workers() -> int:
    """Both stacks are registered, reachable, and in the fan-out."""
    fails = []
    reg = {w["name"]: w for w in api("/downloader/workers")["workers"]}
    for name, url in STACKS.items():
        row = reg.get(name)
        if row is None:
            fails.append(f"{name} is not in the worker registry")
        elif (row.get("base_url") or "").strip() != url:
            fails.append(f"{name} base_url is {row.get('base_url')!r}, expected {url!r}")
        elif not row.get("enabled"):
            fails.append(f"{name} is registered but disabled")
        else:
            print(f"ok    {name} registered at {url}")

    status = api("/downloader/status")
    workers = status.get("workers") or {}
    # THE TRAP: resolve_workers returns registry rows only when at least one
    # carries a base_url, and otherwise falls back to SOULARR_URL as `default`.
    # Register stack 2 alone and stack 1 silently leaves the fan-out -- it keeps
    # claiming and downloading while Seekr stops polling it.
    if set(workers) != set(STACKS):
        fails.append(f"fan-out covers {sorted(workers)}, expected {sorted(STACKS)}")
    else:
        print(f"ok    the fan-out covers exactly {sorted(workers)}")

    for name in STACKS:
        if name in workers and not workers[name].get("reachable"):
            fails.append(f"{name} is not reachable: {workers[name].get('error')}")
    if status.get("worker_count") != len(STACKS):
        fails.append(f"worker_count is {status.get('worker_count')}, "
                     f"expected {len(STACKS)}")
    else:
        print(f"ok    worker_count is {len(STACKS)}")

    for f in fails:
        print(f"FAIL  {f}")
    return 1 if fails else 0


def cmd_disjoint() -> int:
    """No album is held by two workers, and both workers hold some.

    `album_claims.album_id` is the PRIMARY KEY, so a double claim cannot be
    stored -- which means this probe is not testing SQLite. It is testing that
    the two stacks are really both working the ONE queue: a fleet where stack 2
    never claims anything looks identical to a healthy one in every per-stack
    view, and only the broker can tell them apart.
    """
    fails = []

    dupes = sql("SELECT album_id, count(*) FROM album_claims "
                "GROUP BY album_id HAVING count(*) > 1;")
    if dupes:
        fails.append(f"albums claimed more than once: {dupes}")
    else:
        print("ok    no album has two claim rows")

    rows = sql("SELECT worker, count(*) FROM album_claims "
               "WHERE expires_at > strftime('%s','now') GROUP BY worker;")
    held = {}
    for line in [ln for ln in rows.splitlines() if ln.strip()]:
        worker, n = line.rsplit("|", 1)
        held[worker] = int(n)
    print(f"      live claims: {held or 'none'}")

    for name in STACKS:
        if held.get(name, 0) <= 0:
            fails.append(f"{name} holds no live claims -- it is registered but is not "
                         f"taking work. Check its log for claim/search activity.")
    if all(held.get(n, 0) > 0 for n in STACKS):
        print("ok    every stack is holding work")

    # GET /wanted is unchanged by claiming, deliberately: it is the operator's
    # and the UI's view of the queue, and filtering it would be a silent
    # contract break for everything else that reads it (spec 5.2).
    #
    # It returns a BARE LIST, not {"albums": [...]}. POST /wanted/claim returns
    # the wrapped form.
    listed = api("/wanted")
    assert isinstance(listed, list), f"GET /wanted returned {type(listed).__name__}"
    served = {a["id"] for a in listed}
    # Asserted as "every claimed album is STILL LISTED", not as a count against
    # a COUNT(*): get_all_wanted_missing excludes blocked artists via
    # _blocked_predicate, so a raw count of wanted/monitored/unowned rows is
    # legitimately larger whenever anything is blocked, and a count comparison
    # would fail for a reason that has nothing to do with claiming.
    # Restricted to claims on albums that are STILL WANTED. A lease can outlive
    # its album's wanted-ness perfectly legitimately: a stack that imports an
    # album un-wants it, and any lease another stack holds on it is simply stale
    # until it expires or is released. That is the album leaving the queue, not
    # GET /wanted filtering it -- which is the only thing this check is about.
    claimed = {int(x) for x in sql(
        "SELECT c.album_id FROM album_claims c JOIN albums a ON a.id = c.album_id "
        "WHERE c.expires_at > strftime('%s','now') AND a.wanted = 1;"
    ).splitlines() if x.strip()}
    hidden = sorted(claimed - served)
    if hidden:
        fails.append(f"claimed albums {hidden[:5]} are missing from GET /wanted; "
                     f"claiming must not filter the queue view")
    else:
        print(f"ok    GET /wanted still lists all {len(claimed)} claimed album(s) "
              f"among its {len(served)}")

    # THE ASSERTION THAT MATTERS, and the one this probe was missing.
    #
    # Everything above checks that CLAIMS are disjoint. They were -- and the
    # fleet was still broken, because the WORK was not. On 2026-09-01 the
    # continuous-mode backlog refresher fetched the whole wanted list instead of
    # claiming, so fifteen minutes into a run each stack was working every album
    # in the queue and un-wanting the ones it could not find, including albums
    # leased to the other stack. This probe passed twenty minutes before that was
    # noticed. Testing the mechanism rather than what the mechanism serves is the
    # exact trap the design's 12 warns about.
    #
    # So: cross-reference each stack's OWN log against who holds the lease.
    leases = {}
    for line in sql("SELECT album_id, worker FROM album_claims;").splitlines():
        if "|" in line:
            aid, worker = line.rsplit("|", 1)
            leases[int(aid)] = worker
    trespass = []
    for name in STACKS:
        out = subprocess.run(
            ["docker", "compose", "logs", name, "--since", "30m"],
            cwd=str(TESTENV), capture_output=True, **_TEXT)
        lines = out.stdout.splitlines()
        # NO EXCEPTIONS ANY MORE. This used to excuse albums the stack had a
        # `.staging/<id>/` import line for, because two real behaviours made
        # honest un-wants look like trespass:
        #
        #   - a restart resumed an import whose lease had already been released,
        #     and the import seam did not notice; and
        #   - _drop_from_wanted released the lease BEFORE the DELETE, so another
        #     stack could claim the album in that window and have it un-wanted
        #     underneath it.
        #
        # Both are fixed -- the seam re-claims (4b543a4) and the drop is now
        # delete-then-release -- so the exception is no longer a kindness, it is
        # a hole: it would hide a regression of exactly the thing it was working
        # around. If a future run makes you want it back, the honest move is
        # almost certainly to fix the seam it would be excusing.
        for line in lines:
            m = re.search(r"Removed album (\d+) from Seekr wanted list", line)
            if not m:
                continue
            aid = int(m.group(1))
            holder = leases.get(aid)
            if holder is not None and holder != name:
                trespass.append((name, aid, holder))
    if trespass:
        shown = "; ".join(f"{w} un-wanted album {a} held by {h}"
                          for w, a, h in trespass[:5])
        fails.append(f"{len(trespass)} album(s) were worked by a stack that did not "
                     f"hold the lease: {shown}")
    else:
        print(f"ok    no stack un-wanted an album another stack holds "
              f"({len(leases)} lease(s) checked)")

    for f in fails:
        print(f"FAIL  {f}")
    return 1 if fails else 0


def fixture(action: str) -> list[int]:
    """Run fleet_fixture.py inside the seekr container.

    Copied in per call rather than baked into the image, exactly as the rest of
    e2e-harness/ works. `-T` because there is no TTY here and compose would
    otherwise refuse.
    """
    subprocess.run(["docker", "compose", "cp",
                    "e2e-harness/fleet_fixture.py", "seekr:/tmp/fleet_fixture.py"],
                   cwd=str(TESTENV), check=True, capture_output=True)
    out = subprocess.run(
        ["docker", "compose", "exec", "-T", "-e", "PYTHONPATH=/app:/tmp",
         "seekr", "python", "/tmp/fleet_fixture.py", action],
        cwd=str(TESTENV), check=True, capture_output=True, **_TEXT)
    return [int(tok) for tok in out.stdout.split() if tok.strip().isdigit()]


def cmd_guard() -> int:
    """Two duplicate ARTIST rows, one album title, two workers -> never both.

    This is the shape that actually produces the cross-stack collision: two
    artist rows for one real artist, each with an album of the same title.
    Different artist_id, same NAME, one destination directory at PN's Ship --
    and neither stack can see the other's copy.
    """
    fails = []
    fixture("drop")
    album_ids = fixture("make")
    if len(album_ids) != 2:
        print(f"FAIL  fixture produced {album_ids}, expected two album ids")
        return 1
    print(f"ok    fixture: two artist rows named {FIXTURE_NAME!r}, albums {album_ids}")
    try:
        # The fixture must be CLAIMABLE, or the guard is never consulted and
        # every assertion below passes for the wrong reason.
        seed = api("/wanted/claim", "POST", {"worker": "probeSeed", "limit": CLAIM_LIMIT_MAX})
        offered_ids = {a["id"] for a in seed.get("albums", [])}
        api("/wanted/claim/release", "POST",
            {"worker": "probeSeed", "album_ids": sorted(offered_ids)})
        if not set(album_ids) & offered_ids:
            print("FAIL  neither fixture album is claimable at all (wanted, "
                  "monitored, unowned, unblocked?) -- the guard would not be "
                  "consulted and this probe would pass for the wrong reason")
            return 1
        print("ok    the fixture albums are claimable")

        # Worker A takes one, through the real endpoint.
        got_a = api("/wanted/claim", "POST", {"worker": "probeA", "limit": CLAIM_LIMIT_MAX})
        all_a = {a["id"] for a in got_a.get("albums", [])}
        held_a = all_a & set(album_ids)
        if not held_a:
            fails.append("probeA was offered neither fixture album")
        else:
            keep = sorted(held_a)[0]
            api("/wanted/claim/release", "POST",
                {"worker": "probeA", "album_ids": sorted(all_a - {keep})})
            twin = [i for i in album_ids if i != keep][0]
            print(f"ok    probeA holds {keep}; its twin is {twin}")

            # Worker B must never be offered the twin.
            got_b = api("/wanted/claim", "POST", {"worker": "probeB", "limit": CLAIM_LIMIT_MAX})
            offered_b = {a["id"] for a in got_b.get("albums", [])}
            if twin in offered_b:
                fails.append(f"probeB was offered album {twin}, whose Artist/Album "
                             f"is already claimed by probeA -- the collision guard "
                             f"did not fire")
            else:
                print("ok    the twin was withheld from the second worker")
            api("/wanted/claim/release", "POST",
                {"worker": "probeB", "album_ids": sorted(offered_b)})

            # ...but the SAME worker may hold both, and must keep being able to:
            # its own atomic beets publish already handles that case, and
            # refusing it would make a single stack worse than it is today.
            got_a2 = api("/wanted/claim", "POST", {"worker": "probeA", "limit": CLAIM_LIMIT_MAX})
            offered_a2 = {a["id"] for a in got_a2.get("albums", [])}
            if twin not in offered_a2:
                fails.append(f"probeA was NOT offered album {twin}; one worker "
                             f"holding both rows is allowed and must stay allowed")
            else:
                print("ok    one worker may still hold both rows")

            # The payload contract: a claimed album carries media. A missing key
            # raises KeyError in Soularr's matcher, _admit_one catches it as a
            # crash, and the crash path accounts the album as a miss -- which
            # UN-WANTS it. See the 2026-08-31 claim-payload-contract handoff.
            sample = got_a2.get("albums") or got_a.get("albums") or []
            missing = [a.get("id") for a in sample if "media" not in a]
            if missing:
                fails.append(f"claimed albums {missing[:3]} carry no 'media' key")
            elif sample:
                print(f"ok    all {len(sample)} claimed albums carry 'media'")
    finally:
        # EVERYTHING each probe worker still holds, read back from the claims
        # table rather than from what this function remembers offering. The
        # probe claims with a large limit several times over, so releasing only
        # the fixture ids would leave real albums leased to a worker that will
        # never renew them -- starving both stacks for the full 600s TTL, caused
        # by the probe that was checking for starvation.
        for w in ("probeSeed", "probeA", "probeB"):
            try:
                mine = claims_of(w)
                if mine:
                    api("/wanted/claim/release", "POST",
                        {"worker": w, "album_ids": mine})
            except Exception as exc:                       # noqa: BLE001
                print(f"      WARNING: could not release {w}'s claims: {exc}")
        fixture("drop")
        forget_probe_workers("probeSeed", "probeA", "probeB")

    for f in fails:
        print(f"FAIL  {f}")
    return 1 if fails else 0


def cmd_expiry() -> int:
    """A dead stack's albums return to the pool, still wanted.

    The album is UNTOUCHED by expiry: it was and remains wanted, and simply
    becomes claimable again. The reaper is deliberately incapable of un-wanting
    anything -- it never hears from the worker, so it cannot know an album was
    unobtainable, only that a stack went silent.
    """
    fails = []
    victim = sql("SELECT album_id FROM album_claims WHERE worker = 'soularr2' "
                 "AND expires_at > strftime('%s','now') LIMIT 1;")
    if not victim:
        print("FAIL  soularr2 holds no live claim to expire; give the fleet work "
              "first (PER_ARTIST=25 ./mark-wanted.sh)")
        return 1
    victim = int(victim)
    was_wanted = sql(f"SELECT wanted FROM albums WHERE id = {victim};")
    print(f"      victim album {victim}, wanted={was_wanted}")
    if was_wanted != "1":
        print("FAIL  the victim album is not wanted; pick another")
        return 1

    # Backdate rather than wait out the 600s TTL. The reaper's own comparison
    # is against now, so a past expiry is exactly what a silent worker produces.
    sql(f"UPDATE album_claims SET expires_at = strftime('%s','now') - 1 "
        f"WHERE album_id = {victim};")
    print("      backdated the lease; waiting up to 90s for the reaper")

    deadline = time.time() + 90
    reaped = False
    while time.time() < deadline:
        if not sql(f"SELECT 1 FROM album_claims WHERE album_id = {victim};"):
            reaped = True
            break
        time.sleep(5)
    if not reaped:
        fails.append(f"claim on album {victim} was not reaped within 90s "
                     f"(CLAIM_REAP_INTERVAL_SECONDS is 60)")
    else:
        print(f"ok    the expired claim was reaped")

    still = sql(f"SELECT wanted FROM albums WHERE id = {victim};")
    if still != "1":
        fails.append(f"album {victim} is wanted={still} after expiry -- the reaper "
                     f"must NEVER un-want an album (design D5)")
    else:
        print(f"ok    album {victim} is still wanted after its lease expired")

    offered: set[int] = set()   # bound BEFORE the try: the finally reads it
    if not fails:
        # Claimed as a PROBE worker, never as `soularr`. Claiming on the real
        # stack's behalf would hand it albums its daemon does not know it holds,
        # so it would never renew them and they would sit locked out of the
        # other stack for the full 600s TTL -- the exact over-claiming
        # starvation _claim_limit exists to prevent, caused by the probe.
        try:
            got = api("/wanted/claim", "POST",
                      {"worker": "probeExpiry", "limit": CLAIM_LIMIT_MAX})
            offered = {a["id"] for a in got.get("albums", [])}
            if victim in offered:
                print("ok    another worker can claim it now")
            else:
                # Not necessarily a fault: the collision guard, or a real stack
                # having re-claimed it first, are both legitimate. Say which.
                holder = sql(f"SELECT worker FROM album_claims "
                             f"WHERE album_id = {victim};")
                if holder:
                    print(f"ok    already re-claimed by {holder}")
                else:
                    fails.append(f"album {victim} is claimable by nobody after expiry")
        finally:
            # EVERYTHING it was offered, not just the victim: a probe that
            # releases one album leaves the rest leased to a worker that will
            # never renew them, starving both real stacks for 10 minutes.
            if offered:
                api("/wanted/claim/release", "POST",
                    {"worker": "probeExpiry", "album_ids": sorted(offered)})
            forget_probe_workers("probeExpiry")

    for f in fails:
        print(f"FAIL  {f}")
    return 1 if fails else 0


def _sweep() -> list:
    """Run one alert_sweep in the container, capturing what it would send.

    The notifier is replaced with a lambda that just says yes, so no ntfy topic
    is needed and nothing is pushed at anybody -- the DECISION is what this
    probe is about. Task 5 step 5 of the plan is what proves a real message
    actually leaves the building.
    """
    # Joined rather than written with escapes: a "\n" inside this file has been
    # eaten twice by shell heredocs while editing it, producing a raw newline in
    # a string literal and a syntax error. Nothing here needs an escape now.
    script = "\n".join([
        "import json, fleet, main",
        "sent = fleet.alert_sweep(main.db, main.settings_catalog,",
        "                         notifier=lambda *a, **k: True)",
        "print(json.dumps(sent))",
    ])
    out = subprocess.run(
        ["docker", "compose", "exec", "-T", "-e", "PYTHONPATH=/app",
         "seekr", "python", "-c", script],
        cwd=str(TESTENV), check=True, capture_output=True, **_TEXT)
    return json.loads(out.stdout.strip().splitlines()[-1])


def cmd_stale() -> int:
    """A stopped stack becomes stale, and alerts exactly once.

    Everything in tests/test_fleet_alerts.py runs against a hand-written
    last_seen. What only a live run can show is that a REAL registry row parses
    back and that the sweep reaches it through the deployed code path.
    """
    fails = []
    # THE SWEEP'S OWN PRECONDITIONS, both of them. alert_sweep returns []
    # immediately without a URL (nowhere to send) AND without the switch, which
    # now defaults OFF so that setting a notification URL for anything else does
    # not start paging about download stacks. The test environment sets neither. Without this the probe watches
    # the sweep decline to do anything and reports that as a failure to alert.
    #
    # Set as a DB OVERRIDE, which is what the Settings page writes, so the real
    # resolve_effective path is exercised rather than bypassed. Removed in the
    # finally below; the notifier is captured either way, so nothing is sent to
    # the URL and it need not exist.
    sql("INSERT OR REPLACE INTO settings (key, value, updated_at) VALUES "
        "('config.SEEKR_NTFY_URL', 'https://ntfy.invalid/probe', datetime('now')), "
        "('config.SEEKR_ALERT_ON_WORKER_DOWN', '1', datetime('now'));")
    try:
        return _stale_body(fails)
    finally:
        sql("DELETE FROM settings WHERE key IN "
            "('config.SEEKR_NTFY_URL', 'config.SEEKR_ALERT_ON_WORKER_DOWN');")


def _stale_body(fails: list) -> int:
    # Backdate rather than wait 30 minutes. last_seen is what stale_workers
    # reads, so a backdated stamp is indistinguishable from a stack that
    # genuinely went quiet -- the same shortcut cmd_expiry takes.
    sql("UPDATE download_workers SET last_seen = "
        "strftime('%Y-%m-%dT%H:%M:%S', 'now', '-45 minutes') || '+00:00' "
        "WHERE name = 'soularr2';")
    sql("DELETE FROM fleet_alerts WHERE key = 'worker:soularr2';")

    first = _sweep()
    # Asserted as "soularr2 is among them", not "it is the only one": a real
    # fleet can legitimately have another stack down at the same moment, and a
    # probe that demands an otherwise-perfect fleet fails for reasons that have
    # nothing to do with what it is testing.
    mine = [a for a in first if a["key"] == "worker:soularr2"]
    if not mine:
        fails.append(f"soularr2 did not alert; the sweep decided "
                     f"{[a['key'] for a in first]}")
    elif mine[0]["kind"] != "down":
        fails.append(f"soularr2 alerted as {mine[0]['kind']!r}, expected 'down'")
    elif "soularr2" not in mine[0]["message"]:
        fails.append(f"the alert does not name the worker: {mine[0]['message']}")
    else:
        print(f"ok    a stalled stack alerts: {mine[0]['message'][:70]}...")

    second = _sweep()
    if second:
        fails.append(f"the second sweep alerted again: {second} -- a stack stays "
                     f"down until somebody fixes it, and one alert per sweep is "
                     f"how an operator learns to mute the channel")
    else:
        print("ok    a second sweep says nothing")

    # Recovery: let the REAL daemon stamp last_seen again by claiming.
    subprocess.run(["docker", "compose", "restart", "soularr2"],
                   cwd=str(TESTENV), check=True, capture_output=True, **_TEXT)
    print("      restarted soularr2; waiting for it to claim")
    deadline = time.time() + 240
    recovered = False
    while time.time() < deadline:
        rec = _sweep()
        if rec:
            if [a["kind"] for a in rec] == ["recovered"]:
                print("ok    recovery alerts once")
                recovered = True
            else:
                fails.append(f"recovery sweep decided {[a['kind'] for a in rec]}")
            break
        time.sleep(10)
    if not recovered and not fails:
        fails.append("soularr2 never came back within 240s, so recovery was "
                     "not exercised")

    for f in fails:
        print(f"FAIL  {f}")
    return 1 if fails else 0


COMMANDS = {"workers": cmd_workers, "disjoint": cmd_disjoint,
            "guard": cmd_guard, "expiry": cmd_expiry, "stale": cmd_stale}


def main(argv: list[str]) -> int:
    if len(argv) != 2 or argv[1] not in COMMANDS:
        print(f"usage: {argv[0]} {{{'|'.join(COMMANDS)}}}", file=sys.stderr)
        return 2
    rc = COMMANDS[argv[1]]()
    print("PASS" if rc == 0 else "FAILED")
    return rc


if __name__ == "__main__":
    sys.exit(main(sys.argv))
