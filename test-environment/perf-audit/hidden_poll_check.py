"""A background tab does not poll; coming back fetches once, at once.

Drives the scratch instance (port 8765) in system Edge. document.hidden is
made switchable by an init script, since a headless page is never hidden.

    hidden_poll_check.py [BASE]

Checks the Downloader's 5 s htmx poll (the global rule in base.html) and the
Queue page's 15 s badge fetch (_queue_scripts.html), when the Queue page has
a list to poll for.
"""
import sys

from playwright.sync_api import sync_playwright

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8765"
SWITCH = """
window.__hidden = false;
Object.defineProperty(Document.prototype, 'hidden',
  {configurable: true, get() { return window.__hidden; }});
Object.defineProperty(Document.prototype, 'visibilityState',
  {configurable: true, get() { return window.__hidden ? 'hidden' : 'visible'; }});
// Requests opened synchronously while the event is dispatched: the catch-up
// fetch, and nothing a coincident interval tick could add.
window.__opened = 0;
const _fetch = window.fetch;
window.fetch = function () { window.__opened++; return _fetch.apply(this, arguments); };
const _open = XMLHttpRequest.prototype.open;
XMLHttpRequest.prototype.open = function () {
  window.__opened++; return _open.apply(this, arguments);
};
window.__setHidden = function (h) {
  window.__hidden = h;
  const before = window.__opened;
  document.dispatchEvent(new Event('visibilitychange'));
  return window.__opened - before;
};
"""
failures = 0


def check(ok, what):
    global failures
    failures += 0 if ok else 1
    print(f"  [{'PASS' if ok else 'FAIL'}] {what}")


def drive(page, path, marker, interval_s):
    hits = []
    page.on("request", lambda r: hits.append(r.url) if marker in r.url else None)
    page.goto(BASE + path, wait_until="load")
    page.wait_for_timeout(1500)
    if marker == "queue-states" and not page.query_selector("#queue-list"):
        print(f"  (skip {path}: no #queue-list to poll for)")
        return
    n = len(hits)
    page.wait_for_timeout(interval_s * 2400)
    check(len(hits) - n >= 2, f"{path}: a visible tab polls "
          f"({len(hits) - n} in {interval_s * 2.4:.0f}s)")
    page.evaluate("__setHidden(true)")
    n = len(hits)
    page.wait_for_timeout(interval_s * 2400)
    check(len(hits) == n, f"{path}: a hidden tab does not "
          f"({len(hits) - n} in {interval_s * 2.4:.0f}s)")
    bar = page.evaluate("(document.getElementById('loadbar') || {}).className")
    check(not bar or "on" not in bar.split(),
          f"{path}: the load bar is not left running ({bar!r})")
    back = page.evaluate("__setHidden(false)")
    check(back == 1, f"{path}: coming back fetches once, at once ({back})")
    again = page.evaluate("__setHidden(true) + __setHidden(false)")
    check(again == 0, f"{path}: a switch with no tick missed fetches "
          f"nothing ({again})")
    n = len(hits)
    page.wait_for_timeout(interval_s * 2400)
    check(len(hits) - n >= 2, f"{path}: and polling resumes "
          f"({len(hits) - n})")


with sync_playwright() as pw:
    b = pw.chromium.launch(channel="msedge", headless=True)
    ctx = b.new_context(viewport={"width": 1440, "height": 900})
    ctx.add_init_script(SWITCH)
    ctx.request.post(f"{BASE}/login",
                     form={"username": "admin", "password": "test-password"})
    drive(ctx.new_page(), "/ui/downloader", "partials/downloader-status", 5)
    drive(ctx.new_page(), "/ui/queue", "queue-states", 15)
    b.close()

print("PASS" if not failures else f"{failures} FAILED")
sys.exit(1 if failures else 0)
