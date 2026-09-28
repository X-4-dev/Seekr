"""downloader.py - thin HTTP proxy to a Soularr downloader's control API.

seekr is the control plane for a Soularr instance running on the tailnet
(see the Soularr<->seekr integration contract). Soularr exposes an
unauthenticated ``GET /api/status`` plus three key-gated ``POST`` controls
(``/api/run|pause|resume``), a ``GET /api/stats`` for historical statistics,
and a ``GET /stream`` SSE log tail. This module is the small, network-only
shim that the routes in main.py and web.py call: it shapes Soularr's
responses into structured dicts the UI can render and *never raises* on a
network fault — an unreachable or misconfigured downloader is a normal,
displayable state, not a 500.

Config resolution (SOULARR_URL / SOULARR_API_KEY) stays in main.py/web.py
so this module has no DB/settings dependency and is unit-testable with a
fake HTTP client. Entry points: :func:`status`, :func:`queue`,
:func:`command`, :func:`stats`, :func:`log_stream`.
"""

from __future__ import annotations

import time
from datetime import datetime, timezone
from typing import Optional

import requests

# Connect/read timeout for the control calls. Short on purpose: these are
# liveness/health checks and one-shot control pokes against a host on the
# same tailnet, so a hung downloader must fail fast rather than stall the
# admin page behind the source clients' more generous (10, 30) budget.
_TIMEOUT = (3.05, 5)

# The mutating actions Soularr accepts. "stop" needs a Soularr with /api/stop;
# an older one answers 404, which surfaces as that stack refusing the command. The route validates the path
# segment against this set, so command() trusts its `action` argument.
COMMANDS = ("run", "pause", "resume", "import", "stop")

# A daemon is "down" when its heartbeat is older than this. Generous by
# design: a discrete-mode idle daemon only refreshes its heartbeat once per
# daemon_poll_interval (Soularr's default is 300s, sites raise it), so a
# tight threshold would false-alarm on a healthy-but-idle downloader. The
# contract recommends max(120, 3x expected_poll); 900s (15 min) is the safe
# fixed default it suggests when the threshold isn't made configurable.
STALE_THRESHOLD_SECONDS = 900


def _status_url(base_url: str) -> str:
    return base_url.rstrip("/") + "/api/status"


def _command_url(base_url: str, action: str) -> str:
    return base_url.rstrip("/") + "/api/" + action


def _stats_url(base_url: str, window: Optional[str] = None,
               limit: Optional[int] = None) -> str:
    url = base_url.rstrip("/") + "/api/stats"
    query = [f"{name}={value}" for name, value in
             (("window", window), ("limit", limit)) if value]
    return f"{url}?{'&'.join(query)}" if query else url


def _stream_url(base_url: str, tail: Optional[int] = None) -> str:
    url = base_url.rstrip("/") + "/stream"
    return f"{url}?tail={tail}" if tail is not None else url


def _describe(exc: Exception) -> str:
    """A short, leak-free reason string for a failed request. Deliberately
    avoids echoing the exception text, which can carry the full URL (and so
    the downloader's tailnet address) into the admin UI / logs."""
    if isinstance(exc, requests.Timeout):
        return "timed out"
    if isinstance(exc, requests.ConnectionError):
        return "connection refused or host unreachable"
    return "request failed"


def _parse_json(resp) -> Optional[dict]:
    """Soularr's JSON body as a dict, or None for a non-JSON / non-object
    body. Soularr always answers JSON, but a misrouted URL could hit some
    other server returning HTML — tolerate it rather than raising."""
    try:
        body = resp.json()
    except ValueError:
        return None
    return body if isinstance(body, dict) else None


def annotate_status(payload: dict, now: float) -> dict:
    """Add seekr-side fields to a Soularr status payload: ``configured`` and
    ``reachable`` (both True here — we got a live answer), plus liveness
    derived from the heartbeat rather than the (possibly frozen) ``state``.

    ``heartbeat_age`` is seconds since the last heartbeat; ``stale`` is True
    when that exceeds the threshold. Both are None when the payload carries
    no numeric heartbeat (e.g. ``{"exists": false}`` for a run-once/never-run
    daemon), where liveness is undefined and the UI keys off ``exists``."""
    result = dict(payload)
    result["configured"] = True
    result["reachable"] = True
    heartbeat = payload.get("heartbeat")
    if isinstance(heartbeat, (int, float)) and not isinstance(heartbeat, bool):
        age = max(0.0, now - float(heartbeat))
        result["heartbeat_age"] = age
        result["stale"] = age > STALE_THRESHOLD_SECONDS
    else:
        result["heartbeat_age"] = None
        result["stale"] = None
    return result


