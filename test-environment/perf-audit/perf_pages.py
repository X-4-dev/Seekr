"""Measure every UI page in system Edge: load cost, DOM size, and what the
page costs the browser while it just sits open (polling, animations).

    perf_pages.py BASE USER PASSWORD IDLE_SECONDS [page ...]
"""
import json
import sys

from playwright.sync_api import sync_playwright

BASE, USER, PW = sys.argv[1], sys.argv[2], sys.argv[3]
IDLE = int(sys.argv[4])
PAGES = sys.argv[5:] or [
    "/ui", "/ui/genres", "/ui/queue", "/ui/downloader", "/ui/imports",
    "/ui/recommendations", "/ui/add", "/ui/thin-artists", "/ui/lastfm",
    "/ui/lastfm-similar", "/ui/listenbrainz", "/ui/spotify", "/ui/settings",
    "/ui/sync", "/ui/scan", "/ui/download-log", "/ui/users",
    "/ui/empty-artists", "/ui/artist-blocks", "/ui/identity",
    "/ui/merge-split-artists",
]
KEYS = ("TaskDuration", "ScriptDuration", "LayoutDuration",
        "RecalcStyleDuration", "LayoutCount", "RecalcStyleCount")


def metrics(cdp):
    return {m["name"]: m["value"]
            for m in cdp.send("Performance.getMetrics")["metrics"]}


rows = []
with sync_playwright() as pw:
    b = pw.chromium.launch(channel="msedge", headless=True)
    ctx = b.new_context(viewport={"width": 1440, "height": 900})
    ctx.request.post(f"{BASE}/login", form={"username": USER, "password": PW})
    for path in PAGES:
        page = ctx.new_page()
        cdp = ctx.new_cdp_session(page)
        cdp.send("Performance.enable")
        reqs = []
        page.on("request", lambda r: reqs.append(r.url))
        page.goto(BASE + path, wait_until="load", timeout=120000)
        page.wait_for_timeout(1500)          # load-triggered fragments
        nav = page.evaluate("""() => {
          const n = performance.getEntriesByType('navigation')[0];
          return {ttfb: n.responseStart - n.requestStart,
                  html: n.transferSize || n.encodedBodySize,
                  dcl: n.domContentLoadedEventEnd, load: n.loadEventEnd,
                  nodes: document.getElementsByTagName('*').length};
        }""")
        m0 = metrics(cdp)
        n0 = len(reqs)
        page.wait_for_timeout(IDLE * 1000)
        m1 = metrics(cdp)
        idle = {k: round(m1.get(k, 0) - m0.get(k, 0), 3) for k in KEYS}
        rows.append({"page": path, **{k: round(v) for k, v in nav.items()},
                     "heapMB": round(m1.get("JSHeapUsedSize", 0) / 1e6, 1),
                     "idle_task_s": idle["TaskDuration"],
                     "idle_layout_s": idle["LayoutDuration"],
                     "idle_style_s": idle["RecalcStyleDuration"],
                     "idle_script_s": idle["ScriptDuration"],
                     "idle_layouts": int(idle["LayoutCount"]),
                     "idle_requests": len(reqs) - n0})
        page.close()
    b.close()

cols = ["page", "ttfb", "html", "dcl", "load", "nodes", "heapMB",
        "idle_task_s", "idle_layout_s", "idle_style_s", "idle_script_s",
        "idle_layouts", "idle_requests"]
print(" | ".join(cols))
for r in rows:
    print(" | ".join(str(r[c]) for c in cols))
print(json.dumps(rows), file=sys.stderr)
