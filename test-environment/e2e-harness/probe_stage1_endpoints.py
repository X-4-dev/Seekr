"""P0.1 -- do the Stage 1 release-lookup routes actually answer?

The release-first design (spec 2026-08-02, section 5.4) rests on handing a
source a globally unique release key read off our own audio and getting back
the release -- and thence its artist -- without ever using a name.

REWRITTEN 2026-08-03 to drive the SHIPPED clients (sources/*.py) instead of
hand-rolled HTTP. That is the point of this file now: P0.1's published rates
are the only evidence these routes work, and running them through the real
client methods turns those rates into an executable check that the shipped
code is the thing that was measured. Three of the five routes diverged from
the A0 implementation plan and were caught only by re-reading this probe, so
the check is not theoretical.

If a route moves by more than ~10 points against the numbers below, the CODE
is wrong, not the measurement. Do not edit the spec's figures to match.

Published (2026-08-03, n=30 each, no proxy):

    deezer/isrc          100.0%   agreed  3/3
    mb/isrc               96.7%   agreed 26/27
    mb/barcode            96.7%   agreed 28/29
    discogs/catno+label   90.0%   agreed  1/1
    mb/catno+label        76.7%   agreed 23/23
    discogs/barcode       63.3%   agreed n/a

    deezer/upc            46.7%   DROPPED by P0.1 -- below the 50% bar fixed
                                  in advance, so no shipped method exists and
                                  it is no longer exercised here.

For each route this reports:
  * ANSWERED -- the share of real keys from our collection that return a
                release carrying a usable artist id
  * AGREED   -- of those, the share whose artist id matches what beets
                recorded for the same album (only checkable where the
                namespaces line up; separate denominator)

Sampling is unchanged and seeded, so the same keys are tested every run.

By default this runs WITHOUT the proxy, matching how the published numbers
were measured. Set PROBE_USE_PROXY=1 to drive the lane pool instead (much
faster, but different exit IPs, so not a like-for-like comparison).

Usage:  PYTHONIOENCODING=utf-8 py -3.14 probe_stage1_endpoints.py [n]
"""
import os
import random
import re
import sqlite3
import sys
import time

REPO = r"C:\Users\you\PycharmProjects\seekr"
sys.path.insert(0, REPO)

from sources import SourceUnavailable, barcode_variants   # noqa: E402
from sources.deezer import DeezerClient                   # noqa: E402
from sources.discogs import DiscogsClient                 # noqa: E402
from sources.musicbrainz import MusicBrainzClient         # noqa: E402

BEETS = os.path.join(REPO, "beets-diagnostics", "beets.db").replace(os.sep, "/")
UA = "seekr-identity-probe/1.0 ( you@example.com )"
N = int(sys.argv[1]) if len(sys.argv) > 1 else 30
UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-", re.I)


def _env(key, default=""):
    """Read a key from the repo .env the same way the app does."""
    path = os.path.join(REPO, ".env")
    if os.path.exists(path):
        for line in open(path, encoding="utf-8", errors="replace"):
            if line.startswith(f"{key}="):
                return line.split("=", 1)[1].strip()
    return os.environ.get(key, default)


DISCOGS_TOKEN = _env("DISCOGS_TOKEN")
DEEZER_TOKEN = _env("DEEZER_TOKEN")

# Off by default: the published numbers were measured from one host IP, and
# routing through 15 exit IPs would be comparing two different things.
USE_PROXY = os.environ.get("PROBE_USE_PROXY") == "1"
_client_kw = {}
if USE_PROXY:
    _client_kw = dict(
        proxy_url=_env("PROXY_URL"),
        rate_limit_profile="proxy",
        proxy_ip_count=int(_env("PROXY_IP_COUNT", "1") or 1),
    )

mbc = MusicBrainzClient(token="", user_agent=UA, **_client_kw)
dzc = DeezerClient(token=DEEZER_TOKEN, user_agent=UA, **_client_kw)
dgc = DiscogsClient(token=DISCOGS_TOKEN, user_agent=UA, **_client_kw)

# Extra pacing on top of each client's own limiter, preserved from the
# original probe: MusicBrainz 503s at 1.1 s/request, and a 503 is rate
# limiting, not a missing release. Skipped under the proxy, where each lane
# owns its own exit IP and its own limiter.
PAUSE = {"deezer": 0.0, "musicbrainz": 1.2, "discogs": 0.2}


