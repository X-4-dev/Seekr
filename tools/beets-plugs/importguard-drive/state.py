"""Per album: imported (all rows, files under the library), inbox (untouched,
not in the library) or MESS; last line: the counts."""
import os
import sqlite3

LIB = "/home/debian/beets/library.db"
MUSIC = "/mnt/data/music"
INBOX = "/mnt/data/uploaded_music"
counts = {"imported": 0, "inbox": 0, "MESS": 0}
db = sqlite3.connect(LIB) if os.path.exists(LIB) else None
for a in range(1, 7):
    album = f"Album {a}"
    folder = os.path.join(INBOX, album)
    left = [f for f in os.listdir(folder) if f.endswith(".mp3")] if os.path.isdir(folder) else []
    rows = [os.fsdecode(p) for (p,) in db.execute(
        "SELECT path FROM items WHERE album=?", (album,))] if db else []
    files = [p if os.path.isabs(p) else os.path.join(MUSIC, p) for p in rows]
    exist = sum(os.path.exists(p) for p in files)
    outside = sum(os.path.isabs(p) and not p.startswith(MUSIC + "/") for p in rows)
    if len(rows) == 3 and exist == 3 and not outside and not left:
        kind = "imported"
    elif not rows and len(left) == 3:
        kind = "inbox"
    else:
        kind = "MESS"
    counts[kind] += 1
    print(f"  {album}: {kind}" + (f" (rows {len(rows)}, files there {exist}, "
                                  f"rows outside library {outside}, left in inbox {len(left)})"
                                  if kind == "MESS" else ""))
print(f"  imported {counts['imported']}, inbox {counts['inbox']}, MESS {counts['MESS']}")
