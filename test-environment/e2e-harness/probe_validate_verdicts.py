"""Cross-validate the tracklist verdict against MusicBrainz disambiguations.

The tracklist metric is being proposed as the basis for merge/split decisions,
so it cannot be judged by itself. MB's disambiguation comment is written by a
human and is completely independent of tracklists, which makes it the right
control: where the metric says DIFFERENT ARTISTS, do the two rows carry
disambiguations a person would read as two different acts?

Read-only. Fetches each row's MB artist record for the comment.
"""
import os
import sys
import time

sys.path.insert(0, "/app")
from db import Database              # noqa: E402
from sources.musicbrainz import MusicBrainzClient  # noqa: E402

NAMES = sys.argv[1:] or [
    "Outback", "Celeste", "Junior", "Dismantle", "Extasia",   # metric: DIFFERENT
    "Aes Dana", "Culture Shock", "Paul Johnson",              # metric: MIXED
]


def main():
    db = Database(os.environ.get("SEEKR_DB_PATH", "/db/seekr.db"))
    mb = MusicBrainzClient(os.environ.get("MB_TOKEN") or "",
                           "seekr-diag/1.0 (local disambiguation probe)")
    with db._ro() as conn:
        for name in NAMES:
            rows = conn.execute(
                "SELECT id, name, mb_id, deezer_id, discogs_id, "
                "(SELECT count(*) FROM albums WHERE artist_id=artists.id) n "
                "FROM artists WHERE lower(name) = lower(?) ORDER BY n DESC",
                (name,)).fetchall()
            if len(rows) < 2:
                continue
            print(f"\n=== {name}")
            for r in rows:
                dis = "?"
                if r["mb_id"]:
                    try:
                        rec = mb.get(f"/artist/{r['mb_id']}") or {}
                        dis = rec.get("disambiguation") or "(none)"
                    except Exception as exc:
                        dis = f"<lookup failed: {exc}>"
                    time.sleep(1.1)      # MB rate limit
                side = []
                if r["deezer_id"]:
                    side.append("deezer")
                if r["discogs_id"]:
                    side.append("discogs")
                print(f"   id={r['id']:<6} albums={r['n']:<5} "
                      f"xrefs={','.join(side) or '-':<15} {dis}")


main()
