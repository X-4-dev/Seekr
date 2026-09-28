"""The download fleet: who the workers are, and calling all of them at once.

`downloader.py` already talks to ONE Soularr and needs no changes -- every
function there takes `base_url` as a parameter. This module supplies the list
and folds the answers, so the two concerns stay apart: downloader.py knows how
to talk to a stack, fleet.py knows how many there are.
"""

from __future__ import annotations

import ipaddress
import logging
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from typing import Callable, NamedTuple
from urllib.parse import urlsplit

from urllib3.exceptions import LocationParseError
from urllib3.util import parse_url

import downloader
import notify

log = logging.getLogger("seekr.fleet")

# Fan-out is parallel. Sequentially, N workers each with downloader.py's 5s read
# timeout would make the status panel's worst case N x 5s, and the panel polls.
_MAX_FANOUT_WORKERS = 8


class Worker(NamedTuple):
    name: str
    base_url: str
    api_key: str
    # False only for the SOULARR_URL / SOULARR_API_KEY stand-in, whose key IS
    # Seekr's own setting. A registered stack's key is the one it declared.
    registered: bool = True


def _registered_key_advice(w: Worker, result):
    """A worker's result with the key advice fixed for a registered stack.

    downloader.py's wording ("set SOULARR_API_KEY") is right for the
    single-stack stand-in, whose key IS Seekr's setting, and wrong for a
    registered stack, whose key is the one it declared at check-in (config
    drive 2026-09-28, F-02). One place for queue, stats and command, so the
    three cannot drift. Recognises a key failure by its structured fields
    (auth_error, configured False, upstream_status 401), never by the text.
    """
    if not w.registered or not isinstance(result, dict):
        return result
    if result.get("auth_error") or result.get("upstream_status") == 401:
        return {**result, "error": downloader.registered_key_error(
            w.name, bool(w.api_key))}
    # A registered worker always has a base_url (resolve_workers drops rows
    # without one), so `configured: False` can only be the missing key.
    if result.get("configured") is False and not w.api_key:
        return {**result, "error": (
            downloader.registered_key_error(w.name, False)
            + " (status polling works without it; control needs it)")}
    return result


def resolve_workers(db, settings_catalog, *, rows=None) -> list[Worker]:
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
    # `rows` lets a caller that already read the registry pass it in, so one
    # status poll does not read the same handful of rows three times over.
    if rows is None:
        rows = db.list_workers(enabled_only=True)
    # A DEPARTED worker is excluded (D13). It announced that it was going away,
    # so polling it produces a permanently-unreachable row on the panel and
    # control buttons that cannot work.
    workers = [
        Worker(r["name"], r["base_url"], r["api_key"])
        for r in rows
        if r["enabled"] and (r["base_url"] or "").strip()
        and not r["departed_at"]
    ]
    if workers:
        return workers

    # THE FALLBACK MUST NOT FIRE FOR A FLEET THAT HAS DEPARTED. It exists so a
    # deployment which never touched the registry behaves as it did before
    # phase 2 -- that back-compat is a hard requirement, not a convenience. But
    # an all-departed fleet is an EMPTY fleet, not an unconfigured one, and
    # falling back here would silently re-point the whole fan-out at whatever
    # SOULARR_URL holds at the moment the last stack is taken down.
    #
    # ASKED AGAINST AN UNFILTERED READ, never against `rows`. Every caller that
    # supplies rows supplies ENABLED-ONLY ones, so a row that is both departed
    # and disabled is missing from them -- and this test would answer "nothing
    # departed" and fall through, producing exactly the silent re-point the
    # paragraph above forbids. Reached by the ordinary operator gesture of
    # disabling a departed stack to quiet its row on the panel.
    #
    # The extra read costs nothing on the hot path: the 5s status poll has
    # workers and has already returned above. Only an empty fleet gets here.
    try:
        all_rows = db.list_workers()
    except Exception:                                     # noqa: BLE001
        # Fail towards the safe answer. An unreadable registry is not evidence
        # that nothing was ever registered, and the fallback is the one branch
        # here that can point the fan-out somewhere new.
        log.exception("could not read the worker registry; not falling back "
                      "to SOULARR_URL")
        return []
    if any(r["departed_at"] for r in all_rows):
        return []

    base_url = settings_catalog.resolve_effective(db, "SOULARR_URL")
    if not base_url:
        return []
    api_key = settings_catalog.resolve_effective(db, "SOULARR_API_KEY") or ""
    return [Worker("default", base_url, api_key, registered=False)]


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

