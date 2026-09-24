"""A Queue group whose rows failed to load loads them when it is reopened.

The group's <ul> fetches its rows on "queue-expand". With `once` on that
trigger, a failed first fetch left "Loading…" in the group for good: every
later open fired the event into a trigger that had already been used.

    queue_group_retry_check.py [BASE]

Needs a scratch instance with at least one wanted (monitored, unowned)
album, signed in as admin / test-password.
"""
import sys

from playwright.sync_api import sync_playwright

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8765"

with sync_playwright() as pw:
    b = pw.chromium.launch(channel="msedge", headless=True)
    ctx = b.new_context(viewport={"width": 1440, "height": 900})
    ctx.request.post(f"{BASE}/login",
                     form={"username": "admin", "password": "test-password"})
    page = ctx.new_page()
    failed = []

    def fail_first(route):
        if not failed:
            failed.append(route.request.url)
            route.fulfill(status=500, body="boom")
        else:
            route.continue_()

    page.route("**/ui/partials/queue-group/**", fail_first)
    page.goto(f"{BASE}/ui/queue", wait_until="load")
    toggle = page.query_selector("#queue-list .wanted-group__toggle")
    if not toggle:
        print("SKIP: no wanted group on /ui/queue")
        sys.exit(2)
    toggle.click()                      # open: the fetch fails
    page.wait_for_timeout(1000)
    toggle.click()                      # close
    toggle.click()                      # reopen: must try again
    page.wait_for_timeout(1500)
    rows = page.evaluate(
        "document.querySelectorAll('#queue-list .wanted-item').length")
    ok = bool(failed) and rows > 0
    print(f"[{'PASS' if ok else 'FAIL'}] a group whose load failed loads on "
          f"reopen (first fetch failed={bool(failed)}, rows={rows})")
    b.close()
sys.exit(0 if ok else 1)
