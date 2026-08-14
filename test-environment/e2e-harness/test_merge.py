"""Drive the merge in a real browser and verify the DB.

Uses the 'Videoclub' group (15519 survivor / 16170 victim, 24 + 10 albums,
9 shared titles) — small enough to verify every row by hand.
"""
import os
import sqlite3
import sys

sys.path.insert(0, "/tmp")
from drive import Drive  # noqa: E402

DB = os.environ["SEEKR_DB_PATH"]
SURVIVOR, VICTIM = 15519, 16170


def snap(label):
    c = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    c.row_factory = sqlite3.Row
    out = {}
    for aid in (SURVIVOR, VICTIM):
        r = c.execute("SELECT id, name, mb_id, deezer_id, discogs_id, monitor_mode,"
                      " meta_synced_at FROM artists WHERE id=?", (aid,)).fetchone()
        out[f"artist_{aid}"] = dict(r) if r else "GONE"
        for lbl, q in (("albums", "SELECT count(*) FROM albums WHERE artist_id=?"),
                       ("owned", "SELECT count(*) FROM albums WHERE artist_id=? AND owned=1"),
                       ("sim", "SELECT count(*) FROM artist_similar WHERE artist_id=?"),
                       ("genres", "SELECT count(*) FROM artist_genres WHERE artist_id=?"),
                       ("aliases", "SELECT count(*) FROM album_aliases WHERE artist_id=?")):
            out[f"{aid}_{lbl}"] = c.execute(q, (aid,)).fetchone()[0]
    out["total_albums"] = c.execute("SELECT count(*) FROM albums").fetchone()[0]
    out["total_artists"] = c.execute("SELECT count(*) FROM artists").fetchone()[0]
    out["total_aliases"] = c.execute("SELECT count(*) FROM album_aliases").fetchone()[0]
    c.close()
    print(f"--- {label} ---")
    for k, v in out.items():
        print(f"   {k}: {v}")
    return out


def diff(a, b, label):
    d = {k: f"{a[k]} -> {b[k]}" for k in a if a[k] != b[k]}
    print(f"\n{label}: {d if d else 'NO CHANGE'}")
    return d


def main():
    os.makedirs("/tmp/shots", exist_ok=True)
    before = snap("BEFORE")

    with Drive("admin") as d:
        d.go("/ui/merge-split-artists")
        # The page suggests nothing now: type the ids, name the row to keep.
        d.page.fill("input[name=artist_ids]", f"{SURVIVOR}, {VICTIM}")
        d.page.fill("input[name=survivor_id]", str(SURVIVOR))
        d.page.locator(
            "form[hx-post='/ui/merge-split-artists/merge-preview'] "
            "button[type=submit]").click()
        d.page.wait_for_selector("#merge-preview form.merge-preview",
                                 timeout=90000)
        print("preview rendered")
        print(d.shot("dup_preview"))
        print("=== PLAN ===")
        print(d.page.locator("#merge-preview").inner_text())
        print(d.report("preview"))

        mid = snap("AFTER PREVIEW (dry run)")
        diff(before, mid, "DRY-RUN DRIFT (must be NO CHANGE)")

        # Execute the merge. The button carries data-confirm -> JS modal.
        btn = d.page.locator("#merge-preview button[type=submit]")
        print(f"\nmerge button confirm text: {btn.get_attribute('data-confirm')!r}")
        btn.click()
        d.page.wait_for_timeout(600)
        print(d.shot("dup_confirm_modal"))
        # Accept the modal if one appeared.
        modal_btn = d.page.locator(
            ".modal button:has-text('Merge'), .modal button.danger, "
            "dialog button:has-text('Merge'), dialog button.danger")
        if modal_btn.count():
            print(f"confirm modal shown ({modal_btn.count()} btn) — accepting")
            modal_btn.first.click()
        else:
            print("NO CONFIRM MODAL — destructive action ran unguarded?")
        d.page.wait_for_load_state("domcontentloaded")
        d.page.wait_for_timeout(2500)
        print(f"landed on: {d.page.url}")
        print(d.shot("dup_after_merge"))
        notice = d.page.locator(".notice, .error")
        if notice.count():
            print("BANNER:", notice.first.inner_text())
        print(d.report("merge"))

    after = snap("AFTER MERGE")
    diff(before, after, "MERGE EFFECT")


if __name__ == "__main__":
    main()