def status(base_url: Optional[str], *, http=requests, now=time.time) -> dict:
    """Read Soularr's ``GET /api/status`` and return a structured dict the UI
    can always render. Never raises and never surfaces a 5xx: an unset URL,
    an unreachable host, or a junk response all come back as
    ``reachable: false`` with a human reason.

    `http` is the requests-like client (injected in tests); `now` supplies
    the clock for staleness so tests can pin it."""
    if not base_url:
        return {
            "configured": False,
            "reachable": False,
            "error": "downloader not configured: set SOULARR_URL",
        }
    try:
        resp = http.get(_status_url(base_url), timeout=_TIMEOUT)
    except requests.RequestException as exc:
        return {"configured": True, "reachable": False, "error": _describe(exc)}
    if resp.status_code != 200:
        return {
            "configured": True,
            "reachable": False,
            "error": f"Soularr returned HTTP {resp.status_code}",
        }
    payload = _parse_json(resp)
    if payload is None:
        return {
            "configured": True,
            "reachable": False,
            "error": "Soularr returned a non-JSON status body",
        }
    return annotate_status(payload, now())


def _queue_url(base_url: str) -> str:
    return base_url.rstrip("/") + "/api/queue"


def _snapshot_age(updated_at, now: float) -> Optional[float]:
    """Seconds since an ISO-8601 snapshot stamp, or None if it cannot be read.

    Returns None rather than 0 or infinity for anything unparseable: a caller
    that cannot date a snapshot must be able to say "unknown" instead of
    choosing between two confident wrong answers. A naive stamp is read as UTC,
    which is what write_queue emits — comparing a naive datetime against an
    aware one would otherwise raise, and reading it as local time would put the
    age out by the offset.
    """
    if not isinstance(updated_at, str):
        return None
    try:
        parsed = datetime.fromisoformat(updated_at)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return max(0.0, now - parsed.timestamp())


def queue(
    base_url: Optional[str],
    api_key: Optional[str] = None,
    *,
    http=requests,
    now=time.time,
) -> dict:
    """Read Soularr's ``GET /api/queue`` — the live per-album download state.

    Returns a dict the Queue page can always render: ``configured``,
    ``reachable``, ``supported``, ``albums`` and ``error`` are always present.
    ``supported`` is False against a Soularr that predates the endpoint (404) or
    answers something that is not JSON: the page then shows seekr's own wanted
    rows with live state marked unavailable, rather than an error.

    Open like ``/api/status`` — Soularr serves it keylessly, so no key is
    forwarded."""
    empty = {"configured": False, "reachable": False, "supported": False,
             "albums": [], "error": None}
    if not base_url:
        return {**empty,
                "error": "downloader not configured: set SOULARR_URL"}
    try:
        # Forwarded when present, exactly as stats() does: Soularr gates this
        # endpoint whenever a key is configured, and leaves it open when one
        # is not.
        headers = {"X-API-Key": api_key} if api_key else {}
        resp = http.get(_queue_url(base_url), headers=headers, timeout=_TIMEOUT)
    except requests.RequestException as exc:
        return {**empty, "configured": True, "error": _describe(exc)}
    if resp.status_code == 404:
        return {**empty, "configured": True, "reachable": True,
                "error": "this Soularr has no /api/queue — live state "
                         "needs a newer downloader"}
    if resp.status_code in (401, 403):
        # The endpoint is key-gated whenever Soularr has one configured, the
        # same as /api/stats. "HTTP 401" tells an operator nothing they can act
        # on; naming the setting does. Mirrors stats()'s auth_error branch.
        return {**empty, "configured": True, "reachable": True,
                "auth_error": True,
                "error": "the downloader requires its API key for live queue "
                         "state — set SOULARR_API_KEY"}
    if resp.status_code != 200:
        return {**empty, "configured": True, "reachable": True,
                "error": f"Soularr returned HTTP {resp.status_code}"}
    payload = _parse_json(resp)
    if payload is None:
        return {**empty, "configured": True, "reachable": True,
                "error": "Soularr returned a non-JSON queue body"}
    updated_at = payload.get("updated_at")
    age = _snapshot_age(updated_at, now())
    stale = None if age is None else age > STALE_THRESHOLD_SECONDS
    return {
        "configured": True,
        "reachable": True,
        "supported": True,
        # A stale snapshot carries no albums. The daemon writes queue.json and
        # the API server only serves it, so a daemon that died or wedged leaves
        # the last snapshot being served as current indefinitely — and every
        # renderer would show "Downloading 47%" for a transfer that stopped
        # hours ago. Dropping the rows here means callers degrade to their
        # existing no-live-state path without each having to learn about
        # staleness. `or []` covers both an absent key ({"exists": false}) and
        # an explicit null.
        "albums": [] if stale else (payload.get("albums") or []),
        "updated_at": updated_at,
        "updated_age": age,
        # True/False when the snapshot is timestamped, None when we cannot
        # tell — the same three-way contract status() uses for its heartbeat,
        # because "unknown" and "fine" are different answers.
        "stale": stale,
        "error": ("the downloader stopped reporting its queue — showing no "
                  "live state") if stale else None,
    }


