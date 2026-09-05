"""Both import-resolution routes for a Spotify playlist, run over the proxy pool.

MUST RUN INSIDE THE SEEKR CONTAINER: PROXY_URL is a tailnet address the Windows
host does not route, and the Spotify session is bound to the capturing egress IP.

Uses the SHIPPED clients with `rate_limit_profile="proxy"`, so each worker
borrows its own lane and each lane pins to one exit IP. That is what makes
parallelism legitimate here rather than rude: MusicBrainz's 1 req/s floor is
enforced *per lane*, so 15 lanes is 15 req/s across 15 distinct IPs, not 15 req/s
from one. Serial, 720 artists would take 26 minutes; this is the same work
inside two.

Routes measured:
  A. spotify artist id -> MB artist   (url?resource=...&inc=artist-rels)
  B. track -> Deezer search (duration-gated) -> ISRC -> artist

Usage (inside the container):
    python probe_playlist_routes_parallel.py [n_artists] [n_tracks]
"""
import json
import os
import random
import re
import sys
import unicodedata
from collections import Counter
from concurrent.futures import ThreadPoolExecutor

sys.path.insert(0, "/app")
from sources.musicbrainz import MusicBrainzClient                # noqa: E402
from sources.deezer import DeezerClient                          # noqa: E402

UA = "seekr-identity-probe/1.0 ( you@example.com )"
PROXY = os.environ.get("PROXY_URL") or "http://100.64.10.14:3128"
LANES = int(os.environ.get("PROXY_IP_COUNT") or 15)
N_ART = int(sys.argv[1]) if len(sys.argv) > 1 else 300
N_TRK = int(sys.argv[2]) if len(sys.argv) > 2 else 300
TOL = 3.0

kw = dict(proxy_url=PROXY, rate_limit_profile="proxy", proxy_ip_count=LANES)
mbc = MusicBrainzClient("", UA, **kw)
dzc = DeezerClient(os.environ.get("DEEZER_TOKEN", ""), UA, **kw)
print(f"proxy={PROXY}  lanes={LANES}\n")

tracks = json.load(open("/data/spotify_tracks.json", encoding="utf-8"))
arts = json.load(open("/data/spotify_artists.json", encoding="utf-8"))
random.seed(20260803)

# --------------------------------------------------------------- credit match
LIST_SEP = re.compile(r"\s*[,;]\s*")
PUNCT_SEP = re.compile(r"\s*[,;&×•]\s*")
COLLAB_SEP = re.compile(
    r"\s*[,;&×•]\s*|\s+w?[+/_]\s+"
    r"|\s+(?:feat|ft|featuring|vs|versus|v|and|with|meets?|presents?|pres|x)"
    r"\b\.{0,3}'?s?\s+", re.IGNORECASE)


def norm(s):
    s = unicodedata.normalize("NFKD", (s or "").lower())
    s = "".join(ch for ch in s if not unicodedata.combining(ch))
    s = re.sub(r"\(.*?\)|\[.*?\]", " ", s)
    return re.sub(r"[^a-z0-9]+", "", s)


def credit_matches(got, credit):
    if norm(got) == norm(credit):
        return True
    for sep in (LIST_SEP, PUNCT_SEP, COLLAB_SEP):
        parts = [p for p in sep.split(credit or "") if p.strip()]
        if len(parts) > 1 and any(norm(got) == norm(p) for p in parts):
            return True
    return False


# ------------------------------------------- A. spotify artist id -> MB artist
sample_a = random.sample(sorted(arts), min(N_ART, len(arts)))
print(f"[A] {len(sample_a)} of {len(arts)} spotify artist ids -> MusicBrainz")


def one_artist(sid):
    d = mbc.get("/url", params={
        "resource": f"https://open.spotify.com/artist/{sid}",
        "inc": "artist-rels"})
    if d is None:
        return "no MB url / request failed"
    rel = [(r.get("artist") or {}) for r in (d.get("relations") or [])]
    return "RESOLVED" if [a for a in rel if a.get("id")] else "url known, no artist"


with ThreadPoolExecutor(max_workers=LANES) as ex:
    va = Counter(ex.map(one_artist, sample_a))
tot_a = sum(va.values())
for k, n in va.most_common():
    print(f"    {k:28} {n:5}  ({n*100/max(tot_a,1):5.1f}%)")
print(f"  -> RESOLVED {va['RESOLVED']}/{tot_a} = "
      f"{va['RESOLVED']*100/max(tot_a,1):.1f}%")

# --------------------------------- B. track -> deezer -> ISRC (the 5.9b bridge)
sample_b = random.sample(tracks, min(N_TRK, len(tracks)))
print(f"\n[B] {len(sample_b)} of {len(tracks)} tracks -> Deezer -> ISRC")
# NOT the production rule, and do not copy it into anything that ships.
# `\s*-\s*` requires no whitespace around the hyphen, so it strips inside
# hyphenated words: "Spider-Man Theme - Remix" -> "Spider", "Wolf-Man - Radio
# Edit" -> "Wolf". The shipped fold is `sync._SONG_VARIANT_TAIL`, built from
# `trackbridge.MIX_TAIL_WORDS`, which requires the spaces and yields
# "Spider-Man Theme". Left as-is only so this probe's recorded numbers stay
# comparable with the runs that produced them.
_MIX_TAIL = re.compile(
    r"\s*-\s*.*\b(mix|remix|edit|version|remaster(ed)?|dub|instrumental)\b.*$",
    re.IGNORECASE)


def one_track(t):
    primary = t["artists"][0] if t["artists"] else ""
    if norm(primary).startswith("variousartists"):
        return ("skipped: various artists", None)
    titles = [t["title"]]
    stripped = _MIX_TAIL.sub("", t["title"]).strip()
    if stripped and stripped != t["title"]:
        titles.append(stripped)
    for ti in titles:
        d = dzc.get("/search/track", {"q": f'artist:"{primary}" track:"{ti}"',
                                      "limit": 10})
        hits = (d or {}).get("data") or []
        want = t.get("duration_s")
        within = [h for h in hits
                  if want and abs(float(h.get("duration") or 0) - want) <= TOL]
        if not within:
            continue
        pick = within[0]
        got = ((pick.get("artist") or {}).get("name") or "")
        ok = credit_matches(got, ", ".join(t["artists"]))
        full = dzc.get(f"/track/{pick['id']}")
        isrc = (full or {}).get("isrc")
        tag = "resolved" if ok else "artist DIFFERS"
        if ti != t["title"]:
            tag += " (after mix-tail strip)"
        return (tag, isrc)
    return ("no duration-matched candidate", None)


with ThreadPoolExecutor(max_workers=LANES) as ex:
    res = list(ex.map(one_track, sample_b))
vb = Counter(r[0] for r in res)
tot_b = sum(vb.values())
for k, n in vb.most_common():
    print(f"    {k:38} {n:5}  ({n*100/max(tot_b,1):5.1f}%)")
resolved = sum(n for k, n in vb.items() if k.startswith("resolved"))
withisrc = sum(1 for k, i in res if i and k.startswith("resolved"))
print(f"  -> artist resolved {resolved}/{tot_b} = {resolved*100/max(tot_b,1):.1f}%")
print(f"  -> of those, ISRC obtained {withisrc}/{max(resolved,1)} = "
      f"{withisrc*100/max(resolved,1):.1f}%")

json.dump([{"verdict": k, "isrc": i} for k, i in res],
          open("/data/spotify_bridge_out.json", "w", encoding="utf-8"))
mbc.close()
dzc.close()
