"""P0.5c part 2 -- which route reliably matches a Spotify import to the collection?

Runs on the HOST, against the JSON that probe_spotify_reference_set.py wrote
inside the container (/data/spotify_probe.json -> <repo>/data/spotify_probe.json).

Four candidate routes, measured against a real playlist:

  A. spotify album id -> beets `spotify_album_id`      direct, zero API calls
  B. spotify album id -> MusicBrainz URL relationship  -> MB release -> artist
  C. spotify track id -> Web API external_ids.isrc     -> the section 5.4 key
  D. (artist, title, duration) fuzzy match             the fallback

A and B matter most: A is free and needs no network; B is the same mechanism
that put `spotify_album_id` into beets in the first place (MusicBrainz
`external_ids`), so it should be symmetric and should reach albums we do NOT own.

Usage:  PYTHONIOENCODING=utf-8 py -3.14 probe_spotify_match_routes.py
"""
import json
import os
import sqlite3
import sys
import time
import urllib.parse
import urllib.request
from collections import Counter

REPO = r"C:\Users\you\PycharmProjects\seekr"
PROBE = os.path.join(REPO, "data", "spotify_probe.json")
BEETS = os.path.join(REPO, "beets-diagnostics", "beets.db").replace(os.sep, "/")
UA = {"User-Agent": "seekr-identity-probe/1.0 ( you@example.com )"}
MB_PAUSE = 2.2

data = json.load(open(PROBE, encoding="utf-8"))
tracks = data["tracks"]
print(f"playlist {data['playlist']}: {len(tracks)} tracks\n")

albums = {}
for t in tracks:
    u = t.get("album_uri") or ""
    if u.startswith("spotify:album:"):
        albums.setdefault(u.rsplit(":", 1)[-1], t)
print(f"unique spotify albums: {len(albums)}")


def mb(path, params):
    url = f"https://musicbrainz.org/ws/2/{path}?" + urllib.parse.urlencode(
        {**params, "fmt": "json"})
    for attempt in range(3):
        try:
            with urllib.request.urlopen(
                    urllib.request.Request(url, headers=UA), timeout=30) as r:
                out = json.load(r)
            time.sleep(MB_PAUSE)
            return out
        except urllib.error.HTTPError as e:
            if e.code == 404:
                time.sleep(MB_PAUSE)
                return {"_404": True}
            if attempt == 2:
                time.sleep(MB_PAUSE)
                return {"_err": f"HTTP {e.code}"}
            time.sleep(MB_PAUSE * 2)
        except Exception as exc:                          # noqa: BLE001
            if attempt == 2:
                time.sleep(MB_PAUSE)
                return {"_err": f"{type(exc).__name__}: {exc}"}
            time.sleep(MB_PAUSE * 2)
    return {"_err": "unreachable"}


# ---------------------------------------------------- A. direct beets match
print("\n[A] spotify album id -> beets spotify_album_id (zero API calls)")
c = sqlite3.connect(f"file:{BEETS}?mode=ro&immutable=1", uri=True)
c.row_factory = sqlite3.Row
owned = {}
for r in c.execute("SELECT entity_id, value FROM album_attributes "
                   "WHERE key='spotify_album_id'"):
    owned[r["value"]] = r["entity_id"]
for r in c.execute("""SELECT i.album_id AS aid, ia.value AS v
                        FROM item_attributes ia JOIN items i ON i.id=ia.entity_id
                       WHERE ia.key='spotify_album_id'"""):
    owned.setdefault(r["v"], r["aid"])
hitA = [a for a in albums if a in owned]
print(f"    {len(hitA)}/{len(albums)} playlist albums are ALREADY in the "
      f"collection by spotify id ({len(hitA)*100//max(len(albums),1)}%)")
for a in hitA[:5]:
    row = c.execute("SELECT albumartist, album FROM albums WHERE id=?",
                    (owned[a],)).fetchone()
    print(f"      {a} -> {row['albumartist'][:28]:28} | {row['album'][:34]}")

# ------------------------------------- B. MB URL relationship (the real test)
print(f"\n[B] spotify album id -> MusicBrainz URL relationship "
      f"(n={min(len(albums), 30)})")
verdict = Counter()
examples = []
for i, (aid, t) in enumerate(list(albums.items())[:30], 1):
    res = f"https://open.spotify.com/album/{aid}"
    d = mb("url", {"resource": res, "inc": "release-rels"})
    if d.get("_404"):
        verdict["MB has no such URL"] += 1
        continue
    if d.get("_err"):
        verdict["request failed"] += 1
        continue
    rels = d.get("relations") or []
    rel_ids = [(r.get("release") or {}).get("id") for r in rels
               if (r.get("release") or {}).get("id")]
    if not rel_ids:
        verdict["URL known but no release linked"] += 1
        continue
    verdict["RESOLVED to an MB release"] += 1
    if len(examples) < 6:
        examples.append((t.get("artists", ["?"])[0], t.get("album"), rel_ids[0]))

tot = sum(verdict.values())
for k, v in verdict.most_common():
    print(f"    {k:34} {v:4}  ({v*100/max(tot,1):5.1f}%)")
print("    examples:")
for art, alb, rid in examples:
    print(f"      {str(art)[:22]:22} | {str(alb)[:26]:26} -> MB release {rid}")

# ------------------------------------------------------ C. Web API / ISRC
print("\n[C] spotify track id -> Web API external_ids.isrc")
n_isrc = sum(1 for t in tracks if t.get("isrc"))
if n_isrc:
    print(f"    {n_isrc}/{len(tracks)} tracks already carry an ISRC from the probe")
else:
    print("    the container run hit HTTP 429 (rate limited), so no ISRCs were")
    print("    collected. The token was not REJECTED (401) -- it was throttled.")

# ------------------------------------------------------ D. what we get free
print("\n[D] fields the playlist response already carries, per track")
have = Counter()
for t in tracks:
    for k in ("track_id", "album_uri", "title", "artists"):
        if t.get(k):
            have[k] += 1
for k, v in have.most_common():
    print(f"    {k:12} {v}/{len(tracks)}  ({v*100//max(len(tracks),1)}%)")
