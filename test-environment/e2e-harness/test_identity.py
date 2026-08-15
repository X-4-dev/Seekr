"""Drive the Identity page in a real browser and verify it against the DB.

Runs INSIDE the seekr container (see drive.py). Two things are checked that
the unit suite structurally cannot:

  1. The page RENDERS at production scale. Its queries read `album_provenance`,
     which is the largest table in the schema (~2.4M rows here), and before
     m031's partial index the page took 3.1-7.5 SECONDS to answer. A unit test
     against a 10-row fixture is fast either way, so the timing assertion only
     means something on this data.

  2. The read-only property holds in the DOM, not in an HTML string. The unit
     test greps the response body; this counts real elements a real browser
     built, which is the form the property is actually about.

    docker compose cp e2e-harness/drive.py seekr:/tmp/
    docker compose cp e2e-harness/test_identity.py seekr:/tmp/
    docker compose exec -e PYTHONPATH=/app:/tmp seekr python /tmp/test_identity.py
"""
import os
import sys
import time

import db
from drive import Drive

R = []


def check(name, ok, detail=""):
    R.append((name, bool(ok), detail))
    print(f"{'PASS' if ok else 'FAIL'}  {name}" + (f"  :: {detail}" if detail else ""))


def main():
    os.makedirs("/tmp/shots", exist_ok=True)
    D = db.Database(os.environ["SEEKR_DB_PATH"])
    truth = D.identity_overview()
    quarantined = D.quarantined_provenance_summary()
    with D._ro() as c:
        prov_rows = c.execute(
            "SELECT COUNT(*) FROM album_provenance").fetchone()[0]
    D.close()
    print(f"\nDB truth: {truth}")
    print(f"album_provenance rows: {prov_rows:,}\n")

    with Drive("admin") as d:
        # --- reachable from the Admin nav, not just by typing the URL -------
        d.go("/ui")
        d.page.click("summary:has-text('Admin')")
        link = d.page.locator('a[href="/ui/identity"]')
        check("nav: Identity link present", link.count() == 1)
        check("nav: link is visible", link.is_visible())
        link.click()
        d.page.wait_for_load_state("domcontentloaded")
        check("nav: click lands on /ui/identity", "/ui/identity" in d.page.url,
              d.page.url)

        # --- renders, and at what cost --------------------------------------
        times = []
        for _ in range(5):
            t = time.perf_counter()
            d.go("/ui/identity")
            d.page.locator("main table").first.wait_for(timeout=15000)
            times.append((time.perf_counter() - t) * 1000)
        best, worst = min(times), max(times)
        print(f"  render ms over 5 loads: "
              f"{' '.join(f'{t:.0f}' for t in times)}")
        check("renders under 1s at 2.4M provenance rows (m031)", worst < 1000,
              f"best={best:.0f}ms worst={worst:.0f}ms")

        check("h1 is Identity", d.page.locator("h1").inner_text() == "Identity")
        heads = d.page.locator("main h2").all_inner_texts()
        check("all five sections render",
              heads == ["Overview", "Dropped imports", "Anchor disputes",
                        "Proved collisions", "Quarantined catalogue"], str(heads))

        # --- the numbers on screen are the numbers in the DB ----------------
        tiles = {}
        for li in d.page.locator("main .dl-stats .result").all():
            txt = li.inner_text().split("\n")
            tiles[txt[0].strip()] = int(txt[-1].strip())
        print(f"  tiles: {tiles}")
        for label, key in (("Dropped imports", "import_drops"),
                           ("Anchor disputes", "anchor_disputes"),
                           ("Proved collisions", "proved_collisions"),
                           ("Quarantined ids", "quarantined_ids"),
                           ("Quarantined albums", "quarantined_albums")):
            check(f"tile '{label}' matches the DB",
                  tiles.get(label) == truth[key],
                  f"page={tiles.get(label)} db={truth[key]}")

        # --- the quarantine row is the real one -----------------------------
        if quarantined:
            q = quarantined[0]
            body = d.page.locator("main").inner_text()
            check("quarantined source id rendered",
                  str(q["source_artist_id"]) in body, str(q["source_artist_id"]))
            check("quarantined album count rendered",
                  str(q["albums"]) in body, str(q["albums"]))

        # --- READ-ONLY, counted in the DOM ----------------------------------
        for sel in ("main form", "main button", "main input", "main select",
                    "main textarea", "main [hx-post]", "main [hx-put]",
                    "main [hx-delete]"):
            check(f"no {sel}", d.page.locator(sel).count() == 0,
                  f"found {d.page.locator(sel).count()}")

        # --- the one link out, and what it must NOT be ----------------------
        hrefs = [a.get_attribute("href")
                 for a in d.page.locator("main a").all()]
        print(f"  links: {hrefs}")
        check("links to the merge page (the remedy)",
              any(h == "/ui/merge-split-artists" for h in hrefs))
        check("does NOT pre-fill a merge",
              not any(h and h.startswith("/ui/merge-split-artists?")
                      for h in hrefs))

        check("renders the read-only assertion",
              "ranks nothing, suggests nothing, and changes nothing"
              in d.page.locator("main").inner_text())

        print("  " + d.shot("identity"))

        # Clear whatever the 5-load timing loop above cancelled, then judge a
        # SETTLED load. Navigating away mid-poll aborts base.html's
        # status-strip request, which is ambient chrome behaviour -- it does
        # the same on /ui/download-log, a page this change never touched --
        # and reporting it here would be blaming this page for the harness's
        # own impatience.
        d.report("timing loop")
        d.go("/ui/identity")
        d.page.wait_for_timeout(2500)
        rep = d.report("identity")
        check("no console errors / failed requests / page errors", not rep, rep)

    # A second Drive cannot be nested inside the first: playwright's sync API
    # refuses to start a second loop inside a running one.
    with Drive("downloader") as dl:
        dl.go("/ui/identity")
        check("downloader is bounced away",
              "/ui/identity" not in dl.page.url, dl.page.url)

    print("\n===== SUMMARY =====")
    bad = [n for n, ok, _ in R if not ok]
    for n, ok, detail in R:
        if not ok:
            print(f"  FAIL {n} :: {detail}")
    print(f"{len(R) - len(bad)}/{len(R)} passed")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
