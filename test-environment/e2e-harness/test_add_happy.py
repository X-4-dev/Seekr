"""One-click Add, happy path, watched to completion.

Clicks Add on the SECOND candidate (the first was added by an earlier run),
then watches the swapped-in status element: does it poll every 2s, and does it
settle on a real outcome rather than sitting on "Adding..." forever?
"""
import sys
sys.path.insert(0, "/tmp")
from drive import Drive

WAIT_S = int(sys.argv[1]) if len(sys.argv) > 1 else 240


def main():
    with Drive("admin") as d:
        polls, posts = [], []
        d.page.on("response", lambda r: (
            polls.append((r.status, round(__import__("time").time() % 1000, 1)))
            if "ambiguous-add-status" in r.url else
            posts.append(r.status) if "add-candidate" in r.url else None))
        d.go("/ui/lastfm")
        d.page.evaluate(
            "() => document.querySelectorAll('details').forEach(e => e.open = true)")
        d.page.wait_for_timeout(300)
        adds = d.page.locator("form.candidate-add")
        print(f"Add buttons: {adds.count()}")
        if adds.count() == 0:
            print("nothing to click")
            return
        idx = adds.count() - 1  # last candidate
        label = adds.nth(idx).locator("input[name=label]").get_attribute("value")
        mb = adds.nth(idx).locator("input[name=mb_id]").get_attribute("value")
        print(f"clicking Add[{idx}] {label!r} mb={mb}")
        adds.nth(idx).locator("button[type=submit]").click()
        d.page.wait_for_timeout(1000)

        el = d.page.locator("span.ambiguous-add")
        print(f"swapped element present: {el.count()}")
        if el.count():
            print(f"  hx-get={el.nth(0).get_attribute('hx-get')!r} "
                  f"hx-trigger={el.nth(0).get_attribute('hx-trigger')!r}")
            print(f"  text={el.nth(0).inner_text()!r}")

        waited = 0
        settled = None
        while waited < WAIT_S:
            d.page.wait_for_timeout(5000)
            waited += 5
            el = d.page.locator("span.ambiguous-add")
            if el.count() == 0:
                settled = "(element gone)"
                break
            txt = el.nth(0).inner_text().strip()
            if "adding" not in txt.lower():
                settled = txt
                break
            if waited % 30 == 0:
                print(f"  t+{waited}s still running; polls so far={len(polls)}")
        print(f"\npolls observed: {len(polls)}  statuses={sorted({p[0] for p in polls})}")
        print(f"posts observed: {posts}")
        print(f"settled after ~{waited}s: {settled!r}")
        if len(polls) == 0:
            print("  *** the status element never polled — the badge would sit "
                  "on 'Adding...' forever ***")
        rep = d.report("add-happy")
        if rep:
            print(rep)


main()