# How long a registered stack may go without checking in before Seekr treats
# it as departed. Design D16.
#
# GENEROUSLY longer than Soularr's REASSERT_INTERVAL_SECONDS (300), because
# the cost of being wrong is asymmetric: departing a healthy stack takes it out
# of the fan-out and hands it to PN's drain path, while being slow to depart a
# dead one costs nothing but a stale panel row. Six missed check-ins.
WORKER_CHECKIN_EXPIRY_SECONDS = 1800


def expire_stale_checkins(db, *, now=None,
                          max_silence_seconds=None) -> list[str]:
    """Depart rows that stopped checking in. Design D16. Returns the names.

    NOTHING EXPIRED A REGISTRY ROW BEFORE THIS. departed_at was written only by
    an explicit check-out, so a stack that died hard -- SIGKILL, power cut, host
    crash -- stayed PRESENT for ever: never retired, never drained off the end
    of the pipeline, and visible only as a stale_workers alert to a human.

    AN EXPIRY IS A DEPARTURE, NOT A DELETION, and it reaches D14's drain-first
    path exactly as a clean departure does. That is the outcome that matters:
    the crashed stack's albums are drained off a host which is still perfectly
    reachable (the containers died; sshd and /completed are the HOST's), with
    no operator action, and the stack rejoins by registering.

    Reads last_checkin and NEVER last_seen. They mean different things and the
    distinction is load-bearing -- see db.checkin_worker's docstring.
    """
    if max_silence_seconds is None:
        max_silence_seconds = WORKER_CHECKIN_EXPIRY_SECONDS
    now = now or datetime.now(timezone.utc)
    cutoff = (now - timedelta(seconds=max_silence_seconds)).isoformat()
    try:
        return db.expire_stale_checkins(cutoff)
    except Exception:                                     # noqa: BLE001
        log.exception("check-in expiry sweep failed")
        return []


def stale_workers(db, *, max_silence_seconds=STALE_WORKER_SECONDS,
                  now=None, rows=None) -> list[dict]:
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
    if rows is None:
        rows = db.list_workers(enabled_only=True)
    out = []
    for row in rows:
        if not row["enabled"]:
            continue
        # Never report a DEPARTED worker, for exactly the reason a disabled one
        # is never reported: an alert that fires for an intended state teaches
        # people to ignore the alert. A stack that said it was leaving and then
        # stopped taking work has done nothing wrong.
        if row["departed_at"]:
            continue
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


# The subject key for a worker's alert state. Prefixed so fleet_alerts can hold
# other subjects later without a migration.
def _worker_alert_key(name: str) -> str:
    return f"worker:{name}"


# Tailscale's CGNAT range. D6's boundary -- "the fleet sits on the tailnet" --
# expressed in code rather than only in prose.
_TAILNET = ipaddress.ip_network("100.64.0.0/10")

# WinSCP's fingerprint rendering: "<keytype> <bits> SHA256:<base64>". This is a
# SHAPE check and nothing more -- it cannot tell a right key from a wrong one.
# It exists so a typo fails at REGISTRATION, in the stack's own startup log
# naming the fix, instead of three hours later as a host-key mismatch on the
# Windows box, where the operator is not looking and the message names neither
# the stack nor the file to edit.
#
# NOTE THE BIT COUNT: ed25519 is 255 to WinSCP and 256 to `ssh-keygen -lf`.
# That mismatch is why nothing in this system DERIVES the string -- the
# operator pastes `pn-pipeline.ps1 scan-hostkey` output, which is already in
# WinSCP's format, and it travels unchanged from config.ini to the gather.
# `<keytype> <bits> <digest>`, where the digest is a SHA-256 in base64 and the
# `SHA256:` marker is OPTIONAL.
#
# OPTIONAL BECAUSE WinSCP DOES NOT EMIT IT. `Session.ScanFingerprint(opts,
# 'SHA-256')` -- which is what `pn-pipeline.ps1 scan-hostkey` calls, and the only
# supported way to get this value -- returns
#     ssh-ed25519 255 vxYmDj9UbSCIhia/Ir3A+w8dna5CLy+B/nrgavFv5Jk
# with no marker at all. Requiring one made this validator reject every
# fingerprint the tool its own error message tells you to use, and the operator
# who pasted the line unchanged, exactly as instructed, was refused. MEASURED
# against two real hosts, 2026-09-04.
#
# The marker is still ACCEPTED because WinSCP's GUI and its documentation both
# render it that way, so an operator who copies it from there is equally right.
#
# What this still rejects is what it was always for: `ssh-keygen -lf` output
# (`256 SHA256:... user@host (ED25519)`) fails on structure -- bits where the
# keytype belongs -- whether or not the marker is there. MD5 digests fail on the
# colons, which are outside the base64 class.
_HOST_KEY_RE = re.compile(
    r"^[A-Za-z0-9@.\-]+ \d{2,5} (?:SHA256:)?[A-Za-z0-9+/=]{20,}$")


