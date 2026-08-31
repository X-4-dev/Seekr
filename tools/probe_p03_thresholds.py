#!/usr/bin/env python3
"""P0.3 — derive stage 3's three constants instead of guessing them.

`identityproof` ships three numbers that decide whether a candidate's release
is our record:

    TRACK_DURATION_TOLERANCE_S = 3
    MIN_TRACKLIST_CONTAINMENT  = 0.6
    MIN_TRACKS_TO_COMPARE      = 3

All three are marked PROVISIONAL in their own docstrings, and the spec says
plainly that shipping stage 3 on them is the invention §0.5 forbids. P0.3 is
the task that replaces them with measurements. It has never run. This is it.

## The corpus, and why the negatives are the hard part

A labelled sample of release pairs, each one *our* tracklist (from the audio
files, via beets) against *a candidate's release* (from a source's API).

**Positives** are the same record:

- `mb` — beets' own `mb_releasegroupid`. **This is the strong label**: beets
  matched the files to that release group itself, with no help from Seekr's
  matcher, so the pairing is not downstream of anything being measured here.
- `deezer` / `discogs` — the owned album row's `deezer_album_id` /
  `discogs_master_id`. Weaker: those come from Seekr's own matcher. Reported
  separately and never averaged with `mb`.

**Negatives are what make the thresholds mean anything.** A random pairing
would be rejected by any setting and would license a threshold far too loose.
Two classes, both realistic confusions:

- `same_title_other_artist` — a release with the SAME normalized title by a
  DIFFERENT artist. This is precisely stage 2b's `equal_overlap` bucket: 78
  ties where both candidates share a title and titles cannot discriminate.
  **This is the population stage 3 exists for.**
- `other_album_same_artist` — a different record by the right artist. Catches
  a threshold so loose that any release by the correct artist passes, which
  would make stage 3 agree with a wrong id as readily as a right one.

Rows sharing a cross-reference id are excluded from the first class: two rows
for the same artist would make a "different artist" label false.

## Two phases, because only one of them costs anything

    fetch   parallel, over the proxy, writes a JSONL corpus
    sweep   offline, free, re-runnable -- and it calls the SHIPPED
            `identityproof.tracklists_agree` at each parameter point by
            rebinding the module constants, so the sweep measures the
            function that will ship rather than a restatement of it

    ./.venv/Scripts/python.exe tools/probe_p03_thresholds.py \\
        --workers 12 --proxy-url http://100.64.10.14:3128
    ./.venv/Scripts/python.exe tools/probe_p03_thresholds.py --report-only

Read-only on both databases.
"""

from __future__ import annotations

import argparse
import io
import json
import os
import random
import sqlite3
import sys
import time
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_REPO_ROOT))


def _force_utf8_stdout() -> None:
    """From `main()`, never at import -- trap 4.1."""
    if hasattr(sys.stdout, "buffer"):
        sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8",
                                      errors="replace", line_buffering=True)


SOURCES = ("mb", "deezer", "discogs")

#: Which Seekr album column carries each source's album id, and which client
#: method turns it into a tracklist.
_ALBUM_ID_COLUMN = {"mb": "mb_release_group_id",
                    "deezer": "deezer_album_id",
                    "discogs": "discogs_master_id"}
_CLIENT_ATTR = {"mb": "musicbrainz", "deezer": "deezer", "discogs": "discogs"}

#: A track title in more than this many albums is structural, not a title --
#: "Intro", "Untitled", "Outro". Left in, they pair every album with every
#: other and the hard-negative class becomes noise.
_UBIQUITOUS_TITLE = 50

#: Share of OUR track titles a candidate must carry to count as a hard
#: negative. Deliberately at the level a title-only test would ACCEPT, since
#: the point of the class is to be the case level 2 gets wrong.
_HARD_NEGATIVE_CONTAINMENT = 0.6

#: And at least this many titles in absolute terms. A three-track pair
#: agreeing 3/3 is as likely to be a compilation carrying OUR recordings --
#: where the durations legitimately match and the label would be wrong -- as
#: it is to be another artist's reading.
_MIN_SHARED_TITLES = 5


# ---------------------------------------------------------------------------
# our side: the audio files, through beets
# ---------------------------------------------------------------------------

