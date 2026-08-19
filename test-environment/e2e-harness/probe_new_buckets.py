"""What the inverted rule does to the operator's real library.

Runs the shipped classifier — the same artistmerge functions the page calls —
over the production snapshot, and reports how the old buckets map onto the new
ones, how the two known duplicates land, and what the added tracklist fetch
costs on a page view.
"""
import time
from collections import defaultdict

from disamb import connect, groups

conn = connect()
t0 = time.perf_counter()
gs = groups(conn)
elapsed = time.perf_counter() - t0

tally = defaultdict(int)
for g in gs:
    tally[g["bucket"]] += 1
print(f"{len(gs)} same-name groups, classified in {elapsed:.2f}s\n")
for b in ("contaminated", "undetermined", "distinct"):
    print(f"  {b:<14} {tally[b]:>4}")

print("\n=== what the shipped rule used to say about these ===")
print("  old 'likely one artist' pre-ticked a two-click merge. Every group in")
print("  it that is now `contaminated` was a merge recommendation for two")
print("  different artists.")
old = defaultdict(lambda: defaultdict(int))
for g in gs:
    # the old rule, recomputed: overlap + exactly one row with side xrefs
    shared = g["shared_titles"]
    side = sum(1 for r in g["rows"]
               if any(r.get(c) for c in ("deezer_id", "discogs_id")))
    old_bucket = ("unlikely" if not shared
                  else ("likely" if side == 1 else "possible"))
    old[old_bucket][g["bucket"]] += 1
print(f"\n  {'old bucket':<12} {'new bucket':<15} count")
for ob in ("likely", "possible", "unlikely"):
    for nb, n in sorted(old[ob].items(), key=lambda kv: -kv[1]):
        print(f"  {ob:<12} {nb:<15} {n:>4}")

print("\n=== the two known duplicates ===")
by_name = {g["name"]: g for g in gs}
for name in ("Videoclub", "OGUZ"):
    g = by_name.get(name)
    if not g:
        print(f"  {name}: not a group in this snapshot")
        continue
    print(f"  {name:<12} bucket={g['bucket']:<14} "
          f"{g['confirmed_releases']} of {len(g['shared_titles'])} "
          f"colliding titles confirmed")

print("\n=== groups the tracklists rescued from a false merge ===")
rescued = [g for g in gs
           if g["shared_titles"] and not g["confirmed_releases"]]
print(f"  {len(rescued)} groups have colliding titles that NO tracklist "
      f"confirms.")
print("  Under the old rule every one of them counted as a shared release.")
for g in rescued[:10]:
    print(f"    {g['name'][:30]:<30} {len(g['shared_titles'])} colliding, "
          f"0 confirmed")
