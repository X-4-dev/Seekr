"""Why does the one-click Add badge never resolve?

After the click the button is swapped for _ambiguous_add_status.html, which
carries hx-get + hx-trigger="every 2s" while running. This dumps the swapped
element's actual attributes and watches for the poll request, to tell apart:
  (a) the element rendered without the polling attributes,
  (b) the attributes are there but htmx never processes them,
  (c) it polls fine and the job is simply still running.
"""
import sys
sys.path.insert(0, "/tmp")
from drive import Drive


def main():
    with Drive("admin") as d:
        polls = []
        d.page.on("response", lambda r: polls.append((r.status, r.url))
                  if "ambiguous-add-status" in r.url else None)
        d.go("/ui/lastfm")
        d.page.evaluate(
            "() => document.querySelectorAll('details').forEach(e => e.open = true)")
        d.page.wait_for_timeout(300)

        # What is on the page right now (the previous run left it swapped)?
        el = d.page.locator("span.ambiguous-add")
        print(f"span.ambiguous-add present: {el.count()}")
        if el.count():
            print("  outerHTML:", el.nth(0).evaluate("e => e.outerHTML")[:400])
            print("  hx-get   :", el.nth(0).get_attribute("hx-get"))
            print("  hx-trigger:", el.nth(0).get_attribute("hx-trigger"))
            print("  htmx internal set?:",
                  el.nth(0).evaluate("e => !!e['htmx-internal-data']"))

        print("\nwatching 20s for poll requests...")
        d.page.wait_for_timeout(20000)
        print(f"  poll requests seen: {polls}")

        # And what does the route say if asked directly?
        r = d.page.evaluate(
            """async () => {
                const a = await fetch('/ui/partials/ambiguous-add-status?poll=1');
                const b = await fetch('/ui/partials/ambiguous-add-status');
                return {poll1: a.status, poll0: b.status,
                        body: (await b.text()).slice(0, 300)};
            }""")
        print(f"  direct GET ?poll=1 -> {r['poll1']}   (204 = still running)")
        print(f"  direct GET         -> {r['poll0']}")
        print(f"  body: {r['body']}")
        rep = d.report("poll")
        if rep:
            print(rep)


main()