def our_tracks(conn, beets_album_id: int) -> list:
    """Our tracklist as stage 3 would see it: title + duration per file.

    beets stores `length` in seconds as a float. Rounded to int here because
    that is what `RemoteTrack.duration_s` is and what m029 persists --
    comparing a float against an int through a `<=` tolerance would let the
    rounding sit inside the threshold being measured.
    """
    return [
        {"title": r[0], "duration_s": int(round(r[1]))}
        for r in conn.execute(
            "SELECT title, length FROM items WHERE album_id=? "
            "AND length > 0 AND TRIM(COALESCE(title,'')) <> '' "
            "ORDER BY disc, track", (beets_album_id,))
    ]


def _norm(value: str) -> str:
    from matching import normalize_title
    return normalize_title(value or "")


# ---------------------------------------------------------------------------
# building the labelled pairs
# ---------------------------------------------------------------------------

def sample_pairs(beets_db: str, seekr_db: str, per_cell: int, seed: int) -> list:
    """Positives and both negative classes, per source.

    All DB work happens here, before the thread pool starts: a sqlite
    connection cannot be shared across threads, and the fetch phase runs on
    a dozen of them.

    **Joined in Python, not in SQL, and that is not a style choice.** There is
    no index on `albums.normalized_title` (only `artist_id`, `release_key` and
    the three partial source-id ones), so the obvious self-join --
    `a2.normalized_title = a1.normalized_title AND a2.artist_id <> a1.artist_id`
    -- is a full scan against a full scan over 1.77M rows and does not finish.
    Reading each side once through an index it does have, and matching in a
    dict, turns it into seconds.
    """
    rng = random.Random(seed)
    b = sqlite3.connect(f"file:{beets_db}?mode=ro", uri=True)
    s = sqlite3.connect(f"file:{seekr_db}?mode=ro", uri=True)
    s.row_factory = sqlite3.Row
    s.execute("PRAGMA cache_size=-200000")

    # Our side: beets albums with enough durationed files to be comparable.
    beets_albums: dict = {}
    for row in b.execute("""
        SELECT al.id, al.album, al.albumartist, al.mb_releasegroupid,
               COUNT(i.id) n
          FROM albums al JOIN items i ON i.album_id = al.id
         WHERE i.length > 0 AND TRIM(COALESCE(i.title,'')) <> ''
         GROUP BY al.id HAVING n >= 3"""):
        beets_albums.setdefault(_norm(row[1]), []).append(
            {"beets_id": row[0], "title": row[1], "albumartist": row[2],
             "rgid": row[3], "n": row[4]})

    # Owned Seekr albums, by normalized title, with the artists that own them.
    owned_artists_by_title: dict = defaultdict(set)
    owned_titles_by_artist: dict = defaultdict(set)
    for row in s.execute(
            "SELECT normalized_title, artist_id FROM albums WHERE owned = 1"):
        owned_artists_by_title[row[0] or ""].add(row[1])
        owned_titles_by_artist[row[1]].add(row[0] or "")

    artists = {r["id"]: r for r in s.execute(
        "SELECT id, normalized_name, mb_id, deezer_id, discogs_id "
        "FROM artists")}

    def same_entity(a: int, other: int) -> bool:
        """Two rows that are really one artist -- so 'different artist' would
        be a false label. Cheap and deliberately over-inclusive: a negative
        wrongly kept is a threshold set too tight, which is the safe error."""
        x, y = artists.get(a), artists.get(other)
        if x is None or y is None:
            return True
        if x["normalized_name"] and x["normalized_name"] == y["normalized_name"]:
            return True
        for col in ("mb_id", "deezer_id", "discogs_id"):
            if x[col] is not None and x[col] == y[col]:
                return True
        return False

    pairs: list = []

    def take(source, label, basis, album, their_id, desc):
        pairs.append({"source": source, "label": label, "basis": basis,
                      "beets_id": album["beets_id"],
                      "their_id": str(their_id),
                      "our_title": album["title"], "their_desc": desc})

    # ---- POSITIVES: mb, on beets' OWN release-group match (strong label) --
    mb_pool = [a for group in beets_albums.values() for a in group
               if (a["rgid"] or "").strip()]
    rng.shuffle(mb_pool)
    for album in mb_pool[:per_cell]:
        take("mb", "same", "beets_rgid", album, album["rgid"],
             f"mb rg {album['rgid']}")

    # ---- everything keyed on a source album id, read through its index ----
    for source in SOURCES:
        col = _ALBUM_ID_COLUMN[source]
        rows = list(s.execute(
            f"SELECT id, artist_id, title, normalized_title, owned, {col} sid "
            f"  FROM albums WHERE {col} IS NOT NULL LIMIT 120000"))
        rng.shuffle(rows)
        cells = {"same": 0, "same_title_other_artist": 0,
                 "other_album_same_artist": 0}
        for row in rows:
            if all(v >= per_cell for v in cells.values()):
                break
            title = row["normalized_title"] or ""
            group = beets_albums.get(title)

            # POSITIVE: an OWNED row's own album id, and beets holds the same
            # title. mb positives come from beets' rgid above; these rest on
            # Seekr's matcher and are labelled `basis` so they are never
            # averaged with it.
            if (source != "mb" and row["owned"] == 1 and group
                    and cells["same"] < per_cell):
                take(source, "same", "seekr_owned_binding", group[0],
                     row["sid"], f"{source} album {row['sid']}")
                cells["same"] += 1
                continue

            # NEGATIVE 1: same title, genuinely different artist. Stage 3's
            # whole reason for existing -- titles cannot discriminate here.
            if group and cells["same_title_other_artist"] < per_cell:
                owners = owned_artists_by_title.get(title) or set()
                if owners and all(not same_entity(o, row["artist_id"])
                                  for o in owners):
                    take(source, "different", "same_title_other_artist",
                         group[0], row["sid"],
                         f"{source} {row['sid']} ({row['title']}) by another "
                         f"artist")
                    cells["same_title_other_artist"] += 1
                    continue

            # NEGATIVE 2: a different record by the RIGHT artist. Catches a
            # threshold so loose that anything in the right catalogue passes.
            if cells["other_album_same_artist"] < per_cell:
                mine = owned_titles_by_artist.get(row["artist_id"])
                if mine and title not in mine:
                    for owned_title in mine:
                        other = beets_albums.get(owned_title)
                        if other:
                            take(source, "different",
                                 "other_album_same_artist", other[0],
                                 row["sid"],
                                 f"{source} {row['sid']} ({row['title']}) "
                                 f"same artist")
                            cells["other_album_same_artist"] += 1
                            break

    for pair in pairs:
        pair["our_tracks"] = our_tracks(b, pair["beets_id"])
    b.close()
    s.close()
    return [p for p in pairs if len(p["our_tracks"]) >= 3]


