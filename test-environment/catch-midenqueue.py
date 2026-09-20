"""Fire /api/stop the instant slskd reports a transfer mid-enqueue.

wait_out_mid_enqueue only logs when it actually WAITS, so a quiet log is
indistinguishable from the function never running. This forces the case: catch a
real transfer in 'Queued, Locally'/'Requested' and cancel it in that window,
which is precisely what used to strand it. Run inside the soularr container.
"""
import json
import os
import sys
import time
import urllib.request

SK = os.environ["SK"]
CTL = os.environ["CTL"]
DEADLINE = time.time() + float(os.environ.get("SECONDS", "180"))

def get(url, key):
    req = urllib.request.Request(url, headers={"X-API-Key": key})
    return json.load(urllib.request.urlopen(req, timeout=5))

polls = 0
while time.time() < DEADLINE:
    polls += 1
    try:
        data = get("http://slskd:5030/api/v0/transfers/downloads/?includeRemoved=False", SK)
    except Exception as exc:
        print("read failed:", exc); time.sleep(0.2); continue
    pending = [(u.get("username"), f.get("filename"), f.get("state"))
               for u in data for d in u.get("directories", []) for f in d.get("files", [])
               if f.get("state") in ("Queued, Locally", "Requested")]
    if pending:
        print(f"poll {polls}: {len(pending)} mid-enqueue, firing stop")
        for p in pending[:3]:
            print("   ", p[2], "|", p[1].split("\\")[-1][:70])
        req = urllib.request.Request("http://127.0.0.1:8265/api/stop", data=b"",
                                     headers={"X-API-Key": CTL}, method="POST")
        try:
            print("stop ->", urllib.request.urlopen(req, timeout=90).read().decode()[:120])
        except Exception as exc:
            print("stop failed:", exc)
        sys.exit(0)
print(f"no mid-enqueue transfer seen in {polls} polls")
sys.exit(1)
