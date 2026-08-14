"""P0.6 — size the contamination `duplicate_artist_candidates` CANNOT see.

(That query was retired by B5; `disamb.groups` keeps a frozen copy of it,
so the population this probe measures against is unchanged.)

§2.2's 0.99% is a floor because that mechanism only compares rows whose
`normalized_name` matches exactly. It cannot see a single row that fused two
artists. This probe measures exactly that, offline, against the snapshots --
no API calls, no container, no rate limits.

THE SIGNAL. The one proof-grade signal is the `mb_albumartistid` beets wrote
into the audio: beets got it from the files, not from our name search, so it
cannot have been produced by the mis-resolved cross-reference. Every other
signal in this system agrees with the contamination (see the disambiguation
hand-offs). Paths are used ONLY to locate an album's files, never as evidence.

THE DISCRIMINATOR, and the two ways to get it wrong -- both of which this
probe made before arriving here:

  1. Naive "the row's files name >=2 distinct MB artists" gives 1,891 rows and
     is meaningless: Skrillex alone names 35, every extra one a featured
     credit. Collaborations must come out.

  2. Testing the row's name against the OTHER artist's canonical name gives
     4,671 rows and is still wrong: 'Zuma' is tagged Neil Young but credited
     "Neil Young & Crazy Horse", so the Crazy Horse row looks like it holds 16
     foreign albums. The collaboration is visible in THIS ALBUM'S OWN credit
     string, not in the other artist's name.

So: an owned album on row R, tagged with MB artist M != R's own id, is FOREIGN
only when *that album's own credit string* does not name R. Names are used
solely to test participation; identity always comes from the tag.

Alternate name forms are allowed for the participation test, because a naming
variant is not evidence of anything: 'DJ Tiesto' vs a credit saying 'Tiesto',
and -- not a guess -- whatever beets itself canonically credits R's own MB id
as ('Wiener Philharmoniker' -> 'Vienna Philharmonic').

WHAT THIS DOES NOT MEASURE. Owned albums only (~70k of 1.77M rows). The
unowned catalogue has no files, so no proof-grade signal exists for it, and
C18's 0.99% is about unowned rows. These are different slices -- do not
average them or treat one as a refinement of the other.

Usage:  python probe_p06_fusion.py [--tsv PATH]
"""
import argparse
import os
import re
import sqlite3
import unicodedata
from collections import Counter, defaultdict

REPO = os.environ.get("SEEKR_REPO", r"C:\Users\you\PycharmProjects\seekr")
BEETS = os.path.join(REPO, "beets-diagnostics", "beets.db").replace("\\", "/")
SEEKR = os.environ.get(
    "SNAPSHOT",
    os.path.join(REPO, "beets-diagnostics", "seekr.db")).replace("\\", "/")

UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-"
                  r"[0-9a-f]{4}-[0-9a-f]{12}$", re.I)

#: Classical ensembles credit the COMPOSER as album artist and the orchestra as
#: a performer, so an orchestra row legitimately holds albums tagged with the
#: composer. Reported separately rather than silently dropped -- it is a credit
#: convention, not contamination, and lumping it in would inflate the answer.
#: Deliberately generous: the split is a reporting aid, and an ensemble left in
#: the candidate bucket overstates contamination, which is the direction that
#: would flatter a rebuild. Still approximate -- the bucket is a hint for the
#: hand-check, not a verdict.
ENSEMBLE = re.compile(
    r"orchestr|orchester|orkest|philharmon|sinfonie|sinfonia|symphon|simfonin"
    r"|barock|ensemble|quartet|quartett|choir|cho[eœ]ur|coro|kammer|teatro"
    r"|staatskapelle|concertgebouw|academy of|camerata|capella|collegium", re.I)


