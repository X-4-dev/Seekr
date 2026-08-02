"""Shared harness for the artist-identity disambiguation probes.

Runs on the HOST against the production snapshot copy
(beets-diagnostics/seekr.db), read-only. That copy is a standalone file no
container touches, so the "host reads break a container's WAL DB" hazard does
not apply here -- but we still open it with mode=ro and never write.

The group set is reproduced from db.duplicate_artist_candidates() with raw SQL
plus the real artistmerge.build_candidates, so the buckets are exactly what the
shipped page renders.
"""
import os
import sqlite3
import sys
from collections import defaultdict

REPO = r"C:\Users\you\PycharmProjects\seekr"
DB = os.environ.get(
    "SNAPSHOT", os.path.join(REPO, "beets-diagnostics", "seekr.db"))
MB_CACHE = os.path.join(REPO, "data", "mb_identity_cache.json")

sys.path.insert(0, REPO)
import artistmerge                       # noqa: E402
from matching import normalize_title     # noqa: E402


def connect():
    conn = sqlite3.connect(f"file:{DB.replace(os.sep, '/')}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def groups(conn):
    """Exactly db.duplicate_artist_candidates(), read-only and raw.

    Mirrors the shipped query including the tracklist confirmation, so a probe
    sees the same buckets the page renders.
    """
    names = [r["normalized_name"] for r in conn.execute(
        "SELECT normalized_name FROM artists WHERE normalized_name != ''"
        " GROUP BY normalized_name HAVING COUNT(*) > 1")]
    if not names:
        return []
    ph = ",".join("?" * len(names))
    rows = [dict(r) for r in conn.execute(
        f"""SELECT id, name, normalized_name, source, source_artist_id,
                   mb_id, deezer_id, discogs_id, monitor_mode,
                   added_at, synced_at,
                   mb_id_origin, deezer_id_origin, discogs_id_origin
              FROM artists WHERE normalized_name IN ({ph})""", names)]
    ids = [r["id"] for r in rows]
    iph = ",".join("?" * len(ids))
    stats = {r["artist_id"]: r for r in conn.execute(
        f"""SELECT artist_id, COUNT(*) AS album_count,
                   COALESCE(SUM(owned), 0) AS owned_count
              FROM albums WHERE artist_id IN ({iph}) GROUP BY artist_id""",
        ids)}
    by_id = {r["id"]: r for r in rows}
    title_rows = conn.execute(
        f"SELECT id, artist_id, normalized_title FROM albums"
        f" WHERE artist_id IN ({iph})", ids).fetchall()
    per_group = {}
    for r in title_rows:
        key = by_id[r["artist_id"]]["normalized_name"]
        per_group.setdefault(key, {}).setdefault(
            r["normalized_title"], {}).setdefault(
                r["artist_id"], []).append(r["id"])
    shared = {name: sorted(t for t, o in titles.items() if len(o) > 1)
              for name, titles in per_group.items()}

    contested = [aid for name, titles in per_group.items()
                 for t in (shared.get(name) or ())
                 for album_ids in titles[t].values() for aid in album_ids]
    tracks = {}
    for i in range(0, len(contested), 400):
        chunk = contested[i:i + 400]
        ph = ",".join("?" * len(chunk))
        for r in conn.execute(
                f"SELECT album_id, title FROM tracks"
                f" WHERE album_id IN ({ph})", chunk):
            t = normalize_title(r["title"] or "")
            if t:
                tracks.setdefault(r["album_id"], set()).add(t)

    depths = {}
    for name, titles in per_group.items():
        found = []
        for t in shared.get(name) or ():
            sides = [set().union(*(tracks.get(a) or set() for a in album_ids))
                     for album_ids in titles[t].values()]
            best = None
            for i in range(len(sides)):
                for j in range(i + 1, len(sides)):
                    d = artistmerge.release_depth(sides[i], sides[j])
                    if d is not None and (best is None or d > best):
                        best = d
            if best is not None:
                found.append(best)
        depths[name] = found

    for r in rows:
        st = stats.get(r["id"])
        r["album_count"] = st["album_count"] if st else 0
        r["owned_count"] = st["owned_count"] if st else 0
    return artistmerge.build_candidates(rows, shared, depths)


# ---------------------------------------------------------------------------
# Signal D -- listener neighbourhood (artist_similar, m018)
# ---------------------------------------------------------------------------
def neighbours(conn, artist_ids):
    """artist_id -> set of normalized neighbour names."""
    if not artist_ids:
        return {}
    iph = ",".join("?" * len(artist_ids))
    out = defaultdict(set)
    for r in conn.execute(
            f"SELECT artist_id, neighbor_norm FROM artist_similar"
            f" WHERE artist_id IN ({iph})", list(artist_ids)):
        if r["neighbor_norm"]:
            out[r["artist_id"]].add(r["neighbor_norm"])
    return out


def jaccard(a, b):
    if not a or not b:
        return None
    return len(a & b) / len(a | b)


def containment(a, b):
    """Overlap as a share of the SMALLER set -- survives lopsided coverage."""
    if not a or not b:
        return None
    return len(a & b) / min(len(a), len(b))


# ---------------------------------------------------------------------------
# Signal C -- tracklist overlap
# ---------------------------------------------------------------------------
SAME_RELEASE = 0.7
DIFF_RELEASE = 0.3
MIN_TRACKS = 3


def album_titles(conn, artist_id):
    d = defaultdict(list)
    for a in conn.execute(
            "SELECT id, title, normalized_title, year, owned,"
            "       mb_release_group_id, deezer_album_id, discogs_master_id"
            "  FROM albums WHERE artist_id = ?", (artist_id,)):
        d[a["normalized_title"] or normalize_title(a["title"])].append(dict(a))
    return d


def track_set(conn, entries):
    s = set()
    for a in entries:
        for r in conn.execute(
                "SELECT title FROM tracks WHERE album_id = ?", (a["id"],)):
            t = normalize_title(r["title"] or "")
            if t:
                s.add(t)
    return s


def overlap(conn, a_id, b_id):
    """Shared normalized titles split into same-release / different / thin.

    Returns dicts keyed by normalized title so callers can inspect provenance
    per contested album (the move list a split needs).
    """
    A, B = album_titles(conn, a_id), album_titles(conn, b_id)
    same, different, thin = {}, {}, 0
    for t in set(A) & set(B):
        if not t:
            continue
        ta, tb = track_set(conn, A[t]), track_set(conn, B[t])
        if not ta or not tb:
            thin += 1
            continue
        sim = len(ta & tb) / min(len(ta), len(tb))
        if sim >= SAME_RELEASE:
            if min(len(ta), len(tb)) < MIN_TRACKS:
                thin += 1
            else:
                same[t] = (A[t], B[t])
        elif sim <= DIFF_RELEASE:
            different[t] = (A[t], B[t])
        else:
            thin += 1
    return same, different, thin, A, B
