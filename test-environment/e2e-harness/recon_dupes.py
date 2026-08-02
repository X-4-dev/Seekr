"""Why did test_remaining_paths find 0 duplicate-artist group cards?

Dumps the page's headings, counts, and every form (action AND hx-post) so the
selector can be corrected -- or the empty page confirmed as real.
"""
import sys
sys.path.insert(0, "/tmp")
from drive import Drive

PAGE = sys.argv[1] if len(sys.argv) > 1 else "/ui/duplicate-artists"

with Drive("admin") as d:
    d.go(PAGE)
    print(f"url={d.page.url}  title={d.page.title()!r}")
    print("--- headings ---")
    for tag in ("h1", "h2", "h3"):
        els = d.page.locator(tag)
        for i in range(min(els.count(), 12)):
            print(f"  <{tag}> {els.nth(i).inner_text().strip()[:110]!r}")
    print("--- forms ---")
    forms = d.page.locator("form")
    for i in range(forms.count()):
        f = forms.nth(i)
        print(f"  [{i}] action={f.get_attribute('action')!r} "
              f"hx-post={f.get_attribute('hx-post')!r} "
              f"class={f.get_attribute('class')!r}")
    print("--- first 1500 chars of visible text ---")
    print(d.page.locator("body").inner_text()[:1500])
    rep = d.report(PAGE)
    if rep:
        print(rep)
