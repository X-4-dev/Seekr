"""Follow-up to test_oneclick_add.py.

1. Probe all three one-click-add routes directly as `user`, to show the 403 is
   the middleware allowlist and not the routes' own _is_member guard.
2. Drive the happy path as admin: click Add, poll the status panel, and confirm
   the artist actually landed in the DB.
"""
import sys
import time
sys.path.insert(0, "/tmp")
from drive import Drive

ROUTES = [
    ("POST", "/ui/imports/add-candidate"),
    ("POST", "/ui/imports/dismiss-candidate"),
    ("GET", "/ui/partials/ambiguous-add-status"),
]


def probe_routes(role):
    print(f"\n===== direct route probe, role={role}")
    with Drive(role) as d:
        d.go("/ui/lastfm")
        for method, path in ROUTES:
            r = d.page.evaluate(
                """async ([m, p]) => {
                    const tok = document.querySelector('input[name=csrf]')?.value || '';
                    const opts = {method: m, redirect: 'manual'};
                    if (m === 'POST') {
                        opts.headers = {'Content-Type':
                            'application/x-www-form-urlencoded'};
                        opts.body = new URLSearchParams({csrf: tok}).toString();
                    }
                    const r = await fetch(p, opts);
                    return r.status;
                }""",
                [method, path],
            )
            print(f"  {method:5s} {path:42s} -> {r}")


def happy_path():
    print("\n===== one-click Add happy path, role=admin")
    with Drive("admin") as d:
        d.go("/ui/lastfm")
        d.page.evaluate(
            "() => document.querySelectorAll('details').forEach(e => e.open = true)")
        d.page.wait_for_timeout(300)
        adds = d.page.locator("form.candidate-add")
        if adds.count() == 0:
            print("  no ambiguity list in the panel; nothing to click")
            return
        label = adds.nth(0).locator("input[name=label]").get_attribute("value")
        mb_id = adds.nth(0).locator("input[name=mb_id]").get_attribute("value")
        name = adds.nth(0).locator("input[name=name]").get_attribute("value")
        print(f"  clicking Add for {label!r}  name={name!r} mb={mb_id}")
        seen = []
        d.page.on("response", lambda r: seen.append((r.status, r.url))
                  if "add-candidate" in r.url or "ambiguous-add-status" in r.url
                  else None)
        adds.nth(0).locator("button[type=submit]").click()
        d.page.wait_for_timeout(2000)
        print(f"  immediate responses: {seen[:3]}")
        # The panel polls; give the background import time to finish.
        for _ in range(30):
            body = d.page.locator("body").inner_text()
            if "Adding" not in body:
                break
            d.page.wait_for_timeout(2000)
        # Report what the panel now says about this candidate.
        txt = d.page.locator("body").inner_text()
        for line in txt.splitlines():
            low = line.lower()
            if any(k in low for k in ("added", "adding", "already", "failed",
                                      "error", "tr33")):
                print(f"    panel: {line.strip()[:140]}")
        print(f"  poll responses: {[s for s, u in seen if 'ambiguous' in u][:6]}")
        rep = d.report("add")
        if rep:
            print(rep)
        return mb_id, name


probe_routes("user")
probe_routes("downloader")
out = happy_path()
if out:
    print(f"\nVERIFY IN DB: mb_id={out[0]} name={out[1]}")
