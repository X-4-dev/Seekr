"""The Queue's "N with the downloader now" figure survives the 15 s poll with
every group closed.

A group's rows load only when it is opened, so the poll cannot count
rendered rows. It counts the wanted ids on .queue-inflight instead. Before
that, the first poll rewrote the server's figure to "none with the
downloader yet" until the right groups were opened.

    queue_inflight_check.py [BASE] [USER] [PASSWORD]

Needs the real-library perf server with stub_soularr.py (albums in flight).
"""
import re
import sys

from playwright.sync_api import sync_playwright

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8766"
USER = sys.argv[2] if len(sys.argv) > 2 else "admin"
PW = sys.argv[3] if len(sys.argv) > 3 else "perf-admin-pass"

with sync_playwright() as pw:
    b = pw.chromium.launch(channel="msedge", headless=True)
    ctx = b.new_context(viewport={"width": 1440, "height": 900})
    ctx.request.post(f"{BASE}/login", form={"username": USER, "password": PW})
    page = ctx.new_page()
    polled = []
    page.on("response", lambda r: polled.append(r.url)
            if "queue-states" in r.url else None)
    # The server's figure, from the HTML itself: the page polls at once on
    # load, so the live DOM already shows the poll's version.
    html = ctx.request.get(f"{BASE}/ui/queue").text()
    m = re.search(r'class="queue-inflight"[^>]*>(.*?)</span>', html, re.S)
    rendered = re.sub(r"<[^>]+>|\s+", " ", m.group(1)).strip() if m else ""
    rendered = re.sub(r"\s+", " ", rendered)
    page.goto(f"{BASE}/ui/queue", wait_until="load")
    page.wait_for_timeout(2500)                  # the first poll has landed
    after = page.inner_text(".queue-inflight").strip()
    open_groups = page.evaluate(
        "document.querySelectorAll('#queue-list .wanted-item').length")
    after = re.sub(r"\s+", " ", after)
    ok = bool(polled) and "none" not in rendered and after == rendered
    print(f"[{'PASS' if ok else 'FAIL'}] the in-flight figure survives the "
          f"poll with every group closed (rows rendered={open_groups}, "
          f"polls={len(polled)}): {rendered!r} -> {after!r}")
    b.close()
sys.exit(0 if ok else 1)
