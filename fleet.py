"""The download fleet: who the workers are, and calling all of them at once.

`downloader.py` already talks to ONE Soularr and needs no changes -- every
function there takes `base_url` as a parameter. This module supplies the list
and folds the answers, so the two concerns stay apart: downloader.py knows how
to talk to a stack, fleet.py knows how many there are.
"""

from __future__ import annotations

import logging
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from typing import Callable, NamedTuple

import downloader

log = logging.getLogger("seekr.fleet")

# Fan-out is parallel. Sequentially, N workers each with downloader.py's 5s read
# timeout would make the status panel's worst case N x 5s, and the panel polls.
_MAX_FANOUT_WORKERS = 8


class Worker(NamedTuple):
    name: str
    base_url: str
    api_key: str


def resolve_workers(db, settings_catalog) -> list[Worker]:
    """The stacks Seekr should talk to, in name order.

    Registry rows that carry a base_url ARE the fleet. When there are none, the
    single SOULARR_URL / SOULARR_API_KEY pair stands in as a worker called
    `default`, so a deployment that never touches the registry behaves exactly
    as it did before phase 2 -- that back-compat is a hard requirement, not a
    convenience.

    A row with an EMPTY base_url is deliberately not a worker. touch_worker
    creates such rows for stacks that start claiming before an operator
    registers them: they belong in the fleet view (an unexpected stack is
    exactly what an operator needs to see) but they cannot be queried, and
    including them would render them as permanently unreachable.
    """
    rows = db.list_workers(enabled_only=True)
    workers = [
        Worker(r["name"], r["base_url"], r["api_key"])
        for r in rows if (r["base_url"] or "").strip()
    ]
    if workers:
        return workers
    base_url = settings_catalog.resolve_effective(db, "SOULARR_URL")
    if not base_url:
        return []
    api_key = settings_catalog.resolve_effective(db, "SOULARR_API_KEY") or ""
    return [Worker("default", base_url, api_key)]


def fan_out(workers: list[Worker], call: Callable[[Worker], dict]) -> dict:
    """Run `call` for every worker in parallel; return {name: result}.

    A worker whose call RAISES gets a rendered error rather than taking the
    whole fan-out down. downloader.py's functions are already written never to
    raise, so this is a backstop for a bug in them -- but the panel polls, and
    one malformed worker must not blank the page for the rest.
    """
    if not workers:
        return {}

    def _one(worker: Worker) -> tuple[str, dict]:
        try:
            return worker.name, call(worker)
        except Exception as exc:                      # noqa: BLE001
            log.exception("fleet call failed for worker %s", worker.name)
            return worker.name, {
                "configured": True,
                "reachable": False,
                "error": f"seekr failed to query this worker: {exc}",
            }

    with ThreadPoolExecutor(
        max_workers=min(_MAX_FANOUT_WORKERS, len(workers)),
        thread_name_prefix="fleet",
    ) as pool:
        return dict(pool.map(_one, workers))


# The live gauges the status panel renders. Summed across reachable workers so
# the pool's numbers describe the POOL: at N=2 one stack's `pending` is half the
# answer, and the panel has nowhere else to say so. A gauge no reachable worker
# reports is left ABSENT rather than set to 0 -- the panel renders absent as
# '—' and 0 as '0', and a Soularr build predating a field must not be made to
# claim an empty queue.
_POOL_GAUGES = ("admitted", "transferring", "pending", "importing")


def _representative(results: dict, up: list[str]) -> str:
    """The worker whose flat keys stand in for the pool's.

    The freshest healthy one: `state`, `version`, `cycle`, `slskd_healthy` and
    `force_import` describe a single daemon and cannot be aggregated, so the
    pool answers with the stack most likely to be telling the truth right now.
    Falls back to any worker when none is up, purely so the shape stays whole.
    """
    candidates = up or sorted(results)

    def key(name: str):
        age = results[name].get("heartbeat_age")
        has_age = isinstance(age, (int, float)) and not isinstance(age, bool)
        return (not has_age, age if has_age else 0.0, name)

    return min(candidates, key=key)


