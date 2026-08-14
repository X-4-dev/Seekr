"""Drive the split in a real browser and verify the DB.

The row is typed in: B5 retired the page that listed rows whose sources
returned disjoint catalogues, so nothing flags one for you any more.
"""
import os
import sqlite3
import sys

sys.path.insert(0, "/tmp")
from drive import Drive  # noqa: E402

DB = os.environ["SEEKR_DB_PATH"]
AID = 18439


def snap(label):
    c = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    c.row_factory = sqlite3.Row
    out = {"artists": c.execute("SELECT count(*) FROM artists").fetchone()[0],
           "albums": c.execute("SELECT count(*) FROM albums").fetchone()[0]}
    r = c.execute("SELECT id,name,mb_id,deezer_id,discogs_id FROM artists WHERE id=?",
                  (AID,)).fetchone()
    out["row"] = dict(r) if r else "GONE"
    out["albums_here"] = c.execute(
        "SELECT count(*) FROM albums WHERE artist_id=?", (AID,)).fetchone()[0]
    out["owned_here"] = c.execute(
        "SELECT count(*) FROM albums WHERE artist_id=? AND owned=1", (AID,)).fetchone()[0]
    # any row sharing this name
    out["same_name"] = [dict(x) for x in c.execute(
        "SELECT id,name,deezer_id,discogs_id,mb_id,"
        "(SELECT count(*) FROM albums WHERE artist_id=artists.id) albums "
        "FROM artists WHERE normalized_name=(SELECT normalized_name FROM artists WHERE id=?)",
        (AID,))]
    out["findings"] = [dict(x) for x in c.execute(
        "SELECT artist_id,signature,dismissed_at FROM artist_split_findings")]
    c.close()
    print(f"--- {label} ---")
    for k, v in out.items():
        print(f"   {k}: {v}")
    return out


def main():
    os.makedirs("/tmp/shots", exist_ok=True)
    before = snap("BEFORE SPLIT")

    with Drive("admin") as d:
        d.go("/ui/merge-split-artists")
        print(f"\npage title: {d.page.title()!r}")
        print(d.shot("merge_split_page"))
        form = d.page.locator(
            "form[hx-post='/ui/merge-split-artists/split-preview']")
        opts = form.locator("select[name=move_source] option")
        print(f"move_source options: "
              f"{[opts.nth(i).inner_text() for i in range(opts.count())]}")

        # Move the DISCOGS side (3 releases) out - the smaller, wrong catalogue.
        form.locator("input[name=artist_id]").fill(str(AID))
        form.locator("select[name=move_source]").select_option("discogs")
        form.locator("button[type=submit]").click()
        d.page.wait_for_selector("#split-preview form, #split-preview .error-box",
                                 timeout=90000)
        d.page.wait_for_timeout(800)
        print(d.shot("split_preview"))
        print("\n=== SPLIT PREVIEW ===")
        print(d.page.locator("#split-preview").inner_text()[:2500])
        print(d.report("preview"))

        mid = snap("AFTER PREVIEW (must be unchanged)")
        drift = {k: (before[k], mid[k]) for k in before if before[k] != mid[k]}
        print(f"\nDRY-RUN DRIFT (must be empty): {drift}")

        btn = d.page.locator("#split-preview button[type=submit]").last
        print(f"\nsplit button text={btn.inner_text()!r} confirm={btn.get_attribute('data-confirm')!r}")
        btn.click()
        d.page.wait_for_timeout(700)
        m = d.page.locator(".modal button.danger, .modal button:has-text('Split')")
        if m.count():
            print("confirm modal shown — accepting")
            m.first.click()
        else:
            print("no confirm modal")
        d.page.wait_for_load_state("domcontentloaded")
        d.page.wait_for_timeout(2500)
        print(f"landed: {d.page.url}")
        print(d.shot("split_after"))
        n = d.page.locator(".notice, .error")
        if n.count():
            print("BANNER:", n.first.inner_text())
        print(d.report("split"))

    snap("AFTER SPLIT")


if __name__ == "__main__":
    main()
