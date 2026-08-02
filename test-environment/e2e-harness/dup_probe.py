"""Inspect what duplicate_artist_candidates() actually returns."""
import os
import sys
import time
from collections import Counter

sys.path.insert(0, "/app")
import db as dbmod  # noqa: E402

d = dbmod.Database(os.environ["SEEKR_DB_PATH"])
t0 = time.perf_counter()
cands = d.duplicate_artist_candidates()
el = time.perf_counter() - t0
print(f"duplicate_artist_candidates(): {len(cands)} groups in {el:.2f}s")
print("buckets:", Counter(c["bucket"] for c in cands))
print()

shown = 0
for c in cands:
    if c["bucket"] != "likely":
        continue
    shown += 1
    if shown > 8:
        break
    print(f"== {c['name']!r}  bucket={c['bucket']}  "
          f"shared_titles={len(c['shared_titles'])}  "
          f"default_survivor={c['default_survivor']}")
    for m in c["rows"]:
        print(f"   id={m['id']:<6} src={str(m.get('source'))[:9]:9} "
              f"mb={str(m.get('mb_id'))[:8]:8} dz={str(m.get('deezer_id'))[:9]:9} "
              f"dc={str(m.get('discogs_id'))[:8]:8} "
              f"albums={m['album_count']:<5} owned={m['owned_count']:<5} "
              f"mode={str(m.get('monitor_mode'))}")
    print()

# The unlikely bucket is the safety-critical one: these must NOT be merged.
print("=== sample of 'unlikely' (must stay separate) ===")
n = 0
for c in cands:
    if c["bucket"] != "unlikely":
        continue
    n += 1
    if n > 5:
        break
    print(f"  {c['name']!r}: {len(c['rows'])} rows, shared={len(c['shared_titles'])}, "
          f"albums={[m['album_count'] for m in c['rows']]}")
