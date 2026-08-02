"""Prototype: a three-signal classifier for same-named artist rows.

READ-ONLY. Writes nothing to the database and moves no albums. It prints, for
every same-name group the merge page renders, what the three signals say and
what action they imply — so the recommendations can be judged before any of it
reaches the UI.

WHY THREE SIGNALS
-----------------
The shipped classifier (artistmerge.classify) uses two: at least one shared
normalized title, and exactly one row carrying the Deezer/Discogs ids. Finding
D3 is that this fingerprint is equally the signature of the opposite problem, so
"Likely one artist" can confidently recommend merging two different artists.

Measured on this library, neither of the obvious replacements works alone:

  * Tracklist agreement does NOT mean "same artist". Paul Johnson scored 13
    agreeing releases against 7 disagreeing — a confident merge — and is
    provably two acts ("80s/early 90s UK vocalist" vs "Chicago house DJ"). The
    agreeing releases were the *house* records: they sit on the big row because
    a name-resolved cross-ref dragged them there. Identical tracklists prove the
    two ROWS overlap, not that the artists are the same.

  * Provenance is unusable here. 242 of 245 rows in these groups have a NULL
    mb_id_origin — m023 postdates the data — so the merge page's GUESSED marker
    is blank for almost everything.

  * Distinct mb_ids prove nothing on their own: m002 makes mb_id unique, so two
    rows for one artist CANNOT share one. 121 of 122 groups have distinct ids
    by construction.

So the real question is not "do these rows look alike" but "is one of these
rows holding releases that its own MusicBrainz entity does not claim". That is
answerable, and MusicBrainz answers it.

THE SIGNALS
-----------
A. IDENTITY (network, cached).  MB's disambiguation comment for each row's
   mb_id. Human-written and independent of anything in our DB. Two different
   comments is a person saying these are two acts.

B. PROVENANCE (free, in-DB).  For each SHARED release, does it carry an
   mb_release_group_id on this row? Sync writes that only for releases MB
   itself listed under the row's own mb_id, so a shared release without one
   arrived from Deezer or Discogs — via the mis-resolved cross-ref. This is
   per-album, so it produces the move list directly, and it gives the
   DIRECTION: the row where the shared releases are MB-confirmed is the one
   they belong to; the other absorbed them.

   Measured: of Paul Johnson's 28 shared titles, 0 are MB-confirmed on the big
   row while the small row is 100% MB-confirmed. Alison Wonderland is the
   mirror image — big row 100% confirmed, small row 0% — so the small row is
   the contaminated one there. An earlier version of this signal asked MB what
   it claims for the row's mb_id and compared title sets; that read 98%
   "unclaimed" for Paul Johnson simply because the row is Discogs-heavy, and
   our catalogue is a union of three sources while the probe is MB-only. The
   per-album column says the same thing without the network or the noise.

C. OVERLAP + SHAPE (free, in-DB).  Releases held by BOTH rows whose tracklists
   agree, and how large a share of each catalogue that is. Symmetric overlap
   means one artist in two rows; lopsided means one row absorbed part of the
   other's catalogue. Across all 44 groups with confirmed overlap in this
   library, ZERO are symmetric.

Signal C is free and instant; A and B cost two MB calls per row at MB's 1 req/s
floor, cached to disk so a re-run is instant.

USAGE
    docker exec seekr python /tmp/prototype_three_signal.py            # all
    docker exec seekr python /tmp/prototype_three_signal.py --limit 12
    docker exec seekr python /tmp/prototype_three_signal.py --offline  # C only
"""
import json
import os
import sys
import time
from collections import defaultdict

sys.path.insert(0, "/app")
from db import Database                          # noqa: E402
from matching import normalize_title             # noqa: E402
from sources.musicbrainz import MusicBrainzClient  # noqa: E402

CACHE = os.environ.get("MB_IDENTITY_CACHE", "/data/mb_identity_cache.json")

# A shared title counts as the same release at this tracklist containment.
# Not 1.0: sources disagree about bonus tracks, and a deluxe edition of the
# same record is still the same record.
SAME_RELEASE = 0.7
# Below this they are clearly different records that happen to share a title.
DIFF_RELEASE = 0.3
# One- and two-track agreements are not evidence: two different artists can
# each have a single whose only track shares the release title.
MIN_TRACKS = 3
# Overlap covering at least this much of BOTH catalogues reads as one artist
# held twice rather than one row contaminated by the other's releases.
SYMMETRIC_SMALL, SYMMETRIC_BIG = 0.6, 0.3
# A row holding this share of releases its own MB entity does not claim is
# carrying someone else's catalogue.
CONTAMINATED = 0.25