def _different_artists(ours: str, theirs: str, our_mbaa, their_mbaa) -> bool:
    """Are these two credits genuinely different ARTISTS?

    **The label stage 3 needs is about the artist, not the release**, and
    getting that backwards is what the first two cuts of this class did. Stage
    3 asks *"is this candidate the artist who made our record?"* -- so a
    COMPILATION carrying our recordings is a correct YES, not a negative. The
    first output offered `Ahmad Jamal` against 'The Complete Ahmad Jamal Trio
    Argo Sessions 1956-62' by 'The Ahmad Jamal Trio' as a negative, along with
    Bob Marley, Bill Evans, Schiller, Carlos Gardel, Desmond Dekker and the
    RAH Band -- every one of them the right artist under a different credit
    string, and every one of them would have scored a correct match as a false
    positive.

    Equality of the credit string does not catch those, and neither does
    `mb_albumartistid`, which is frequently absent or points at a different MB
    entity for a compilation. **A shared word does**: "Ahmad Jamal" and "The
    Ahmad Jamal Trio" share two, "Bob Marley" and "Bob Marley" share both.
    Stopwords are dropped so "The" alone cannot fuse two unrelated acts.

    Over-inclusive by design: it will also reject some genuinely different
    artists who happen to share a word, which loses negatives rather than
    inventing them. A lost negative makes the corpus smaller; a false one
    makes every threshold wrong.
    """
    if our_mbaa and their_mbaa and our_mbaa == their_mbaa:
        return False
    stop = {"the", "a", "an", "and", "of", "his", "her", "trio", "band",
            "orchestra", "quartet", "ensemble", "feat", "featuring", "with"}
    def tokens(name):
        return {t for t in _norm(name).split() if t and t not in stop}
    ours_t, theirs_t = tokens(ours), tokens(theirs)
    if not ours_t or not theirs_t:
        return False
    return not (ours_t & theirs_t)


