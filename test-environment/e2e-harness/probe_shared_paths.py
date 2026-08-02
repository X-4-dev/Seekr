"""A positive signal nobody has used: the filesystem.

Two artist rows cannot both own the same directory. `albums.path` is set by the
collection scan from a real folder, so if an album on row A and an album on row
B carry the SAME path, the scan bound one physical release to both rows -- and
that is proof the two rows are the same artist, not an inference.

Unlike every other signal here it cannot be produced by a mis-resolved
cross-reference: nothing about a wrong deezer_id puts a folder on disk.
"""
from collections import defaultdict

from disamb import connect, groups

conn = connect()
gs = groups(conn)
rows = [r for g in gs for r in g["rows"]]
ids = [r["id"] for r in rows]
iph = ",".join("?" * len(ids))

paths = defaultdict(dict)  # artist_id -> path -> title
for a in conn.execute(
        f"SELECT artist_id, title, normalized_title, path, owned FROM albums"
        f" WHERE artist_id IN ({iph}) AND path IS NOT NULL AND path != ''", ids):
    paths[a["artist_id"]][a["path"]] = a["title"]

print(f"rows with any album path: {len(paths)}/{len(rows)}")

hits = []
for g in gs:
    rs = sorted(g["rows"], key=lambda r: -(r.get("album_count") or 0))
    for i in range(len(rs)):
        for j in range(i + 1, len(rs)):
            a, b = rs[i]["id"], rs[j]["id"]
            common = set(paths.get(a, {})) & set(paths.get(b, {}))
            if common:
                hits.append((g["name"], a, b, sorted(common),
                             g["bucket"], len(paths.get(a, {})),
                             len(paths.get(b, {}))))

print(f"\n=== groups where two rows share a PATH on disk ===")
print(f"  {len(hits)} of {len(gs)} groups\n")
for name, a, b, common, bucket, na, nb in sorted(hits, key=lambda h: -len(h[3])):
    print(f"  {name}  rows {a}/{b}  [shipped bucket: {bucket}]  "
          f"{len(common)} shared path(s) of {na}/{nb} owned")
    for p in common[:6]:
        print(f"      {p}")
    if len(common) > 6:
        print(f"      ... and {len(common)-6} more")

# also: same normalized title owned on both rows, even without a path match
print("\n=== same title marked owned on BOTH rows ===")
owned = defaultdict(set)
for a in conn.execute(
        f"SELECT artist_id, normalized_title FROM albums"
        f" WHERE artist_id IN ({iph}) AND owned = 1", ids):
    owned[a["artist_id"]].add(a["normalized_title"])
n = 0
for g in gs:
    rs = sorted(g["rows"], key=lambda r: -(r.get("album_count") or 0))
    a, b = rs[0]["id"], rs[1]["id"]
    both = owned.get(a, set()) & owned.get(b, set())
    if both:
        n += 1
        print(f"  {g['name'][:28]:<28} [{g['bucket']:<8}] rows {a}/{b}  "
              f"{len(both)} title(s): {', '.join(sorted(both)[:5])}")
print(f"\n  {n} of {len(gs)} groups own the same release twice")
