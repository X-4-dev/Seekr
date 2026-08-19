"""Would tracklist evidence actually separate "one artist split in two" from
"two artists sharing a name"?

The merge page currently buckets a group on two signals: at least one shared
normalized title, and exactly one row carrying the Deezer/Discogs ids. Finding
D3 is that this fingerprint is equally the signature of the OPPOSITE problem,
so "Likely one artist" can confidently recommend merging two different artists.

The proposal under test: for every title two same-named rows share, compare the
TRACKLISTS. Two rows that are one artist hold the same release twice (imported
from different sources), so the shared titles agree track for track. Two genuine
namesakes share a title by coincidence — a self-titled record, a "Greatest
Hits" — and the tracklists disagree.

Read-only. Prints, per group, how many shared titles agree vs disagree, so the
distribution can be inspected rather than assumed.
"""
import os
import sqlite3
import sys
from collections import defaultdict

sys.path.insert(0, "/app")
from matching import normalize_title  # noqa: E402

DB = os.environ.get("SEEKR_DB_PATH", "/db/seekr.db")

# A shared title counts as the same release when the two tracklists agree this
# well. Not 1.0: sources disagree about bonus tracks, and a deluxe edition of
# the same record is still the same artist.
AGREE = 0.7
# Below this they are clearly different records that happen to share a title.
DISAGREE = 0.3


def norm_track(t):
    return normalize_title(t or "")


def main():
    conn = sqlite3.connect(DB, timeout=60)
    conn.row_factory = sqlite3.Row

    groups = conn.execute("""
        SELECT normalized_name, count(*) n, group_concat(id) ids
          FROM artists WHERE normalized_name <> ''
         GROUP BY normalized_name HAVING n > 1
         ORDER BY normalized_name
    """).fetchall()

    print(f"{len(groups)} same-name groups\n")
    verdicts = defaultdict(int)
    detail = []

    for g in groups:
        ids = [int(i) for i in g["ids"].split(",")]
        # albums per artist, keyed by normalized title
        by_artist = {}
        for aid in ids:
            titles = defaultdict(list)
            for row in conn.execute(
                    "SELECT id, title FROM albums WHERE artist_id = ?", (aid,)):
                titles[normalize_title(row["title"])].append(row["id"])
            by_artist[aid] = titles

        agree = disagree = unknown = 0
        examples = []
        for i in range(len(ids)):
            for j in range(i + 1, len(ids)):
                a, b = by_artist[ids[i]], by_artist[ids[j]]
                for title in set(a) & set(b):
                    if not title:
                        continue
                    ta = _tracks(conn, a[title])
                    tb = _tracks(conn, b[title])
                    if not ta or not tb:
                        unknown += 1
                        continue
                    inter = len(ta & tb)
                    sim = inter / min(len(ta), len(tb))
                    if sim >= AGREE:
                        agree += 1
                        if len(examples) < 2:
                            examples.append(f"agree({sim:.2f}) {title[:40]!r}")
                    elif sim <= DISAGREE:
                        disagree += 1
                        if len(examples) < 2:
                            examples.append(f"DIFFER({sim:.2f}) {title[:40]!r}")
                    else:
                        unknown += 1

        if agree and not disagree:
            v = "SAME ARTIST"
        elif disagree and not agree:
            v = "DIFFERENT ARTISTS"
        elif agree and disagree:
            v = "MIXED"
        elif unknown:
            v = "no usable overlap"
        else:
            v = "no shared titles"
        verdicts[v] += 1
        detail.append((v, g["normalized_name"], agree, disagree, unknown,
                       examples))

    print("verdict distribution")
    for v, n in sorted(verdicts.items(), key=lambda kv: -kv[1]):
        print(f"  {v:<20} {n:>4}")

    print("\nper group (agree / differ / unknown)")
    for v, name, a, d, u, ex in sorted(detail):
        print(f"  {v:<20} {name[:26]:<26} {a:>4} {d:>4} {u:>4}   "
              + "; ".join(ex))


def _tracks(conn, album_ids):
    """The union of normalized track titles across the rows sharing this title
    for one artist. A union rather than one album: the same release can already
    be duplicated WITHIN an artist, and either copy is equally good evidence."""
    out = set()
    for aid in album_ids:
        for r in conn.execute(
                "SELECT title FROM tracks WHERE album_id = ?", (aid,)):
            t = norm_track(r["title"])
            if t:
                out.add(t)
    return out


main()
