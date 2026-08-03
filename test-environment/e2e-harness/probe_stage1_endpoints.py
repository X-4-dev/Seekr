"""P0.1 -- do the six Stage 1 release-lookup endpoints actually answer?

The release-first design (spec 2026-08-02, section 5.3) rests on being able to
hand a source a globally unique release key we read off our own audio, and get
back the release -- and thence its artist -- without ever using a name.

Two of the six routes are already known to respond (Deezer ISRC, MusicBrainz
ISRC). The other four are asserted from documentation and have never been run:

    Deezer      /album/upc:{barcode}
    MusicBrainz /ws/2/release?query=barcode:{b}
    MusicBrainz /ws/2/release?query=catno:{c} AND label:{l}
    Discogs     /database/search?barcode={b}
    Discogs     /database/search?catno={c}&label={l}

For each route this reports:
  * ANSWERED -- the share of real keys from our collection that return a release
  * AGREED   -- of those, the share whose credited artist matches what beets
                recorded for the same album (only checkable where the namespaces
                line up; reported as a separate denominator)

Decision rule fixed in advance (spec section 8, P0.1): a route answering for
fewer than 50% of the keys we hold for it is not a Stage 1 route.

Barcodes are tried in several shapes, because UPC-12 / EAN-13 zero-padding is a
formatting accident and we are testing the route, not the padding.

Usage:  PYTHONIOENCODING=utf-8 py -3.14 probe_stage1_endpoints.py [n]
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
N = int(sys.argv[1]) if len(sys.argv) > 1 else 30
UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-", re.I)

# Discogs needs a token; read it the same way the app does.
DISCOGS_TOKEN = ""
for envfile in (os.path.join(REPO, ".env"),):
    if os.path.exists(envfile):
        for line in open(envfile, encoding="utf-8", errors="replace"):
            if line.startswith("DISCOGS_TOKEN="):
                DISCOGS_TOKEN = line.split("=", 1)[1].strip()

PAUSE = {"deezer": 0.4, "musicbrainz": 2.2, "discogs": 1.2}


def get(url, source):
    """One request. Returns parsed JSON, or {'_err': ...}."""
    try:
        req = urllib.request.Request(url, headers=UA)
        with urllib.request.urlopen(req, timeout=30) as r:
            out = json.load(r)
    except Exception as exc:                      # noqa: BLE001 - probe
        out = {"_err": f"{type(exc).__name__}: {exc}"}
    time.sleep(PAUSE[source])
    return out


def barcode_variants(b):
    """UPC-12 and EAN-13 are the same number with different padding."""
    b = re.sub(r"\D", "", b or "")
    if not b:
        return []
    out = [b]
    if len(b) < 13:
        out.append(b.zfill(13))
    if len(b) < 12:
        out.append(b.zfill(12))
    out.append(b.lstrip("0") or b)
    seen, uniq = set(), []
    for v in out:
        if v not in seen:
            seen.add(v)
            uniq.append(v)
    return uniq


# ---------------------------------------------------------------- sampling
c = sqlite3.connect(f"file:{BEETS}?mode=ro&immutable=1", uri=True)
c.row_factory = sqlite3.Row
ds = {r[0]: r[1] for r in c.execute(
    "SELECT entity_id, value FROM album_attributes WHERE key='data_source'")}


def sample(where, extra_cols="", n=N):
    rows = [dict(r) for r in c.execute(f"""
        SELECT a.id, a.albumartist, a.album, a.barcode, a.catalognum, a.label,
               a.mb_albumartistid {extra_cols}
          FROM albums a
         WHERE a.comp = 0 AND a.albumartist NOT LIKE '%Various%' AND {where}
    """)]
    random.seed(20260803)
    return random.sample(rows, min(n, len(rows)))


def one_isrc(album_id):
    r = c.execute("SELECT isrc FROM items WHERE album_id=? AND isrc IS NOT NULL"
                  " AND isrc<>'' LIMIT 1", (album_id,)).fetchone()
    return r[0] if r else None


results = {}


def record(route, answered, checked, agreed, notes):
    results[route] = (answered, checked, agreed, notes)
    pct = f"{answered * 100 // max(len(notes['tried']), 1)}%"
    print(f"  -> ANSWERED {answered}/{len(notes['tried'])} ({pct})"
          f"   AGREED {agreed}/{checked}")


# ------------------------------------------------------- 1. Deezer / ISRC
print(f"\n[1/6] Deezer  /track/isrc:  (n={N})")
alb = sample("EXISTS (SELECT 1 FROM items i WHERE i.album_id=a.id"
             " AND i.isrc IS NOT NULL AND i.isrc<>'')")
ans = chk = agr = 0
tried = []
for a in alb:
    code = one_isrc(a["id"])
    if not code:
        continue
    tried.append(code)
    d = get(f"https://api.deezer.com/track/isrc:{code}", "deezer")
    if d.get("_err") or d.get("error") or not d.get("artist"):
        continue
    ans += 1
    if ds.get(a["id"]) == "Deezer" and a["mb_albumartistid"]:
        chk += 1
        if str(d["artist"].get("id")) == str(a["mb_albumartistid"]):
            agr += 1
record("deezer/isrc", ans, chk, agr, {"tried": tried})

# -------------------------------------------------------- 2. Deezer / UPC
print(f"\n[2/6] Deezer  /album/upc:  (n={N})")
alb = sample("a.barcode IS NOT NULL AND a.barcode<>''")
ans = chk = agr = 0
tried = []
for a in alb:
    variants = barcode_variants(a["barcode"])
    if not variants:
        continue
    tried.append(a["barcode"])
    hit = None
    for v in variants:
        d = get(f"https://api.deezer.com/album/upc:{v}", "deezer")
        if not d.get("_err") and not d.get("error") and d.get("artist"):
            hit = d
            break
    if hit is None:
        continue
    ans += 1
    if ds.get(a["id"]) == "Deezer" and a["mb_albumartistid"]:
        chk += 1
        if str(hit["artist"].get("id")) == str(a["mb_albumartistid"]):
            agr += 1
record("deezer/upc", ans, chk, agr, {"tried": tried})

# -------------------------------------------------- 3. MusicBrainz / ISRC
print(f"\n[3/6] MusicBrainz  /ws/2/isrc/  (n={N})")
alb = sample("EXISTS (SELECT 1 FROM items i WHERE i.album_id=a.id"
             " AND i.isrc IS NOT NULL AND i.isrc<>'')")
ans = chk = agr = 0
tried = []
for a in alb:
    code = one_isrc(a["id"])
    if not code:
        continue
    tried.append(code)
    d = get(f"https://musicbrainz.org/ws/2/isrc/{code}"
            f"?inc=artist-credits&fmt=json", "musicbrainz")
    recs = d.get("recordings") or []
    if d.get("_err") or not recs:
        continue
    credits = (recs[0].get("artist-credit") or [])
    if not credits:
        continue
    ans += 1
    got = (credits[0].get("artist") or {}).get("id")
    if UUID.match(a["mb_albumartistid"] or ""):
        chk += 1
        if got == a["mb_albumartistid"]:
            agr += 1
record("mb/isrc", ans, chk, agr, {"tried": tried})

# ----------------------------------------------- 4. MusicBrainz / barcode
print(f"\n[4/6] MusicBrainz  ?query=barcode:  (n={N})")
alb = sample("a.barcode IS NOT NULL AND a.barcode<>''")
ans = chk = agr = 0
tried = []
for a in alb:
    variants = barcode_variants(a["barcode"])
    if not variants:
        continue
    tried.append(a["barcode"])
    hit = None
    for v in variants:
        q = urllib.parse.quote(f"barcode:{v}")
        d = get(f"https://musicbrainz.org/ws/2/release?query={q}&fmt=json",
                "musicbrainz")
        rel = (d.get("releases") or [])
        if rel and (rel[0].get("artist-credit")):
            hit = rel[0]
            break
    if hit is None:
        continue
    ans += 1
    got = ((hit["artist-credit"][0] or {}).get("artist") or {}).get("id")
    if UUID.match(a["mb_albumartistid"] or ""):
        chk += 1
        if got == a["mb_albumartistid"]:
            agr += 1
record("mb/barcode", ans, chk, agr, {"tried": tried})

# ------------------------------------------ 5. MusicBrainz / catno + label
print(f"\n[5/6] MusicBrainz  ?query=catno: AND label:  (n={N})")
alb = sample("a.catalognum IS NOT NULL AND a.catalognum<>''"
             " AND a.label IS NOT NULL AND a.label<>''")
ans = chk = agr = 0
tried = []
for a in alb:
    tried.append(f"{a['catalognum']} / {a['label']}")
    q = urllib.parse.quote(
        f'catno:"{a["catalognum"]}" AND label:"{a["label"]}"')
    d = get(f"https://musicbrainz.org/ws/2/release?query={q}&fmt=json",
            "musicbrainz")
    rel = (d.get("releases") or [])
    if not rel or not rel[0].get("artist-credit"):
        continue
    ans += 1
    got = ((rel[0]["artist-credit"][0] or {}).get("artist") or {}).get("id")
    if UUID.match(a["mb_albumartistid"] or ""):
        chk += 1
        if got == a["mb_albumartistid"]:
            agr += 1
record("mb/catno+label", ans, chk, agr, {"tried": tried})

# --------------------------------------------------- 6. Discogs / barcode
print(f"\n[6/6] Discogs  /database/search?barcode=  (n={N})")
if not DISCOGS_TOKEN:
    print("  !! no DISCOGS_TOKEN in .env -- skipped")
    record("discogs/barcode", 0, 0, 0, {"tried": []})
else:
    alb = sample("a.barcode IS NOT NULL AND a.barcode<>''")
    ans = chk = agr = 0
    tried = []
    for a in alb:
        variants = barcode_variants(a["barcode"])
        if not variants:
            continue
        tried.append(a["barcode"])
        rel_id = None
        for v in variants:
            u = ("https://api.discogs.com/database/search?barcode="
                 f"{urllib.parse.quote(v)}&type=release&token={DISCOGS_TOKEN}")
            d = get(u, "discogs")
            res = d.get("results") or []
            if res:
                rel_id = res[0].get("id")
                break
        if not rel_id:
            continue
        ans += 1
        # resolve the release to its artist ids (not names)
        rd = get(f"https://api.discogs.com/releases/{rel_id}"
                 f"?token={DISCOGS_TOKEN}", "discogs")
        arts = rd.get("artists") or []
        if arts and ds.get(a["id"]) == "Discogs" and a["mb_albumartistid"]:
            chk += 1
            if str(arts[0].get("id")) == str(a["mb_albumartistid"]):
                agr += 1
    record("discogs/barcode", ans, chk, agr, {"tried": tried})

# ---------------------------------------------- 7. Discogs / catno + label
print(f"\n[7/7] Discogs  /database/search?catno=&label=  (n={N})")
if not DISCOGS_TOKEN:
    print("  !! no DISCOGS_TOKEN in .env -- skipped")
else:
    alb = sample("a.catalognum IS NOT NULL AND a.catalognum<>''"
                 " AND a.label IS NOT NULL AND a.label<>''")
    ans = chk = agr = 0
    tried = []
    for a in alb:
        tried.append(f"{a['catalognum']} / {a['label']}")
        u = ("https://api.discogs.com/database/search?catno="
             f"{urllib.parse.quote(a['catalognum'])}&label="
             f"{urllib.parse.quote(a['label'])}"
             f"&type=release&token={DISCOGS_TOKEN}")
        d = get(u, "discogs")
        res = d.get("results") or []
        if not res:
            continue
        ans += 1
        rd = get(f"https://api.discogs.com/releases/{res[0]['id']}"
                 f"?token={DISCOGS_TOKEN}", "discogs")
        arts = rd.get("artists") or []
        if arts and ds.get(a["id"]) == "Discogs" and a["mb_albumartistid"]:
            chk += 1
            if str(arts[0].get("id")) == str(a["mb_albumartistid"]):
                agr += 1
    record("discogs/catno+label", ans, chk, agr, {"tried": tried})

# ------------------------------------------------------------- verdict
print("\n" + "=" * 68)
print(f"{'route':24} {'answered':>12} {'agreed':>14}   verdict (>=50% = Stage 1)")
print("-" * 68)
for route, (ans, chk, agr, notes) in results.items():
    n = len(notes["tried"])
    rate = ans / n if n else 0.0
    agreed = f"{agr}/{chk}" if chk else "n/a"
    print(f"{route:24} {ans:5}/{n:<6} {rate*100:5.1f}% {agreed:>10}   "
          f"{'KEEP' if rate >= 0.5 else 'DROP'}")
