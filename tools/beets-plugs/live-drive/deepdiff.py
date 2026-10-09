"""Field-by-field diff of two runs' libraries and files, album by album.

    python deepdiff.py <drive_dir> RUN_A RUN_B

Albums are paired by (data_source, album id). Every item column and flexible
attribute is compared except those that only record where and when (path,
mtime, added, ids), plus the files' embedded art size and the cover file.
"""
import os
import sqlite3
import sys

import mediafile

SKIP = {"id", "album_id", "path", "mtime", "added", "deezer_updated", "artpath",
        "data_url"}


def load(drive, run):
    root = os.path.join(drive, "data", run)
    db = sqlite3.connect(os.path.join(root, "library.db"))
    db.row_factory = sqlite3.Row
    out = {}
    for a in db.execute("SELECT * FROM albums"):
        aflex = dict(db.execute("SELECT key, value FROM album_attributes WHERE entity_id=?",
                                (a["id"],)).fetchall())
        album = {k: a[k] for k in a.keys() if k not in SKIP}
        album.update({f"flex:{k}": v for k, v in aflex.items() if k not in SKIP})
        album["has_cover_file"] = bool(a["artpath"])
        items = []
        for i in db.execute("SELECT * FROM items WHERE album_id=? ORDER BY disc, track",
                            (a["id"],)):
            iflex = dict(db.execute("SELECT key, value FROM item_attributes WHERE entity_id=?",
                                    (i["id"],)).fetchall())
            row = {k: i[k] for k in i.keys() if k not in SKIP}
            row.update({f"flex:{k}": v for k, v in iflex.items() if k not in SKIP})
            path = i["path"].decode() if isinstance(i["path"], bytes) else i["path"]
            f = mediafile.MediaFile(os.path.join(root, "music", path))
            row["file:art_bytes"] = len(f.art or b"")
            row["file:title"] = f.title
            row["file:mb_trackid"] = f.mb_trackid
            row["file:comments"] = f.comments
            items.append(row)
        key = (aflex.get("data_source"), a["mb_albumid"])
        out[key] = (album, items)
    return out


def main(drive, ra, rb):
    a, b = load(drive, ra), load(drive, rb)
    print(f"{ra}: {len(a)} albums, {rb}: {len(b)} albums; paired: {len(a.keys() & b.keys())}")
    for key in sorted(a.keys() ^ b.keys(), key=str):
        side = ra if key in a else rb
        album = (a.get(key) or b.get(key))[0]
        print(f"  only in {side}: {key} {album.get('albumartist')} - {album.get('album')}")
    fields_differing = 0
    for key in sorted(a.keys() & b.keys(), key=str):
        (aa, ai), (ba, bi) = a[key], b[key]
        diffs = [f"album {k}: {aa.get(k)!r} != {ba.get(k)!r}"
                 for k in sorted(aa.keys() | ba.keys()) if aa.get(k) != ba.get(k)]
        if len(ai) != len(bi):
            diffs.append(f"item count {len(ai)} != {len(bi)}")
        for x, y in zip(ai, bi):
            for k in sorted(x.keys() | y.keys()):
                if x.get(k) != y.get(k):
                    diffs.append(f"track {x.get('disc')}-{x.get('track')} {k}: "
                                 f"{x.get(k)!r} != {y.get(k)!r}")
        if diffs:
            fields_differing += 1
            print(f"  {aa.get('albumartist')} - {aa.get('album')} ({key[0]}): {len(diffs)} "
                  f"differences")
            for d in diffs[:8]:
                print("     ", d)
    print(f"paired albums with any difference: {fields_differing}")


if __name__ == "__main__":
    main(*sys.argv[1:4])
