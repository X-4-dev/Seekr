"""Verify a merge never loses owned/wanted/monitored on a collapsed album.

'Bloodlust': survivor 18439 has 48 albums / 1 owned; victim 18536 has 33 / 18.
If the collapse OR-s flags, every title the victim owned must still be owned
after the merge. If it takes the survivor's row verbatim, ownership vanishes —
silent data loss on an irreversible operation.
"""
import os
import sqlite3
import sys

sys.path.insert(0, "/tmp")
from drive import Drive  # noqa: E402

DB = os.environ["SEEKR_DB_PATH"]
SURVIVOR, VICTIM = 18439, 18536


def titles(aid):
    c = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    c.row_factory = sqlite3.Row
    rows = {r["normalized_title"]: dict(r) for r in c.execute(
        "SELECT id, normalized_title, title, owned, wanted, monitored "
        "FROM albums WHERE artist_id=?", (aid,))}
    c.close()
    return rows


def main():
    s_before, v_before = titles(SURVIVOR), titles(VICTIM)
    print(f"survivor {SURVIVOR}: {len(s_before)} albums, "
          f"{sum(r['owned'] for r in s_before.values())} owned, "
          f"{sum(r['wanted'] for r in s_before.values())} wanted")
    print(f"victim   {VICTIM}: {len(v_before)} albums, "
          f"{sum(r['owned'] for r in v_before.values())} owned, "
          f"{sum(r['wanted'] for r in v_before.values())} wanted")

    shared = set(s_before) & set(v_before)
    print(f"shared normalized titles: {len(shared)}")
    # The dangerous set: victim owns it, survivor's same-titled row does NOT.
    at_risk = {t for t in shared if v_before[t]["owned"] and not s_before[t]["owned"]}
    print(f"AT RISK (victim owned, survivor not): {len(at_risk)}")
    for t in sorted(at_risk):
        print(f"   {t!r}")
    risk_wanted = {t for t in shared
                   if v_before[t]["wanted"] and not s_before[t]["wanted"]}
    print(f"AT RISK wanted: {len(risk_wanted)} {sorted(risk_wanted)}")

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
        print("\n=== PLAN ===")
        print(d.page.locator("#merge-preview").inner_text()[:600])
        btn = d.page.locator("#merge-preview button[type=submit]")
        btn.click()
        d.page.wait_for_timeout(600)
        m = d.page.locator(".modal button.danger, .modal button:has-text('Merge')")
        if m.count():
            m.first.click()
        d.page.wait_for_load_state("domcontentloaded")
        d.page.wait_for_timeout(2000)
        n = d.page.locator(".notice, .error")
        if n.count():
            print("BANNER:", n.first.inner_text())
        print(d.report("merge"))

    s_after = titles(SURVIVOR)
    print(f"\nsurvivor after: {len(s_after)} albums, "
          f"{sum(r['owned'] for r in s_after.values())} owned, "
          f"{sum(r['wanted'] for r in s_after.values())} wanted")

    lost = [t for t in at_risk if not s_after.get(t, {}).get("owned")]
    print(f"\n*** OWNERSHIP LOST on {len(lost)}/{len(at_risk)} at-risk titles ***")
    for t in sorted(lost):
        print(f"   LOST owned: {t!r}")
    lost_w = [t for t in risk_wanted if not s_after.get(t, {}).get("wanted")]
    print(f"*** WANTED LOST on {len(lost_w)}/{len(risk_wanted)} ***")
    for t in sorted(lost_w):
        print(f"   LOST wanted: {t!r}")

    missing = [t for t in v_before if t not in s_after]
    print(f"\nvictim titles absent from survivor afterwards: {len(missing)}")
    for t in sorted(missing)[:10]:
        print(f"   {t!r}")


if __name__ == "__main__":
    main()
