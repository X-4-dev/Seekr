#!/usr/bin/env python3
"""§6.2 — confirm A3b in production on ONE artist, deliberately.

A3b (the scan builds a reference set for every artist it adds) has now shipped
through two full production scans and executed in NEITHER: the first run
predated it, the second had nothing to add because the first had already
monitored the collection. C73 verified the code is present in the running
image, so this is no longer "maybe not deployed" — it is deployed, running and
unreached. Waiting for the collection to gain an artist is the only passive way
to close it.

This drives it deliberately instead: delete one artist and rescan its folder,
so the scan's add path runs with real evidence from real files. It is the only
known way to see an `origins` value of `proved`, which no production row has
ever carried.

    THIS MUTATES PRODUCTION. `--run` deletes an artist row and its albums.
    The default is a read-only check that mutates nothing.

Runs on the collection HOST (the box with docker). It never opens a database
file itself — every read goes through `docker exec` into the container that
owns it, because opening a container's SQLite from outside unlinks its
-wal/-shm and breaks it for the running process.

    # 1. read-only: validate the candidate and prove the scan plumbing
    python3 tools/probe_a3b_one_artist.py --artist-id 309 \
        --music-root /music

    # 2. destructive, after reading step 1's verdict
    python3 tools/probe_a3b_one_artist.py --artist-id 309 \
        --music-root /music --run --yes

`--music-root` is the path INSIDE the agent container, not on the host.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time

PROBE_ROOT = "/tmp/a3b-probe"


# ---------------------------------------------------------------------------
# docker plumbing
# ---------------------------------------------------------------------------

def _exec(container: str, code: str, env: dict | None = None,
          *, label: str) -> dict:
    """Run `code` under python3 inside `container` and parse its JSON stdout.

    The code arrives on stdin and its parameters arrive as environment
    variables, so nothing has to survive shell quoting — artist names in this
    library include Hebrew, Japanese and bracketed punctuation.
    """
    cmd = ["docker", "exec", "-i"]
    for key, value in (env or {}).items():
        cmd += ["-e", f"{key}={value}"]
    # Windows consoles and a plain container both default to something that
    # raises UnicodeEncodeError on half this library's artist names.
    cmd += ["-e", "PYTHONIOENCODING=utf-8", container, "python3", "-"]

    proc = subprocess.run(cmd, input=code, capture_output=True, text=True,
                          encoding="utf-8", errors="replace")
    if proc.returncode != 0:
        die(f"{label}: docker exec into {container!r} failed "
            f"(exit {proc.returncode})\n{proc.stderr.strip()}")
    try:
        return json.loads(proc.stdout)
    except json.JSONDecodeError:
        die(f"{label}: expected JSON from {container!r}, got:\n"
            f"{proc.stdout.strip()[:2000]}\n{proc.stderr.strip()[:2000]}")


def _run_scan(container: str, root: str, *, dry_run: bool) -> str:
    """Invoke the real `seekr scan` and return its output."""
    cmd = ["docker", "exec", "-e", "PYTHONIOENCODING=utf-8", container,
           "seekr", "scan", root]
    if dry_run:
        cmd.append("--dry-run")
    say(f"    $ {' '.join(cmd[cmd.index(container):])}")
    proc = subprocess.run(cmd, capture_output=True, text=True,
                          encoding="utf-8", errors="replace")
    out = (proc.stdout or "") + (proc.stderr or "")
    if proc.returncode != 0:
        say(f"    scan exited {proc.returncode} (it exits 0 even when "
            f"DEGRADED, so this is unusual)")
    return out


def die(msg: str) -> None:
    print(f"\nABORT: {msg}", file=sys.stderr)
    sys.exit(1)


def say(msg: str = "") -> None:
    print(msg, flush=True)


# ---------------------------------------------------------------------------
# in-container payloads
# ---------------------------------------------------------------------------

# Read one artist row plus its album tallies, and the current max(id) so the
# run phase can identify whatever the rescan creates. Read-only, on the live
# DB, from inside the container that owns it.
READ_ARTIST = r"""
import json, os, sqlite3
db = os.environ["DB_PATH"]
aid = os.environ.get("ARTIST_ID") or ""
c = sqlite3.connect("file:%s?mode=ro" % db, uri=True)
c.row_factory = sqlite3.Row
out = {"max_id": c.execute("SELECT MAX(id) FROM artists").fetchone()[0]}
if aid:
    row = c.execute("SELECT * FROM artists WHERE id=?", (int(aid),)).fetchone()
    if row is None:
        out["artist"] = None
    else:
        r = dict(row)
        n = c.execute(
            "SELECT COUNT(*), COALESCE(SUM(owned),0), COALESCE(SUM(wanted),0)"
            " FROM albums WHERE artist_id=?", (int(aid),)).fetchone()
        same = c.execute(
            "SELECT COUNT(*) FROM artists WHERE normalized_name=?"
            "   AND id<>?", (r["normalized_name"], int(aid))).fetchone()[0]
        out["artist"] = {
            "id": r["id"], "name": r["name"], "monitor_mode": r["monitor_mode"],
            "added_at": r["added_at"], "synced_at": r["synced_at"],
            "mb_id": r["mb_id"], "deezer_id": r["deezer_id"],
            "discogs_id": r["discogs_id"],
            "mb_id_origin": r["mb_id_origin"],
            "deezer_id_origin": r["deezer_id_origin"],
            "discogs_id_origin": r["discogs_id_origin"],
            "albums": n[0], "owned": n[1], "wanted": n[2],
            "same_named_rows": same,
        }
