"""Sync the row the merge just created and see whether the split detector
flags it. If it does, the two maintenance pages contradict each other: the
merge page recommended making a row the split page wants unmade.
"""
import os
import sqlite3
import sys

sys.path.insert(0, "/tmp")
from drive import Drive  # noqa: E402

DB = os.environ["SEEKR_DB_PATH"]
AID = 18439


def findings():
    c = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    c.row_factory = sqlite3.Row
    rows = [dict(r) for r in c.execute(
        "SELECT artist_id, signature, detected_at, dismissed_at, evidence "
        "FROM artist_split_findings")]
    c.close()
    return rows


def main():
    os.makedirs("/tmp/shots", exist_ok=True)
    print("findings BEFORE sync:", findings())

    with Drive("admin") as d:
        d.go(f"/ui/artists/{AID}")
        print(f"artist page title: {d.page.title()!r}")
        # The controls live in a collapsed <details class="actions-menu">.
        summary = d.page.locator("details.actions-menu > summary")
        if summary.count():
            summary.first.click()
            d.page.wait_for_timeout(300)
        btn = d.page.locator(f"button[hx-post='/ui/artists/{AID}/sync']").first
        btn.click()
        print("sync started; polling status…")
        for i in range(60):
            d.page.wait_for_timeout(5000)
            txt = d.page.inner_text("body")
            if "Syncing" not in txt and "Sync started" not in txt:
                # status partial may have settled
                pass
            f = findings()
            if f:
                print(f"finding appeared after ~{(i+1)*5}s")
                break
            if i % 4 == 3:
                print(f"  …{(i+1)*5}s")
        print(d.shot("artist_after_sync"))
        print(d.report("sync"))

    fs = findings()
    print("\nfindings AFTER sync:")
    for f in fs:
        print(f"  artist_id={f['artist_id']} sig={f['signature']}")
        print(f"    evidence={f['evidence']}")
    if any(f["artist_id"] == AID for f in fs):
        print("\n*** CONFIRMED: the split detector flags the row the merge created ***")
    else:
        print("\n(no finding for the merged row)")


if __name__ == "__main__":
    main()
