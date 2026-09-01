"""The operator's list of rotating endpoints.

state.json already holds this as flags on each endpoint record; this file exists
for the human reading it. These endpoints are the candidates to re-point at idle
VPS capacity or hand to another project, so the list has to survive a redeploy,
be readable at a glance, and reduce to a bare list of hostnames with

    grep -v '^#' endpoints-rotating.txt | cut -f1

It lives under /state, NOT /vpn-confs: that mount is read-only in the manager
and holds the WireGuard template with the private key.
"""
from __future__ import annotations

import logging
import os

from .state import iso

log = logging.getLogger("rotator.rotatinglist")

COLUMNS = (
    "host",
    "reason",
    "since",
    "last_signal_at",
    # NOT "distinct_exits": counted against a capped list, so an address that
    # was evicted and later seen again counts twice. Exact up to the cap, an
    # over-estimate past it -- which only ever overstates rotation, and an
    # endpoint minting that many addresses is rotating anyway.
    "exits_counted",
    "probes_since_rotation",
    "ipv6_hits",
    "last_ipv6_exit",
    # NOT "last_exit": exit_ip is written only by a SUCCESSFUL probe, so this is
    # the last address that actually worked, not the last one observed. Measured
    # live 2026-09-01, the file read 203.0.113.11 while the most recent probe
    # had seen 203.0.113.12 -- the old name invited exactly that misreading.
    "last_ok_exit",
)


def _row(host: str, rec) -> str:
    return "\t".join(str(field) for field in (
        host,
        rec.rotating_reason or "?",
        rec.rotating_since or "?",
        rec.last_signal_at or "-",
        rec.distinct_exits,
        rec.probes_since_rotation,
        rec.ipv6_hits,
        rec.last_ipv6_exit or "-",
        rec.exit_ip or "-",
    ))


def render(state, now: float) -> str:
    """The whole file, re-derived from the whole pool.

    Re-derived rather than appended because the interesting change is an
    endpoint the provider has re-homed onto a fixed address: that shows up as
    probes_since_rotation climbing, which an append-only log would bury.
    """
    rotating = state.rotating_endpoints()
    lines = [
        "# Rotating endpoints seen by the ip-rotator manager.",
        "#",
        "# These return a different exit address per request, and some of those",
        "# addresses are IPv6 -- which MusicBrainz does not answer over. While",
        "# lanes are IPv4-only (allow_ipv6_exits=false) they are NOT assigned to",
        "# lanes. They are still probed on every sweep pass and still appear in",
        "# the census, so a provider re-homing one onto a fixed datacentre",
        "# address will show up here as probes_since_rotation climbing.",
        "#",
        "# The flag is sticky and is never cleared automatically: a rotating pool",
        "# answering one tidy address proves nothing about the next request.",
        "#",
        "# Reading the columns:",
        "#   probes_since_rotation stays 0 for as long as a signal keeps firing,",
        "#     and off-a-record fires on EVERY probe while the exit is not the",
        "#     endpoint's own A record. So 0 does not mean 'just flagged' -- use",
        "#     last_signal_at for freshness, and watch this climb if a provider",
        "#     re-homes the endpoint onto a fixed datacentre address.",
        "#   exits_counted is exact up to the retained-address cap and an",
        "#     over-estimate beyond it (an evicted address seen again recounts).",
        "#   last_ok_exit is the last address that PASSED a probe, which is not",
        "#     necessarily the last address seen.",
        "#",
        f"# Rewritten after each completed sweep pass. Last: {iso(now)}",
        f"# columns: {'  '.join(COLUMNS)}  (tab-separated)",
    ]
    lines.extend(_row(host, rec) for host, rec in sorted(rotating.items()))
    if not rotating:
        lines.append("# (none)")
    return "\n".join(lines) + "\n"


def hosts_in(body: str) -> list[str]:
    """The hostnames a consumer would read back out. Mirrors the cut -f1 recipe."""
    return [line.split("\t")[0] for line in body.splitlines()
            if line and not line.startswith("#")]


def write_rotating_list(path: str, state, now: float) -> None:
    """Write atomically, and never raise.

    Called at the end of a sweep pass, where an exception would abandon the
    upgrade judgement that follows it -- the same rule _save already follows:
    the report is the part that gets to fail, because the next pass carries it.
    """
    try:
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        tmp = f"{path}.tmp"
        with open(tmp, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(render(state, now))
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    except OSError as exc:
        log.warning("could not write the rotating-endpoint list to %s (%s); "
                    "the next completed pass will carry it", path, exc)