class BaseUrlRejected(ValueError):
    """A self-asserted base_url is outside the permitted range. Design D10."""


class HostKeyRejected(ValueError):
    """A declared SSH host key is not a well-formed fingerprint."""


def validate_checkin_base_url(url: str, *, allowlist=()) -> str:
    """Bound a SELF-ASSERTED base_url to the tailnet. Design D10.

    Returns the URL unchanged when it passes; raises BaseUrlRejected with a
    message naming the fix when it does not.

    THE OPERATOR PUT IS NOT BOUNDED and must never be routed through this: an
    operator may legitimately point Seekr at anything, and that path was
    always operator-only.

    Why this is worth a validator when D9 already refuses a check-in that
    names another stack's row: downloader.py sends the ROW's api_key to the
    ROW's base_url on the queue and command paths (though not on status, which
    sends nothing). So an unbounded assertion is lateral movement BETWEEN
    stacks, which is a different class from the "this node is compromised" risk
    D7 accepts. D9 is the effective control; this is the cheap second one.

    Note what D9 rests on: instance_id being unreadable by a stack. It is not a
    secret, but it is the discriminator, and it is withheld from
    GET /downloader/workers (main._clean_worker) precisely so this sentence
    stays true. If that ever changes, THIS validator becomes the only bound
    left -- so keep it even though it reads as belt-and-braces today.

    A BARE HOSTNAME IS REFUSED unless allowlisted. A name resolves to whatever
    DNS says at USE time, which is not a bound at all -- it is a bound-shaped
    thing that an attacker with any influence over resolution can step around.
    """
    parts = urlsplit((url or "").strip())
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise BaseUrlRejected(
            f"base_url must be an http(s) URL with a host, got {url!r}. "
            f"Set [Seekr] advertise_url in the stack's config.ini to this "
            f"stack's tailnet address, e.g. http://100.64.10.12:8265")

    # THE HOST CHECKED MUST BE THE HOST CONNECTED TO. urlsplit is not what
    # sends the request -- urllib3 is -- and the two disagree on a backslash:
    # 'http://evil.example\@100.64.0.9:8265' is 100.64.0.9 to urlsplit and
    # evil.example to urllib3 (WHATWG reads '\' as '/'), so it passed this
    # bound and downloader.py then sent the row's api_key to evil.example.
    # A stack's own address never needs userinfo, a backslash or whitespace,
    # so those are refused outright, and urllib3 must independently agree on
    # the host so that a differential nobody has listed yet fails closed.
    text = url.strip()
    if ("@" in parts.netloc
            or any(c == "\\" or c.isspace() or ord(c) < 0x20 for c in text)):
        raise BaseUrlRejected(
            f"base_url {url!r} contains userinfo, a backslash or whitespace. "
            f"Use a plain http://<tailnet address>:<port>.")
    try:
        connect_host = (parse_url(text).host or "").strip("[]").lower()
    except LocationParseError:
        connect_host = ""
    if connect_host != parts.hostname:
        raise BaseUrlRejected(
            f"base_url {url!r} is ambiguous: it does not name one host "
            f"unambiguously. Use a plain http://<tailnet address>:<port>.")

    # urlsplit().hostname LOWER-CASES the host, so the allowlist has to be
    # folded too or an entry with a capital in it silently never matches --
    # and the rejection below then tells the operator to add a name they have
    # already added, which is the worst kind of error message there is.
    # Hostnames are case-insensitive by RFC 4343; only the CIDR arm below is
    # unaffected, and lower-casing does nothing to a CIDR.
    host = parts.hostname
    allowed = [a.strip().lower() for a in allowlist if a and a.strip()]

    try:
        addr = ipaddress.ip_address(host)
    except ValueError:
        if host in allowed:
            return url.strip()
        raise BaseUrlRejected(
            f"base_url host {host!r} is a name, not a tailnet address. A name "
            f"resolves to whatever DNS says when Seekr calls it, so it is not "
            f"a bound. Use the stack's 100.64.0.0/10 address, or add {host!r} "
            f"to SEEKR_CHECKIN_HOST_ALLOWLIST.") from None

    if addr in _TAILNET:
        return url.strip()
    for entry in allowed:
        try:
            if addr in ipaddress.ip_network(entry, strict=False):
                return url.strip()
        except ValueError:
            continue

    raise BaseUrlRejected(
        f"base_url host {host} is outside the tailnet (100.64.0.0/10). Set "
        f"[Seekr] advertise_url in the stack's config.ini to its tailnet "
        f"address, or add its range to SEEKR_CHECKIN_HOST_ALLOWLIST.")


