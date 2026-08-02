"""Does tracklist evidence disagree with what the merge page recommends?

The decisive number for D3. The page buckets a group "likely one artist" on
shared titles + exactly one row carrying Deezer/Discogs ids, pre-selects a
survivor, pre-ticks every row, and a merge is then two clicks. This asks, for
each bucket the page renders, what the tracklists say about the SAME group.

Read-only: uses db.duplicate_artist_candidates(), the exact query the page runs.
"""
import os
import sys
from collections import defaultdict

sys.path.insert(0, "/app")
from db import Database          # noqa: E402
from matching import normalize_title  # noqa: E402

AGREE, DISAGREE = 0.7, 0.3
# A one- or two-track agreement is not evidence: two different artists can each
# have a single whose only track shares the release title. Require a real
# tracklist before letting an agreement count.
MIN_TRACKS_FOR_AGREEMENT = 3


def verdict(conn, rows):
    by_artist = {}
    for r in rows:
        titles = defaultdict(list)
        for a in conn.execute(
                "SELECT id, title FROM albums WHERE artist_id = ?", (r["id"],)):
            titles[normalize_title(a["title"])].append(a["id"])
        by_artist[r["id"]] = titles

    agree = differ = weak = unknown = 0
    ids = [r["id"] for r in rows]
    for i in range(len(ids)):
        for j in range(i + 1, len(ids)):
            a, b = by_artist[ids[i]], by_artist[ids[j]]
            for t in set(a) & set(b):
                if not t:
                    continue
                ta, tb = _tracks(conn, a[t]), _tracks(conn, b[t])
                if not ta or not tb:
                    unknown += 1
                    continue
                sim = len(ta & tb) / min(len(ta), len(tb))
                if sim >= AGREE:
                    if min(len(ta), len(tb)) < MIN_TRACKS_FOR_AGREEMENT:
                        weak += 1
                    else:
                        agree += 1
                elif sim <= DISAGREE:
                    differ += 1
                else:
                    unknown += 1

    if agree and not differ:
        return "SAME ARTIST", agree, differ, weak, unknown
    if differ and not agree:
        return "DIFFERENT ARTISTS", agree, differ, weak, unknown
    if agree and differ:
        return "MIXED (split, not merge)", agree, differ, weak, unknown
    if weak:
        return "only weak agreement", agree, differ, weak, unknown
    return "no usable evidence", agree, differ, weak, unknown


def _tracks(conn, album_ids):
    out = set()
    for aid in album_ids:
        for r in conn.execute(
                "SELECT title FROM tracks WHERE album_id = ?", (aid,)):
            t = normalize_title(r["title"] or "")
            if t:
                out.add(t)
    return out


def main():
    db = Database(os.environ.get("SEEKR_DB_PATH", "/db/seekr.db"))
    conn = db._ro().__enter__()
    groups = db.duplicate_artist_candidates()
    print(f"{len(groups)} groups rendered by the merge page\n")

    matrix = defaultdict(lambda: defaultdict(int))
    worst = []
    for g in groups:
        bucket = g.get("classification") or g.get("bucket") or "?"
        v, a, d, w, u = verdict(conn, g["rows"])
        matrix[bucket][v] += 1
        if bucket == "likely" and v != "SAME ARTIST":
            worst.append((g["rows"][0].get("name", "?"), v, a, d, w, u))

    print(f"{'page bucket':<12} {'tracklist verdict':<26} count")
    for bucket in sorted(matrix):
        for v, n in sorted(matrix[bucket].items(), key=lambda kv: -kv[1]):
            print(f"  {bucket:<10} {v:<26} {n:>4}")

    print(f"\n'Likely one artist' groups the tracklists do NOT confirm: "
          f"{len(worst)}")
    print(f"  {'artist':<26} {'verdict':<26} agree differ weak unknown")
    for name, v, a, d, w, u in sorted(worst):
        print(f"  {name[:26]:<26} {v:<26} {a:>5} {d:>6} {w:>4} {u:>7}")


main()