# --------------------------------------------------------------------------
# Signals A and B — what MusicBrainz says about each row's own id
# --------------------------------------------------------------------------
class MBIdentity:
    """Disambiguation + claimed release titles per mb_id, cached on disk.

    Cached because this is the only expensive part: two calls per row at MB's
    1 req/s floor. The cache makes re-runs (and tuning the thresholds below)
    instant, which is the difference between a prototype you can iterate on and
    one you run once.
    """

    def __init__(self, offline=False):
        self.offline = offline
        self.hits = self.misses = 0
        try:
            with open(CACHE, encoding="utf-8") as fh:
                self.cache = json.load(fh)
        except (OSError, ValueError):
            self.cache = {}
        self.mb = None if offline else MusicBrainzClient(
            os.environ.get("MB_TOKEN") or "",
            "seekr-three-signal-prototype/1.0",
        )

    def get(self, mb_id):
        if not mb_id:
            return None
        if mb_id in self.cache:
            self.hits += 1
            return self.cache[mb_id]
        if self.offline:
            return None
        self.misses += 1
        entry = {"disambiguation": None, "titles": [], "error": None}
        try:
            rec = self.mb.get(f"/artist/{mb_id}") or {}
            entry["disambiguation"] = rec.get("disambiguation") or ""
            time.sleep(1.1)
            entry["titles"] = sorted(self.mb.release_group_titles(mb_id))
            time.sleep(1.1)
        except Exception as exc:                     # noqa: BLE001
            entry["error"] = f"{type(exc).__name__}: {exc}"
        self.cache[mb_id] = entry
        return entry

    def save(self):
        try:
            with open(CACHE, "w", encoding="utf-8") as fh:
                json.dump(self.cache, fh)
        except OSError as exc:
            print(f"  (could not write cache {CACHE}: {exc})")


# --------------------------------------------------------------------------
# Signal C — overlap and shape, straight from the DB
# --------------------------------------------------------------------------
def album_titles(conn, artist_id):
    d = defaultdict(list)
    for a in conn.execute(
            "SELECT id, title FROM albums WHERE artist_id = ?", (artist_id,)):
        d[normalize_title(a["title"])].append((a["id"], a["title"]))
    return d


def track_set(conn, entries):
    s = set()
    for aid, _title in entries:
        for r in conn.execute(
                "SELECT title FROM tracks WHERE album_id = ?", (aid,)):
            t = normalize_title(r["title"] or "")
            if t:
                s.add(t)
    return s


def mb_confirmed(conn, entries):
    """True if any row for this title carries an mb_release_group_id — i.e. MB
    listed it under this artist's own mb_id, rather than it arriving from
    Deezer/Discogs by name."""
    for aid, _title in entries:
        r = conn.execute(
            "SELECT mb_release_group_id FROM albums WHERE id = ?", (aid,)
        ).fetchone()
        if r and r["mb_release_group_id"]:
            return True
    return False


def compare(conn, a_id, b_id):
    """Shared releases between two rows, split into same/different/too-thin.

    For the same-release set also records, per side, whether MB confirms it —
    signal B. Returns (same, different, thin, n_a, n_b, conf_a, conf_b) where
    conf_* counts how many of `same` are MB-confirmed on that side.
    """
    A, B = album_titles(conn, a_id), album_titles(conn, b_id)
    same, different, thin = [], [], 0
    conf_a = conf_b = 0
    for t in set(A) & set(B):
        if not t:
            continue
        ta, tb = track_set(conn, A[t]), track_set(conn, B[t])
        if not ta or not tb:
            thin += 1
            continue
        sim = len(ta & tb) / min(len(ta), len(tb))
        label = A[t][0][1]
        if sim >= SAME_RELEASE:
            if min(len(ta), len(tb)) < MIN_TRACKS:
                thin += 1
            else:
                same.append(label)
                conf_a += mb_confirmed(conn, A[t])
                conf_b += mb_confirmed(conn, B[t])
        elif sim <= DIFF_RELEASE:
            different.append(label)
        else:
            thin += 1
    return sorted(same), sorted(different), thin, len(A), len(B), conf_a, conf_b


# --------------------------------------------------------------------------
# The recommendation
# --------------------------------------------------------------------------
def recommend(ident_differ, same, different, f_small, f_big,
              conf_big, conf_small, big_id, small_id):
    """Turn the three signals into an action, with the reason that drove it.

    Where the shared releases ARE MB-confirmed decides direction: that row is
    where they belong, and the other one absorbed them by name.
    """
    symmetric = f_small >= SYMMETRIC_SMALL and f_big >= SYMMETRIC_BIG
    if same:
        if conf_small > conf_big:
            holder, thief = small_id, big_id
        elif conf_big > conf_small:
            holder, thief = big_id, small_id
        else:
            holder = thief = None

    if ident_differ and same:
        if holder:
            return ("SPLIT / STRIP",
                    f"MusicBrainz describes these as different acts, and the "
                    f"{len(same)} shared release(s) are MB-confirmed on {holder} "
                    f"but not on {thief} — {thief} absorbed them through a "
                    f"name-resolved id. Strip that id and drop those releases "
                    f"from {thief}.")
        return ("SPLIT / STRIP",
                f"MusicBrainz describes these as different acts, yet {len(same)} "
                f"release(s) sit on both rows. Provenance does not say which way "
                f"round, so the operator must pick.")
    if ident_differ:
        return ("NOT DUPLICATES",
                "MusicBrainz describes these as different acts and no release is "
                "shared. Nothing to merge; stop offering it.")
    if symmetric and same:
        return ("MERGE",
                f"{len(same)} shared release(s) match track for track and cover "
                f"{f_small:.0%} of the smaller and {f_big:.0%} of the larger "
                f"catalogue — one artist held twice.")
    if same and not symmetric:
        if holder:
            return ("SPLIT / STRIP",
                    f"{len(same)} shared release(s) match track for track, are "
                    f"only {f_big:.0%} of the larger catalogue, and are "
                    f"MB-confirmed on {holder} alone — a leak into {thief}.")
        return ("INVESTIGATE",
                f"{len(same)} shared release(s) match track for track but are "
                f"only {f_big:.0%} of the larger catalogue, and provenance is "
                f"silent. Too little to act on automatically.")
    if different and not same:
        return ("NOT DUPLICATES",
                f"{len(different)} title(s) collide but no tracklist matches — "
                f"coincidental names.")
    return ("INSUFFICIENT EVIDENCE",
            "No tracklist-confirmed overlap and no usable identity signal.")


