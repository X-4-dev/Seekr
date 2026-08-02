"""Snapshot slskd's download transfer list.

Answers handoff item 5.1: does Soularr remove a COMPLETED transfer from slskd's
transfer list after importing it? Run before and after an import and diff.

    docker exec seekr python /tmp/slskd_transfers.py            # summary
    docker exec seekr python /tmp/slskd_transfers.py --json     # raw ids

Read-only. Runs from any container on profile-net (seekr has requests+python).
"""
import json
import sys
import urllib.request

API = "http://slskd:5030/api/v0/transfers/downloads"
KEY = "example-slskd-api-key-for-local-testing"


def fetch():
    req = urllib.request.Request(API, headers={"X-API-Key": KEY})
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.load(resp)


def main():
    data = fetch()
    rows = []
    for user in data:
        for directory in user.get("directories", []):
            for f in directory.get("files", []):
                rows.append({
                    "id": f.get("id"),
                    "user": user.get("username"),
                    "state": f.get("state"),
                    "filename": f.get("filename", "").rsplit("\\", 1)[-1],
                    "bytes": f.get("size"),
                })
    if "--json" in sys.argv:
        print(json.dumps(rows, indent=2))
        return
    by_state = {}
    for r in rows:
        by_state.setdefault(r["state"], []).append(r)
    print(f"slskd download transfers: {len(rows)} file(s), {len(data)} peer(s)")
    for state in sorted(by_state):
        print(f"  {state:45s} {len(by_state[state]):4d}")
    if "-v" in sys.argv:
        for r in rows:
            print(f"    [{r['id']}] {r['state']:40s} {r['user']:20s} {r['filename']}")


if __name__ == "__main__":
    main()
