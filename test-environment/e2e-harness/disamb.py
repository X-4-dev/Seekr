"""Shared harness for the artist-identity disambiguation probes.

Runs on the HOST against the production snapshot copy
(beets-diagnostics/seekr.db), read-only. That copy is a standalone file no
container touches, so the "host reads break a container's WAL DB" hazard does
not apply here -- but we still open it with mode=ro and never write.

The group set is reproduced from db.duplicate_artist_candidates() with raw SQL
plus a FROZEN COPY of the artistmerge bucket rule (below). It used to import
the real one; B5 of the provenance work retired both the query and the rule,
because deciding identity by comparing two Seekr rows to each other is the
question that failed four times. The copy stays so the probes that quote
figures from this group set -- the census of 73 overlapping groups, and
everything the provenance probes measured against it -- can still be re-run
and reproduce the same numbers. Nothing in Seekr reads this rule any more, and
nothing should: it is a historical instrument, not a live one.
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
from matching import normalize_title     # noqa: E402

# ---------------------------------------------------------------------------
# The retired artistmerge bucket rule, frozen at its shipped values.
# ---------------------------------------------------------------------------
SAME_RELEASE_SHARE = 0.7   # tracklist containment at which two titles agree
MIN_DEEP_TRACKS = 3        # one agreement counts only with some depth
MIN_SHALLOW_AGREEMENTS = 3 # ...or enough shallow ones
_BUCKET_RANK = {"contaminated": 0, "undetermined": 1, "distinct": 2}


def release_depth(tracks_a, tracks_b):
    """How deep two tracklists agree for one shared title, or None."""
    a, b = set(tracks_a), set(tracks_b)
    if not a or not b:
        return None
    depth = min(len(a), len(b))
    if len(a & b) / depth < SAME_RELEASE_SHARE:
        return None
    return depth


def classify(shared_titles, agreement_depths=()):
    """Bucket a same-named group by what its catalogues say."""
    depths = list(agreement_depths)
    if (any(d >= MIN_DEEP_TRACKS for d in depths)
            or len(depths) >= MIN_SHALLOW_AGREEMENTS):
        return "contaminated"
    if shared_titles:
        return "distinct"
    return "undetermined"


def build_candidates(rows, shared_by_name, depths_by_name):
    """Group artist rows into same-name candidates, most actionable first."""
    grouped = {}
    for row in rows:
        key = (row.get("normalized_name") or "").strip()
        if key:
            grouped.setdefault(key, []).append(row)
    out = []
    for key, members in grouped.items():
        if len(members) < 2:
            continue
        members = sorted(members, key=lambda r: r["id"])
        shared = list(shared_by_name.get(key) or ())
        depths = list(depths_by_name.get(key) or ())
        out.append({
            "normalized_name": key,
            "name": members[0]["name"],
            "rows": members,
            "shared_titles": shared,
            "confirmed_releases": len(depths),
            "bucket": classify(shared, depths),
            "default_survivor": min(
                members,
                key=lambda r: (-(r.get("album_count") or 0), r["id"]))["id"],
        })
    out.sort(key=lambda c: (
        _BUCKET_RANK[c["bucket"]], -len(c["shared_titles"]), c["name"].lower(),
    ))
    return out


def connect():
    conn = sqlite3.connect(f"file:{DB.replace(os.sep, '/')}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def groups(conn):
    """The retired db.duplicate_artist_candidates(), read-only and raw.

    Mirrors the query as it shipped, including the tracklist confirmation, so
    a probe re-run today sees the same buckets the probes were written
    against. See the module docstring: this is a frozen instrument.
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
                    d = release_depth(sides[i], sides[j])
                    if d is not None and (best is None or d > best):
                        best = d
            if best is not None:
                found.append(best)
        depths[name] = found

    for r in rows:
        st = stats.get(r["id"])
        r["album_count"] = st["album_count"] if st else 0
        r["owned_count"] = st["owned_count"] if st else 0
    return build_candidates(rows, shared, depths)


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
