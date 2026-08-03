"""P0.5b -- does the Last.fm tag importer's reference set identify its artists?

Last.fm hands `_import_artist_list` a `{"name", "mbid"}` pair and throws the
*tag* away (spec section 5.2). Its own docstring says `mbid` is "empty for many
artists", and for those entries the tag is the entire reference set. So this
measures both halves of the question:

  1. FILL   -- how often does Last.fm supply an MBID at all, by tag and by depth?
  2. RESCUE -- for the entries with no MBID, is the name even ambiguous on
               MusicBrainz, and where it is, would the tag pick the right
               candidate?

(2) is the one that decides R16. If same-named MB candidates carry disjoint tag
sets, carrying the tag through rescues the residue. If they share tags, the tag
is decoration and those entries must be reported rather than added.

Reads the key from the LASTFM_API_KEY environment variable. Never hardcode it:
this file is committed.

Usage:
  $env:LASTFM_API_KEY="..."; py -3.14 probe_lastfm_reference_set.py [limit]
"""
import json
import os
import sys
import time
import urllib.parse
import urllib.request
from collections import Counter

REPO = r"C:\Users\you\PycharmProjects\seekr"
sys.path.insert(0, REPO)
from sources.lastfm import LastfmClient                 # noqa: E402

UA = "seekr-identity-probe/1.0 ( you@example.com )"
MB_UA = {"User-Agent": UA}
LIMIT = int(sys.argv[1]) if len(sys.argv) > 1 else 200
MB_PAUSE = 2.2
MAX_RESIDUE = 25                  # MB is 1 req/s; bound the second half

KEY = os.environ.get("LASTFM_API_KEY", "").strip()
if not KEY:
    sys.exit("set LASTFM_API_KEY in the environment")

TAGS = ["electronic", "rock", "jazz", "hip-hop", "metal", "ambient",
        "drum and bass", "classical"]
SEEDS = ["Radiohead", "Aphex Twin", "Miles Davis"]

lf = LastfmClient(KEY, UA)


def mb(path, params):
    url = f"https://musicbrainz.org/ws/2/{path}?" + urllib.parse.urlencode(
        {**params, "fmt": "json"})
    for attempt in range(3):
        try:
            with urllib.request.urlopen(
                    urllib.request.Request(url, headers=MB_UA), timeout=30) as r:
                out = json.load(r)
            time.sleep(MB_PAUSE)
            return out
        except Exception as exc:                        # noqa: BLE001 - probe
            if attempt == 2:
                time.sleep(MB_PAUSE)
                return {"_err": f"{type(exc).__name__}: {exc}"}
            time.sleep(MB_PAUSE * 2)                    # a 503 is rate limiting
    return {"_err": "unreachable"}


def norm(s):
    return "".join(ch.lower() for ch in (s or "") if ch.isalnum())


def fill(entries):
    return sum(1 for e in entries if (e.get("mbid") or "").strip()), len(entries)


# ------------------------------------------------------------ 1. FILL
print(f"[1] tag.gettopartists MBID fill (limit={LIMIT})\n")
print(f"  {'tag':18} {'with mbid':>12}   {'fill':>6}")
residue = []            # (name, tag) for entries with no mbid
tot_got = tot_all = 0
for tag in TAGS:
    entries = lf.top_artists_for_tag(tag, LIMIT)
    got, tot = fill(entries)
    tot_got += got
    tot_all += tot
    pct = f"{got*100/tot:5.1f}%" if tot else "  n/a"
    print(f"  {tag:18} {got:5}/{tot:<6} {pct}")
    for e in entries:
        if not (e.get("mbid") or "").strip():
            residue.append((e["name"], tag))

print(f"\n  {'TOTAL':18} {tot_got:5}/{tot_all:<6} "
      f"{tot_got*100/max(tot_all,1):5.1f}%")

