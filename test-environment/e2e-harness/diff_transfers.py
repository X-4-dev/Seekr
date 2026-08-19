"""Diff two slskd_transfers.py --json snapshots.

Answers handoff item 5.1 precisely: which transfers Soularr removed from slskd
across a window in which albums imported, and which succeeded transfers it
left behind.
"""
import json
import sys

before = {r["id"]: r for r in json.load(open(sys.argv[1], encoding="utf-8"))}
after = {r["id"]: r for r in json.load(open(sys.argv[2], encoding="utf-8"))}

removed = [before[i] for i in before if i not in after]
added = [after[i] for i in after if i not in before]
kept = [after[i] for i in after if i in before]

print(f"before={len(before)}  after={len(after)}  "
      f"removed={len(removed)}  added={len(added)}  kept={len(kept)}")


def by_state(rows):
    out = {}
    for r in rows:
        out.setdefault(r["state"], []).append(r)
    return out


print("\nREMOVED from slskd (Soularr cleaned these up):")
for state, rows in sorted(by_state(removed).items()):
    print(f"  {state:40s} {len(rows):4d}")
    for r in rows[:3]:
        print(f"      e.g. {r['user']:18s} {r['filename'][:70]}")

print("\nSTILL PRESENT and previously seen (not cleaned):")
for state, rows in sorted(by_state(kept).items()):
    print(f"  {state:40s} {len(rows):4d}")
    for r in rows[:3]:
        print(f"      e.g. {r['user']:18s} {r['filename'][:70]}")

print("\nNEW since the before-snapshot:")
for state, rows in sorted(by_state(added).items()):
    print(f"  {state:40s} {len(rows):4d}")
