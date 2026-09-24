"""A stand-in Soularr for measuring Seekr's Queue and Downloader pages: the
endpoints those pages poll, with realistic, moving payloads."""
import json
import sqlite3
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

DB, PORT = sys.argv[1], int(sys.argv[2])
IN_FLIGHT = int(sys.argv[3]) if len(sys.argv) > 3 else 80

con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
wanted = [r[0] for r in con.execute(
    "SELECT id FROM albums WHERE wanted = 1 ORDER BY id LIMIT ?", (IN_FLIGHT,))]
con.close()
t0 = time.time()


def queue_payload():
    step = int((time.time() - t0) / 5)
    albums = []
    for n, aid in enumerate(wanted):
        state = ("downloading", "not_started", "stalled")[n % 3]
        total = 400_000_000
        done = min(total, (step * 7 + n * 13) % 100 * total // 100)
        albums.append({"album_id": aid, "state": state, "files": 12,
                       "bytes_total": total, "bytes_done": done})
    return {"updated_at": time.time(), "albums": albums}


def status_payload():
    return {"exists": True, "state": "running", "heartbeat": time.time(),
            "admitted": len(wanted), "transferring": len(wanted) // 3,
            "pending": len(wanted) // 3, "importing": 2, "version": "stub",
            "cycle": int(time.time() - t0) // 30, "slskd_healthy": True,
            "disk_free_gb": 512, "last_cycle_outcome": "ok", "paused": False}


def stats_payload():
    return {"exists": True, "ok": True,
            "totals": {"imported": 4321, "failed": 87, "needs_review": 12,
                       "bytes_downloaded": 3_210_000_000_000},
            "quality": [{"filetype": f, "albums": 100 + i, "bytes": 10**11}
                        for i, f in enumerate(["flac", "mp3", "m4a", "ogg"])],
            "peers": [{"username": f"peer{i}", "files": 500 - i,
                       "bytes": 10**10, "avg_speed": 2_000_000}
                      for i in range(25)]}


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _json(self, obj):
        body = json.dumps(obj).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        p = self.path.split("?")[0]
        if p == "/api/status":
            return self._json(status_payload())
        if p == "/api/queue":
            return self._json(queue_payload())
        if p == "/api/stats":
            return self._json(stats_payload())
        if p == "/stream":
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            try:
                i = 0
                while True:
                    self.wfile.write(f"data: log line {i} "
                                     f"{'x' * 60}\n\n".encode())
                    self.wfile.flush()
                    i += 1
                    time.sleep(0.2)
            except OSError:
                return
        self.send_response(404)
        self.end_headers()


print(f"stub soularr on :{PORT}, {len(wanted)} albums in flight", flush=True)
ThreadingHTTPServer(("127.0.0.1", PORT), H).serve_forever()
