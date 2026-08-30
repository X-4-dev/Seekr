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


def build_status(cfg, state, now: float) -> dict:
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

    return {
        "now": iso(now),
        "lane_count": len(lanes),
        "distinct_exit_ips": len({ln["exit_ip"] for ln in lanes if ln["exit_ip"]}),
        "lanes": lanes,
        "recent_swaps": state.swaps[-20:],
        "upgrades_last_hour": state.upgrades_in_last_hour(now),
        "endpoints_known": len(state.endpoints),
    }


def serve_status(cfg, state, clock=time.time) -> threading.Thread:
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802 - BaseHTTPRequestHandler's interface
            if self.path.rstrip("/") == "/healthz":
                body = b'{"ok": true}'
            elif self.path.rstrip("/") in ("", "/status"):
                body = json.dumps(build_status(cfg, state, clock()), indent=2).encode()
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
