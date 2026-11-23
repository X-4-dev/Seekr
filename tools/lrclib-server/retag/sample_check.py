"""Step 7: compare the sample after the run with before.jsonl - library AND file tags.

    sample_check.py LIBRARY_DB MUSIC_DIR OUT_DIR ITEM_LOG
"""
import collections, csv, json, re, sqlite3, sys
from pathlib import Path
from mutagen.id3 import ID3, ID3NoHeaderError

db, music, out, item_log = sys.argv[1], Path(sys.argv[2]), Path(sys.argv[3]), sys.argv[4]
synced_pat = re.compile(r"^\[\d\d:\d\d\.\d{2,3}\]", re.M)
def kind(t):
    if not t: return "empty"
    if t.strip() == "[Instrumental]": return "instrumental"
    return "synced" if synced_pat.search(t) else "plain"

before = [json.loads(l) for l in open(out / "before.jsonl", encoding="utf-8")]
status = {}
for r in csv.DictReader(open(item_log, encoding="utf-8", newline=""), delimiter="\t"):
    status[int(r["item_id"])] = (r["status"], r["source"], r["detail"])
con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
trans = collections.Counter()
by_status = collections.Counter()
problems = []
rows = []
for b in before:
    lyr, path = con.execute("SELECT lyrics, path FROM items WHERE id=?", (b["id"],)).fetchone()
    p = Path(path.decode() if isinstance(path, bytes) else path)
    p = p if p.is_absolute() else music / p
    backend = (con.execute("SELECT value FROM item_attributes WHERE entity_id=? AND "
                           "key='lyrics_backend'", (b["id"],)).fetchone() or [None])[0]
    try:
        tags = ID3(p)
        uslt = [f.text for f in tags.getall("USLT")]
        sylt = tags.getall("SYLT")
    except ID3NoHeaderError:
        uslt, sylt = [], []
    except Exception as e:
        problems.append(f"{b['id']} unreadable: {e}")
        continue
    st = status.get(b["id"], ("(not logged)", "", ""))
    by_status[(b["stratum"], st[0])] += 1
    ka = kind(lyr)
    trans[(b["stratum"], ka)] += 1
    file_text = uslt[0] if uslt else ""
    if file_text != (lyr or ""):
        problems.append(f"{b['id']} file USLT != library ({kind(file_text)} vs {ka}): {p}")
    if bool(sylt) != (ka == "synced"):
        problems.append(f"{b['id']} SYLT {'present' if sylt else 'missing'} with {ka} lyrics: {p}")
    if not lyr and backend:
        problems.append(f"{b['id']} empty lyrics but lyrics_backend={backend}")
    rows.append({"id": b["id"], "stratum": b["stratum"], "status": st[0],
                 "before": kind(b["lyrics"]), "after": ka, "changed": (b["lyrics"] or "") != (lyr or ""),
                 "artist": b["artist"], "title": b["title"],
                 "old": (b["lyrics"] or "")[:70], "new": (lyr or "")[:70]})
with open(out / "after.jsonl", "w", encoding="utf-8") as fh:
    for r in rows:
        fh.write(json.dumps(r, ensure_ascii=False) + "\n")
print("status by stratum:")
for s in sorted({k[0] for k in by_status}):
    print(f"  {s:22}", ", ".join(f"{st} {n}" for (ss, st), n in sorted(by_status.items()) if ss == s))
print("stratum -> kind after:")
for s in sorted({k[0] for k in trans}):
    print(f"  {s:22}", ", ".join(f"{k} {n}" for (ss, k), n in sorted(trans.items()) if ss == s))
changed = sum(r["changed"] for r in rows)
print(f"changed {changed} of {len(rows)}; problems {len(problems)}")
for p in problems[:30]:
    print("  !", p)
