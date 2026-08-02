"""Overlap SHAPE, not overlap count.

probe_why_mixed showed that two provably different artists share releases
track-for-track when one row has absorbed the other's catalogue via a
name-resolved cross-ref. So "identical tracklist" cannot mean "same artist" --
it means "same release, on both rows".

What should separate the two cases is how much of EACH catalogue the overlap
covers:

  duplicate rows (one artist, two rows)  the same releases are in both, so the
                                         overlap is a large share of both
  contamination (two artists, one row    the overlap is whatever leaked, so it
  polluted by a namesake's id)           is a small share of the big row

Prints both ratios per group so the separation can be seen rather than assumed.
"""
import os
import sys
from collections import defaultdict

sys.path.insert(0, "/app")
from db import Database              # noqa: E402
from matching import normalize_title  # noqa: E402

AGREE, MIN_TRACKS = 0.7, 3


def main():
    db = Database(os.environ.get("SEEKR_DB_PATH", "/db/seekr.db"))
    out = []
    with db._ro() as conn:
        for g in db.duplicate_artist_candidates():
            rows = sorted(g["rows"], key=lambda r: -(r.get("album_count") or 0))
            if len(rows) < 2:
                continue
            big, small = rows[0], rows[1]
            A, B = _titles(conn, big["id"]), _titles(conn, small["id"])
            shared = 0
            for t in set(A) & set(B):
                if not t:
                    continue
                ta, tb = _tracks(conn, A[t]), _tracks(conn, B[t])
                if not ta or not tb or min(len(ta), len(tb)) < MIN_TRACKS:
                    continue
                if len(ta & tb) / min(len(ta), len(tb)) >= AGREE:
                    shared += 1
            nb, ns = len(A), len(B)
            if not shared or not nb or not ns:
                continue
            out.append((shared / ns, shared / nb, shared, nb, ns,
                        big.get("name", "?"), g.get("classification", "?")))

    out.sort(reverse=True)
    print(f"{'artist':<24} {'bucket':<9} {'shared':>6} {'big':>5} {'small':>5} "
          f"{'%small':>7} {'%big':>6}")
    for fs, fb, shared, nb, ns, name, bucket in out:
        flag = ""
        if fs >= 0.6 and fb >= 0.3:
            flag = "  <- symmetric: one artist, two rows"
        elif fb < 0.2:
            flag = "  <- lopsided: big row contaminated"
        print(f"{name[:24]:<24} {bucket:<9} {shared:>6} {nb:>5} {ns:>5} "
              f"{fs:>6.0%} {fb:>5.0%}{flag}")


def _titles(conn, artist_id):
    d = defaultdict(list)
    for a in conn.execute("SELECT id, title FROM albums WHERE artist_id=?",
                          (artist_id,)):
        d[normalize_title(a["title"])].append(a["id"])
    return d


def _tracks(conn, ids):
    s = set()
    for aid in ids:
        for r in conn.execute("SELECT title FROM tracks WHERE album_id=?", (aid,)):
            t = normalize_title(r["title"] or "")
            if t:
                s.add(t)
    return s


main()
