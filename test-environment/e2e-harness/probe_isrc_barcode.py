"""Are ISRC and barcode usable as identity rungs, and how?

Both are label-issued, namespace-independent identifiers present in the
collection's tags (ISRC on 55.6% of tracks, barcode on 60.9% of albums), which
makes them candidates for proving an artist's id on a source without ever
touching a name.

A first spot-check showed they behave very differently:

    Alesso / Forever       ISRC -> Deezer says Calvin Harris   (a real duet)
    Alicia Keys / As I Am  ISRC -> Deezer says Jack White      (a real duet)
    all three              barcode -> MusicBrainz, correct

ISRC identifies a RECORDING, and a recording's credited artist is frequently a
collaborator rather than the album's artist. So this probe asks whether a
majority vote over several of an album's ISRCs recovers the album artist, and
how reliable the barcode route is over a larger sample.
"""
import json
import random
import sqlite3
import sys
import time
import urllib.parse
import urllib.request
from collections import Counter

BEETS = "C:/Users/you/PycharmProjects/seekr/beets-diagnostics/beets.db"
UA = {"User-Agent": "seekr-identity-probe/1.0 ( you@example.com )"}
N = int(sys.argv[1]) if len(sys.argv) > 1 else 12
PER_ALBUM = 5


def get(url, pause):
    try:
        with urllib.request.urlopen(
                urllib.request.Request(url, headers=UA), timeout=25) as r:
            d = json.load(r)
    except Exception as exc:
        d = {"_err": str(exc)}
    time.sleep(pause)
    return d


c = sqlite3.connect(f"file:{BEETS}?mode=ro", uri=True)
c.row_factory = sqlite3.Row
albums = [dict(r) for r in c.execute(
    """SELECT a.id, a.albumartist, a.album, a.barcode, a.mb_albumartistid
         FROM albums a
        WHERE a.barcode IS NOT NULL AND a.barcode != ''
          AND EXISTS (SELECT 1 FROM items i
                       WHERE i.album_id = a.id AND i.isrc IS NOT NULL
                         AND i.isrc != '')""")]
random.seed(20260803)
sample = random.sample(albums, min(N, len(albums)))
print(f"{len(sample)} albums sampled (each has a barcode and >=1 ISRC)\n")

isrc_single = Counter()
isrc_vote = Counter()
bar = Counter()
for a in sample:
    isrcs = [r["isrc"] for r in c.execute(
        "SELECT DISTINCT isrc FROM items WHERE album_id=? AND isrc!=''"
        " LIMIT ?", (a["id"], PER_ALBUM))]
    names = []
    for code in isrcs:
        d = get(f"https://api.deezer.com/track/isrc:{code}", 0.5)
        if d.get("_err") or d.get("error"):
            continue
        art = (d.get("artist") or {})
        if art.get("name"):
            names.append((art["name"], art.get("id")))
    want = (a["albumartist"] or "").casefold()
    if names:
        isrc_single["correct" if names[0][0].casefold() == want
                    else "WRONG"] += 1
        top = Counter(n for n, _ in names).most_common(1)[0][0]
        isrc_vote["correct" if top.casefold() == want else "WRONG"] += 1
    else:
        isrc_single["no answer"] += 1
        isrc_vote["no answer"] += 1

    q = urllib.parse.urlencode(
        {"query": f"barcode:{a['barcode']}", "fmt": "json"})
    d = get(f"https://musicbrainz.org/ws/2/release?{q}", 2.2)
    rel = (d.get("releases") or []) if not d.get("_err") else []
    if not rel:
        bar["no answer"] += 1
        mb = None
    else:
        ac = (rel[0].get("artist-credit") or [{}])[0].get("artist") or {}
        mb = ac.get("id")
        if a["mb_albumartistid"] and mb == a["mb_albumartistid"]:
            bar["exact id match"] += 1
        elif (ac.get("name") or "").casefold() == want:
            bar["name match (id differs/absent)"] += 1
        else:
            bar["WRONG"] += 1
    print(f"  {(a['albumartist'] or '?')[:22]:<22} "
          f"isrc[{len(names)}]={(names[0][0][:18] if names else '-'):<18} "
          f"vote={(Counter(n for n,_ in names).most_common(1)[0][0][:18] if names else '-'):<18} "
          f"barcode={'ok' if mb else '-'}")

print("\n=== ISRC -> Deezer artist ===")
for k, v in isrc_single.most_common():
    print(f"  first ISRC only : {v:>3}  {k}")
for k, v in isrc_vote.most_common():
    print(f"  majority vote   : {v:>3}  {k}")
print("\n=== barcode -> MusicBrainz release -> artist-credit ===")
for k, v in bar.most_common():
    print(f"  {v:>3}  {k}")
