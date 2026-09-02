"""Read-only status endpoint on :9101.

Deliberately stdlib-only: this replaces a manual IP-Tester.py run with one curl
and is not worth a web framework.
"""
from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from .scoring import score
from .state import iso


def build_status(cfg, state, now: float, static_monitor=None) -> dict:
    lanes = []
    for lane in sorted(state.lanes):
        rec = state.lanes[lane]
        endpoint_rec = state.endpoints.get(rec.endpoint) if rec.endpoint else None
        lanes.append({
            "lane": lane,
            "endpoint": rec.endpoint,
            "exit_ip": rec.exit_ip,
            "state": rec.state,
            "assigned_at": rec.assigned_at,
            "last_verified_at": rec.last_verified_at,
            "score": round(score(endpoint_rec), 4) if endpoint_rec else 0.0,
        })

    # The benched pool, with the evidence that benched it. This is the same
    # data as state/endpoints-rotating.txt, served so that answering "which
    # endpoints rotate, and why" needs one curl rather than reading a file the
    # manager owns and rewrites every tick.
    rotating = [
        {
            "host": host,
            "reason": rec.rotating_reason,
            "since": rec.rotating_since,
            "last_signal_at": rec.last_signal_at,
            # Named as in endpoints-rotating.txt: counted against a capped list,
            # so exact up to the cap and an over-estimate beyond it.
            "exits_counted": rec.distinct_exits,
            "probes_since_rotation": rec.probes_since_rotation,
            "ipv6_hits": rec.ipv6_hits,
            "last_ipv6_exit": rec.last_ipv6_exit,
            "exit_off_a_record": rec.exit_off_a_record,
        }
        for host, rec in sorted(state.rotating_endpoints().items())
    ]

    # Permanent operator-owned exits. Reported beside the lanes but never mixed
    # into them: they hold no endpoint, are never scored and are never swapped,
    # so every lane field would be empty or misleading for one.
    static_lanes = [
        {
            "name": health.name,
            "status": health.status,
            "exit_ip": health.exit_ip,
            "drained": health.drained,
            "consecutive_failures": health.consecutive_failures,
            "last_checked_at": health.last_checked_at,
            "detail": health.detail,
        }
        for _, health in sorted((static_monitor.lanes if static_monitor else {}).items())
    ]

    return {
        "now": iso(now),
        "lane_count": len(lanes),
        "distinct_exit_ips": len({ln["exit_ip"] for ln in lanes if ln["exit_ip"]}),
        "static_lanes": static_lanes,
        # Deliberately NOT folded into distinct_exit_ips, which is derived from
        # state.lanes and means "rotator lanes".
        "static_exit_ips": len({ln["exit_ip"] for ln in static_lanes if ln["exit_ip"]}),
        "lanes": lanes,
        "recent_swaps": state.swaps[-20:],
        "upgrades_last_hour": state.upgrades_in_last_hour(now),
        "endpoints_known": len(state.endpoints),
        # The bench applies only while lanes are IPv4-only, so the mode belongs
        # next to the list it explains.
        "allow_ipv6_exits": cfg.allow_ipv6_exits,
        "rotating_endpoints": rotating,
    }


def serve_status(cfg, state, clock=time.time, static_monitor=None) -> threading.Thread:
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802 - BaseHTTPRequestHandler's interface
            if self.path.rstrip("/") == "/healthz":
                body = b'{"ok": true}'
            elif self.path.rstrip("/") in ("", "/status"):
                body = json.dumps(
                    build_status(cfg, state, clock(), static_monitor), indent=2
                ).encode()
            else:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass  # the manager's own logger is the record of what happened

    server = ThreadingHTTPServer(("0.0.0.0", cfg.status_port), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return thread