def registered_key_error(stack: str, key_sent: bool) -> str:
    """The key advice for a REGISTERED stack, whose key is the one it declared
    at check-in -- so "set SOULARR_API_KEY", the stand-in's advice, sends the
    operator to a Seekr setting that changes nothing (config drive 2026-09-28,
    F-02). No key sent means the stack declared none; a key sent and refused
    means the stack enforces a different key from the one it declared."""
    if not key_sent:
        return (f"stack {stack} declared no control key: set [API] api_key "
                f"(or SOULARR_API_KEY) on that stack and restart it")
    return (f"stack {stack} rejected the key it declared at check-in: restart "
            f"it so the key it enforces is the one it declares ([API] api_key)")


def command(
    base_url: Optional[str],
    api_key: Optional[str],
    action: str,
    *,
    http=requests,
) -> tuple[int, dict]:
    """Forward a mutating control action to Soularr and translate its outcome
    into an ``(http_status, body)`` pair for the seekr route to return.

    - Missing config short-circuits to 400 (don't call out half-configured).
    - 200 -> 200 ``{ok: true, command, signalled?}``.
    - 401/403/5xx and unreachable -> 502 with an admin-facing message that
      points at the likely fix, never a bare 500.

    `action` must be one of :data:`COMMANDS` (the route enforces this)."""
    if action not in COMMANDS:
        raise ValueError(f"unknown downloader command: {action!r}")
    if not base_url:
        return 400, {
            "ok": False,
            "configured": False,
            "error": "downloader not configured: set SOULARR_URL",
        }
    if not api_key:
        return 400, {
            "ok": False,
            "configured": False,
            "error": (
                "downloader control not configured: set SOULARR_API_KEY "
                "(status polling works without it; run/pause/resume need it)"
            ),
        }
    try:
        resp = http.post(
            _command_url(base_url, action),
            headers={"X-API-Key": api_key},
            timeout=_TIMEOUT,
        )
    except requests.RequestException as exc:
        return 502, {
            "ok": False,
            "reachable": False,
            "error": f"Soularr unreachable: {_describe(exc)}",
        }
    body = _parse_json(resp) or {}
    if resp.status_code == 200:
        out = {"ok": True, "command": action}
        # `signalled` (run only) reports whether the low-latency SIGUSR1 wake
        # reached the daemon; pass it through so the UI can show it, but the
        # command is accepted on any 200 regardless of its value.
        if "signalled" in body:
            out["signalled"] = body["signalled"]
        return 200, out
    if resp.status_code == 401:
        return 502, {
            "ok": False,
            "upstream_status": 401,
            "error": (
                "Soularr rejected the API key — check SOULARR_API_KEY matches "
                "Soularr's [WebUI] api_key"
            ),
        }
    if resp.status_code == 403:
        return 502, {
            "ok": False,
            "upstream_status": 403,
            "error": (
                "Soularr has no control API key configured — its mutating "
                "endpoints are disabled (set [WebUI] api_key on Soularr)"
            ),
        }
    upstream_error = body.get("error") if isinstance(body, dict) else None
    return 502, {
        "ok": False,
        "upstream_status": resp.status_code,
        "error": (
            f"Soularr error: {upstream_error}"
            if upstream_error
            else f"Soularr returned HTTP {resp.status_code}"
        ),
    }


# Stats and log-stream timeouts are more generous than the control timeouts:
# stats triggers a DB query on Soularr's side.
_STATS_TIMEOUT = (3.05, 10)
_STREAM_CONNECT_TIMEOUT = 5
# The stream is an indefinite SSE tail, and it used to have no read timeout.
# StreamingResponse iterates it on a threadpool thread -- the SAME pool (40
# slots) every sync route uses -- and a thread blocked on a silent upstream
# notices a closed browser tab only when the next chunk arrives. A quiet log
# (idle or paused daemon) sends nothing for hours, so every closed panel pinned
# a slot. Soularr now sends a keepalive every 15 s; this bound frees the slot
# even against a stack that predates that, by ending the stream quietly so the
# browser's EventSource simply reconnects.
_STREAM_READ_TIMEOUT = 60