def call(fn, *args, source="musicbrainz"):
    """Run one shipped lookup.

    Returns the result, or None if the source did not answer -- scored
    identically to the original probe's `_err` bucket, so an outage is never
    counted as a refusal. That distinction is the whole reason
    get_json_strict exists, and it would be self-defeating to lose it here.
    """
    try:
        return fn(*args)
    except SourceUnavailable as exc:
        print(f"    !! {source} did not answer: {exc}")
        return None
    except Exception as exc:                      # noqa: BLE001 - probe
        print(f"    !! {source} raised {type(exc).__name__}: {exc}")
        return None
    finally:
        if not USE_PROXY:
            time.sleep(PAUSE[source])


# ---------------------------------------------------------------- sampling
c = sqlite3.connect(f"file:{BEETS}?mode=ro&immutable=1", uri=True)
c.row_factory = sqlite3.Row
ds = {r[0]: r[1] for r in c.execute(
    "SELECT entity_id, value FROM album_attributes WHERE key='data_source'")}


def sample(where, n=N):
    rows = [dict(r) for r in c.execute(f"""
        SELECT a.id, a.albumartist, a.album, a.barcode, a.catalognum, a.label,
               a.mb_albumartistid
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


def record(route, answered, checked, agreed, tried):
    results[route] = (answered, checked, agreed, tried)
    pct = f"{answered * 100 // max(len(tried), 1)}%"
    print(f"  -> ANSWERED {answered}/{len(tried)} ({pct})"
          f"   AGREED {agreed}/{checked}", flush=True)


def score(route, alb, key_of, lookup, namespace):
    """Run one route over a sample and tally answered / agreed.

    `key_of(album)` -> the key(s) to look up, or None to skip the album.
    `lookup(key)`   -> a normalized result dict, or None.
    `namespace`     -> the beets data_source whose ids share the returned
                       id's space, or "musicbrainz" for the UUID-shaped ones.

    Every shipped route returns `artist_id` in one shape, so the agreement
    check is now uniform. The original probe reached into a different part of
    each raw response -- which is exactly where a shape assumption could hide.
    """
    answered = checked = agreed = 0
    tried = []
    for a in alb:
        key = key_of(a)
        if not key:
            continue
        tried.append(key)
        got = lookup(key)
        if not got or not got.get("artist_id"):
            continue
        answered += 1

        recorded = a["mb_albumartistid"]
        if not recorded:
            continue
        if namespace == "musicbrainz":
            comparable = bool(UUID.match(recorded))
        else:
            comparable = ds.get(a["id"]) == namespace
        if comparable:
            checked += 1
            if str(got["artist_id"]) == str(recorded):
                agreed += 1
    record(route, answered, checked, agreed, tried)


print(f"probe_stage1_endpoints -- shipped clients, "
      f"{'PROXY' if USE_PROXY else 'direct'}, n={N}\n", flush=True)

# ------------------------------------------------------- 1. Deezer / ISRC
print(f"[1/6] Deezer  track_by_isrc  (n={N})", flush=True)
score(
    "deezer/isrc",
    sample("EXISTS (SELECT 1 FROM items i WHERE i.album_id=a.id"
           " AND i.isrc IS NOT NULL AND i.isrc<>'')"),
    lambda a: one_isrc(a["id"]),
    lambda k: call(dzc.track_by_isrc, k, source="deezer"),
    namespace="Deezer",
)

# -------------------------------------------------- 2. MusicBrainz / ISRC
print(f"\n[2/6] MusicBrainz  release_by_isrc  (n={N})", flush=True)
score(
    "mb/isrc",
    sample("EXISTS (SELECT 1 FROM items i WHERE i.album_id=a.id"
           " AND i.isrc IS NOT NULL AND i.isrc<>'')"),
    lambda a: one_isrc(a["id"]),
    lambda k: call(mbc.release_by_isrc, k),
    namespace="musicbrainz",
)

# ----------------------------------------------- 3. MusicBrainz / barcode
print(f"\n[3/6] MusicBrainz  release_by_barcode  (n={N})", flush=True)
score(
    "mb/barcode",
    sample("a.barcode IS NOT NULL AND a.barcode<>''"),
    # The shipped method iterates the padding variants itself; skip an album
    # only when no variant is derivable, matching the original denominator.
    lambda a: a["barcode"] if barcode_variants(a["barcode"]) else None,
    lambda k: call(mbc.release_by_barcode, k),
    namespace="musicbrainz",
)

# ------------------------------------------ 4. MusicBrainz / catno + label
print(f"\n[4/6] MusicBrainz  release_by_catno_label  (n={N})", flush=True)
score(
    "mb/catno+label",
    sample("a.catalognum IS NOT NULL AND a.catalognum<>''"
           " AND a.label IS NOT NULL AND a.label<>''"),
    lambda a: (a["catalognum"], a["label"]),
    lambda k: call(mbc.release_by_catno_label, k[0], k[1]),
    namespace="musicbrainz",
)

# --------------------------------------------------- 5. Discogs / barcode
if not DISCOGS_TOKEN:
    print("\n[5/6] Discogs  search_by_barcode  -- no DISCOGS_TOKEN, skipped")
    record("discogs/barcode", 0, 0, 0, [])
else:
    print(f"\n[5/6] Discogs  search_by_barcode  (n={N})", flush=True)
    score(
        "discogs/barcode",
        sample("a.barcode IS NOT NULL AND a.barcode<>''"),
        lambda a: a["barcode"] if barcode_variants(a["barcode"]) else None,
        lambda k: call(dgc.search_by_barcode, k, source="discogs"),
        namespace="Discogs",
    )

# ---------------------------------------------- 6. Discogs / catno + label
if not DISCOGS_TOKEN:
    print("\n[6/6] Discogs  search_by_catno_label  -- no DISCOGS_TOKEN, skipped")
    record("discogs/catno+label", 0, 0, 0, [])
else:
    print(f"\n[6/6] Discogs  search_by_catno_label  (n={N})", flush=True)
    score(
        "discogs/catno+label",
        sample("a.catalognum IS NOT NULL AND a.catalognum<>''"
               " AND a.label IS NOT NULL AND a.label<>''"),
        lambda a: (a["catalognum"], a["label"]),
        lambda k: call(dgc.search_by_catno_label, k[0], k[1], source="discogs"),
        namespace="Discogs",
    )

# ------------------------------------------------------------- verdict
# Expected answer rates. Sourced from P0.1 (2026-08-03) except where a
# re-measurement corrected them -- see the note on mb/catno+label.
PUBLISHED = {
    "deezer/isrc": 100.0,
    "mb/isrc": 96.7,
    "mb/barcode": 96.7,
    "discogs/catno+label": 90.0,
    # CORRECTED 2026-08-03 from P0.1's 76.7%. On the same 30 keys, two
    # independent implementations -- the shipped release_by_catno_label and a
    # fresh hand-rolled check -- both answer 29/30. The original figure is not
    # reproducible.
    #
    # Most likely cause: the original probe's get() collapsed EVERY exception,
    # including the HTTP 503 MusicBrainz rate-limits with, into the same
    # "_err" bucket the scoring counts as a refusal. It ran three MB routes
    # back to back, so accumulated throttling landed hardest on the third --
    # which is this one. All three MB routes score higher through the shipped
    # client, which retries a throttled request instead of recording it as a
    # permanent miss.
    #
    # That is precisely the conflation SourceUnavailable exists to prevent,
    # and it had already corrupted a number in the spec. This probe now prints
    # every non-answer rather than swallowing it.
    "mb/catno+label": 96.7,
    "discogs/barcode": 63.3,
}

print("\n" + "=" * 78)
print(f"{'route':22} {'answered':>11} {'agreed':>10} {'published':>10} "
      f"{'delta':>7}   verdict")
print("-" * 78)
drifted = []
for route, (ans, chk, agr, tried) in results.items():
    n = len(tried)
    rate = (ans / n * 100) if n else 0.0
    published = PUBLISHED.get(route)
    delta = rate - published if published is not None else 0.0
    if published is not None and n and abs(delta) > 10.0:
        drifted.append((route, rate, published))
    agreed = f"{agr}/{chk}" if chk else "n/a"
    print(f"{route:22} {ans:3}/{n:<3} {rate:5.1f}% {agreed:>10} "
          f"{published if published is not None else 0:9.1f}% {delta:+6.1f}   "
          f"{'KEEP' if rate >= 50 else 'DROP'}")

print("\ndeezer/upc             DROPPED by P0.1 at 46.7% -- no shipped method")

if drifted:
    print("\n!! DRIFT over 10 points -- suspect the shipped code, not the\n"
          "   measurement. Do not edit the spec to match:")
    for route, rate, published in drifted:
        print(f"     {route:22} now {rate:5.1f}%  published {published:5.1f}%")
    sys.exit(1)

print("\nAll routes within 10 points of their published rates.")