def hard_negatives(beets_db: str, seekr_db: str, per_cell: int,
                   seed: int) -> list:
    """The negative class that separates level 2 from level 3, and without
    which P0.3 cannot answer the question §8.1 asks.

    The first corpus made both levels look equally good, and reading it said
    why: **130 of 150 negatives shared ZERO track titles with our record**, so
    a title-only comparison rejected them without doing any work. A negative
    that easy licenses any threshold.

    The discriminating case is two DIFFERENT recordings that carry the SAME
    track titles -- two performers of the same work, a covers or tribute
    record, two compilations of the same songs. Titles agree completely and
    only the durations disagree, which is the entire argument for level 3 and
    the entire risk of level 2.

    Found offline, from beets alone: an inverted index from normalized track
    title to album, then any other album sharing at least
    `_HARD_NEGATIVE_CONTAINMENT` of ours under a different `albumartist` AND a
    different `mb_albumartistid`. Titles appearing in more than
    `_UBIQUITOUS_TITLE` albums are dropped first -- "Intro", "Untitled" and
    silence-track names would otherwise pair everything with everything.
    """
    rng = random.Random(seed)
    b = sqlite3.connect(f"file:{beets_db}?mode=ro", uri=True)
    s = sqlite3.connect(f"file:{seekr_db}?mode=ro", uri=True)
    s.row_factory = sqlite3.Row
    s.execute("PRAGMA cache_size=-200000")

    titles_by_album: dict = defaultdict(set)
    meta: dict = {}
    for row in b.execute("""
        SELECT al.id, al.album, al.albumartist, al.mb_albumartistid,
               al.mb_releasegroupid, i.title
          FROM albums al JOIN items i ON i.album_id = al.id
         WHERE i.length > 0 AND TRIM(COALESCE(i.title,'')) <> ''
           AND TRIM(COALESCE(al.mb_releasegroupid,'')) <> ''"""):
        titles_by_album[row[0]].add(_norm(row[5]))
        meta[row[0]] = {"beets_id": row[0], "title": row[1],
                        "albumartist": row[2], "mbaa": row[3],
                        "rgid": row[4]}

    albums_by_title: dict = defaultdict(set)
    for album_id, titles in titles_by_album.items():
        for title in titles:
            albums_by_title[title].add(album_id)
    for title in [t for t, a in albums_by_title.items()
                  if len(a) > _UBIQUITOUS_TITLE or not t]:
        del albums_by_title[title]

    # Which Seekr album rows can supply a candidate-side release id.
    source_ids: dict = defaultdict(dict)
    for source in SOURCES:
        col = _ALBUM_ID_COLUMN[source]
        for row in s.execute(
                f"SELECT normalized_title, {col} sid FROM albums "
                f"WHERE {col} IS NOT NULL LIMIT 200000"):
            source_ids[source].setdefault(row[0] or "", row[1])

    ours_pool = [a for a in titles_by_album if len(titles_by_album[a]) >= 3]
    rng.shuffle(ours_pool)
    pairs: list = []
    taken = Counter()
    for album_id in ours_pool:
        if all(taken[src] >= per_cell for src in SOURCES):
            break
        mine = titles_by_album[album_id]
        shared = Counter()
        for title in mine:
            for other in albums_by_title.get(title, ()):
                if other != album_id:
                    shared[other] += 1
        for other, n in shared.most_common(8):
            if n / len(mine) < _HARD_NEGATIVE_CONTAINMENT:
                break
            if n < _MIN_SHARED_TITLES:
                continue
            a, c = meta[album_id], meta[other]
            # DIFFERENT RELEASE GROUPS, and this is the label. MusicBrainz's
            # release group IS the "same record" unit -- a reissue or a
            # remaster shares one, a covers version or another performer's
            # reading gets its own. The first cut labelled on the credit
            # string instead and produced "Raising Sand" by `Robert Plant |
            # Alison Krauss` as a NEGATIVE against our own copy of Raising
            # Sand: same record, different spelling of the credit, 13/13
            # track titles, and it would have been scored as a false positive
            # for every threshold that got it right.
            if not a["rgid"] or not c["rgid"] or a["rgid"] == c["rgid"]:
                continue
            # And a DIFFERENT album title. Distinct release groups are not
            # enough on their own: an artist ALIAS or a separate edition gets
            # its own rgid while being the same record, and reading the first
            # output found `Analord 01` vs 'Analord 01' by AFX, `Hangable
            # Auto Bulb EP` vs Aphex Twin, and `Ramones` vs Ramones all
            # labelled DIFFERENT. The cost is stated rather than hidden: this
            # also drops genuine same-title re-recordings (`Keasbey Nights`,
            # Streetlight Manifesto re-cutting Catch 22), so the class is now
            # covers, tributes and compilations only -- still exactly the case
            # where titles agree and durations do not, which is what it is
            # for.
            if _norm(a["title"]) == _norm(c["title"]):
                continue
            if not _different_artists(a["albumartist"], c["albumartist"],
                                      a["mbaa"], c["mbaa"]):
                continue
            for source in SOURCES:
                if taken[source] >= per_cell:
                    continue
                sid = source_ids[source].get(_norm(c["title"]))
                if sid is None:
                    continue
                pairs.append({
                    "source": source, "label": "different",
                    "basis": "same_tracks_other_artist",
                    "beets_id": album_id, "their_id": str(sid),
                    "our_title": a["title"],
                    "their_desc": f"{source} {sid} — {c['title']!r} by "
                                  f"{c['albumartist']!r}, shares "
                                  f"{n}/{len(mine)} track titles",
                })
                taken[source] += 1
            break

    for pair in pairs:
        pair["our_tracks"] = our_tracks(b, pair["beets_id"])
    b.close()
    s.close()
    return [p for p in pairs if len(p["our_tracks"]) >= 3]


