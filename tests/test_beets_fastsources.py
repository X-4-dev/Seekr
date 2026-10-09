"""fastsources (tools/beets-plugs/fastsources.py): beets' MusicBrainz requests
are paced by `musicbrainz.ratelimit` alone, not also by the hardcoded 4/s
adapter under it.

Each case runs in its own interpreter: beets' MusicBrainz session is a
process-wide singleton, so one made in this process would leak between cases.
The requests go to a local stand-in for the mirror.
"""
import http.server
import os
import subprocess
import sys
import threading
from pathlib import Path

import pytest

pytest.importorskip("beets", reason="needs the interpreter that has beets (py -3.14)")

REPO = Path(__file__).resolve().parent.parent
PLUGS = REPO / "tools" / "beets-plugs"
REQUESTS = 12

# Loads the configured plugins as `beet` does, then sends REQUESTS requests
# through beets' own MusicBrainz API helper, one after another.
SCRIPT = f"""
import json, time
from beets import plugins
plugins.load_plugins()
from beetsplug._utils.musicbrainz import MusicBrainzAPI
api = MusicBrainzAPI()
gaps = sorted(a.rate_limit for a in api.session.adapters.values()
              if hasattr(a, "rate_limit"))
t0 = time.perf_counter()
for _ in range({REQUESTS}):
    api.get_json(api.api_root + "/release/x")
print(json.dumps({{"secs": time.perf_counter() - t0, "gaps": gaps}}))
"""


@pytest.fixture(scope="module")
def mirror():
    hits = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            hits.append(self.path)
            body = b"{}"
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        yield f"127.0.0.1:{httpd.server_address[1]}", hits
    finally:
        httpd.shutdown()


def _run(tmp_path, host, plugins, ratelimit):
    import json

    beetsdir = tmp_path / "beetsdir"
    beetsdir.mkdir()
    (beetsdir / "config.yaml").write_text(
        f"library: {(tmp_path / 'lib.db').as_posix()}\n"
        f"pluginpath: [{PLUGS.as_posix()}]\n"
        f"plugins: {plugins}\n"
        f"musicbrainz:\n  host: {host}\n  https: no\n"
        f"  ratelimit: {ratelimit}\n  ratelimit_interval: 1\n",
        encoding="utf-8")
    result = subprocess.run(
        [sys.executable, "-c", SCRIPT],
        env={**os.environ, "BEETSDIR": str(beetsdir), "PYTHONUTF8": "1"},
        capture_output=True, text=True, timeout=120)
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout.strip().splitlines()[-1])


def test_without_the_plugin_beets_caps_musicbrainz_at_four_a_second(tmp_path, mirror):
    # The premise: ratelimit 100 is configured, yet 12 requests take ~2.75s.
    host, _hits = mirror
    out = _run(tmp_path, host, "musicbrainz", 100)
    assert out["gaps"] == [0.25, 0.25]
    assert out["secs"] >= (REQUESTS - 1) * 0.25 * 0.9


def test_the_plugin_leaves_ratelimit_as_the_only_limit(tmp_path, mirror):
    host, hits = mirror
    before = len(hits)
    out = _run(tmp_path, host, "musicbrainz fastsources", 100)
    assert out["gaps"] == [0, 0]
    assert len(hits) - before == REQUESTS
    assert out["secs"] < 1.0, out


def test_the_configured_ratelimit_still_paces(tmp_path, mirror):
    # ratelimit 4 a second, the hidden gap gone: still ~4 a second.
    host, _hits = mirror
    out = _run(tmp_path, host, "musicbrainz fastsources", 4)
    assert out["gaps"] == [0, 0]
    assert out["secs"] >= 2.0, out