print(json.dumps(out))
"""

# Rows created after a known high-water mark, i.e. whatever the rescan added.
READ_NEW_ROWS = r"""
import json, os, sqlite3
c = sqlite3.connect("file:%s?mode=ro" % os.environ["DB_PATH"], uri=True)
c.row_factory = sqlite3.Row
rows = []
for r in c.execute("SELECT * FROM artists WHERE id>? ORDER BY id",
                   (int(os.environ["SINCE_ID"]),)):
    r = dict(r)
    n = c.execute(
        "SELECT COUNT(*), COALESCE(SUM(owned),0) FROM albums WHERE artist_id=?",
        (r["id"],)).fetchone()
    rows.append({
        "id": r["id"], "name": r["name"], "added_at": r["added_at"],
        "synced_at": r["synced_at"],
        "mb_id": r["mb_id"], "deezer_id": r["deezer_id"],
        "discogs_id": r["discogs_id"],
        "mb_id_origin": r["mb_id_origin"],
        "deezer_id_origin": r["deezer_id_origin"],
        "discogs_id_origin": r["discogs_id_origin"],
        "albums": n[0], "owned": n[1],
    })
out = {"rows": rows}
out["anchor_disputes"] = c.execute(
    "SELECT COUNT(*) FROM anchor_disputes").fetchone()[0]
out["proved_collisions"] = c.execute(
    "SELECT COUNT(*) FROM proved_collisions").fetchone()[0]
print(json.dumps(out))
"""

# WAL-safe backup. A plain file copy silently drops the WAL; .backup does not.
BACKUP = r"""
import json, os, sqlite3
src = sqlite3.connect("file:%s?mode=ro" % os.environ["DB_PATH"], uri=True)
dst = sqlite3.connect(os.environ["BACKUP_PATH"])
with dst:
    src.backup(dst)
dst.close(); src.close()
print(json.dumps({"path": os.environ["BACKUP_PATH"],
                  "bytes": os.path.getsize(os.environ["BACKUP_PATH"])}))
"""

# Locate the artist's directory and build the reference set with the SAME
# helper A3b uses, so this measures the code under test rather than a
# reimplementation of it.
BUILD_REFERENCE_SET = r"""
import importlib.util, json, os, sys
from importlib.machinery import SourceFileLoader
from pathlib import Path

loader = SourceFileLoader("_seekr_cli", os.environ.get("CLI", "/usr/local/bin/seekr"))
spec = importlib.util.spec_from_loader("_seekr_cli", loader)
cli = importlib.util.module_from_spec(spec)
sys.modules["_seekr_cli"] = cli
loader.exec_module(cli)

