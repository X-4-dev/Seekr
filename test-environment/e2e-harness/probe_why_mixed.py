"""Why do two provably different artists share releases track-for-track?

MB's disambiguations say Paul Johnson / Culture Shock / Aes Dana are each two
different acts, yet their shared titles' tracklists AGREE. If "identical
tracklist" meant "same artist" that could not happen.

Hypothesis: it means the two ROWS overlap, not that the artists are the same.
The big row carries a Deezer/Discogs id resolved by NAME onto the namesake, so
it has absorbed some of the other artist's catalogue. The agreeing titles are
that contamination — releases sitting on both rows, legitimately on the small
one and wrongly on the big one.

If that is right, the agreeing titles should look like the SMALL row's genre,
not the big row's. Prints them so a human can judge.
"""
import os
import sys
from collections import defaultdict

sys.path.insert(0, "/app")
from db import Database              # noqa: E402
from matching import normalize_title  # noqa: E402

NAMES = sys.argv[1:] or ["Paul Johnson", "Culture Shock", "Aes Dana"]


def tracks(conn, album_ids):
    out = set()
    for aid in album_ids:
        for r in conn.execute("SELECT title FROM tracks WHERE album_id = ?",
                              (aid,)):
            t = normalize_title(r["title"] or "")
            if t:
                out.add(t)
    return out


def main():
    db = Database(os.environ.get("SEEKR_DB_PATH", "/db/seekr.db"))
    with db._ro() as conn:
        for name in NAMES:
            rows = conn.execute(
                "SELECT id, (SELECT count(*) FROM albums WHERE artist_id=artists.id) n,"
                " deezer_id, discogs_id FROM artists WHERE lower(name)=lower(?)"
                " ORDER BY n DESC", (name,)).fetchall()
            if len(rows) < 2:
                continue
            big, small = rows[0], rows[1]
            print(f"\n=== {name}   big=id{big['id']}({big['n']} albums, "
                  f"xrefs={'deezer' if big['deezer_id'] else ''}"
                  f"{'+discogs' if big['discogs_id'] else ''})"
                  f"   small=id{small['id']}({small['n']} albums)")

            def titles(aid):
                d = defaultdict(list)
                for a in conn.execute(
                        "SELECT id, title FROM albums WHERE artist_id=?", (aid,)):
                    d[normalize_title(a["title"])].append((a["id"], a["title"]))
                return d

            A, B = titles(big["id"]), titles(small["id"])
            agreeing = []
            for t in set(A) & set(B):
                if not t:
                    continue
                ta, tb = tracks(conn, [i for i, _ in A[t]]), tracks(conn, [i for i, _ in B[t]])
                if not ta or not tb:
                    continue
                sim = len(ta & tb) / min(len(ta), len(tb))
                if sim >= 0.7 and min(len(ta), len(tb)) >= 3:
                    agreeing.append((A[t][0][1], len(ta & tb), min(len(ta), len(tb))))
            print(f"  releases present on BOTH rows, track-for-track ({len(agreeing)}):")
            for title, shared, total in sorted(agreeing):
                print(f"    {title[:58]:<58} {shared}/{total} tracks")

            # What does the big row hold that the small one does not? A sample,
            # to show whose catalogue the big row is mostly made of.
            only_big = [v[0][1] for k, v in A.items() if k and k not in B]
            print(f"  on the big row only ({len(only_big)}), sample:")
            for t in sorted(only_big)[:6]:
                print(f"    {t[:58]}")


main()
