"""Dump the actionable controls on each page so targeted tests can be written
against real selectors instead of guessed ones. Read-only: loads pages, lists
forms/buttons/inputs, clicks nothing."""
import sys
sys.path.insert(0, "/tmp")
from drive import Drive

PAGES = sys.argv[1:] or [
    "/ui/lastfm", "/ui/lastfm-similar", "/ui/listenbrainz", "/ui/queue",
    "/ui/wanted", "/ui/empty-artists", "/ui/recommendations",
    "/ui/duplicate-artists", "/ui/mixed-discography",
]


def dump(d, path):
    d.go(path)
    print(f"\n########## {path}   title={d.page.title()!r}")
    forms = d.page.locator("form")
    for i in range(forms.count()):
        f = forms.nth(i)
        action = f.get_attribute("action") or f.get_attribute("hx-post") or ""
        cls = f.get_attribute("class") or ""
        names = f.locator("input[name], select[name], textarea[name]")
        fields = []
        for j in range(names.count()):
            el = names.nth(j)
            n = el.get_attribute("name")
            t = el.get_attribute("type") or el.evaluate("e => e.tagName.toLowerCase()")
            v = el.get_attribute("value")
            if t == "hidden" and n == "csrf":
                v = f"<{len(v or '')} chars>"
            fields.append(f"{n}:{t}={v!r}")
        btns = f.locator("button, input[type=submit]")
        labels = [btns.nth(k).inner_text().strip() or
                  (btns.nth(k).get_attribute("value") or "?")
                  for k in range(min(btns.count(), 4))]
        print(f"  FORM[{i}] action={action!r} class={cls!r}")
        print(f"          fields={fields[:12]}")
        print(f"          buttons={labels}")
    rep = d.report(path)
    if rep:
        print(rep)


def main():
    with Drive("admin") as d:
        for p in PAGES:
            try:
                dump(d, p)
            except Exception as exc:
                print(f"\n########## {p}  FAILED {type(exc).__name__}: {exc}")


main()