root = Path(os.environ["MUSIC_ROOT"])
want = os.environ["ARTIST_NAME"]
folder = os.environ.get("FOLDER") or ""

if folder:
    matches = [root / folder] if (root / folder).is_dir() else []
else:
    dirs = [d for d in root.iterdir() if d.is_dir() and not d.name.startswith(".")]
    matches = [d for d in dirs if d.name == want]
    if not matches:
        matches = [d for d in dirs if d.name.casefold() == want.casefold()]

out = {"candidates": [d.name for d in matches]}
if len(matches) == 1:
    adir = matches[0]
    out["folder"] = adir.name
    album_dirs = sorted(
        d for d in adir.iterdir() if d.is_dir() and not d.name.startswith("."))
    out["album_dirs"] = [d.name for d in album_dirs]
    ID3, NoHeader, MutagenFile = cli._try_import_id3()
    out["mutagen"] = ID3 is not None or MutagenFile is not None
    rs = cli._scan_reference_set(album_dirs, ID3, NoHeader, MutagenFile)
    out["reference_set"] = rs
    releases = (rs or {}).get("releases") or []
    out["n_releases"] = len(releases)
    keyed = [r for r in releases
             if any(r.get(k) for k in
                    ("isrc", "barcode", "catalognum", "mb_release_group_id",
                     "mb_release_id"))]
    out["n_keyed"] = len(keyed)
    out["keys"] = [
        {k: r[k] for k in
         ("title", "isrc", "barcode", "catalognum", "mb_release_group_id",
          "mb_release_id") if r.get(k)}
        for r in releases]
print(json.dumps(out, default=str))
"""

# Build the temp root: one symlink, named exactly as the real folder.
#
# The scan takes every immediate child of its music_root as an artist dir and
# has no per-artist filter, so this is how you scan one artist. The recorded
# album path is `relative_to(music_root)`, and because the symlink carries the
# SAME name as the real folder the relpath comes out identical -- no download
# location is rewritten. The incremental cache is keyed on sha1(music_root),
# so this writes its own cache file and leaves the collection's baseline alone.
MAKE_PROBE_ROOT = r"""
import json, os, shutil
from pathlib import Path
root = Path(os.environ["PROBE_ROOT"])
if root.exists():
    shutil.rmtree(root)
root.mkdir(parents=True)
target = Path(os.environ["MUSIC_ROOT"]) / os.environ["FOLDER"]
link = root / os.environ["FOLDER"]
os.symlink(target, link)
print(json.dumps({
    "root": str(root), "link": str(link), "target": str(target),
    "resolves": link.is_dir(),
    "albums_visible": sorted(d.name for d in link.iterdir() if d.is_dir()),
}))
"""

CLEANUP_PROBE_ROOT = r"""
import json, os, shutil
from pathlib import Path
root = Path(os.environ["PROBE_ROOT"])
existed = root.exists()
if existed:
    shutil.rmtree(root)
print(json.dumps({"removed": existed}))
"""

# Delete through the API, so the real cascade and the real code path run.
DELETE_ARTIST = r"""
import importlib.util, json, os, sys
from importlib.machinery import SourceFileLoader
loader = SourceFileLoader("_seekr_cli", os.environ.get("CLI", "/usr/local/bin/seekr"))
spec = importlib.util.spec_from_loader("_seekr_cli", loader)
cli = importlib.util.module_from_spec(spec)
sys.modules["_seekr_cli"] = cli
loader.exec_module(cli)
resp = cli.client().delete("/artists/%s" % os.environ["ARTIST_ID"])
print(json.dumps({"response": resp, "failed": bool(cli.request_failed(resp))},
                 default=str))