def validate_host_key(value) -> str:
    """Shape-check a declared SSH host key. Returns it trimmed.

    NOT a trust decision -- it cannot tell a right key from a wrong one, and
    must not be documented as though it could. It moves a typo's failure from
    the PN box (a WinSCP host-key mismatch, hours later, on a machine nobody is
    watching, in a message that names neither the stack nor the file to edit)
    to the stack's own startup log, where the fix is one line away.
    """
    text = (value or "").strip()
    if not text:
        raise HostKeyRejected(
            "ssh_host_key_fingerprint is required in [Seekr]. Get it with "
            "`pn-pipeline.ps1 scan-hostkey -SshHost <this stack's tailnet ip>` "
            "and paste the line it prints, unchanged.")
    if not _HOST_KEY_RE.match(text):
        hint = ""
        if text[:1] in ("'", '"') or text[-1:] in ("'", '"'):
            # THE MISTAKE THIS ACTUALLY CATCHES IN PRACTICE. scan-hostkey prints
            # a config.psd1 assignment, quotes and all, and config.ini is not
            # PowerShell -- quotes there are part of the value. Named explicitly
            # because the generic "wrong shape" message sends an operator to
            # re-scan a fingerprint that was right all along.
            hint = (" The value is wrapped in QUOTES; config.ini is not "
                    "PowerShell, so they became part of it. Paste just the "
                    "fingerprint, with no quotes.")
        raise HostKeyRejected(
            f"ssh_host_key_fingerprint {text!r} is not a WinSCP fingerprint. "
            f"Expected '<keytype> <bits> <base64>' -- e.g. "
            f"'ssh-ed25519 255 4jVPtdkm...', or with an optional 'SHA256:' "
            f"before the digest.{hint} Get it with "
            f"`pn-pipeline.ps1 scan-hostkey -SshHost <this stack's tailnet ip>` "
            f"and paste the value it prints -- do NOT use `ssh-keygen -lf`, "
            f"which puts the bit count first and renders ed25519 as 256 bits "
            f"where WinSCP says 255.")
    return text


class OverflowRejected(ValueError):
    """A stack's [Offload] declaration cannot be used. The message names the fix."""


_OVERFLOW_HOST_RE = re.compile(r"^[A-Za-z0-9.\-:\[\]]{1,255}$")


def validate_overflow(decl: dict) -> dict:
    """Shape-check a stack's storage-box declaration. Returns it normalised.

    NOT allowlist-bound like base_url (D10), deliberately: a stack can already
    put arbitrary files in its own /completed, which PN pulls, so naming another
    SFTP host adds nothing a compromised stack lacks. What this does is move a
    typo from PN's log on another machine, hours later, to this stack's startup.
    """
    host = str(decl.get("host") or "").strip()
    if not _OVERFLOW_HOST_RE.match(host):
        raise OverflowRejected(
            f"[Offload] sftp_host {host!r} is not a host name or address. Give "
            f"just the host -- no user@, no path, no spaces.")
    path = str(decl.get("path") or "").strip()
    if not path.startswith("/") or "\n" in path or "\0" in path:
        raise OverflowRejected(
            f"[Offload] path {path!r} must be an absolute path on the storage "
            f"box, e.g. /home/overflow.")
    user = str(decl.get("user") or "").strip()
    if not user or any(c.isspace() for c in user) or "@" in user:
        raise OverflowRejected(
            f"[Offload] sftp_user {user!r} must be the storage box's login name.")
    host_key = str(decl.get("host_key") or "").strip()
    if not _HOST_KEY_RE.match(host_key):
        raise OverflowRejected(
            f"[Offload] host_key_fingerprint {host_key!r} is not a WinSCP "
            f"fingerprint. Get it with `pn-pipeline.ps1 scan-hostkey -SshHost "
            f"{host}` and paste the value it prints, with no quotes.")
    return {"host": host, "port": int(decl.get("port") or 22), "user": user,
            "path": path, "host_key": host_key}


