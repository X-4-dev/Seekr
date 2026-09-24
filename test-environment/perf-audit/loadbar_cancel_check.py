"""A request a page script cancels in htmx:beforeRequest must not leave the
load bar running.

htmx 1.9 returns without htmx:afterRequest when beforeRequest is cancelled,
so a bar started on beforeRequest was never stopped. The Queue page cancels
its own full refresh while the operator has a selection or an open group.

    loadbar_cancel_check.py [BASE]

Needs a scratch instance with at least one wanted album (see add_wanted in
hidden_poll_check.py's notes), signed in as admin / test-password.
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
    page.goto(f"{BASE}/ui/queue", wait_until="load")
    page.wait_for_timeout(1000)
    if not page.query_selector("#queue-list .select-all-group"):
        print("SKIP: no wanted group on /ui/queue")
        sys.exit(2)
    page.check("#queue-list .select-all-group")     # the list is now busy
    page.evaluate("htmx.trigger('#queue-list', 'queue-stale')")
    page.wait_for_timeout(1500)
    cls = page.evaluate("document.getElementById('loadbar').className")
    ok = "on" not in cls.split()
    print(f"[{'PASS' if ok else 'FAIL'}] a cancelled refresh leaves the "
          f"load bar stopped (class={cls!r})")
    # And a request that does go out still shows and clears it.
    page.uncheck("#queue-list .select-all-group")
    page.evaluate("htmx.trigger('#queue-list', 'queue-stale')")
    page.wait_for_timeout(1500)
    cls2 = page.evaluate("document.getElementById('loadbar').className")
    ok2 = "on" not in cls2.split()
    print(f"[{'PASS' if ok2 else 'FAIL'}] a refresh that runs clears it "
          f"(class={cls2!r})")
    b.close()
sys.exit(0 if ok and ok2 else 1)