"""


# ---------------------------------------------------------------------------
# candidate scoring
# ---------------------------------------------------------------------------

def assess(artist: dict, probe: dict) -> tuple[list[str], list[str]]:
    """Return (blockers, warnings) for using this artist as the §6.2 target.

    Blockers make the test meaningless or unsafe. Warnings make it messier to
    interpret but not wrong.
    """
    blockers, warnings = [], []

    if not probe.get("mutagen"):
        blockers.append(
            "mutagen is missing in the agent container, so the scan resolves "
            "by name search only and A3b has nothing to send — this would "
            "measure the container, not the fix")
    if probe.get("n_keyed", 0) < 1:
        blockers.append(
            f"no release in this folder carries an evidence key "
            f"(isrc/barcode/catalognum/mb id): {probe.get('n_releases', 0)} "
            f"releases read, 0 keyed. A5 would refuse for want of evidence "
            f"and the run would prove nothing about proving")
    if artist.get("wanted"):
        blockers.append(
            f"{artist['wanted']} albums are WANTED on this artist; deleting "
            f"the row discards that queue and nothing re-derives it "
            f"(tools/export_residue.py exists for exactly this)")

    if artist.get("albums", 0) > 12:
        warnings.append(
            f"{artist['albums']} albums — the rescan has to re-fetch all of "
            f"them, and a big catalogue makes a partial result harder to read")
    if artist.get("owned", 0) != artist.get("albums", 0):
        warnings.append(
            f"{artist['owned']} of {artist['albums']} albums are owned; the "
            f"unowned ones came from a source sync and will not necessarily "
            f"come back identically")
    if artist.get("same_named_rows"):
        warnings.append(
            f"{artist['same_named_rows']} other row(s) share this "
            f"normalized_name — the re-add may dedup against one of them "
            f"(C66's population), which is interesting but is not the test "
            f"you meant to run")
    if artist.get("monitor_mode") != "all":
        warnings.append(
            f"monitor_mode is {artist['monitor_mode']!r}, not the default "
            f"'all'; the rescan re-adds with whatever --monitor-mode you pass")
    n_ids = sum(1 for k in ("mb_id", "deezer_id", "discogs_id") if artist.get(k))
    if n_ids < 2:
        warnings.append(
            f"the row holds only {n_ids} source id today, so there is little "
            f"to regress against — a richer row makes the comparison sharper")
    return blockers, warnings


def describe(a: dict) -> str:
    ids = " ".join(
        f"{k.split('_')[0]}={a[k]}({a.get(k + '_origin') or 'NULL'})"
        for k in ("mb_id", "deezer_id", "discogs_id") if a.get(k))
    return (f"id={a['id']} {a['name']!r}\n"
            f"      ids: {ids or '(none)'}\n"
            f"      albums={a['albums']} owned={a.get('owned', 0)} "
            f"wanted={a.get('wanted', 0)} monitor={a.get('monitor_mode')}\n"
            f"      added={a.get('added_at')} synced={a.get('synced_at')}")


# ---------------------------------------------------------------------------
# phases
# ---------------------------------------------------------------------------

def phase_check(args) -> dict:
    say("=" * 72)
    say("§6.2 PROBE — read-only check. Nothing is mutated in this phase.")
    say("=" * 72)

    say("\n[1/4] Reading the artist row from the server's live DB")
    state = _exec(args.server_container, READ_ARTIST,
                  {"DB_PATH": args.db_path, "ARTIST_ID": str(args.artist_id)},
                  label="read artist")
    artist = state.get("artist")
    if artist is None:
        die(f"no artist with id {args.artist_id} in {args.db_path}")
    say(f"      {describe(artist)}")
    say(f"      max(id) in artists = {state['max_id']}")

    say("\n[2/4] Building the reference set with the scan's own helper")
    probe = _exec(args.agent_container, BUILD_REFERENCE_SET,
                  {"MUSIC_ROOT": args.music_root, "ARTIST_NAME": artist["name"],
                   "FOLDER": args.folder or "", "CLI": args.cli_path},
                  label="build reference set")
    cands = probe.get("candidates") or []
    if len(cands) != 1:
        die(f"expected exactly one folder for {artist['name']!r} under "
            f"{args.music_root}, found {len(cands)}: {cands[:8]}\n"
            f"       pass --folder to name it explicitly")
    say(f"      folder: {probe['folder']!r}")
    say(f"      album dirs: {len(probe.get('album_dirs') or [])}")
    say(f"      mutagen available: {probe.get('mutagen')}")
    say(f"      releases read: {probe.get('n_releases')}  "
        f"with an evidence key: {probe.get('n_keyed')}")
    for k in (probe.get("keys") or [])[:10]:
        say(f"        - {k}")

    say("\n[3/4] Building the probe root and proving the scan sees it")
    made = _exec(args.agent_container, MAKE_PROBE_ROOT,
                 {"PROBE_ROOT": args.probe_root, "MUSIC_ROOT": args.music_root,
                  "FOLDER": probe["folder"]}, label="make probe root")
    say(f"      {made['link']} -> {made['target']}")
    say(f"      resolves: {made['resolves']}  "
        f"albums visible: {len(made['albums_visible'])}")
    if not made["resolves"]:
        die("the symlink does not resolve inside the agent container — the "
            "music mount does not cover that path")

    say("\n[4/4] Dry-run scan of the probe root (posts nothing)")
    out = _run_scan(args.agent_container, args.probe_root, dry_run=True)
    say(_indent(_summary_of(out)))

    blockers, warnings = assess(artist, probe)
    say("\n" + "=" * 72)
    if blockers:
        say("VERDICT: NOT a usable §6.2 target.")
        for b in blockers:
            say(f"  BLOCKER  {b}")
    else:
        say("VERDICT: usable.")
    for w in warnings:
        say(f"  warning  {w}")
    say("=" * 72)

    if not blockers:
        say("\nTo run it for real (THIS DELETES THE ROW AND ITS ALBUMS):")
        say(f"  python3 {sys.argv[0]} --artist-id {args.artist_id} "
            f"--music-root {args.music_root} --run --yes")
    return {"artist": artist, "probe": probe, "max_id": state["max_id"],
            "blockers": blockers, "warnings": warnings}


def phase_run(args, checked: dict) -> dict:
    artist = checked["artist"]
    before_max = checked["max_id"]

    say("\n" + "=" * 72)
    say("DESTRUCTIVE PHASE")
    say("=" * 72)

    say("\n[1/5] WAL-safe backup")
    backup_path = args.backup or f"{args.db_path}.pre62-{int(time.time())}.bak"
    b = _exec(args.server_container, BACKUP,
              {"DB_PATH": args.db_path, "BACKUP_PATH": backup_path},
              label="backup")
    say(f"      {b['path']}  ({b['bytes']:,} bytes)")
    say(f"      restore with: docker cp / mv {b['path']} -> {args.db_path} "
        f"(stop the container first)")

    say(f"\n[2/5] DELETE /artists/{args.artist_id}")
    d = _exec(args.agent_container, DELETE_ARTIST,
              {"ARTIST_ID": str(args.artist_id), "CLI": args.cli_path},
              label="delete artist")
    if d.get("failed"):
        die(f"delete failed: {d.get('response')!r} — nothing else was done, "
            f"and the backup at {b['path']} is untouched")
    say(f"      {d.get('response')}")

    say("\n[3/5] Real scan of the probe root — this is the code under test")
    out = _run_scan(args.agent_container, args.probe_root, dry_run=False)
    say(_indent(_summary_of(out)))

    say("\n[4/5] Reading what the scan created")
    after = _exec(args.server_container, READ_NEW_ROWS,
                  {"DB_PATH": args.db_path, "SINCE_ID": str(before_max)},
                  label="read new rows")
    rows = after["rows"]
    if not rows:
        say("      NO NEW ROW. The scan did not add the artist back.")
        say("      That is a finding, not a crash — read the scan output "
            "above for which branch it took (a dedup against a same-named "
            "row, a refused add, or an empty verdict).")
    for r in rows:
        say(f"      {describe(dict(r, wanted=0, monitor_mode='?'))}")

    say("\n[5/5] Gate tables")
    say(f"      anchor_disputes   {after['anchor_disputes']}")
    say(f"      proved_collisions {after['proved_collisions']}")

    origins = [v for r in rows for k, v in r.items()
               if k.endswith("_origin") and v]
    say("\n" + "=" * 72)
    say("RESULT")
    say("=" * 72)
    say(f"  before: {sum(1 for k in ('mb_id', 'deezer_id', 'discogs_id') if artist.get(k))} "
        f"source ids, origins "
        f"{[artist.get(k + '_origin') for k in ('mb_id', 'deezer_id', 'discogs_id')]}")
    if rows:
        r = rows[0]
        say(f"  after:  {sum(1 for k in ('mb_id', 'deezer_id', 'discogs_id') if r.get(k))} "
            f"source ids, origins "
            f"{[r.get(k + '_origin') for k in ('mb_id', 'deezer_id', 'discogs_id')]}")
        say(f"          albums {r['albums']} (was {artist['albums']}), "
            f"owned {r['owned']} (was {artist.get('owned', 0)})")
    if "proved" in origins:
        say("\n  *** An origin reads 'proved'. No production row has ever "
            "carried one. A5 decided this identity on evidence. ***")
    else:
        say("\n  No 'proved' origin. Read the scan output for A3b's counters: "
            "'Artists Added With Reference Set' means the evidence was SENT "
            "and the server still declined to prove — which is a server-side "
            "verdict and needs the seekr log, not this script (§8.1).")
    return {"after": after, "backup": b["path"]}


def _summary_of(out: str) -> str:
    """The SCAN SUMMARY block plus any DEGRADED banner; the rest is noise."""
    lines = out.splitlines()
    keep, on = [], False
    for line in lines:
        if "SCAN SUMMARY" in line:
            on = True
        if on and line.strip():
            keep.append(line.rstrip())
    tail = [l.rstrip() for l in lines
            if "DEGRADED" in l or "no releases at all" in l]
    return "\n".join(keep + tail) if (keep or tail) else out.strip()[-2000:]


def _indent(text: str, pad: str = "      ") -> str:
    return "\n".join(pad + l for l in text.splitlines())


def main() -> int:
    p = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--artist-id", type=int, required=True,
                   help="the artist row to delete and rebuild")
    p.add_argument("--music-root", required=True,
                   help="collection root as seen INSIDE the agent container")
    p.add_argument("--folder",
                   help="artist directory name, if it differs from the DB name")
    p.add_argument("--run", action="store_true",
                   help="perform the destructive test (default: check only)")
    p.add_argument("--yes", action="store_true",
                   help="required with --run; confirms the production mutation")
    p.add_argument("--server-container", default="seekr")
    p.add_argument("--agent-container", default="collection-agent")
    p.add_argument("--db-path", default="/db/seekr.db",
                   help="SEEKR_DB_PATH inside the server container. NOT "
                        "/data/seekr.db, which is a stale copy stuck at m015")
    p.add_argument("--cli-path", default="/usr/local/bin/seekr")
    p.add_argument("--probe-root", default=PROBE_ROOT)
    p.add_argument("--backup", help="where to write the .backup (server "
                                    "container path); default is alongside the DB")
    p.add_argument("--journal", help="write the before/after JSON here")
    p.add_argument("--keep-probe-root", action="store_true")
    args = p.parse_args()

    if args.run and not args.yes:
        die("--run mutates production (it DELETES an artist row and its "
            "albums). Re-run with --yes once you have read the check output.")

    record = {"artist_id": args.artist_id, "when": time.strftime("%FT%T%z")}
    try:
        record["check"] = phase_check(args)
        if args.run:
            if record["check"]["blockers"]:
                die("the check reported blockers; refusing to mutate. "
                    "Pick another artist.")
            record["run"] = phase_run(args, record["check"])
    finally:
        if not args.keep_probe_root:
            try:
                _exec(args.agent_container, CLEANUP_PROBE_ROOT,
                      {"PROBE_ROOT": args.probe_root}, label="cleanup")
            except SystemExit:
                say(f"\n(could not remove {args.probe_root}; harmless)")
        if args.journal:
            with open(args.journal, "w", encoding="utf-8") as fh:
                json.dump(record, fh, indent=2, default=str)
            say(f"\njournal: {args.journal}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
