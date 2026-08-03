"""P0.5c -- can a Spotify playlist import be matched to the collection?

Spotify is the only import path carrying no MusicBrainz ids (spec section 5.2),
so resolution rests entirely on matching a playlist track into a candidate's
catalogue. Today `SpotifyScrapeClient.fetch_playlist` keeps only
``(artist_names, title)`` and **throws the track's Spotify URI away** -- the
same discard pattern as section 1.4.

This probe asks, in order:

  1. What does the playlist GraphQL response actually carry per item? (Maybe the
     identifier is already in a response we are already paying for.)
  2. Does the captured anonymous web-player token reach the *public Web API*
     (`api.spotify.com/v1/tracks`)? That endpoint returns
     ``external_ids.isrc`` per track and ``external_ids.upc`` per album -- ISRC
     being exactly the key section 5.4 already uses against Deezer and
     MusicBrainz, and which the collection carries on 400,184 tracks.
  3. If so, what share of a real playlist yields an ISRC?

Output is written to /data/spotify_probe.json for host-side matching against
beets.db and seekr.db (the container cannot see those).

MUST RUN INSIDE THE SEEKR CONTAINER -- it needs the bundled Playwright Chromium
and the anonymous token is tied to the egress IP that captured it:

    docker cp probe_spotify_reference_set.py seekr:/tmp/
    docker exec seekr python /tmp/probe_spotify_reference_set.py <playlist-url>
"""
import copy
import json
import sys
from collections import Counter

sys.path.insert(0, "/app")

import requests                                          # noqa: E402
from sources.spotify_scrape import (                     # noqa: E402
    SpotifyScrapeClient, parse_playlist_id, PAGE_SIZE, MAX_PLAYLIST_TRACKS,
)

ARG = sys.argv[1] if len(sys.argv) > 1 else (
    "https://open.spotify.com/playlist/37i9dQZF1DX202yvKb0g9m")
PLAYLIST = parse_playlist_id(ARG)
if not PLAYLIST:
    sys.exit(f"could not parse a playlist id from {ARG!r}")
OUT = "/data/spotify_probe.json"

c = SpotifyScrapeClient()
print(f"playlist: {PLAYLIST}\n")

# ------------------------------------------------------------------
# 1. Capture a session and look at ONE raw item
# ------------------------------------------------------------------
from sources.spotify_scrape import _AuthExpired          # noqa: E402


def query(sess, off, limit=PAGE_SIZE):
    """_query, but recapture once on an expired session (as fetch_playlist does)."""
    global session
    try:
        return sess, c._query(sess, f"spotify:playlist:{PLAYLIST}", off, limit)
    except _AuthExpired:
        print("    cached session expired -> recapturing")
        sess = c._capture_session(PLAYLIST)
        session = sess
        return sess, c._query(sess, f"spotify:playlist:{PLAYLIST}", off, limit)


session = c._load_cached_session() or c._capture_session(PLAYLIST)
print("[1] session loaded")
session, content = query(session, 0)
print("    header keys:", sorted((session.get("headers") or {}).keys()))
auth = (session.get("headers") or {}).get("authorization", "")
print("    authorization:", (auth[:24] + "...") if auth else "(none)")
items = content.get("items") or []
print(f"    totalCount={content.get('totalCount')}  items on page 1={len(items)}")

if not items:
    sys.exit("no items returned; cannot continue")

sample = (items[0].get("itemV2") or {}).get("data") or {}
print("\n[1b] fields available on itemV2.data:")
for k in sorted(sample.keys()):
    v = sample[k]
    prev = v if isinstance(v, (str, int, float, bool, type(None))) else type(v).__name__
    print(f"     {k:22} {str(prev)[:60]}")

# Is there an identifier hiding in there already?
uri = sample.get("uri")
print(f"\n     -> track uri present in the response we already fetch: {uri!r}")
alb = sample.get("albumOfTrack") or {}
print(f"     -> albumOfTrack uri: {(alb.get('uri') if alb else None)!r}")

