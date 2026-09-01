#!/usr/bin/env python3
"""Prove notify.send really posts, without sending anything outward.

The unit tests patch requests.post, so they show what send() INTENDS. This runs
the real function against a real HTTP server -- started in this process, bound
to loopback inside the seekr container -- and reads back exactly what arrived on
the wire: method, path, headers, body bytes.

No external service is contacted and nothing is published anywhere, so this can
run unattended. What it deliberately cannot prove is that ntfy.sh itself accepts
the shape; that needs a real topic and is the operator's call.

Run INSIDE the seekr container:
    docker compose cp e2e-harness/probe_notify_transport.py seekr:/tmp/
    docker compose exec -T -e PYTHONPATH=/app:/tmp seekr \
        python /tmp/probe_notify_transport.py
"""
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import notify

CAPTURED = {}


class _Handler(BaseHTTPRequestHandler):
    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        CAPTURED["path"] = self.path
        CAPTURED["headers"] = dict(self.headers)
        CAPTURED["body"] = self.rfile.read(length)
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"ok")

    def log_message(self, *args):
        pass          # quiet


class _Settings:
    """The real resolver's interface, with one value. Not the catalog: this is
    testing the transport, and threading a DB override through would make a
    failure here ambiguous between the two."""

    def __init__(self, url):
        self.url = url

    def resolve_effective(self, db, key):
        return self.url if key == "SEEKR_NTFY_URL" else None


def main() -> int:
    server = HTTPServer(("127.0.0.1", 8099), _Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()

    fails = []
    ok = notify.send(None, _Settings("http://127.0.0.1:8099/seekr-alerts"),
                     "Download stack stopped taking work",
                     "soularr2 has not claimed for 45 minutes",
                     priority="high", tags="warning")
    server.shutdown()

    if not ok:
        fails.append("send() reported failure against a server that returned 200")
    else:
        print("ok    send() reported success")

    if not CAPTURED:
        fails.append("nothing arrived at the server -- no request was made")
    else:
        print(f"      path    {CAPTURED['path']}")
        print(f"      Title   {CAPTURED['headers'].get('Title')!r}")
        print(f"      Priority {CAPTURED['headers'].get('Priority')!r}")
        print(f"      Tags    {CAPTURED['headers'].get('Tags')!r}")
        print(f"      body    {CAPTURED['body']!r}")
        if CAPTURED["path"] != "/seekr-alerts":
            fails.append(f"posted to {CAPTURED['path']}, expected /seekr-alerts")
        if CAPTURED["headers"].get("Title") != "Download stack stopped taking work":
            fails.append("the Title header did not survive the wire")
        if CAPTURED["headers"].get("Priority") != "high":
            fails.append("the Priority header did not survive the wire")
        if CAPTURED["headers"].get("Tags") != "warning":
            fails.append("the Tags header did not survive the wire")
        if b"soularr2" not in CAPTURED["body"]:
            fails.append("the message body did not survive the wire")
        if not fails:
            print("ok    method, path, all three headers and the body arrived intact")

    print()
    for f in fails:
        print(f"FAIL  {f}")
    if fails:
        return 1
    print("ALL CHECKS PASSED (nothing was sent outside this container)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