def fetch_their_tracks(sources, pair: dict) -> dict:
    """One pair's candidate-side tracklist. A failure is recorded, never
    silently turned into an empty tracklist -- an unfetched release would
    score as a non-match and quietly bias every threshold downward."""
    client = getattr(sources, _CLIENT_ATTR[pair["source"]], None)
    out = dict(pair)
    if client is None:
        out["error"] = "no client"
        return out
    try:
        ident = (pair["their_id"] if pair["source"] == "mb"
                 else int(pair["their_id"]))
        tracks = client.fetch_tracks(ident)
    except Exception as exc:
        out["error"] = f"{type(exc).__name__}: {exc}"[:160]
        return out
    if not tracks:
        out["error"] = "no tracklist"
        return out
    out["their_tracks"] = [{"title": t.title, "duration_s": t.duration_s}
                           for t in tracks]
    return out


# ---------------------------------------------------------------------------
# the sweep
# ---------------------------------------------------------------------------

def sweep(rows: list, tolerances, containments, min_tracks) -> list:
    """Every parameter point, scored against the labels.

    Calls the SHIPPED `identityproof.tracklists_agree` with the module
    constants rebound, so what is measured is the function that ships. A
    reimplementation here would measure the reimplementation -- the mistake
    `matching.py` is this project's standing example of.
    """
    import identityproof
    saved = (identityproof.TRACK_DURATION_TOLERANCE_S,
             identityproof.MIN_TRACKLIST_CONTAINMENT,
             identityproof.MIN_TRACKS_TO_COMPARE)
    usable = [r for r in rows if r.get("their_tracks") and r.get("our_tracks")]
    results = []
    try:
        for tol in tolerances:
            for cont in containments:
                for mt in min_tracks:
                    identityproof.TRACK_DURATION_TOLERANCE_S = tol
                    identityproof.MIN_TRACKLIST_CONTAINMENT = cont
                    identityproof.MIN_TRACKS_TO_COMPARE = mt
                    cell = Counter()
                    for row in usable:
                        agreed = identityproof.tracklists_agree(
                            row["our_tracks"], row["their_tracks"])
                        same = row["label"] == "same"
                        cell["TP" if (agreed and same) else
                             "FP" if (agreed and not same) else
                             "FN" if same else "TN"] += 1
                    tp, fp, fn = cell["TP"], cell["FP"], cell["FN"]
                    results.append({
                        "tolerance_s": tol, "containment": cont,
                        "min_tracks": mt,
                        # Explicit, not **cell: a Counter yields only the keys
                        # it saw, so a point with zero false positives would
                        # have no "FP" key at all -- and the cell that matters
                        # most here is exactly the one that can be empty.
                        "TP": cell["TP"], "FP": cell["FP"],
                        "FN": cell["FN"], "TN": cell["TN"],
                        "precision": tp / (tp + fp) if tp + fp else None,
                        "recall": tp / (tp + fn) if tp + fn else None,
                    })
    finally:
        (identityproof.TRACK_DURATION_TOLERANCE_S,
         identityproof.MIN_TRACKLIST_CONTAINMENT,
         identityproof.MIN_TRACKS_TO_COMPARE) = saved
    return results