# ------------------------------------------------------------------
# 2. Collect every track (artists, title, uri) across the playlist
# ------------------------------------------------------------------
print("\n[2] paginating the whole playlist")
tracks = []
offset = 0
total = content.get("totalCount") or 0
page = content
while True:
    for item in page.get("items") or []:
        d = (item.get("itemV2") or {}).get("data") or {}
        u = d.get("uri") or ""
        tid = u.rsplit(":", 1)[-1] if u.startswith("spotify:track:") else None
        artists = [n for a in ((d.get("artists") or {}).get("items") or [])
                   if (n := (a.get("profile") or {}).get("name"))]
        a_of_t = d.get("albumOfTrack") or {}
        if d.get("name"):
            tracks.append({
                "track_id": tid,
                "title": d.get("name"),
                "artists": artists,
                "album": a_of_t.get("name"),
                "album_uri": a_of_t.get("uri"),
            })
    offset += PAGE_SIZE
    if offset >= min(total, MAX_PLAYLIST_TRACKS):
        break
    session, page = query(session, offset)

withid = sum(1 for t in tracks if t["track_id"])
print(f"    {len(tracks)} tracks; {withid} carry a spotify track id "
      f"({withid*100//max(len(tracks),1)}%)")

# ------------------------------------------------------------------
# 3. Does the anonymous token reach the public Web API?
# ------------------------------------------------------------------
print("\n[3] testing the captured token against api.spotify.com/v1/tracks")
hdrs = {k: v for k, v in (session.get("headers") or {}).items()
        if k in ("authorization", "client-token", "user-agent",
                 "app-platform", "spotify-app-version")}
ids = [t["track_id"] for t in tracks if t["track_id"]][:50]
r = requests.get("https://api.spotify.com/v1/tracks",
                 params={"ids": ",".join(ids)}, headers=hdrs, timeout=30)
print(f"    HTTP {r.status_code}")
webapi_ok = r.status_code == 200
if not webapi_ok:
    print("    body:", r.text[:300])
else:
    body = r.json()
    got = [t for t in (body.get("tracks") or []) if t]
    isrcs = [(t.get("external_ids") or {}).get("isrc") for t in got]
    print(f"    returned {len(got)} tracks; "
          f"{sum(1 for i in isrcs if i)} carry an ISRC")
    print(f"    example: {got[0].get('name')!r} -> {isrcs[0]!r}")

# ------------------------------------------------------------------
# 4. Full ISRC sweep
# ------------------------------------------------------------------
if webapi_ok:
    print("\n[4] fetching ISRCs for every track (50 per request)")
    by_id = {}
    allids = [t["track_id"] for t in tracks if t["track_id"]]
    for i in range(0, len(allids), 50):
        chunk = allids[i:i + 50]
        rr = requests.get("https://api.spotify.com/v1/tracks",
                          params={"ids": ",".join(chunk)}, headers=hdrs,
                          timeout=30)
        if rr.status_code != 200:
            print(f"    batch {i//50}: HTTP {rr.status_code} -- stopping")
            break
        for t in (rr.json().get("tracks") or []):
            if not t:
                continue
            by_id[t["id"]] = {
                "isrc": (t.get("external_ids") or {}).get("isrc"),
                "duration_ms": t.get("duration_ms"),
                "album_name": (t.get("album") or {}).get("name"),
                "album_id": (t.get("album") or {}).get("id"),
            }
    for t in tracks:
        extra = by_id.get(t["track_id"] or "", {})
        t.update(extra)
    n_isrc = sum(1 for t in tracks if t.get("isrc"))
    print(f"    {n_isrc}/{len(tracks)} tracks have an ISRC "
          f"({n_isrc*100//max(len(tracks),1)}%)")
    n_dur = sum(1 for t in tracks if t.get("duration_ms"))
    print(f"    {n_dur}/{len(tracks)} have a duration")

# ------------------------------------------------------------------
with open(OUT, "w", encoding="utf-8") as f:
    json.dump({"playlist": PLAYLIST, "webapi_ok": webapi_ok,
               "tracks": tracks}, f, indent=1)
print(f"\nwrote {OUT}  ({len(tracks)} tracks)")

uniq = Counter()
for t in tracks:
    for a in t["artists"]:
        uniq[a] += 1
print(f"unique credited artists: {len(uniq)}")
c.close()
