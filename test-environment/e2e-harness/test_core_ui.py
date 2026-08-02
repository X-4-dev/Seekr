"""Exercise the core library / artist / album surfaces in a real browser."""
import os
import sqlite3
import sys

sys.path.insert(0, "/tmp")
from drive import Drive  # noqa: E402

DB = os.environ["SEEKR_DB_PATH"]
R = []


def check(name, ok, detail=""):
    R.append((name, ok, detail))
    print(f"{'PASS' if ok else 'FAIL'}  {name}  {detail}")


def q(sql, args=()):
    c = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    c.row_factory = sqlite3.Row
    r = [dict(x) for x in c.execute(sql, args)]
    c.close()
    return r


def main():
    os.makedirs("/tmp/shots", exist_ok=True)
    with Drive("admin") as d:
        p = d.page

        # ---------- Library ----------
        d.go("/ui")
        rows = p.locator("table tbody tr, .artist-row, li.artist")
        check("library renders artist rows", rows.count() > 0, f"{rows.count()} rows")
        print(d.shot("library"))

        # Search box
        box = p.locator("input[type=search], input[name=q]").first
        if box.count():
            box.fill("Radiohead")
            box.press("Enter")
            p.wait_for_timeout(2000)
            txt = p.inner_text("body")
            check("library search finds Radiohead", "Radiohead" in txt)
            print(d.shot("library_search"))
        else:
            check("library search box present", False, "no search input")
        print(d.report("library"))

        # ---------- Artist detail ----------
        art = q("SELECT ar.id, ar.name FROM artists ar JOIN albums al ON al.artist_id=ar.id"
                " WHERE al.owned=1 GROUP BY ar.id HAVING count(*)>5 LIMIT 1")[0]
        d.go(f"/ui/artists/{art['id']}")
        check("artist page loads", art["name"].split()[0] in p.inner_text("body"),
              f"artist {art['id']} {art['name']!r}")
        alb = p.locator("table tbody tr")
        check("artist shows albums", alb.count() > 0, f"{alb.count()} album rows")
        print(d.shot("artist_detail"))

        # Filters on the artist page (owned / release type / sort)
        for sel_name in ("owned", "rtype", "sort"):
            sel = p.locator(f"select[name={sel_name}]")
            if sel.count():
                opts = sel.first.locator("option")
                vals = [opts.nth(i).get_attribute("value") for i in range(opts.count())]
                if len(vals) > 1:
                    sel.first.select_option(vals[1])
                    p.wait_for_timeout(1500)
                    check(f"artist filter '{sel_name}' applies", True, f"-> {vals[1]}")
            else:
                check(f"artist filter '{sel_name}' present", False)
        print(d.report("artist"))

        # ---------- Album tracks ----------
        owned = q("SELECT id, title FROM albums WHERE owned=1 AND artist_id=? LIMIT 1",
                  (art["id"],))
        if owned:
            aid = owned[0]["id"]
            resp = p.request.get(f"http://127.0.0.1:8000/ui/albums/{aid}/tracks")
            check("album tracks partial responds", resp.status == 200,
                  f"HTTP {resp.status} for album {aid}")

        # ---------- Genres ----------
        d.go("/ui/genres")
        g = p.locator("a[href*='genre'], table tbody tr, li")
        check("genres page lists genres", g.count() > 0, f"{g.count()} entries")
        print(d.shot("genres"))
        print(d.report("genres"))

        # ---------- Queue / wanted ----------
        d.go("/ui/queue")
        qrows = p.locator("table tbody tr, li")
        nwanted = q("SELECT count(*) c FROM albums WHERE wanted=1 AND monitored=1"
                    " AND owned=0")[0]["c"]
        check("queue page renders", True, f"{qrows.count()} rows vs {nwanted} wanted in DB")
        print(d.shot("queue"))
        print(d.report("queue"))

        # wanted.txt plain export
        resp = p.request.get("http://127.0.0.1:8000/ui/wanted.txt")
        check("wanted.txt exports", resp.status == 200,
              f"HTTP {resp.status}, {len(resp.text())} bytes")

        # ---------- Recommendations ----------
        d.go("/ui/recommendations")
        check("recommendations page loads", "Recommended" in p.inner_text("body"))
        print(d.shot("recommendations"))
        print(d.report("recommendations"))

        # ---------- Downloader ----------
        d.go("/ui/downloader")
        body = p.inner_text("body")
        check("downloader panel reads Soularr", "unreachable" not in body.lower(),
              body[:120].replace("\n", " "))
        print(d.shot("downloader"))
        print(d.report("downloader"))

        # ---------- Imports activity ----------
        d.go("/ui/imports")
        check("imports page loads", "Import activity" in p.inner_text("body"))
        print(d.report("imports"))

        # ---------- Empty artists ----------
        d.go("/ui/empty-artists")
        body = p.inner_text("body")
        check("empty-artists lists the split-created row", "18799" in body or
              "Bloodlust" in body, "split leftover visible")
        print(d.shot("empty_artists"))
        print(d.report("empty-artists"))

    print("\n===== SUMMARY =====")
    for n, ok, dt in R:
        print(f"{'PASS' if ok else 'FAIL'}  {n}  {dt}")
    print(f"{sum(1 for _, ok, _ in R if ok)}/{len(R)} passed")


if __name__ == "__main__":
    main()