def title_only_sweep(rows: list, containments, min_tracks) -> list:
    """LEVEL 2, measured: the same comparison with durations removed.

    §5.7.2 records "title-only tracklists are insufficient" as an UNMEASURED
    PRIOR -- reached about a single track against a search hit, never tested
    for a whole tracklist. This is the test. Durations are stripped from both
    sides and replaced with a constant so `_durationed` keeps every track and
    the duration comparison always passes; what remains is titles in
    containment, which is exactly what level 2 would be.
    """
    import identityproof
    saved = (identityproof.TRACK_DURATION_TOLERANCE_S,
             identityproof.MIN_TRACKLIST_CONTAINMENT,
             identityproof.MIN_TRACKS_TO_COMPARE)
    usable = [r for r in rows if r.get("their_tracks") and r.get("our_tracks")]
    results = []
    try:
        identityproof.TRACK_DURATION_TOLERANCE_S = 0
        for cont in containments:
            for mt in min_tracks:
                identityproof.MIN_TRACKLIST_CONTAINMENT = cont
                identityproof.MIN_TRACKS_TO_COMPARE = mt
                cell = Counter()
                for row in usable:
                    ours = [{"title": t["title"], "duration_s": 1}
                            for t in row["our_tracks"]]
                    theirs = [{"title": t["title"], "duration_s": 1}
                              for t in row["their_tracks"]]
                    agreed = identityproof.tracklists_agree(ours, theirs)
                    same = row["label"] == "same"
                    cell["TP" if (agreed and same) else
                         "FP" if (agreed and not same) else
                         "FN" if same else "TN"] += 1
                tp, fp, fn = cell["TP"], cell["FP"], cell["FN"]
                results.append({
                    "containment": cont, "min_tracks": mt,
                    "TP": cell["TP"], "FP": cell["FP"],
                    "FN": cell["FN"], "TN": cell["TN"],
                    "precision": tp / (tp + fp) if tp + fp else None,
                    "recall": tp / (tp + fn) if tp + fn else None,
                })
    finally:
        (identityproof.TRACK_DURATION_TOLERANCE_S,
         identityproof.MIN_TRACKLIST_CONTAINMENT,
         identityproof.MIN_TRACKS_TO_COMPARE) = saved
    return results


# ---------------------------------------------------------------------------

def _pct(v):
    return "   -  " if v is None else f"{100*v:5.1f}%"


def report(rows: list) -> None:
    print("\n=== CORPUS ===\n")
    have = [r for r in rows if r.get("their_tracks")]
    print(f"  {len(rows)} pairs sampled, {len(have)} with a candidate "
          f"tracklist, {len(rows)-len(have)} unfetchable")
    by = Counter((r["source"], r["label"], r["basis"]) for r in have)
    for key, n in sorted(by.items()):
        print(f"    {key[0]:<8} {key[1]:<10} {key[2]:<26} {n:>4}")
    errs = Counter(r.get("error") for r in rows if r.get("error"))
    if errs:
        print("\n  unfetchable, by reason:")
        for reason, n in errs.most_common(6):
            print(f"    {str(reason)[:60]:<60} {n:>4}")
    print("\n  candidate-side duration coverage (what level 3 can even use):")
    for source in SOURCES:
        sub = [r for r in have if r["source"] == source]
        if not sub:
            continue
        withdur = sum(1 for r in sub if any(
            t.get("duration_s") for t in r["their_tracks"]))
        print(f"    {source:<8} {withdur}/{len(sub)} releases carry any "
              f"duration ({_pct(withdur/len(sub)).strip()})")


