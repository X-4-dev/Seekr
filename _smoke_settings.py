"""Throwaway end-to-end smoke for the editable settings page.

Boots the real app via uvicorn in a subprocess (temp DB, insecure cookies),
logs in through /login, and drives save / pending-restart / reset through
real HTTP with the real CSRF token. Deleted after the run.
"""
import os
import re
import subprocess
import sys
import tempfile
import time

import httpx

PORT = 8765
BASE = f"http://127.0.0.1:{PORT}"

tmp = tempfile.mkdtemp()
env = dict(os.environ)
env.update({
    "SEEKR_DB_PATH": os.path.join(tmp, "smoke.db"),
    "SEEKR_UI_PASSWORD": "pw",
    "SEEKR_INSECURE_COOKIES": "1",
    "SEEKR_API_KEY": "",
    "DISCOGS_TOKEN": "x",
})

proc = subprocess.Popen(
    [sys.executable, "-m", "uvicorn", "main:app", "--port", str(PORT)],
    env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
)
try:
    client = httpx.Client(base_url=BASE, timeout=5)
    for _ in range(50):
        try:
            if client.get("/health").status_code == 200:
                break
        except Exception:
            pass
        time.sleep(0.3)
    else:
        raise SystemExit("server never came up")

    r = client.post("/login", data={"password": "pw"}, follow_redirects=True)
    assert r.status_code == 200, r.status_code

    page = client.get("/ui/settings").text
    csrf = re.search(r'"X-CSRF-Token": "([^"]+)"', page).group(1)
    h = {"X-CSRF-Token": csrf}
    assert "SEEKR_GENRE_MAX_PER_ARTIST" in page
    assert "restart-pending" not in page

    # Save a live genre knob.
    r = client.post("/ui/settings/save", headers=h, data={
        "section": "Genre aggregation",
        "SEEKR_GENRE_MIN_SHARE": "",
        "SEEKR_GENRE_MIN_ALBUMS_FOR_AGG": "",
        "SEEKR_GENRE_MAX_PER_ARTIST": "3",
    })
    assert r.status_code == 200 and "Saved." in r.text and "custom" in r.text, r.text[:500]

    # Invalid value renders inline error, valid sibling not written.
    r = client.post("/ui/settings/save", headers=h, data={
        "section": "Genre aggregation",
        "SEEKR_GENRE_MIN_SHARE": "1.5",
        "SEEKR_GENRE_MAX_PER_ARTIST": "3",
    })
    assert "must be at most 1" in r.text, r.text[:500]

    # Restart-required key -> pending chip on the full page.
    r = client.post("/ui/settings/save", headers=h, data={
        "section": "Outbound proxy",
        "RATE_LIMIT_PROFILE": "",
        "PROXY_IP_COUNT": "9",
        "PROXY_VERIFY_LANES": "",
        "PROXY_VERIFY_ECHO_URL": "",
        "MAX_WORKERS": "",
    })
    assert r.status_code == 200 and "Saved." in r.text, r.text[:300]
    page = client.get("/ui/settings").text
    assert "restart-pending" in page

    # Reset clears the override and the chip.
    r = client.post("/ui/settings/reset", headers=h, data={"name": "PROXY_IP_COUNT"})
    assert r.status_code == 200
    page = client.get("/ui/settings").text
    assert "restart-pending" not in page

    print("SMOKE OK")
finally:
    proc.terminate()
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()