def _numbers(results: dict, names, key: str) -> list:
    """Every numeric value of `key` across `names`. Bools are not numbers here:
    bool is an int in Python, and a flag folded into a sum reads as a count."""
    out = []
    for name in names:
        value = results[name].get(key)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            continue
        out.append(value)
    return out


# A worker claims or renews at least every claim_renew_interval (60s), so half
# an hour of silence is ~30 missed heartbeats: comfortably not a blip, and well
# short of the point where an operator would rather have found out sooner.
STALE_WORKER_SECONDS = 1800


def stale_workers(db, *, max_silence_seconds=STALE_WORKER_SECONDS,
                  now=None) -> list[dict]:
    """Enabled workers that have not claimed, renewed or released recently.

    This catches the failure a reachability check CANNOT: a stack whose API
    still answers but whose daemon has stopped taking work. At two stacks that
    is half the fleet's throughput gone while every panel reads healthy and the
    wanted list still drains -- just at half rate, with nothing saying why.

    Disabled workers are never reported: an operator who took a stack out does
    not want to be told about it on every poll, and an alert that fires for an
    intended state teaches people to ignore the alert.
    """
    now = now or datetime.now(timezone.utc)
    out = []
    for row in db.list_workers(enabled_only=True):
        try:
            seen = datetime.fromisoformat(row["last_seen"])
        except (TypeError, ValueError):
            # An unparseable stamp is not evidence of silence. Skip it rather
            # than alerting on a formatting bug.
            log.warning("worker %s has an unparseable last_seen: %r",
                        row["name"], row.get("last_seen"))
            continue
        if seen.tzinfo is None:
            seen = seen.replace(tzinfo=timezone.utc)
        silent = (now - seen).total_seconds()
        if silent > max_silence_seconds:
            out.append({"name": row["name"], "last_seen": row["last_seen"],
                        "silent_for": silent})
    return sorted(out, key=lambda w: w["name"])


def status(db, settings_catalog, *, status_fn=None) -> dict:
    """Pool status, with each worker's own status beside it.

    The TOP-LEVEL keys are the pool view and keep the exact shape
    downloader.status returns for one stack, because web.py's panel reads them
    flat and an existing deployment must keep rendering unchanged. Per-worker
    detail is additive, under `workers`.

    The pool is reachable while ANY worker is (spec 7.2). At N=2 reporting a
    fleet as down because one stack died would call a 50% capacity loss a total
    outage, and an operator would go looking for the wrong fault.
    """
    status_fn = status_fn or downloader.status
    workers = resolve_workers(db, settings_catalog)
    if not workers:
        return {
            "configured": False,
            "reachable": False,
            "error": "no download workers: set SOULARR_URL or register one",
            "workers": {},
            "worker_count": 0,
            "workers_up": 0,
            "workers_down": 0,
            # Always present: web.py's view copies it through an ALLOWLIST, and
            # an absent key would reach the template as Undefined -- falsy --
            # hiding the warning forever rather than erroring once.
            "stale_workers": [],
        }
    results = fan_out(workers, lambda w: status_fn(w.base_url))
    up = sorted(n for n, r in results.items() if r.get("reachable"))
    down = sorted(n for n in results if n not in up)

    # Start from one worker's whole payload rather than building a fresh dict:
    # `_downloader_view` is an ALLOWLIST over flat keys (exists, state, version,
    # force_import, ...), and anything missing reaches the template as Undefined
    # -- which is falsy, so a pool dict carrying only configured/reachable would
    # render every fleet as "No daemon" with no error anywhere.
    pool = dict(results[_representative(results, up)])
    pool.update({
        "configured": True,
        "reachable": bool(up),
        "workers": results,
        "worker_count": len(workers),
        "workers_up": len(up),
        "workers_down": len(down),
        "error": None,
    })

    # A daemon exists if ANY live stack has one, and the pool is stale only when
    # EVERY live stack is: the panel treats `stale` as Down regardless of state,
    # so one frozen daemon beside a healthy one must not read as a dead fleet.
    pool["exists"] = any(results[n].get("exists") for n in up)
    pool["stale"] = bool(up) and all(results[n].get("stale") for n in up)
    ages = _numbers(results, up, "heartbeat_age")
    # The FRESHEST, not the worst: the honest pool-level answer to "is anything
    # alive" -- the per-worker rows carry each stack's own.
    pool["heartbeat_age"] = min(ages) if ages else None

    for gauge in _POOL_GAUGES:
        values = _numbers(results, up, gauge)
        if values:
            pool[gauge] = sum(values)
        else:
            pool.pop(gauge, None)

    if down:
        # Name the SHAPE of the degradation, not one worker's message. With a
        # fleet, "connection refused" from whichever worker answered last tells
        # an operator nothing about how much capacity is gone.
        pool["error"] = (
            f"{len(down)} of {len(workers)} download stack(s) unreachable: "
            + ", ".join(down)
        )
    # Independent of reachability on purpose: a stack whose API answers while
    # its daemon has stopped claiming is invisible to every other signal here.
    pool["stale_workers"] = stale_workers(db)
    return pool