def best_points(results: list, label: str) -> None:
    print(f"\n=== {label} ===\n")
    print(f"{'tol':>4} {'cont':>5} {'mintr':>5} {'TP':>4} {'FP':>4} "
          f"{'FN':>4} {'TN':>4} {'precision':>10} {'recall':>8}")
    perfect = [r for r in results if r["precision"] == 1.0]
    ranked = sorted(
        results,
        key=lambda r: (-(r["precision"] or 0), -(r["recall"] or 0)))
    for r in ranked[:12]:
        print(f"{r.get('tolerance_s','-'):>4} {r['containment']:>5.2f} "
              f"{r['min_tracks']:>5} {r['TP']:>4} {r['FP']:>4} {r['FN']:>4} "
              f"{r['TN']:>4} {_pct(r['precision']):>10} "
              f"{_pct(r['recall']):>8}")
    if perfect:
        # The decision rule, fixed before the numbers were read: among points
        # with NO false positive, take the most recall. A false positive here
        # attaches a wrong artist id; a false negative leaves a refusal that
        # already exists.
        pick = max(perfect, key=lambda r: (r["recall"] or 0))
        print(f"\n  -> no-false-positive points: {len(perfect)}; "
              f"best recall among them: tolerance="
              f"{pick.get('tolerance_s','n/a')}s containment="
              f"{pick['containment']} min_tracks={pick['min_tracks']} "
              f"recall={_pct(pick['recall']).strip()}")
    else:
        print("\n  -> NO parameter point achieves zero false positives.")


def append_row(path: Path, row: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(row, ensure_ascii=False) + "\n")


def read_rows(path: Path) -> list:
    if not path.exists():
        return []
    return [json.loads(l) for l in path.read_text(encoding="utf-8").splitlines()
            if l.strip()]


def _load_env(path: Path) -> None:
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


TOLERANCES = (1, 2, 3, 5, 10)
CONTAINMENTS = (0.4, 0.5, 0.6, 0.7, 0.8, 0.9, 1.0)
MIN_TRACKS = (2, 3, 4, 5)


def main() -> int:
    p = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--beets-db", default="beets-diagnostics/beets.db")
    p.add_argument("--db", default="beets-diagnostics/seekr.db")
    p.add_argument("--out", default="import-diagnostics/p03-corpus.jsonl")
    p.add_argument("--per-cell", type=int, default=25,
                   help="pairs per (source x class) cell")
    p.add_argument("--seed", type=int, default=20260807)
    p.add_argument("--workers", type=int, default=1)
    p.add_argument("--proxy-url", default="")
    p.add_argument("--report-only", action="store_true")
    args = p.parse_args()
    _force_utf8_stdout()

    out = Path(args.out)
    if args.report_only:
        rows = read_rows(out)
        report(rows)
        best_points(sweep(rows, TOLERANCES, CONTAINMENTS, MIN_TRACKS),
                    "LEVEL 3 — titles AND durations")
        best_points(title_only_sweep(rows, CONTAINMENTS, MIN_TRACKS),
                    "LEVEL 2 — titles ONLY (the unmeasured prior, measured)")
        return 0

    _load_env(_REPO_ROOT / ".env")
    if args.proxy_url:
        os.environ["PROXY_URL"] = args.proxy_url
    if args.workers > 1:
        os.environ["RATE_LIMIT_PROFILE"] = "proxy"
        os.environ["PROXY_IP_COUNT"] = str(args.workers)
    import tools.probe_verdict_distribution as probe   # noqa: E402
    probe.check_parallel_config(args.workers, os.environ.get("PROXY_URL", ""))

    from main import build_sources_from_env             # noqa: E402
    sources = build_sources_from_env({})

    pairs = sample_pairs(args.beets_db, args.db, args.per_cell, args.seed)
    pairs += hard_negatives(args.beets_db, args.db, args.per_cell, args.seed)
    done = {(r["source"], r["beets_id"], r["their_id"]) for r in read_rows(out)}
    todo = [p for p in pairs
            if (p["source"], p["beets_id"], p["their_id"]) not in done]
    print(f"{len(pairs)} labelled pairs, {len(todo)} to fetch — "
          f"{args.workers} worker(s)\n")

    started = time.time()
    n = 0
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        futures = [pool.submit(fetch_their_tracks, sources, p) for p in todo]
        for future in as_completed(futures):
            append_row(out, future.result())
            n += 1
            if n % 20 == 0 or n == len(todo):
                print(f"  [{n:>4}/{len(todo)}] "
                      f"{n/max(time.time()-started,1e-9)*60:5.1f}/min")

    rows = read_rows(out)
    report(rows)
    best_points(sweep(rows, TOLERANCES, CONTAINMENTS, MIN_TRACKS),
                "LEVEL 3 — titles AND durations")
    best_points(title_only_sweep(rows, CONTAINMENTS, MIN_TRACKS),
                "LEVEL 2 — titles ONLY (the unmeasured prior, measured)")
    print(f"\nraw: {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
