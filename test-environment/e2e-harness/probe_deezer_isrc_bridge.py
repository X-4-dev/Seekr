"""Can (artist, title, duration) be turned into an ISRC via Deezer search?

This is the proposed rescue for the import residue (spec section 5.9b): an
import entry that no identifier route resolved still names a *track*. Spotify
gives title + album + duration for free; Last.fm gives a tracklist for one call.
If a track can be turned into an ISRC, it resolves to an artist on MusicBrainz
(96.7%) and Deezer (100%) by section 5.4's measured routes, and matches the
collection directly (400,184 ISRCs in beets).

Measured against GROUND TRUTH rather than the residue, because the residue has
no known answer: sample owned tracks that already carry an ISRC, hide it, and
see whether the bridge recovers it.

Two different questions, and the second is the one that matters for identity:

  * ISRC EXACT  -- does the bridge return the same recording?
                   (a remaster/reissue is a different ISRC but the same artist)
  * ARTIST OK   -- does it return the right ARTIST? that is what an import needs

Duration is the guard: search by name, then accept only a candidate whose
duration is within tolerance. That keeps the decision a countable threshold
rather than a name judgement.

Usage:  PYTHONIOENCODING=utf-8 py -3.14 probe_deezer_isrc_bridge.py [n] [tol_s]
"""
import json
import os
import random
import re
import sqlite3
import sys
import time
import urllib.parse
import urllib.request
from collections import Counter

REPO = r"C:\Users\you\PycharmProjects\seekr"
BEETS = os.path.join(REPO, "beets-diagnostics", "beets.db").replace(os.sep, "/")
UA = {"User-Agent": "seekr-identity-probe/1.0 ( you@example.com )"}
PAUSE = 0.35

#: The ground-truth sample: owned tracks that already carry an ISRC, on a
#: non-compilation album. Hiding the ISRC and asking the bridge to recover
#: it is what makes this measurable at all.
#:
#: Extracted from main() so P0.3's tolerance sweep draws the SAME 120
#: tracks by construction rather than by a re-typed query. A sweep across
#: tolerance points is only a sweep if the population is held fixed.
GROUND_TRUTH_SQL = """
    SELECT i.title, i.length, i.isrc, a.albumartist, a.album
      FROM items i JOIN albums a ON a.id = i.album_id
     WHERE i.isrc IS NOT NULL AND i.isrc <> ''
       AND i.length > 30 AND a.comp = 0
       AND a.albumartist NOT LIKE '%Various%'
"""
SAMPLE_SEED = 20260803


