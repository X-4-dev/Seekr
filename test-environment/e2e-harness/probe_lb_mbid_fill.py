"""P0.5 (ListenBrainz slice) -- how often does ListenBrainz supply an MBID?

R17 (spec 2026-08-02, section 7) says a ListenBrainz *sitewide artist chart*
entry with no `artist_mbid` is skipped and reported, never name-resolved: a
popularity rank is not identity, and that path is the one that produces fusion.

This measures what that rule actually costs, and checks the assumption that the
other LB feeds are MBID-native (their docstrings claim it; nobody has counted).

Measured per feed:
  * fill  -- share of entries carrying a usable artist MBID
  * depth -- the sitewide chart is measured at several offsets, because the
             long tail is where MBIDs are expected to thin out and that is
             exactly the population an operator reaches with a large offset.

Runs against the live keyless API using the SHIPPED client, so what it measures
is what the importer would see -- not a hand-rolled URL that might differ.

Usage:  PYTHONIOENCODING=utf-8 py -3.14 probe_lb_mbid_fill.py [limit]
"""
import sys
from collections import Counter

REPO = r"C:\Users\you\PycharmProjects\seekr"
sys.path.insert(0, REPO)

from sources.listenbrainz import (                      # noqa: E402
    ListenBrainzClient, SITEWIDE_RANGES,
)

UA = "seekr-identity-probe/1.0 ( you@example.com )"
LIMIT = int(sys.argv[1]) if len(sys.argv) > 1 else 200

c = ListenBrainzClient(UA)


def fill(entries, key="mbid"):
    """(with_mbid, total) over a list of {name, mbid} dicts."""
    total = len(entries)
    got = sum(1 for e in entries if (e.get(key) or "").strip())
    return got, total


def line(label, got, total, extra=""):
    pct = f"{got * 100 / total:5.1f}%" if total else "  n/a"
    print(f"  {label:44} {got:5}/{total:<5} {pct}  {extra}")


print(f"ListenBrainz MBID fill rate (limit={LIMIT} per call)\n")

# ------------------------------------------------------------------
# 1. Sitewide ARTIST chart -- the path R17 gates
# ------------------------------------------------------------------
print("[1] /1/stats/sitewide/artists   <-- the path R17 skips")
print("    by time range, at offset 0")
totals = Counter()
for rng in ("all_time", "year", "month", "week"):
    got, tot = fill(c.top_artists_sitewide(rng, LIMIT))
    line(f"range={rng}", got, tot)
    totals["got"] += got
    totals["tot"] += tot

print("\n    by depth into the ranking (range=all_time)")
depth_rows = []
for off in (0, 100, 250, 500, 750):
    entries = c.top_artists_sitewide("all_time", LIMIT, offset=off)
    got, tot = fill(entries)
    depth_rows.append((off, got, tot))
    line(f"offset={off}", got, tot)

# ------------------------------------------------------------------
# 2. Sitewide RELEASE-GROUP chart -- claims to be MBID-native
# ------------------------------------------------------------------
print("\n[2] /1/stats/sitewide/release-groups")
rg = c.top_release_groups_sitewide("all_time", LIMIT)
got, tot = fill(rg)
line("artist mbid present", got, tot)
rggot = sum(1 for e in rg if (e.get("release_group_mbid") or "").strip())
line("release_group_mbid present", rggot, tot)

# ------------------------------------------------------------------
# 3. Fresh releases -- the other release feed
# ------------------------------------------------------------------
print("\n[3] /1/explore/fresh-releases/")
try:
    fr = c.fresh_releases(days=14)
    got, tot = fill(fr)
    line("artist mbid present", got, tot)
    frgot = sum(1 for e in fr if (e.get("release_group_mbid") or "").strip())
    line("release_group_mbid present", frgot, tot)
except Exception as exc:                                # noqa: BLE001 - probe
    print(f"  fresh_releases failed: {type(exc).__name__}: {exc}")

# ------------------------------------------------------------------
# 4. Similar artists -- MBID-seeded, so should be ~100%
# ------------------------------------------------------------------
print("\n[4] labs similar-artists (seeded by MBID)")
SEEDS = {
    "Radiohead": "a74b1b7f-71a5-4011-9441-d0b5e4122711",
    "Aphex Twin": "f22942a1-6f70-4f48-866e-238cb2308fbd",
    "Miles Davis": "561d854a-6a28-4aa7-8c99-323e6ce46c2a",
}
for name, mbid in SEEDS.items():
    sim = c.similar_artists(mbid, 100)
    got, tot = fill(sim)
    line(f"similar to {name}", got, tot)

# ------------------------------------------------------------------
print("\n" + "=" * 74)
print("VERDICT")
print(f"  sitewide artist chart, all ranges: {totals['got']}/{totals['tot']}"
      f" = {totals['got']*100/max(totals['tot'],1):.1f}% carry an MBID")
skipped = totals["tot"] - totals["got"]
print(f"  R17 would SKIP {skipped} of {totals['tot']} chart entries"
      f" ({skipped*100/max(totals['tot'],1):.1f}%)")
if depth_rows:
    first = depth_rows[0]
    last = depth_rows[-1]
    f0 = first[1] * 100 / max(first[2], 1)
    fN = last[1] * 100 / max(last[2], 1)
    print(f"  fill at offset {first[0]}: {f0:.1f}%   at offset {last[0]}: {fN:.1f}%"
          f"   (delta {fN - f0:+.1f}pp)")
c.close()
