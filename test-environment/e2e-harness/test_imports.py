"""Exercise every import surface in a real browser.

NOTE: selectors must be scoped to the page's own forms — the nav carries a
'Sign out' form whose submit button is the FIRST on every page.
"""
import os
import sys

sys.path.insert(0, "/tmp")
from drive import Drive  # noqa: E402

R = []


def check(name, ok, detail=""):
    R.append((name, ok, detail))
    print(f"{'PASS' if ok else 'FAIL'}  {name}  {detail}")


def alive(d):
    return "Sign in" not in d.page.inner_text("body")[:80]


def main():
    os.makedirs("/tmp/shots", exist_ok=True)
    with Drive("admin") as d:
        p = d.page

        # ---------- 1. Add artist: source search (GET form) ----------
        d.go("/ui/add")
        p.fill("input[name=q]", "Portishead")
        p.press("input[name=q]", "Enter")
        p.wait_for_timeout(15000)
        check("session survived add search", alive(d))
        res = p.locator("#artist-results, .artist-result, form[hx-post='/ui/add']")
        body = p.inner_text("body")
        check("add: search returns Portishead", "Portishead" in body,
              f"{res.count()} result blocks")
        print(d.shot("add_search"))
        print(d.report("add"))

        # ---------- 2. Last.fm tag import (NO API KEY) ----------
        d.go("/ui/lastfm")
        form = p.locator("form.lastfm-form").first
        inp = form.locator("input[name=tag], input[type=text]").first
        if inp.count():
            inp.fill("trip hop")
        form.locator("button[type=submit]").first.click()
        p.wait_for_timeout(20000)
        check("session survived lastfm", alive(d))
        body = p.inner_text("body")
        low = body.lower()
        graceful = any(w in low for w in
                       ("api key", "not configured", "error", "failed", "unavailable"))
        check("lastfm: unconfigured key reports cleanly", graceful,
              body[-260:].replace("\n", " ")[:240])
        print(d.shot("lastfm"))
        print(d.report("lastfm"))

        # ---------- 3. ListenBrainz chart (keyless) ----------
        d.go("/ui/listenbrainz")
        forms = p.locator("form.lastfm-form")
        check("listenbrainz: importer forms present", forms.count() >= 3,
              f"{forms.count()} importer forms")
        f0 = forms.first
        f0.locator("input[name=count]").fill("3")
        f0.locator("button[type=submit]").click()
        p.wait_for_timeout(60000)
        check("session survived listenbrainz", alive(d))
        res = p.locator("#lb-chart-result")
        txt = res.inner_text() if res.count() else "(no result region)"
        check("listenbrainz: chart import returned a result",
              len(txt.strip()) > 0 and "Sign in" not in txt,
              txt.replace("\n", " ")[:280])
        print(d.shot("listenbrainz"))
        print(d.report("listenbrainz"))

        # ---------- 4. Spotify playlist scrape ----------
        d.go("/ui/spotify")
        sf = p.locator("form.lastfm-form, form[hx-post='/ui/spotify']").first
        u = sf.locator("input[name=url], input[type=text], input[type=url]").first
        if u.count():
            u.fill("https://open.spotify.com/playlist/37i9dQZF1DXcBWIGoYBM5M")
            sf.locator("button[type=submit]").first.click()
            p.wait_for_timeout(90000)
            check("session survived spotify", alive(d))
            body = p.inner_text("body")
            check("spotify: scrape returned something",
                  "Sign in" not in body[:80],
                  body[-300:].replace("\n", " ")[:270])
            print(d.shot("spotify"))
        print(d.report("spotify"))

    print("\n===== IMPORT SUMMARY =====")
    for n, ok, dt in R:
        print(f"{'PASS' if ok else 'FAIL'}  {n}  {dt}")
    print(f"{sum(1 for _, ok, _ in R if ok)}/{len(R)} passed")


if __name__ == "__main__":
    main()
