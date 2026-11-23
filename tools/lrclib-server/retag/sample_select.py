"""Step 7: pick a stratified sample from the live beets library, READ-ONLY, and save
each item's current lyrics (the "before" snapshot, also the rollback record).

    sample_select.py LIBRARY_DB OUT_DIR [PER_STRATUM]

Strata: kind (empty/plain/synced/instrumental) x lyrics_backend, PER_STRATUM each
(reservoir sampling in one scan), plus every Utah Saints track.
Writes OUT_DIR/ids.txt and OUT_DIR/before.jsonl.
"""
import json, random, re, sqlite3, sys
from pathlib import Path

db, out = sys.argv[1], Path(sys.argv[2])
per = int(sys.argv[3]) if len(sys.argv) > 3 else 60
out.mkdir(parents=True, exist_ok=True)
rng = random.Random(20261123)
con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
con.execute("PRAGMA query_only=1")
meta = {}
for eid, key, value in con.execute(
        "SELECT entity_id, key, value FROM item_attributes WHERE key IN "
        "('lyrics_backend','lyrics_url','lyrics_instrumental','lyrics_language',"
        "'lyrics_translation_language','lyrics_write_failed')"):
    meta.setdefault(eid, {})[key] = value
synced_pat = re.compile(r"^\[\d\d:\d\d\.\d{2,3}\]", re.M)

def kind(lyrics):
    if not lyrics:
        return "empty"
    if lyrics.strip() == "[Instrumental]":
        return "instrumental"
    return "synced" if synced_pat.search(lyrics) else "plain"

seen, res, extra = {}, {}, []
for item_id, lyrics, path, artist, title in con.execute(
        "SELECT id, lyrics, path, artist, title FROM items"):
    p = bytes(path) if isinstance(path, (bytes, memoryview)) else str(path).encode()
    if not p.lower().endswith(b".mp3"):
        continue
    row = (item_id, lyrics, p.decode("utf-8", "surrogateescape"), artist, title)
    if "utah saints" in (artist or "").lower():
        extra.append(row)
        continue
    s = (kind(lyrics), meta.get(item_id, {}).get("lyrics_backend") or "-")
    n = seen[s] = seen.get(s, 0) + 1
    bucket = res.setdefault(s, [])
    if len(bucket) < per:
        bucket.append(row)
    elif (j := rng.randrange(n)) < per:
        bucket[j] = row

rows = [(s, r) for s, b in res.items() for r in b] + [(("utah", "-"), r) for r in extra]
with open(out / "before.jsonl", "w", encoding="utf-8") as fh:
    for (k, b), (item_id, lyrics, path, artist, title) in rows:
        fh.write(json.dumps({"id": item_id, "stratum": f"{k}/{b}", "path": path,
                             "artist": artist, "title": title, "lyrics": lyrics,
                             "meta": meta.get(item_id, {})}, ensure_ascii=False) + "\n")
(out / "ids.txt").write_text("".join(f"{r[0]}\n" for _, r in sorted(rows, key=lambda x: x[1][0])))
print(f"{len(rows)} items")
for s in sorted(res):
    print(f"  {s[0]:12} {s[1]:8} {len(res[s]):4} of {seen[s]}")
print(f"  utah saints          {len(extra)}")
