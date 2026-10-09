"""Read back live-drive runs and compare them.

    python compare.py <drive_dir> RUN [RUN ...]

Per run and album: what happened (imported / left in place / discarded), how it
was matched (beettiming's lookup record), what the library holds, whether that
is the release the corpus was made from, and whether every imported file's
written tags agree with the library. Then the albums where runs differ, and per
run the request counts by host.
"""
import collections
import difflib
import json
import os
import sqlite3
import sys

import mediafile


def load_run(drive, run, manifest):
    root = os.path.join(drive, "data", run)
    meta = open(os.path.join(root, "run.txt"), encoding="utf-8").read().strip()
    spans = [json.loads(line) for line in
             open(os.path.join(root, "beettiming.jsonl"), encoding="utf-8")]
    lookups = {}
    choices = {}
    for s in spans:
        if s.get("kind") == "task" and "album" in s:
            folder = os.path.relpath(s["album"], os.path.join(root, "import"))
            folder = os.path.dirname(folder) if folder.lower().endswith(".mp3") else folder
            if s["name"] == "lookup":
                lookups[folder] = s
            elif s["name"] == "choose":
                choices[folder] = s.get("action")

    db = sqlite3.connect(os.path.join(root, "library.db"))
    db.row_factory = sqlite3.Row
    albums = {}
    for a in db.execute("SELECT * FROM albums"):
        flex = dict(db.execute("SELECT key, value FROM album_attributes WHERE entity_id=?",
                               (a["id"],)).fetchall())
        items = db.execute("SELECT * FROM items WHERE album_id=? ORDER BY disc, track",
                           (a["id"],)).fetchall()
        albums[a["id"]] = {"row": dict(a), "flex": flex, "items": [dict(i) for i in items]}

    by_folder = {}
    taken = set()
    for entry in manifest:
        # beets overwrites an item's length with the matched release's, so map
        # by album artist, then the closest album title among that artist's.
        mine = [aid for aid, a in albums.items() if aid not in taken and
                (a["row"].get("albumartist") or "").casefold() == entry["albumartist"].casefold()]
        best = max(mine, key=lambda aid: difflib.SequenceMatcher(
            None, (albums[aid]["row"].get("album") or "").casefold(),
            entry["tagged_album"].casefold()).ratio(), default=None)
        if best is not None:
            taken.add(best)
        left = os.path.isdir(os.path.join(root, "import", entry["folder"])) and any(
            f.endswith(".mp3") for f in os.listdir(os.path.join(root, "import", entry["folder"])))
        discarded = any(entry["folder"].split(os.sep)[-1] in d
                        for _, dirs, _ in os.walk(os.path.join(root, "discarded")) for d in dirs)
        rec = {"lookup": lookups.get(entry["folder"], {}),
               "action": choices.get(entry["folder"])}
        if best is not None:
            a = albums[best]
            rec.update(outcome="imported", album_id=best, a=a)
        else:
            rec.update(outcome="discarded" if discarded else "left" if left else "MISSING")
        by_folder[entry["folder"]] = rec
    return {"meta": meta, "spans": spans, "albums": albums, "by_folder": by_folder,
            "root": root}


def tag_mismatches(a, music):
    bad = []
    for i in a["items"]:
        path = i["path"].decode() if isinstance(i["path"], bytes) else i["path"]
        path = os.path.join(music, path)
        try:
            f = mediafile.MediaFile(path)
        except Exception as exc:
            bad.append(f"{os.path.basename(path)}: unreadable {exc}")
            continue
        for field in ("title", "album", "albumartist", "artist", "track", "disc",
                      "mb_albumid", "mb_trackid", "year"):
            if (getattr(f, field) or None) != (i.get(field) or None):
                bad.append(f"{os.path.basename(path)}: {field} file={getattr(f, field)!r} "
                           f"db={i.get(field)!r}")
    return bad


def summary(entry, rec):
    if rec["outcome"] != "imported":
        return (rec["outcome"], None, None, None)
    a = rec["a"]
    return ("imported", a["flex"].get("data_source"),
            a["row"].get("mb_albumid"), a["row"].get("album"))


def main(drive, runs):
    manifest = json.load(open(os.path.join(drive, "data", "master", "manifest.json"),
                              encoding="utf-8"))
    data = {r: load_run(drive, r, manifest) for r in runs}
    for r in runs:
        d = data[r]
        print(f"\n=== {r}: {d['meta']}")
        outcomes = collections.Counter(rec["outcome"] for rec in d["by_folder"].values())
        print("  outcomes:", dict(outcomes))
        right = wrong = 0
        tag_problems = 0
        for entry in manifest:
            rec = d["by_folder"][entry["folder"]]
            lk = rec["lookup"]
            line = (f"  {entry['category']:9} {entry['albumartist'][:22]:22} "
                    f"{entry['album'][:30]:30} rec={lk.get('rec')!s:7} "
                    f"best={lk.get('best_source')!s:12} cands={lk.get('n_candidates')!s:3} "
                    f"lookup={lk.get('ms', 0) / 1000:6.2f}s  -> {rec['outcome']}")
            if rec["outcome"] == "imported":
                a = rec["a"]
                same = a["row"].get("mb_albumid") == entry["release"]
                right += same
                wrong += not same
                line += (f" {a['flex'].get('data_source')} "
                         f"{'RELEASE OK' if same else 'other: ' + str(a['row'].get('mb_albumid'))}")
                bad = tag_mismatches(a, os.path.join(d["root"], "music"))
                if bad:
                    tag_problems += len(bad)
                    line += f"  TAGS {len(bad)} mismatched: {bad[:2]}"
            print(line)
        print(f"  imported as the corpus release: {right}; as another: {wrong}; "
              f"tag mismatches: {tag_problems}")
        hosts = collections.Counter()
        statuses = collections.Counter()
        errs = collections.Counter()
        for s in d["spans"]:
            if s.get("kind") == "http":
                hosts[s["name"]] += 1
                statuses[(s["name"], s.get("status"))] += 1
                if s.get("err"):
                    errs[(s["name"], s["err"])] += 1
            elif s.get("err"):
                errs[(s.get("kind"), s.get("name"), s["err"])] += 1
        print("  http by host:", dict(hosts))
        print("  non-200:", {k: v for k, v in statuses.items() if k[1] != 200})
        print("  errors:", dict(errs))
        sleeps = collections.defaultdict(float)
        for s in d["spans"]:
            if s.get("kind") == "sleep":
                sleeps[s["name"]] += s["ms"] / 1000
        print("  sleeps (s):", {k: round(v, 1) for k, v in sleeps.items()})

    if len(runs) > 1:
        print("\n=== differences between runs")
        n = 0
        for entry in manifest:
            rows = {r: summary(entry, data[r]["by_folder"][entry["folder"]]) for r in runs}
            if len(set(rows.values())) > 1:
                n += 1
                print(f"  {entry['category']:9} {entry['albumartist']} - {entry['album']}")
                for r, row in rows.items():
                    lk = data[r]["by_folder"][entry["folder"]]["lookup"]
                    print(f"      {r:4} {row}  rec={lk.get('rec')} best={lk.get('best_source')}")
        print(f"  {n} of {len(manifest)} albums differ")


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2:])