def _fold_errors(results: dict) -> str | None:
    """One message from the workers' own, or None.

    A reachable stack still reports things the pool cannot infer -- a snapshot
    too old to believe, a Soularr with no /api/queue. Nothing is unreachable in
    those cases, so the pool has no message of its own, and dropping the
    worker's would leave the page's notice blank. At N=1 it passes through
    verbatim, which is what keeps the single-stack wording unchanged.
    """
    named = [(n, results[n].get("error")) for n in sorted(results)]
    named = [(n, e) for n, e in named if e]
    if not named:
        return None
    if len(results) == 1:
        return named[0][1]
    return "; ".join(f"{n}: {e}" for n, e in named)


def queue(db, settings_catalog, *, queue_fn=None) -> dict:
    """Every worker's live queue, unioned, each album tagged with its worker.

    `supported` is True when ANY worker answers /api/queue, for the same reason
    the pool is reachable while any worker is: one old or wedged stack must not
    hide the live state of the rest. `stale` is the mirror image -- true only
    when EVERY live worker's snapshot is too old, since one frozen stack must
    not cost the operator the live column for the others.
    """
    queue_fn = queue_fn or downloader.queue
    workers = resolve_workers(db, settings_catalog)
    if not workers:
        # A fleet with no workers IS an unconfigured downloader, and
        # downloader.py already owns that answer -- shape, wording and all.
        # Inventing a second phrasing here would give the Queue page two ways
        # to say the same thing and let them drift apart.
        result = dict(queue_fn(None, None))
        result.setdefault("albums", [])
        result.update({"workers": {}, "worker_count": 0})
        return result
    results = fan_out(workers, lambda w: queue_fn(w.base_url, w.api_key))
    albums = []
    for name in sorted(results):
        for album in (results[name].get("albums") or []):
            # Tagged, not merged blindly: "which stack is pulling this" is the
            # question the Queue page exists to answer once there is more than
            # one. Copied so a worker's own result dict is never mutated.
            albums.append({**album, "worker": name})
    up = [n for n, r in results.items() if r.get("reachable")]
    down = sorted(n for n in results if n not in up)
    return {
        "configured": True,
        "reachable": bool(up),
        "supported": any(r.get("supported") for r in results.values()),
        "stale": bool(up) and all(results[n].get("stale") for n in up),
        "albums": albums,
        "workers": results,
        "worker_count": len(workers),
        "error": (f"{len(down)} of {len(workers)} download stack(s) "
                  f"unreachable: " + ", ".join(down)) if down
                 else _fold_errors(results),
    }


def _command_error(action, workers, results, failed) -> str | None:
    """Why a control action did not take, in the terms the operator needs.

    At ONE stack its own message is the whole truth: "1 of 1 stack(s) did not
    accept 'pause': default" tells an operator nothing they did not already
    know, and hides the "Soularr unreachable: timed out" that would. With a
    fleet the shape leads -- how much capacity refused -- with each stack's own
    reason beside its name.
    """
    if not failed:
        return None
    details = []
    for name in failed:
        body = results[name].get("body") or {}
        details.append((name, body.get("error") or results[name].get("error")))
    if len(workers) == 1:
        return (details[0][1]
                or f"the download stack did not accept '{action}'")
    return (f"{len(failed)} of {len(workers)} stack(s) did not accept "
            f"'{action}': "
            + ", ".join(f"{n} ({m})" if m else n for n, m in details))


