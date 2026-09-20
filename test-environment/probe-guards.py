"""Live probe: run the new guards against REAL slskd payloads and the REAL grab list.

Unit tests mock get_downloads and hand-write file_dir strings. What they cannot
prove is that the real shapes agree: that slskd's state lives where the code
reads it, and that real remote folder names -- Unicode, backslashes, disc
suffixes -- reduce to the leaves the guard expects. Run inside the soularr
container.
"""
import json
import os
import urllib.request

import soularr
from soularr.search import _folder_leaf, folder_available, claim_folder, rebuild_folder_claims
from soularr.slskd_ops import MID_ENQUEUE_STATES

print("=== 1. MID_ENQUEUE_STATES vs the real slskd state vocabulary ===")
req = urllib.request.Request(
    "http://slskd:5030/api/v0/transfers/downloads/?includeRemoved=False",
    headers={"X-API-Key": os.environ["SK"]})
data = json.load(urllib.request.urlopen(req, timeout=20))
seen = set()
files = []
for user in data:
    for directory in user.get("directories", []):
        for f in directory.get("files", []):
            seen.add(f.get("state"))
            files.append((user.get("username"), f))
print(f"  states slskd actually reported : {sorted(seen)}")
print(f"  states the guard treats as mid-enqueue: {sorted(MID_ENQUEUE_STATES)}")
unknown = MID_ENQUEUE_STATES - seen
print(f"  guard states not seen in THIS sample : {sorted(unknown)} "
      f"(expected: they last <2s, see the compose log for live ones)")
print(f"  files read: {len(files)}")

print()
print("=== 2. _folder_leaf over REAL remote folder names ===")
grab_path = "/data/grab_list.json"
grab = {}
if os.path.exists(grab_path):
    with open(grab_path, encoding="utf-8") as fh:
        grab = json.load(fh)
print(f"  grab_list entries: {len(grab)}")
pairs = []
for album_id, entry in grab.items():
    for f in (entry.get("files") or [])[:1]:
        pairs.append((album_id, f.get("file_dir"), _folder_leaf(f.get("file_dir"))))
for album_id, file_dir, leaf in pairs[:8]:
    print(f"  {album_id:>8}  leaf={leaf!r}")
    print(f"            from={file_dir!r}"[:160])

print()
print("=== 3. rebuild_folder_claims over the REAL grab list ===")
rebuild_folder_claims(grab)
print(f"  claims built: {len(soularr.folder_claims)}")
leaves = sorted(soularr.folder_claims)
for leaf in leaves[:8]:
    print(f"    {leaf!r} -> album {soularr.folder_claims[leaf]}")

print()
print("=== 4. the guard's actual decisions on that real state ===")
if leaves:
    taken = leaves[0]
    owner = soularr.folder_claims[taken]
    print(f"  owner  reclaims its own leaf : {folder_available('x\\\\' + taken, owner)}  (expect True)")
    print(f"  another album takes the leaf : {folder_available('y\\\\' + taken, 'OTHER')}  (expect False)")
    print(f"  a distinct leaf is free      : {folder_available('z\\\\definitely-not-taken', 'OTHER')}  (expect True)")

print()
print("=== 5. collision-prone leaves in the live wanted set ===")
import re
GENERIC = re.compile(r"^(cd\s*\d+|disc\s*\d+|disk\s*\d+|vol(ume)?\s*\d+|\d{1,2})$", re.I)
risky = [leaf for leaf in leaves if GENERIC.match(leaf)]
print(f"  {len(risky)} of {len(leaves)} leaves carry no album identity: {risky}")
