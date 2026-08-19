"""Drive the one-click add / hide controls on an importer's ambiguity list.

Handoff item 5.4: these are the newest routes and the ones carrying the
documented Jinja `with context` landmine (a macro imported without it renders
every csrf blank, so every Add button 403s with nothing on screen to say why).

Checks, per role:
  1. is the Add form rendered at all, and is its csrf token non-blank?
  2. does clicking Add actually reach the route, or does something 403 first?
  3. does Hide remove the row?
"""
import sys
import time
sys.path.insert(0, "/tmp")
from drive import Drive

PAGE = sys.argv[1] if len(sys.argv) > 1 else "/ui/lastfm"


def inspect(d, role):
    print(f"\n===== role={role}  page={PAGE}")
    d.go(PAGE)
    # Every candidate control lives inside a collapsed <details>; an unopened
    # one makes the button invisible and the click times out (handoff trap).
    d.page.evaluate(
        "() => document.querySelectorAll('details').forEach(e => e.open = true)")
    d.page.wait_for_timeout(300)
    adds = d.page.locator("form.candidate-add")
    hides = d.page.locator("form.candidate-hide")
    print(f"  Add buttons rendered : {adds.count()}")
    print(f"  Hide buttons rendered: {hides.count()}")
    if adds.count() == 0:
        print("  (no ambiguity list in this panel's last-run state)")
        return None
    # The landmine check: a blank csrf renders as value="" and every post 403s.
    for i in range(adds.count()):
        tok = adds.nth(i).locator("input[name=csrf]").get_attribute("value") or ""
        name = adds.nth(i).locator("input[name=name]").get_attribute("value")
        label = adds.nth(i).locator("input[name=label]").get_attribute("value")
        print(f"    [{i}] name={name!r} csrf={len(tok)} chars"
              f"{'  *** BLANK CSRF ***' if not tok else ''}  label={label!r}")
    return adds


def click_add(d, adds, role):
    """Click the first Add and report what the server said."""
    # Capture the response status directly -- an htmx swap that silently does
    # nothing looks identical to one that worked, so read the wire.
    seen = {}

    def on_resp(resp):
        if "add-candidate" in resp.url:
            seen["status"] = resp.status
            seen["url"] = resp.url

    d.page.on("response", on_resp)
    before = adds.nth(0).inner_html()[:60]
    adds.nth(0).locator("button[type=submit]").click()
    for _ in range(40):
        if seen:
            break
        d.page.wait_for_timeout(250)
    d.page.wait_for_timeout(1500)
    after_html = d.page.locator("form.candidate-add, .candidate-add").first
    print(f"  click Add -> HTTP {seen.get('status', 'NO RESPONSE SEEN')}")
    if seen.get("status") == 403:
        print("    *** 403: the control is rendered but the route refuses this role ***")
    body = d.page.locator("body").inner_text()
    for marker in ("Adding", "Added", "already", "Nothing to add", "Forbidden"):
        if marker.lower() in body.lower():
            print(f"    panel text mentions: {marker!r}")
    return seen.get("status")


def main():
    for role in ("admin", "user"):
        try:
            with Drive(role) as d:
                adds = inspect(d, role)
                if adds is None:
                    continue
                if role == "user":
                    status = click_add(d, adds, role)
                    print(f"  RESULT user click-through status={status}")
                else:
                    # Non-destructive for admin: exercise Hide, which records
                    # nothing by design, rather than adding an artist.
                    hides = d.page.locator("form.candidate-hide")
                    if hides.count():
                        rows_before = d.page.locator(
                            "form.candidate-hide").count()
                        hides.nth(0).locator("button[type=submit]").click()
                        d.page.wait_for_timeout(1500)
                        rows_after = d.page.locator(
                            "form.candidate-hide").count()
                        print(f"  click Hide -> rows {rows_before} -> {rows_after}"
                              f"  {'OK' if rows_after < rows_before else '*** ROW DID NOT DISAPPEAR ***'}")
                rep = d.report(role)
                if rep:
                    print(rep)
        except Exception as exc:
            print(f"  role={role} FAILED {type(exc).__name__}: {exc}")


main()