def stats(
    base_url: Optional[str],
    api_key: Optional[str],
    *,
    window: Optional[str] = None,
    limit: Optional[int] = None,
    http=requests,
) -> dict:
    """Fetch Soularr's ``GET /api/stats``. Returns a structured dict — never
    raises. The key is forwarded when present; without it the request is open
    if Soularr has no key configured, or returns 401 if it does.

    ``window`` (24h/7d/30d/all) scopes the aggregate panels to a wall-clock
    window; it is forwarded as a query param. Soularr normalises an
    absent/invalid value to its default, so the caller need not validate.

    ``limit`` is how many recent imports/review/failures rows to ask for, for a
    caller paging through them. Left absent it is not sent at all, so Soularr
    serves its own default — the depth the panel has always rendered. An older
    Soularr ignores the param and serves that default too."""
    if not base_url:
        return {
            "configured": False,
            "reachable": False,
            "error": "downloader not configured: set SOULARR_URL",
        }
    headers = {}
    if api_key:
        headers["X-API-Key"] = api_key
    try:
        resp = http.get(_stats_url(base_url, window, limit), headers=headers,
                        timeout=_STATS_TIMEOUT)
    except requests.RequestException as exc:
        return {"configured": True, "reachable": False, "error": _describe(exc)}
    if resp.status_code == 401:
        return {
            "configured": True,
            "reachable": True,
            "auth_error": True,
            "error": "Stats require the API key — set SOULARR_API_KEY",
        }
    if resp.status_code != 200:
        return {
            "configured": True,
            "reachable": True,
            "error": f"Soularr stats returned HTTP {resp.status_code}",
        }
    payload = _parse_json(resp)
    if payload is None:
        return {
            "configured": True,
            "reachable": True,
            "error": "Soularr returned a non-JSON stats body",
        }
    # seekr's transport envelope is authoritative and must win over any
    # same-named key in Soularr's body — spread the payload FIRST, then set
    # our fields, so a stray {"reachable": false} / {"ok": false} in the stats
    # body can't make the UI render an error state on a healthy fetch. Mirrors
    # annotate_status, which sets configured/reachable after copying payload.
    return {**payload, "configured": True, "reachable": True, "ok": True}


#: SSE frame the client listens for to stop reconnecting. EventSource cannot
#: be told to stop via HTTP status once a 200 stream is open (any clean close
#: is treated as "reconnect"), so a terminal fault must be signalled in-band.
#: Without this, a down/misconfigured Soularr produces a ~3s reconnect storm:
#: connect → immediate fault → clean close → EventSource reconnects → repeat,
#: hammering both Soularr and a server thread per attempt, forever.
def _fatal(message: str) -> bytes:
    # Two frames: a human-readable line for the log pane, then a `fatal` event
    # the client handles by closing the EventSource.
    return (
        f"data: [{message}]\n\n"
        "event: fatal\ndata: 1\n\n"
    ).encode()


def log_stream(
    base_url: Optional[str],
    api_key: Optional[str],
    *,
    http=requests,
    stack: Optional[str] = None,
):
    """Generator that proxies Soularr's ``GET /stream`` SSE endpoint. Yields
    raw bytes chunks. Never raises — yields a terminal error event and returns
    cleanly on any fault. Runs synchronously in a thread via StreamingResponse.

    Connects with ``?tail=200`` so Soularr replays only the last 200 lines
    rather than the full log file, keeping the browser panel responsive.

    On any unrecoverable condition (not configured, auth failure, non-200,
    connection error, timeout) the generator emits a terminal ``event: fatal``
    frame so the browser stops its automatic reconnect loop instead of
    re-dialling a down/misconfigured Soularr every few seconds."""
    if not base_url:
        yield _fatal("not configured: set SOULARR_URL")
        return
    headers = {"Accept": "text/event-stream"}
    if api_key:
        headers["X-API-Key"] = api_key
    resp = None
    try:
        resp = http.get(
            _stream_url(base_url, tail=200),
            headers=headers,
            stream=True,
            timeout=(_STREAM_CONNECT_TIMEOUT, _STREAM_READ_TIMEOUT),
        )
        if resp.status_code == 401:
            # `stack` names a registered stack, whose key advice differs.
            yield _fatal(
                "API key required for log stream: set SOULARR_API_KEY"
                if stack is None else
                f"API key required for log stream: "
                f"{registered_key_error(stack, bool(api_key))}")
            return
        if resp.status_code != 200:
            yield _fatal(f"Soularr stream returned HTTP {resp.status_code}")
            return
        try:
            for chunk in resp.iter_content(chunk_size=None):
                if chunk:
                    yield chunk
        except requests.RequestException:
            # Mid-stream: the connection was up, so this is silence past
            # _STREAM_READ_TIMEOUT (requests raises it as ConnectionError here,
            # not Timeout) or a dropped link. Not fatal: end the stream and let
            # EventSource reconnect, rather than tell the browser to give up.
            return
    except requests.Timeout:
        yield _fatal("stream: connection timed out")
    except requests.ConnectionError:
        yield _fatal("stream: connection refused or host unreachable")
    except Exception:
        yield _fatal("stream: unexpected error")
    finally:
        if resp is not None:
            resp.close()