def _switch_on(db, settings_catalog, name: str) -> bool:
    """Is this boolean setting switched ON?

    ONE implementation, because the two call sites had drifted and one of them
    was broken. `resolve_effective` returns a STRING, so `if resolve_effective(
    db, name):` is `if "0":` -- true for every value a bool setting can hold,
    including the "0" an operator sets to turn it off. That is how
    SEEKR_EXPIRE_STALE_CHECKINS became impossible to disable, while its
    neighbour six lines away tested the string correctly and worked.

    Tested POSITIVELY, not by excluding falsy spellings: an unset or
    unrecognised value has to mean off rather than on.
    """
    raw = (settings_catalog.resolve_effective(db, name) or "").strip().lower()
    return raw in ("1", "true", "yes", "on")


def _expire_checkins_step(db, settings_catalog, now) -> None:
    """Depart anything that stopped checking in. Design D16. Never raises.

    Runs under the alert sweep's lock rather than on its own timer, because
    this is the one place in the codebase that periodically reconciles fleet
    state under a cross-process lock; a second timer would need a second lock
    and could interleave with this one. It is NOT part of alerting, though, and
    is deliberately reached whether or not alerting is configured -- see
    alert_sweep.
    """
    try:
        if not _switch_on(db, settings_catalog, "SEEKR_EXPIRE_STALE_CHECKINS"):
            return
        for name in expire_stale_checkins(db, now=now):
            log.warning(
                "worker %s has not checked in for %ds; marked departed. "
                "Its albums will be drained by the PN pipeline and it "
                "will rejoin automatically when it next registers.",
                name, WORKER_CHECKIN_EXPIRY_SECONDS)
    except Exception:                                     # noqa: BLE001
        # Never let the expiry take the alert sweep down with it: alerting on
        # a stalled stack is the more important of the two jobs here.
        log.exception("check-in expiry step of the alert sweep failed")


def _deliver(send, db, settings_catalog, title, message, **kw) -> bool:
    """Call the notifier, swallowing anything it throws.

    A FAILED SEND IS NOT RECORDED AS SAID. If it were, one ntfy blip would lose
    the alert for ever: the state would read 'down' as though announced, and
    the transition that triggers it never happens again.
    """
    try:
        return bool(send(db, settings_catalog, title, message, **kw))
    except Exception:                                     # noqa: BLE001
        log.exception("fleet alert notifier raised")
        return False


# How long one sweep may hold the lock before another process assumes it died.
# Generously longer than a sweep takes (a handful of DB reads and at most a few
# HTTP posts, each capped at notify._TIMEOUT_SECONDS) and far shorter than
# STALE_WORKER_SECONDS, so a crashed holder costs at most one missed sweep.
_SWEEP_LOCK_SECONDS = 120
_SWEEP_LOCK_KEY = "sweep:lock"