def main():
    argv = sys.argv[1:]
    offline = "--offline" in argv
    limit = None
    if "--limit" in argv:
        limit = int(argv[argv.index("--limit") + 1])

    db = Database(os.environ.get("SEEKR_DB_PATH", "/db/seekr.db"))
    ident = MBIdentity(offline=offline)
    groups = db.duplicate_artist_candidates()
    if limit:
        groups = groups[:limit]

    tally = defaultdict(int)
    # What the SHIPPED classifier says about the same group, so the two can be
    # compared directly. "likely" is the bucket that pre-selects a survivor,
    # pre-ticks every row, and makes a merge two clicks.
    versus = defaultdict(lambda: defaultdict(int))
    directed = 0
    print(f"{len(groups)} same-name groups"
          f"{'  (offline: signal C only)' if offline else ''}\n")

    with db._ro() as conn:
        for g in groups:
            rows = sorted(g["rows"],
                          key=lambda r: -(r.get("album_count") or 0))
            big, small = rows[0], rows[1]
            name = big.get("name") or "?"

            ids = [ident.get(r.get("mb_id")) for r in rows]
            comments = [i.get("disambiguation") for i in ids
                        if i and not i.get("error")]
            named = [c for c in comments if c]
            ident_differ = len(named) >= 2 and len(set(named)) > 1

            (same, different, thin, nb, ns,
             conf_big, conf_small) = compare(conn, big["id"], small["id"])
            f_small = len(same) / ns if ns else 0
            f_big = len(same) / nb if nb else 0

            action, why = recommend(
                ident_differ, same, different, f_small, f_big,
                conf_big, conf_small, big["id"], small["id"])
            tally[action] += 1
            versus[g.get("bucket", "?")][action] += 1
            if same and conf_big != conf_small:
                directed += 1

            print(f"=== {name}")
            for r, i in zip(rows, ids):
                dis = "(not fetched)" if i is None else (
                    i.get("error") or i.get("disambiguation") or "(none)")
                print(f"      id={r['id']:<6} albums={r.get('album_count'):<5} "
                      f"{dis[:58]}")
            print(f"    A identity  : "
                  f"{'DIFFERENT acts per MusicBrainz' if ident_differ else 'no usable comment'}")
            if same:
                print(f"    B provenance: of {len(same)} shared release(s), "
                      f"MB-confirmed on {big['id']}: {conf_big}, "
                      f"on {small['id']}: {conf_small}")
            print(f"    C overlap   : {len(same)} same / {len(different)} "
                  f"different / {thin} too thin   "
                  f"({f_small:.0%} of small, {f_big:.0%} of big)")
            if same:
                print(f"        shared: {', '.join(same[:4])}"
                      f"{' …' if len(same) > 4 else ''}")
            print(f"    -> {action}: {why}\n")

    if not offline:
        ident.save()
    print("=" * 66)
    for action, n in sorted(tally.items(), key=lambda kv: -kv[1]):
        print(f"  {action:<24} {n:>4}")

    # Whatever buckets the running image actually produces, rather than a
    # hard-coded list: the shipped names changed when the rule was inverted
    # (likely/possible/unlikely -> contaminated/undetermined/distinct), and a
    # fixed list silently prints an empty table against the other image.
    print("\nagainst the shipped classifier (artistmerge.classify)")
    print(f"  {'its bucket':<14} {'this prototype says':<24} count")
    for bucket in sorted(versus):
        for action, n in sorted(versus[bucket].items(),
                                key=lambda kv: -kv[1]):
            print(f"  {bucket:<14} {action:<24} {n:>4}")

    split = tally.get("SPLIT / STRIP", 0)
    print(f"\nsplits with a provenance-determined direction: {directed}/{split}")
    print(f"MB lookups: {ident.hits} cached, {ident.misses} fetched")


main()
