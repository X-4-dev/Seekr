"""Drive the lazy Queue page on the perf server (real library copy)."""
import sys
from playwright.sync_api import sync_playwright

BASE = "http://127.0.0.1:8766"
results = []


def check(name, ok, detail=""):
    results.append(ok)
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f"  -- {detail}" if detail else ""))


with sync_playwright() as pw:
    b = pw.chromium.launch(channel="msedge", headless=True)
    ctx = b.new_context(viewport={"width": 1440, "height": 900})
    ctx.request.post(f"{BASE}/login", form={"username": "admin",
                                            "password": "perf-admin-pass"})
    page = ctx.new_page()
    dialogs, group_reqs, full_reqs = [], [], []
    page.on("dialog", lambda d: (dialogs.append(d.message), d.dismiss()))
    page.on("request", lambda r: (
        group_reqs.append(r.url) if "/queue-group/" in r.url else
        full_reqs.append(r.url) if "expand=all" in r.url else None))
    page.goto(f"{BASE}/ui/queue", wait_until="load")
    nodes = page.evaluate("document.getElementsByTagName('*').length")
    groups = page.locator("#queue-list .wanted-group").count()
    check("the page renders headers only", nodes < 12000
          and page.locator(".wanted-item").count() == 0,
          f"nodes={nodes} groups={groups}")

    first = page.locator("#queue-list .wanted-group").first
    first.locator(".wanted-group__toggle").click()
    page.wait_for_timeout(1500)
    rows = first.locator(".wanted-item").count()
    check("opening a group loads its rows", rows > 0 and len(group_reqs) == 1,
          f"rows={rows} requests={len(group_reqs)}")
    check("...without a confirm dialog", not dialogs
          and page.locator("#modal [data-modal]").count() == 0, str(dialogs))
    check("...and the rows land inside that group, not over the list",
          page.locator("#queue-list .wanted-group").count() == groups)

    # Select an UNOPENED group and remove it.
    second = page.locator("#queue-list .wanted-group").nth(1)
    artist = second.get_attribute("data-artist-id")
    second.locator(".select-all-group").check()
    page.wait_for_timeout(200)
    check("a selected unopened group enables Remove",
          page.locator("#remove-selected-wanted").is_enabled())
    dialogs.clear()
    page.locator("#remove-selected-wanted").click()
    page.wait_for_timeout(300)
    page.locator("#modal [data-confirm-go]").click()
    page.wait_for_timeout(2500)
    gone = page.locator(f'#queue-list .wanted-group[data-artist-id="{artist}"]').count()
    check("removing it drops the whole group", gone == 0,
          f"groups before={groups} after={page.locator('#queue-list .wanted-group').count()}")

    # Show all: one request, every group open, no dialog. (Collapse the one
    # opened above first, so the button reads Show all.)
    dialogs.clear()
    if page.inner_text("#toggle-all-wanted") == "Hide all":
        page.locator("#toggle-all-wanted").click()
        page.wait_for_timeout(300)
    page.locator("#toggle-all-wanted").click()
    page.wait_for_timeout(6000)
    items = page.locator(".wanted-item").count()
    check("Show all opens everything in ONE request", len(full_reqs) == 1
          and items > 2500, f"requests={len(full_reqs)} rows={items}")
    check("...without a dialog", not dialogs
          and page.locator("#modal [data-modal]").count() == 0, str(dialogs))
    check("...and the button now says Hide all",
          page.inner_text("#toggle-all-wanted") == "Hide all")
    page.locator("#toggle-all-wanted").click()
    page.wait_for_timeout(300)
    check("Hide all collapses locally",
          page.locator("#queue-list .wanted-group.collapsed").count()
          == page.locator("#queue-list .wanted-group").count())
    b.close()
print(f"\n{sum(results)}/{len(results)} passed")
sys.exit(0 if all(results) else 1)