def alert_sweep(db, settings_catalog, *, notifier=None, now=None,
                release_lock=True) -> list[dict]:
    """Say a stack has stopped taking work -- once -- and say when it comes back.

    ON TRANSITIONS ONLY. A stack stays down until somebody fixes it, so one
    notification per sweep would train the operator to mute the channel, and
    that costs every future alert including the ones about something else. The
    last state announced per worker lives in fleet_alerts, which survives a
    restart so a reboot does not re-announce a stack already known to be down.

    Returns what it decided to send, so a caller (and a test) can see the
    decision without reading the notifier. NEVER RAISES: this runs on a
    background thread, and an exception here would kill it and silence every
    future alert -- the exact failure the alert exists to prevent.
    """
    send = notifier or notify.send

    # WHETHER TO ALERT IS DECIDED HERE BUT ACTED ON LATER, because the check-in
    # expiry below is NOT alerting and must not be gated on it.
    #
    # It used to be: the expiry lived inside _alert_sweep_locked, which these
    # two gates return in front of. So on any deployment without ntfy
    # configured AND worker-down alerting explicitly switched on -- the DEFAULT,
    # since SEEKR_ALERT_ON_WORKER_DOWN ships "0" -- D16 never ran at all, and a
    # stack that died hard stayed PRESENT for ever. An on-by-default setting
    # was silently inert behind an off-by-default one.
    alerting = (notify.configured(db, settings_catalog)
                and _switch_on(db, settings_catalog,
                               "SEEKR_ALERT_ON_WORKER_DOWN"))

    # ONE SWEEP AT A TIME. Two Seekr processes against one database would each
    # see the same transition and each send, paging the operator N times for
    # one event. `release_lock=False` lets a test hold it and watch the next
    # sweep decline.
    #
    # TAKEN EVEN WHEN ALERTING IS OFF, now that the expiry runs underneath it:
    # it is the reconciliation that needs serialising, not the notification.
    moment = now or datetime.now(timezone.utc)
    try:
        if not db.try_take_alert_lock(
                _SWEEP_LOCK_KEY, moment.isoformat(),
                (moment - timedelta(seconds=_SWEEP_LOCK_SECONDS)).isoformat()):
            return []
    except Exception:                                     # noqa: BLE001
        log.exception("fleet alert sweep could not take its lock")
        return []

    try:
        # BEFORE the alert pass reads its rows, so a stack expired on this
        # sweep is not also reported as a stalled worker on the same sweep --
        # two notifications for one event, one of which would be wrong.
        _expire_checkins_step(db, settings_catalog, now)
        if not alerting:
            return []
        return _alert_sweep_locked(db, settings_catalog, send, now, [])
    finally:
        if release_lock:
            try:
                db.clear_alert_state(_SWEEP_LOCK_KEY)
            except Exception:                             # noqa: BLE001
                log.exception("fleet alert sweep could not release its lock")


