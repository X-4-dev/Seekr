import json, sqlite3, collections, pathlib

rows = [json.loads(l) for l in
        open("sync-diagnostics/nonlead-census.jsonl", encoding="utf-8")]
part = [r for r in rows if r["bucket"] == "participant_nonlead"]
ids = [r["artist_id"] for r in part]
matched_mb = {r["artist_id"] for r in part if "mb_id" in r["matched_columns"]}
matched_dg = {r["artist_id"] for r in part if "discogs_id" in r["matched_columns"]}

conn = sqlite3.connect("file:sync-diagnostics/seekr-resynced.db?mode=ro&immutable=1", uri=True)
conn.row_factory = sqlite3.Row
cols = {r[1] for r in conn.execute("PRAGMA table_info(artists)")}
print("has 'source' column:", "source" in cols)

q = ("SELECT id, name, source_artist_id, mb_id, mb_id_origin, discogs_id, "
     "discogs_id_origin, deezer_id" + (", source" if "source" in cols else "") +
     " FROM artists WHERE id IN (%s)" % ",".join("?" * len(ids)))
recs = {r["id"]: r for r in conn.execute(q, ids)}

same = collections.Counter()
srcs = collections.Counter()
origins = collections.Counter()
for aid in matched_mb:
    r = recs[aid]
    same["mb_id == source_artist_id" if str(r["mb_id"]) == str(r["source_artist_id"])
         else "mb_id DIFFERS from source_artist_id"] += 1
    srcs[r["source"] if "source" in cols else "?"] += 1
    origins[r["mb_id_origin"]] += 1

print("\n--- the 3,724 rows whose mb_id the credit matched ---")
for k, n in same.most_common():
    print(f"  {k:36s} {n}")
print("  source column :", dict(srcs.most_common()))
print("  mb_id_origin  :", dict(origins.most_common()))

dg = collections.Counter()
for aid in matched_dg:
    r = recs[aid]
    dg["discogs_id == source_artist_id" if str(r["discogs_id"]) == str(r["source_artist_id"])
       else "discogs_id DIFFERS"] += 1
print("\n--- the 203 rows whose discogs_id the credit matched ---")
for k, n in dg.most_common():
    print(f"  {k:36s} {n}")

# how many rows carry an mb_id that is NOT the anchor at all?
non_anchor = [a for a in ids
              if str(recs[a]["mb_id"]) != str(recs[a]["source_artist_id"])]
print(f"\nparticipants whose mb_id != source_artist_id : {len(non_anchor)} / {len(ids)}")
print("  ... of those, credit matched mb_id        :",
      len([a for a in non_anchor if a in matched_mb]))