def fold(s):
    s = unicodedata.normalize("NFKD", s or "")
    s = "".join(c for c in s if not unicodedata.combining(c))
    return re.sub(r"[^a-z0-9]+", " ", s.casefold()).strip()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--tsv", default=None,
                    help="write the candidate list here for hand-checking")
    args = ap.parse_args()

    b = sqlite3.connect(f"file:{BEETS}?mode=ro", uri=True)
    b.row_factory = sqlite3.Row

    album_dir = {}
    for r in b.execute(
            "SELECT album_id, path FROM items WHERE album_id IS NOT NULL"):
        if r["album_id"] in album_dir:
            continue
        p = r["path"]
        if isinstance(p, bytes):
            p = p.decode("utf-8", "replace")
        album_dir[r["album_id"]] = os.path.dirname(p).replace("\\", "/")

    meta = {}
    canon_votes = defaultdict(Counter)
    for r in b.execute(
            "SELECT id, albumartist, album, mb_albumartistid FROM albums"):
        d = dict(r)
        meta[d["id"]] = d
        t = (d.get("mb_albumartistid") or "").strip().lower()
        if UUID.match(t) and d.get("albumartist"):
            canon_votes[t][d["albumartist"].strip()] += 1
    canonical = {m: v.most_common(1)[0][0] for m, v in canon_votes.items()}
    canonical_fold = {m: fold(n) for m, n in canonical.items()}

    by_tail = defaultdict(list)
    for aid, d in album_dir.items():
        parts = d.rstrip("/").split("/")
        if len(parts) >= 2:
            by_tail["/".join(parts[-2:])].append(aid)

    s = sqlite3.connect(f"file:{SEEKR}?mode=ro", uri=True)
    s.row_factory = sqlite3.Row
    artists = {r["id"]: dict(r) for r in s.execute(
        "SELECT id, name, normalized_name, mb_id FROM artists")}
    owned = defaultdict(list)
    for a in s.execute("SELECT id, artist_id, title, path FROM albums"
                       " WHERE owned=1 AND path IS NOT NULL AND path != ''"):
        owned[a["artist_id"]].append(dict(a))
    dupe_names = {r["normalized_name"] for r in s.execute(
        "SELECT normalized_name FROM artists WHERE normalized_name != ''"
        " GROUP BY normalized_name HAVING COUNT(*) > 1")}

    foreign = defaultdict(list)
    stat = Counter()

    for aid, albums in owned.items():
        art = artists.get(aid)
        if not art:
            continue
        rname = fold(art.get("name"))
        if not rname:
            continue
        alts = {rname}
        for pre in ("dj ", "the "):
            if rname.startswith(pre):
                alts.add(rname[len(pre):])
            alts.add(pre + rname)

        votes = Counter()
        per_album = []
        for a in albums:
            tail = a["path"].replace("\\", "/").rstrip("/")
            for c in by_tail.get(tail, []):
                t = (meta[c].get("mb_albumartistid") or "").strip().lower()
                if UUID.match(t):
                    votes[t] += 1
                    per_album.append((a, t, meta[c].get("albumartist") or ""))
        if not votes:
            continue
        own = (art.get("mb_id") or "").strip().lower()
        if not UUID.match(own):
            own = votes.most_common(1)[0][0]
            stat["row has no mb_id; identity taken from its dominant tag"] += 1
        if canonical_fold.get(own):
            alts.add(canonical_fold[own])

        for a, t, credit in per_album:
            if t == own:
                stat["album's tag IS the row's artist"] += 1
                continue
            cred_f = f" {fold(credit)} "
            if any(f" {alt} " in cred_f for alt in alts if alt):
                stat["other tag, but the album's own credit names this row"] += 1
                continue
            stat["FOREIGN: an album on this row belongs to someone else"] += 1
            foreign[aid].append((a, t, canonical.get(t, "?"), credit))

    print("=== every owned album with a UUID album-artist tag, judged ===")
    tot = sum(stat.values())
    for k, v in stat.most_common():
        print(f"  {v:>6} ({v/tot:>5.1%})  {k}")

    ens = [k for k in foreign if ENSEMBLE.search(artists[k]["name"])]
    rest = [k for k in foreign if k not in set(ens)]
    n_alb = sum(len(v) for v in foreign.values())
    vis = [k for k in foreign
           if artists[k].get("normalized_name") in dupe_names]

    print(f"\nrows holding >=1 foreign album : {len(foreign)}  "
          f"({n_alb} albums)")
    print(f"  classical ensemble credit    : {len(ens):>3} rows, "
          f"{sum(len(foreign[k]) for k in ens):>3} albums   "
          f"<- credit convention, NOT contamination")
    print(f"  everything else              : {len(rest):>3} rows, "
          f"{sum(len(foreign[k]) for k in rest):>3} albums   "
          f"<- contamination candidates, need hand-checking")
    print(f"\nalready visible to duplicate_artist_candidates (retired): {len(vis)}")
    print(f"INVISIBLE to it -- what P0.6 asked for       : "
          f"{len(foreign) - len(vis)} rows")

    print("\n=== candidates, largest first (hand-check these) ===")
    for aid in sorted(rest, key=lambda k: -len(foreign[k]))[:25]:
        art = artists[aid]
        tags = sorted({c for _, _, c, _ in foreign[aid]})
        print(f"  {art['name'][:34]:<34} x{len(foreign[aid]):<3} -> {tags[:3]}")

    if args.tsv:
        with open(args.tsv, "w", encoding="utf-8") as f:
            f.write("row_id\trow_name\trow_mb_id\tclass\tseen_by_dupe_check\t"
                    "album_title\talbum_path\tfile_tag_mb_id\tfile_credit\t"
                    "tag_canonical_name\n")
            for aid in sorted(foreign, key=lambda k: -len(foreign[k])):
                art = artists[aid]
                kind = ("classical_ensemble"
                        if ENSEMBLE.search(art["name"]) else "candidate")
                seen = ("yes" if art.get("normalized_name") in dupe_names
                        else "no")
                for a, t, c, credit in foreign[aid]:
                    f.write("\t".join(
                        str(x).replace("\t", " ") for x in (
                            aid, art["name"], art.get("mb_id") or "", kind,
                            seen, a["title"], a["path"], t, credit, c)) + "\n")
        print(f"\ncandidate list -> {args.tsv}")


if __name__ == "__main__":
    main()