print("\n  by depth into the ranking (tag=rock)")
for off in (0, 200, 500):
    entries = lf.top_artists_for_tag("rock", LIMIT, offset=off)
    got, tot = fill(entries)
    pct = f"{got*100/tot:5.1f}%" if tot else "  n/a"
    print(f"    offset={off:<4} {got:5}/{tot:<6} {pct}")

print("\n[2] artist.getsimilar MBID fill")
for seed in SEEDS:
    entries = lf.similar_artists(seed, 100)
    got, tot = fill(entries)
    pct = f"{got*100/tot:5.1f}%" if tot else "  n/a"
    print(f"  similar to {seed:14} {got:4}/{tot:<5} {pct}")

# --------------------------------------------------- 2. RESCUE the residue
print(f"\n[3] the no-MBID residue: {len(residue)} entries; "
      f"probing the first {MAX_RESIDUE} against MusicBrainz\n")
probe = residue[:MAX_RESIDUE]
verdict = Counter()
rescued = Counter()
examples = []

for name, tag in probe:
    data = mb("artist", {"query": f'artist:"{name}"', "limit": 10})
    if data.get("_err"):
        verdict["MB search failed"] += 1
        continue
    arts = data.get("artists") or []
    exact = [a for a in arts if norm(a.get("name")) == norm(name)]
    if not exact:
        verdict["no exact MB match at all"] += 1
        continue
    if len(exact) == 1:
        verdict["unambiguous on MB (1 exact match)"] += 1
        continue
    verdict[f"AMBIGUOUS on MB (>1 exact match)"] += 1

    # Does the import tag pick exactly one of them?
    hits = []
    for a in exact[:4]:
        d = mb(f"artist/{a['id']}", {"inc": "tags+genres"})
        if d.get("_err"):
            hits.append(None)
            continue
        names_ = {(x.get("name") or "").lower()
                  for x in (d.get("tags") or []) if (x.get("count") or 0) > 0}
        names_ |= {(x.get("name") or "").lower() for x in (d.get("genres") or [])}
        hits.append(names_)
    usable = [h for h in hits if h is not None]
    matching = [h for h in usable if tag.lower() in h]
    if len(matching) == 1:
        rescued["tag picks exactly ONE candidate"] += 1
        examples.append((name, tag, "RESCUED", usable))
    elif len(matching) == 0:
        rescued["tag matches NO candidate"] += 1
        examples.append((name, tag, "no match", usable))
    else:
        rescued["tag matches SEVERAL candidates"] += 1
        examples.append((name, tag, "still ambiguous", usable))

print("  MB ambiguity of the no-MBID residue:")
for k, v in verdict.most_common():
    print(f"    {k:38} {v:4}  ({v*100/max(len(probe),1):5.1f}%)")

amb = sum(rescued.values())
if amb:
    print(f"\n  of the {amb} genuinely ambiguous, does the tag decide?")
    for k, v in rescued.most_common():
        print(f"    {k:38} {v:4}  ({v*100/amb:5.1f}%)")
    print("\n  examples:")
    for name, tag, kind, sets in examples[:8]:
        shown = " | ".join(",".join(sorted(s)[:3]) or "(none)" for s in sets[:3])
        print(f"    [{kind:15}] {name[:20]:20} tag={tag:12} -> {shown[:70]}")

print("\n" + "=" * 74)
print("VERDICT")
print(f"  Last.fm tag charts supply an MBID for "
      f"{tot_got*100/max(tot_all,1):.1f}% of entries")
unamb = verdict["unambiguous on MB (1 exact match)"]
noexact = verdict["no exact MB match at all"]
print(f"  of the residue, {unamb} of {len(probe)} names are unambiguous on MB"
      f" ({unamb*100/max(len(probe),1):.1f}%) -- a plain search is safe there")
print(f"  {noexact} had no exact MB match at all -- these cannot be added by name")
if amb:
    good = rescued["tag picks exactly ONE candidate"]
    print(f"  of the genuinely ambiguous, the tag decides {good}/{amb}"
          f" = {good*100/amb:.1f}%")
lf.close()