def command(db, settings_catalog, action, *, worker=None,
            command_fn=None) -> tuple[int, dict]:
    """Send a control action to the whole pool, or to one named worker.

    Status codes carry the fleet-shaped outcome, because "did my pause take
    effect" now has three answers rather than two:
      200 - every targeted worker accepted it
      207 - some did, some did not (partial; the body names which)
      502 - none did, and at least one blamed its upstream
      400 - none did, and every one of them said "you have not configured this"
      404 - the named worker is not a registered, enabled, reachable stack

    404 rather than a silent success matters: an operator pausing a mistyped
    worker name would otherwise believe a stack was paused while it carried on
    downloading.
    """
    command_fn = command_fn or downloader.command
    workers = resolve_workers(db, settings_catalog)
    if worker is not None:
        workers = [w for w in workers if w.name == worker]
        if not workers:
            return 404, {"error": f"no such download worker: {worker}",
                         "results": {}, "ok": 0, "failed": []}
    if not workers:
        # A fleet with no workers IS an unconfigured downloader, and
        # downloader.command already owns that answer -- its 400, and its
        # wording. Asking it rather than inventing a second phrasing keeps the
        # single-stack contract exactly: a configuration fault stays a 400, and
        # never becomes a 502 that sends an operator hunting a dead host.
        code, body = command_fn(None, None, action)
        return code, {**body, "results": {}, "ok": 0, "failed": []}

    def _call(w: Worker) -> dict:
        code, body = command_fn(w.base_url, w.api_key, action)
        return {"code": code, "body": body}

    results = fan_out(workers, _call)
    # fan_out's error backstop returns a dict with NO `code`, so a worker whose
    # call raised falls into `failed` on its own -- which is the right answer
    # and needs no extra branch.
    ok = [n for n, r in results.items() if r.get("code") == 200]
    failed = sorted(n for n in results if n not in ok)
    if not ok:
        # A UNANIMOUS 4xx is carried up rather than flattened to 502: every
        # stack saying "set SOULARR_API_KEY" is a configuration fault, and
        # relabelling it as a bad gateway sends the operator to look for a dead
        # host. A mixed or 5xx outcome is a genuine upstream failure.
        codes = {r.get("code") for r in results.values()}
        only = codes.pop() if len(codes) == 1 else None
        code = only if isinstance(only, int) and 400 <= only < 500 else 502
    elif failed:
        code = 207
    else:
        code = 200
    return code, {"results": results, "ok": len(ok), "failed": failed,
                  "error": _command_error(action, workers, results, failed)}


def stats(db, settings_catalog, *, window=None, stats_fn=None) -> dict:
    """Per-worker stats plus summed totals.

    Only int/float values are summed, and bools are excluded (bool is an int in
    Python, and summing "enabled" flags produces a number that looks like a
    count). Anything else -- a window label, a list of recent albums -- is left
    to the per-worker breakdown rather than folded into a total that would be
    meaningless.

    An unreachable worker still appears under `workers`. Dropping it would make
    a stack producing nothing and a stack Seekr cannot reach look identical in
    the totals, and those are entirely different faults.
    """
    stats_fn = stats_fn or downloader.stats
    workers = resolve_workers(db, settings_catalog)
    if not workers:
        return {"workers": {}, "totals": {}, "worker_count": 0,
                "reachable": False,
                "error": "no download workers: set SOULARR_URL or register one"}
    results = fan_out(
        workers, lambda w: stats_fn(w.base_url, w.api_key, window=window))
    totals: dict = {}
    for result in results.values():
        if not result.get("reachable"):
            continue
        for key, value in (result.get("totals") or {}).items():
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                continue
            totals[key] = totals.get(key, 0) + value
    down = sorted(n for n, r in results.items() if not r.get("reachable"))
    return {
        "workers": results,
        "totals": totals,
        "worker_count": len(workers),
        "reachable": any(r.get("reachable") for r in results.values()),
        "error": (f"{len(down)} of {len(workers)} download stack(s) "
                  f"unreachable: " + ", ".join(down)) if down else None,
    }