def sample_tracks(n, beets_path=None, seed=SAMPLE_SEED):
    """The probe's ground truth, reproducibly.

    Deterministic given the same beets.db and seed, which is what lets a
    later run compare against a published figure instead of a new sample.
    """
    conn = sqlite3.connect(
        f"file:{beets_path or BEETS}?mode=ro&immutable=1", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        rows = [dict(r) for r in conn.execute(GROUND_TRUTH_SQL)]
    finally:
        conn.close()
    random.seed(seed)
    return random.sample(rows, min(n, len(rows)))


def dz(path, params=None):
    url = "https://api.deezer.com" + path
    if params:
        url += "?" + urllib.parse.urlencode(params)
    for attempt in range(3):
        try:
            with urllib.request.urlopen(
                    urllib.request.Request(url, headers=UA), timeout=25) as r:
                out = json.load(r)
            time.sleep(PAUSE)
            return out
        except Exception as exc:                            # noqa: BLE001
            if attempt == 2:
                time.sleep(PAUSE)
                return {"_err": f"{type(exc).__name__}: {exc}"}
            time.sleep(1.5)
    return {"_err": "unreachable"}


import unicodedata

# Split a multi-artist credit the way the CLI's _name_matches_credit does: a
# Deezer track credits ONE contributor, while beets' albumartist carries the
# whole credit string ("DEATHPIXIE & RezaDead").
# `x` is a SEPARATOR ONLY BETWEEN WORDS. It used to sit in the character
# class, where `\s*` on both sides let it match a bare letter anywhere inside
# a name: "DEATHPIXIE" split into "DEATHPI" + "IE", so the bridge returning
# the correct artist was scored as returning the wrong one. Punctuation is
# safe as a bare character; a letter is not. Every other copy of this splitter
# in the repo already had `x` in the word-delimited alternation.
_CREDIT_SEP = re.compile(
    r"\s*[,;&×•]\s*|\s+(?:feat|ft|featuring|vs|with|and|x)\s+",
    re.IGNORECASE)


def norm(s):
    """Fold case, diacritics and punctuation. Diacritics matter: without the
    NFKD pass 'thuy' != 'thuy' when one side is composed, which reads as a
    wrong artist when it is the same one."""
    s = unicodedata.normalize("NFKD", (s or "").lower())
    s = "".join(ch for ch in s if not unicodedata.combining(ch))
    s = re.sub(r"\(.*?\)|\[.*?\]", " ", s)          # drop bracketed qualifiers
    return re.sub(r"[^a-z0-9]+", "", s)


def credit_matches(got, credit):
    """True when `got` is the whole credit or any one contributor in it."""
    if norm(got) == norm(credit):
        return True
    parts = [p for p in _CREDIT_SEP.split(credit or "") if p.strip()]
    return len(parts) > 1 and any(norm(got) == norm(p) for p in parts)


def isrc_set(raw):
    """beets stores ISRC multi-valued, ';'-joined. Deezer returns exactly one."""
    return {x.strip().upper() for x in (raw or "").split(";") if x.strip()}


def main(argv=None):
    argv = sys.argv if argv is None else argv
    N = int(argv[1]) if len(argv) > 1 else 60
    TOL = int(argv[2]) if len(argv) > 2 else 3          # seconds
    sample = sample_tracks(N)
    print(f"{len(sample)} owned tracks sampled (each has a known ISRC)")
    print(f"duration tolerance: +/-{TOL}s\n")

    v = Counter()
    mismatch_examples = []
    artist_fail = []

    for t in sample:
        q = f'artist:"{t["albumartist"]}" track:"{t["title"]}"'
        d = dz("/search/track", {"q": q, "limit": 10})
        if d.get("_err"):
            v["search failed"] += 1
            continue
        hits = d.get("data") or []
        if not hits:
            v["no search result"] += 1
            continue
        want = float(t["length"])
        within = [h for h in hits if abs(float(h.get("duration") or 0) - want) <= TOL]
        if not within:
            v["result(s), but none within tolerance"] += 1
            continue
        pick = within[0]
        v["candidate accepted"] += 1

        # does it name the right artist?
        got_art = ((pick.get("artist") or {}).get("name") or "")
        artist_ok = credit_matches(got_art, t["albumartist"])
        if artist_ok:
            v["  -> ARTIST OK"] += 1
        else:
            v["  -> artist differs"] += 1
            if len(artist_fail) < 8:
                artist_fail.append((t["albumartist"], got_art, t["title"]))

        # does it recover the ISRC?
        full = dz(f"/track/{pick['id']}")
        got_isrc = (full or {}).get("isrc")
        if not got_isrc:
            v["  -> no ISRC on the deezer track"] += 1
            continue
        if got_isrc.upper() in isrc_set(t["isrc"]):
            v["  -> ISRC EXACT"] += 1
        else:
            v["  -> ISRC differs (other pressing?)"] += 1
            if len(mismatch_examples) < 8:
                mismatch_examples.append(
                    (t["albumartist"], t["title"], t["isrc"], got_isrc, artist_ok))

    print("results:")
    for k, n in v.most_common():
        print(f"  {k:42} {n:4}  ({n*100/len(sample):5.1f}%)")

    acc = v["candidate accepted"]
    print(f"\n  reached a duration-matched candidate : {acc}/{len(sample)}"
          f" = {acc*100/max(len(sample),1):.1f}%")
    if acc:
        print(f"  of those, ARTIST correct            : {v['  -> ARTIST OK']}/{acc}"
              f" = {v['  -> ARTIST OK']*100/acc:.1f}%")
        print(f"  of those, ISRC exactly recovered    : {v['  -> ISRC EXACT']}/{acc}"
              f" = {v['  -> ISRC EXACT']*100/acc:.1f}%")

    if artist_fail:
        print("\n  artist mismatches (the failure that matters):")
        for want, got, title in artist_fail:
            print(f"    {want[:26]:26} -> {got[:26]:26} | {title[:30]}")
    if mismatch_examples:
        print("\n  ISRC differs (artist ok? -> a different pressing, still usable):")
        for art, title, a, b, aok in mismatch_examples:
            print(f"    {art[:20]:20} {title[:24]:24} {a} -> {b}  artist_ok={aok}")


if __name__ == "__main__":
    main()
