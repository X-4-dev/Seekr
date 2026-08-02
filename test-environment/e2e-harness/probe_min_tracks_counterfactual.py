"""What does gating the AGGREGATE instead of each pair actually buy?

Re-runs the shipped classifier over the snapshot with `overlap_confirmed`
replaced by the old per-pair rule -- a shared release only counts when its
tracklist has >= MIN_DEEP_TRACKS tracks -- and diffs the buckets.

Any group that moves is one whose evidence is entirely shallow agreements:
singles matching track for track, which the old rule discarded one at a time.
"""
import sys
from collections import defaultdict

sys.path.insert(0, r"C:\Users\you\PycharmProjects\seekr")
import artistmerge  # noqa: E402

import disamb  # noqa: E402

conn = disamb.connect()
new = {g["name"]: g for g in disamb.groups(conn)}

# The old rule: a shallow agreement never counts, however many there are.
artistmerge.overlap_confirmed = lambda depths: any(
    d >= artistmerge.MIN_DEEP_TRACKS for d in depths)
old = {g["name"]: g for g in disamb.groups(conn)}

tally_new, tally_old = defaultdict(int), defaultdict(int)
for n in new:
    tally_new[new[n]["bucket"]] += 1
    tally_old[old[n]["bucket"]] += 1
print(f"{'bucket':<15} {'per-pair gate':>14} {'aggregate gate':>15}")
for b in ("contaminated", "undetermined", "distinct"):
    print(f"{b:<15} {tally_old[b]:>14} {tally_new[b]:>15}")

moved = [n for n in new if new[n]["bucket"] != old[n]["bucket"]]
print(f"\n{len(moved)} group(s) move when the gate is applied to the "
      f"aggregate:\n")
for n in sorted(moved):
    g = new[n]
    print(f"  {n[:28]:<28} {old[n]['bucket']:<14} -> {g['bucket']:<14} "
          f"{g['confirmed_releases']} confirmed of "
          f"{len(g['shared_titles'])} colliding")