def _alert_sweep_locked(db, settings_catalog, send, now, sent) -> list[dict]:
    """The sweep proper, with the lock held. Split out so the lock is released
    on every path out, including a raise."""
    try:
        rows = db.list_workers(enabled_only=True)
        stale = {w["name"]: w for w in stale_workers(db, now=now, rows=rows)}
    except Exception:                                     # noqa: BLE001
        log.exception("fleet alert sweep could not read the worker registry")
        return []

    for row in rows:
        # ONLY WORKERS THE OPERATOR REGISTERED. touch_worker creates a row for
        # any name that calls a claim endpoint -- enabled, with an EMPTY
        # base_url -- so one typo'd worker name in one API call would otherwise
        # alert for ever. MEASURED 2026-09-01: two rows left by ad-hoc curl
        # calls while testing an endpoint were being reported as stalled
        # download stacks.
        #
        # Narrowed HERE and not in stale_workers: the panel should keep showing
        # them, because a stack that is claiming but was never registered is
        # exactly what an operator needs to see. It is only worth WAKING
        # somebody for a stack they deployed.
        #
        # A DEPARTED WORKER IS SKIPPED ENTIRELY, and the reason is the RECOVERY
        # branch rather than the down branch. list_workers(enabled_only=True)
        # does not filter departed rows, and stale_workers now skips them -- so
        # a stack that was alerted as down and then departed lands in
        # `not in stale` with `was == "down"`, which is precisely the recovery
        # condition. Without this the operator is told "X is claiming again"
        # about a stack that has left the fleet and is claiming nothing.
        #
        # The alert state is deliberately LEFT as it is rather than cleared:
        # if that stack comes back and starts claiming, it is no longer
        # departed, this skip stops applying, and the recovery fires then --
        # which is the moment it is actually true.
        if not (row.get("base_url") or "").strip():
            continue
        if row["departed_at"]:
            continue
        name = row["name"]
        key = _worker_alert_key(name)
        try:
            was = db.get_alert_state(key)
        except Exception:                                 # noqa: BLE001
            log.exception("could not read alert state for %s", name)
            continue

        if name in stale and was != "down":
            minutes = int(stale[name]["silent_for"] // 60)
            title = "Download stack stopped taking work"
            message = (
                f"{name} has not claimed, renewed or released an album for "
                f"{minutes} minutes (last seen {stale[name]['last_seen']}). "
                f"The fleet is still running, at reduced capacity, and nothing "
                f"else will say so."
            )
            if _deliver(send, db, settings_catalog, title, message,
                        priority="high", tags="warning"):
                db.set_alert_state(key, "down")
                sent.append({"key": key, "kind": "down",
                             "title": title, "message": message})

        elif name not in stale and was == "down":
            title = "Download stack is taking work again"
            message = f"{name} is claiming again."
            if _deliver(send, db, settings_catalog, title, message,
                        tags="white_check_mark"):
                # CLEARED, not set to "up": absent is the resting state, so a
                # worker that has never been down and one that recovered are
                # the same row, and the table stays the size of the problem
                # rather than the size of the fleet.
                db.clear_alert_state(key)
                sent.append({"key": key, "kind": "recovered",
                             "title": title, "message": message})

    return sent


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
    # ONE registry read, shared with stale_workers below. The panel polls every
    # 5s and this used to read the same handful of rows three times per poll.
    rows = db.list_workers(enabled_only=True)
    workers = resolve_workers(db, settings_catalog, rows=rows)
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
    pool["stale_workers"] = stale_workers(db, rows=rows)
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
    results = fan_out(workers, lambda w: _registered_key_advice(
        w, queue_fn(w.base_url, w.api_key)))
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
        body = _registered_key_advice(w, body)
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


# Time-ordered lists in a stats payload, and the key each entry is dated by.
# Merged across workers rather than taken from one, because showing a single
# stack's recent imports as though they were the fleet's silently halves the
# history an operator is reading.
_STATS_FEEDS = (("imports", "recorded_at"), ("review", "recorded_at"),
                ("failures", "recorded_at"))


def _merge_feed(results, names, key: str, dated_by: str, limit=None) -> list:
    """One worker's entries after another's, newest first, each tagged.

    Capped at the longest single worker's list so a fleet does not make the
    panel N times taller than the page was designed for -- an operator wants
    the fleet's most recent activity, not every stack's whole window.

    An explicit `limit` replaces that cap rather than tightening it: a caller
    passing one is paging through the list, so height is no longer the thing to
    protect, and it asked for the FLEET's newest N -- one stack's worth of them
    would be the same half-a-history the merge exists to prevent.
    """
    merged, longest = [], 0
    for name in names:
        entries = results[name].get(key) or []
        longest = max(longest, len(entries))
        merged.extend({**e, "worker": name} for e in entries)
    if not merged:
        return []
    merged.sort(key=lambda e: e.get(dated_by) or "", reverse=True)
    return merged[:limit if limit else longest]


def _merge_review_dir(results, names, limit=None):
    """The fleet's live review queue: every configured stack's parked folders,
    newest first, each tagged with the stack it is sitting on.

    Tagged because this list is a to-do list, not a report. The remedy for a
    parked album is `beet import` on ONE box, so a row that does not say which
    box is not actionable -- and showing a single stack's folders while another
    quietly accumulates its own is exactly how a backlog goes unnoticed.

    `total` sums the stacks' own totals, so it stays the whole queue's depth
    even when the merged listing is capped. A stack that reports no total is an
    older Soularr, where the listing IS the whole queue.

    Returns None when no reachable stack reports a review_dir at all, so the
    caller leaves the pool's value alone. An absent key means "this Soularr
    predates the live queue", and the panel falls back to the stats history;
    inventing configured=False would say something stronger and wrong -- that
    the queue is switched off.
    """
    merged, total, configured = [], 0, False
    for name in names:
        queue = results[name].get("review_dir")
        if not isinstance(queue, dict) or not queue.get("configured"):
            continue
        configured = True
        albums = [a for a in (queue.get("albums") or []) if isinstance(a, dict)]
        merged.extend({**a, "worker": name} for a in albums)
        count = queue.get("total")
        total += (count if isinstance(count, int) and not isinstance(count, bool)
                  else len(albums))
    if not configured:
        return None
    merged.sort(key=lambda a: a.get("parked_at") or "", reverse=True)
    return {"configured": True, "total": total,
            "albums": merged[:limit] if limit else merged}


def _merge_quality(results, names) -> list:
    """Format breakdown, summed per filetype across the fleet."""
    out: dict = {}
    for name in names:
        for row in results[name].get("quality") or []:
            key = row.get("filetype")
            acc = out.setdefault(key, {"filetype": key, "albums": 0,
                                       "bytes": 0})
            acc["albums"] += row.get("albums") or 0
            acc["bytes"] += row.get("bytes") or 0
    return sorted(out.values(), key=lambda r: r["bytes"], reverse=True)


def _merge_peers(results, names) -> list:
    """Top peers, summed per username.

    One peer commonly serves several stacks, and two rows for one username
    would read as two peers -- leaving the fleet's actual top peer as neither
    of them. avg_speed is re-derived weighted by files: averaging two averages
    is only right when both moved the same number of files.

    The weighting divides by the files that actually CARRIED a speed, not by
    the peer's total. A stack that reports files but no avg_speed would
    otherwise drag the mean toward zero in proportion to how much it moved --
    reporting the fleet's fastest peer as its slowest.
    """
    out: dict = {}
    for name in names:
        for row in results[name].get("peers") or []:
            key = row.get("username")
            acc = out.setdefault(key, {"username": key, "files": 0,
                                       "bytes": 0, "_speed_sum": 0,
                                       "_speed_files": 0})
            files = row.get("files") or 0
            acc["files"] += files
            acc["bytes"] += row.get("bytes") or 0
            if row.get("avg_speed") and files:
                acc["_speed_sum"] += row["avg_speed"] * files
                acc["_speed_files"] += files
    peers = []
    for acc in out.values():
        total, counted = acc.pop("_speed_sum"), acc.pop("_speed_files")
        acc["avg_speed"] = (total / counted) if counted else None
        peers.append(acc)
    return sorted(peers, key=lambda r: r["bytes"], reverse=True)


def stats(db, settings_catalog, *, window=None, limit=None,
          stats_fn=None) -> dict:
    """Fleet stats: the pool's aggregate, with each worker's own beside it.

    Shaped like fleet.status and for the same reason -- templates/_downloader_
    stats.html reads flat keys (`ok`, `exists`, `auth_error`, `review_dir`) and
    a dict carrying only totals would render the panel's "not configured"
    branch. So the pool starts from a representative reachable worker and only
    the things a POOL answers differently are replaced.

    Only int/float values are summed, and bools are excluded (bool is an int in
    Python, and summing "enabled" flags produces a number that looks like a
    count). The lists are merged rather than taken from the representative:
    summing the numbers while showing one stack's history would be a panel that
    contradicts itself.

    An unreachable worker still appears under `workers` but contributes
    nothing. Dropping it would make a stack producing nothing and a stack Seekr
    cannot reach look identical in the totals, and those are entirely different
    faults.

    `limit` is how deep each worker's recent lists should come back, for a
    caller paging through the merged result. It is passed through to every
    worker and then caps the merge; left absent, nothing about the request or
    the merge changes.
    """
    stats_fn = stats_fn or downloader.stats
    workers = resolve_workers(db, settings_catalog)
    if not workers:
        # As with queue() and command(): downloader.py owns the wording for an
        # unconfigured downloader, and a second phrasing here would drift.
        result = dict(stats_fn(None, None, window=window, limit=limit))
        # setdefault, never overwrite: delegating means reporting exactly what
        # the single-stack layer reports, and blanking its `totals` would hand
        # the template an empty dict whose keys it then reads as Undefined.
        result.setdefault("totals", {})
        result.update({"workers": {}, "worker_count": 0})
        return result
    results = fan_out(
        workers,
        lambda w: _registered_key_advice(
            w, stats_fn(w.base_url, w.api_key, window=window, limit=limit)))
    up = sorted(n for n, r in results.items() if r.get("reachable"))
    down = sorted(n for n in results if n not in up)

    pool = dict(results[_representative(results, up)])
    totals: dict = {}
    for name in up:
        for key, value in (results[name].get("totals") or {}).items():
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                continue
            totals[key] = totals.get(key, 0) + value
    pool.update({
        "workers": results,
        "totals": totals,
        "worker_count": len(workers),
        "reachable": bool(up),
        "error": (f"{len(down)} of {len(workers)} download stack(s) "
                  f"unreachable: " + ", ".join(down)) if down
                 else _fold_errors(results),
    })
    for key, dated_by in _STATS_FEEDS:
        merged = _merge_feed(results, up, key, dated_by, limit=limit)
        if merged or key in pool:
            pool[key] = merged
    for key, merge in (("quality", _merge_quality), ("peers", _merge_peers)):
        merged = merge(results, up)
        if merged or key in pool:
            pool[key] = merged
    review_dir = _merge_review_dir(results, up, limit=limit)
    if review_dir is not None:
        pool["review_dir"] = review_dir
    return pool
