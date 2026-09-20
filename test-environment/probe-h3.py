"""Live probe: does the H3 confirmation read a REAL slskd correctly?

The unit tests mock get_download and _download_is_missing. What they cannot
prove is how a real slskd answers for (a) a transfer id that does not exist and
(b) one that is genuinely live -- and the whole fix turns on telling those apart.
Run inside the soularr container.
"""
import json
import os
import urllib.request

import slskd_api

import soularr
from soularr import slskd_ops

HOST = "http://slskd:5030"
KEY = os.environ["SK"]
soularr.slskd = slskd_api.SlskdClient(HOST, KEY)

req = urllib.request.Request(
    f"{HOST}/api/v0/transfers/downloads/?includeRemoved=False",
    headers={"X-API-Key": KEY})
data = json.load(urllib.request.urlopen(req, timeout=20))

live, ended = None, None
for user in data:
    for d in user.get("directories", []):
        for f in d.get("files", []):
            rec = {"username": user.get("username"), "id": f.get("id"),
                   "filename": f.get("filename"), "file_dir": "x",
                   "state": f.get("state")}
            if not (f.get("state") or "").startswith("Completed") and live is None:
                live = rec
            if (f.get("state") or "").startswith("Completed") and ended is None:
                ended = rec

exc = RuntimeError("pretend the cancel raised")

print("=== 1. a transfer id slskd does NOT have (the 404 path) ===")
bogus = {"username": (live or ended or {}).get("username", "nobody"),
         "id": "00000000-0000-0000-0000-000000000000",
         "filename": "x\\gone.flac", "file_dir": "x"}
print("  _download_is_missing :", slskd_ops._download_is_missing(bogus, exc))
print("  _transfer_is_finished:", slskd_ops._transfer_is_finished(bogus, exc),
      " (True => safe to delete: slskd does not hold it)")

print()
print("=== 2. a transfer that has ENDED ===")
if ended:
    print(f"  state={ended['state']!r}")
    print("  _transfer_is_finished:", slskd_ops._transfer_is_finished(ended, exc),
          " (True => safe to delete)")
else:
    print("  none in this snapshot")

print()
print("=== 3. a transfer that is still LIVE ===")
if live:
    print(f"  state={live['state']!r}")
    result = slskd_ops._transfer_is_finished(live, exc)
    print("  _transfer_is_finished:", result,
          " (False => KEEP the bytes; deleting is the bug)")
else:
    print("  none in this snapshot")
