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

## Where it runs

**On the collection-agent host**, and it assumes nothing about where Seekr
lives. Every read and write goes over HTTP through the agent's own
`SEEKR_URL` + `SEEKR_API_KEY` — the same route the scan uses — so the database
is never opened and it does not matter whether the server is the same box or
across a tailnet. `GET /artists/{id}` returns the row whole, origins included.

Only two things want the Seekr container directly, and the script finds it
itself: it uses **local docker** if the container is running on this host,
falls back to `--server-ssh USER@HOST` if given, and otherwise says so.

  * the **WAL-safe backup**, mandatory before `--run`. If neither route
    reaches the server, pass `--backup-taken` to assert you took one yourself.
    Nothing is deleted until one of those three is true.
  * `anchor_disputes` / `proved_collisions`, which no API exposes. Skipped with
    a note when unreachable — they are context, not the result.

    # 1. read-only: validate the candidate and prove the scan plumbing
    python3 tools/probe_a3b_one_artist.py --artist-id 309

    # 2. destructive (co-located server: the backup is taken automatically)
    python3 tools/probe_a3b_one_artist.py --artist-id 309 --run --yes

    # 2b. ...server on another host
    python3 tools/probe_a3b_one_artist.py --artist-id 309 \
        --server-ssh user@host --run --yes

`--music-root` defaults to `/music`, the agent's read-only collection mount.

## Rolling the whole thing back

If you already take WAL-safe snapshots, the cleanest rollback is to restore
one: it undoes the delete and the re-add together, with no partial state.

    stop seekr → replace the DB file with the snapshot → start seekr

**It also undoes everything else written in that window**, so the instance has
to be quiet: no Soularr run, no downloads landing, no other scan, nobody
marking albums wanted. Take the snapshot immediately before `--run` and
restore immediately after reading the result, or don't restore at all.

**And consider not restoring.** If the re-add produces a *better* row — more
source ids, or an origin reading `proved` — restoring throws that away and
puts the guessed row back. Decide after reading the result, not before.
"""

from __future__ import annotations

import argparse
import json
import shlex
import subprocess
import sys
import time

PROBE_ROOT = "/tmp/a3b-probe"
ID_COLUMNS = ("mb_id", "deezer_id", "discogs_id")


# ---------------------------------------------------------------------------
# plumbing
# ---------------------------------------------------------------------------

def _exec(container: str, code: str, env: dict | None = None, *,
          label: str, ssh: str | None = None, sudo: bool = False,
          tolerate_failure: bool = False) -> dict | None:
    """Run `code` under python3 inside `container` and parse its JSON stdout.

    The code arrives on stdin and its parameters arrive as environment
    variables, so nothing has to survive shell quoting — artist names in this
    library include Hebrew, Japanese and bracketed punctuation. With `ssh` the
    whole docker invocation is quoted once and handed to the remote shell,
    which is the only place quoting is unavoidable.
    """
    inner = ["docker", "exec", "-i"]
    if sudo:
        inner.insert(0, "sudo")
    for key, value in (env or {}).items():
        inner += ["-e", f"{key}={value}"]
    inner += ["-e", "PYTHONIOENCODING=utf-8", container, "python3", "-"]
    cmd = ["ssh", ssh, " ".join(shlex.quote(c) for c in inner)] if ssh else inner

    proc = subprocess.run(cmd, input=code, capture_output=True, text=True,
                          encoding="utf-8", errors="replace")
    if proc.returncode != 0:
        where = f"{ssh}:{container}" if ssh else container
        msg = (f"{label}: exec into {where} failed (exit {proc.returncode})\n"
               f"{proc.stderr.strip()}")
        if tolerate_failure:
            say(f"      skipped — {msg.splitlines()[0]}")
            return None
        die(msg)
    try:
        return json.loads(proc.stdout)
    except json.JSONDecodeError:
        if tolerate_failure:
            say(f"      skipped — {label}: no JSON back")
            return None
        die(f"{label}: expected JSON, got:\n{proc.stdout.strip()[:2000]}\n"
            f"{proc.stderr.strip()[:2000]}")


def _run_scan(container: str, root: str, *, dry_run: bool) -> str:
    """Invoke the real `seekr scan` in the agent and return its output."""
    cmd = ["docker", "exec", "-e", "PYTHONIOENCODING=utf-8", container,
           "seekr", "scan", root]
    if dry_run:
        cmd.append("--dry-run")
    say(f"    $ {' '.join(cmd[2:])}")
    proc = subprocess.run(cmd, capture_output=True, text=True,
                          encoding="utf-8", errors="replace")
    if proc.returncode != 0:
        say(f"    scan exited {proc.returncode} (it exits 0 even when "
            f"DEGRADED, so this is unusual)")
    return (proc.stdout or "") + (proc.stderr or "")


def _container_is_local(name: str) -> bool:
    """Is `name` running under docker on THIS host?

    Decides whether the Seekr container is reachable without ssh. Asked rather
    than assumed, because the collection-agent exists for split-host setups but
    does not imply one — the server may well be the same box.
    """
    try:
        proc = subprocess.run(["docker", "ps", "--format", "{{.Names}}"],
                              capture_output=True, text=True,
                              encoding="utf-8", errors="replace", timeout=30)
    except (OSError, subprocess.SubprocessError):
        return False
    if proc.returncode != 0:
        return False
    return name in proc.stdout.split()


def server_route(args) -> tuple[str | None, str]:
    """Pick how to reach the Seekr container: (ssh_target_or_None, label).

    Local docker wins over ssh — if the container is right here, an ssh hop to
    reach it would be theatre. Returns (None, "unreachable") when neither
    works, which is what makes `--backup-taken` necessary rather than
    decorative.
    """
    if _container_is_local(args.server_container):
        return None, f"local docker ({args.server_container})"
    if args.server_ssh:
        return args.server_ssh, f"ssh {args.server_ssh} ({args.server_container})"
    return None, "unreachable"


def die(msg: str) -> None:
    print(f"\nABORT: {msg}", file=sys.stderr)
    sys.exit(1)


def say(msg: str = "") -> None:
    print(msg, flush=True)


# ---------------------------------------------------------------------------
# payloads that run inside the AGENT container
# ---------------------------------------------------------------------------

# Every payload that talks to Seekr loads the bundled CLI and reuses its
# client, so it inherits SEEKR_URL / SEEKR_API_KEY and the tailnet route
# already proven to work by the scan itself.
_LOAD_CLI = r"""
import importlib.util, json, os, sys
from importlib.machinery import SourceFileLoader
from pathlib import Path
loader = SourceFileLoader("_seekr_cli", os.environ.get("CLI", "/usr/local/bin/seekr"))
spec = importlib.util.spec_from_loader("_seekr_cli", loader)
cli = importlib.util.module_from_spec(spec)
sys.modules["_seekr_cli"] = cli
loader.exec_module(cli)
"""

# The artist row (origins included -- GET /artists/{id} is SELECT * with only
# the name cleaned), its album tallies, the full id set as a high-water mark,
# and how many rows share its lookup key. That key is `artist_lookup_key`, the
# scan's OWN name key, because the question it answers is "will the re-add
# dedup against a sibling instead of proving anything".
READ_STATE = _LOAD_CLI + r"""
c = cli.client()
aid = int(os.environ["ARTIST_ID"])
row = c.get("/artists/%d" % aid, tolerate=(404,))
if cli.request_failed(row) or not row:
    print(json.dumps({"artist": None})); raise SystemExit(0)
albums = c.get("/artists/%d/albums" % aid)
if cli.request_failed(albums):
    albums = []
slim = c.get("/artists", slim=1)
if cli.request_failed(slim):
    slim = []
key = cli.artist_lookup_key(row.get("name") or "")
same = sum(1 for a in slim
           if a.get("id") != aid
           and cli.artist_lookup_key(a.get("name") or "") == key)
artist = {k: row.get(k) for k in (
    "id", "name", "monitor_mode", "added_at", "synced_at",
    "mb_id", "deezer_id", "discogs_id",
    "mb_id_origin", "deezer_id_origin", "discogs_id_origin")}
artist.update({
    "albums": len(albums),
    "owned": sum(1 for a in albums if a.get("owned")),
    "wanted": sum(1 for a in albums if a.get("wanted")),
    "same_named_rows": same,
})
print(json.dumps({"artist": artist,
                  "known_ids": sorted(a["id"] for a in slim if a.get("id"))}))
"""

# Whatever the rescan created: the id set diffed against the high-water mark.
# A diff rather than max(id)+1 because it also catches the case where nothing
# was created at all, which is a result and not an error.
READ_NEW_ROWS = _LOAD_CLI + r"""
c = cli.client()
before = set(json.loads(os.environ["KNOWN_IDS"]))
slim = c.get("/artists", slim=1)
if cli.request_failed(slim):
    print(json.dumps({"error": "listing failed", "rows": []})); raise SystemExit(0)
rows = []
for aid in sorted({a["id"] for a in slim if a.get("id")} - before):
    row = c.get("/artists/%d" % aid, tolerate=(404,))
    if cli.request_failed(row) or not row:
        continue
    albums = c.get("/artists/%d/albums" % aid)
    if cli.request_failed(albums):
        albums = []
    r = {k: row.get(k) for k in (
        "id", "name", "added_at", "synced_at",
        "mb_id", "deezer_id", "discogs_id",
        "mb_id_origin", "deezer_id_origin", "discogs_id_origin")}
    r.update({"albums": len(albums),
              "owned": sum(1 for a in albums if a.get("owned")),
              "wanted": sum(1 for a in albums if a.get("wanted")),
              "monitor_mode": row.get("monitor_mode")})
    rows.append(r)
print(json.dumps({"rows": rows}))
"""

# Locate the artist's directory and build the reference set with the SAME
# helper A3b uses, so the pre-flight measures the code under test rather than
# a reimplementation of it.
BUILD_REFERENCE_SET = _LOAD_CLI + r"""
root = Path(os.environ["MUSIC_ROOT"])
want = os.environ["ARTIST_NAME"]
folder = os.environ.get("FOLDER") or ""

if folder:
    matches = [root / folder] if (root / folder).is_dir() else []
else:
    dirs = [d for d in root.iterdir() if d.is_dir() and not d.name.startswith(".")]
    matches = [d for d in dirs if d.name == want]
    if not matches:
        key = cli.artist_lookup_key(want)
        matches = [d for d in dirs if cli.artist_lookup_key(d.name) == key]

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
    # Take the field names from the CLI's own mirror of
    # referenceset._EVIDENCE_KEYS (seekr:3006) rather than restating them: an
    # earlier draft looked for `mb_release_id`/`mb_release_group_id`, which do
    # not exist, so every folder scored 0 keyed and would have been blocked.
    # `referenceset` itself is not in the agent image; the CLI's mirror is.
    keyfields = tuple(cli._EVIDENCE_KEYS)
    out["n_keyed"] = sum(1 for r in releases if any(r.get(k) for k in keyfields))
    out["keys"] = [{k: r[k] for k in ("title",) + keyfields if r.get(k)}
                   for r in releases]
    # NOT computed here: whether these releases can reach MIN_CORROBORATION.
    # That is identityproof.release_key's job and it is server-side, absent
    # from this image. Reimplementing its priority order would be a second
    # hand-copy to drift out of step (matching.py is the precedent). The rule
    # is in the runbook: distinct RELEASES corroborate, two rips of one record
    # do not, and stage 1b is worth exactly one fact however many there are.
print(json.dumps(out, default=str))
"""

# Build the temp root: one symlink, named exactly as the real folder.
#
# `seekr scan` takes every immediate child of its music_root as an artist dir
# and has no per-artist filter, so this is how you scan one artist. The
# recorded album path is `relative_to(music_root)`, and because the symlink
# carries the SAME name as the real folder the relpath comes out identical --
# no download location is rewritten. The incremental cache is keyed on
# sha1(music_root) (`_scan_state_path`), so this writes its own cache file and
# leaves the collection's baseline alone.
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
DELETE_ARTIST = _LOAD_CLI + r"""
resp = cli.client().delete("/artists/%s" % os.environ["ARTIST_ID"])
print(json.dumps({"response": resp, "failed": bool(cli.request_failed(resp))},
                 default=str))
"""


# ---------------------------------------------------------------------------
# payloads that run inside the SEEKR container (optional, over --server-ssh)
# ---------------------------------------------------------------------------

# WAL-safe. A plain file copy silently drops the WAL; .backup does not.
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

GATE_TABLES = r"""
import json, os, sqlite3
c = sqlite3.connect("file:%s?mode=ro" % os.environ["DB_PATH"], uri=True)
print(json.dumps({
    "anchor_disputes": c.execute("SELECT COUNT(*) FROM anchor_disputes").fetchone()[0],
    "proved_collisions": c.execute("SELECT COUNT(*) FROM proved_collisions").fetchone()[0],
}))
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
            f"(artist_id/release_id/release_group_id/isrc/barcode/"
            f"catalognum/track_titles): {probe.get('n_releases', 0)} releases "
            f"read, 0 keyed. A5 would refuse for want of evidence and the run "
            f"would prove nothing about proving")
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
            f"artist_lookup_key — the re-add may dedup against one of them "
            f"(C66's population), which is interesting but is not the test "
            f"you meant to run. NOTE the key is the scan's own "
            f"NFC+casefold lookup key, which is what decides that dedup — "
            f"NOT the DB's normalized_name, and C72 is what happens when "
            f"those two get conflated")
    if artist.get("monitor_mode") != "all":
        warnings.append(
            f"monitor_mode is {artist['monitor_mode']!r}, not the default "
            f"'all'; the rescan re-adds with whatever --monitor-mode you pass")
    n_ids = sum(1 for k in ID_COLUMNS if artist.get(k))
    if n_ids < 2:
        warnings.append(
            f"the row holds only {n_ids} source id today, so there is little "
            f"to regress against — a richer row makes the comparison sharper")
    return blockers, warnings


def describe(a: dict) -> str:
    ids = " ".join(
        f"{k.split('_')[0]}={a[k]}({a.get(k + '_origin') or 'NULL'})"
        for k in ID_COLUMNS if a.get(k))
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
    ssh, label = server_route(args)
    say(f"  agent container : {args.agent_container} (this host)")
    say(f"  seekr container : {label}")
    if label == "unreachable":
        say("                    all state is still readable over the API; "
            "only the backup")
        say("                    and the gate tables want the container")
    say("=" * 72)

    say("\n[1/4] Reading the artist over the API (the agent's own route)")
    state = _exec(args.agent_container, READ_STATE,
                  {"ARTIST_ID": str(args.artist_id), "CLI": args.cli_path},
                  label="read artist")
    artist = state.get("artist")
    if artist is None:
        die(f"the server has no artist with id {args.artist_id}")
    say(f"      {describe(artist)}")
    say(f"      rows currently known to the server: {len(state['known_ids'])}")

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
    say(_indent(_summary_of(_run_scan(args.agent_container, args.probe_root,
                                      dry_run=True))))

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
        extra = "" if label != "unreachable" else " --server-ssh <user@host>"
        say(f"  python3 {sys.argv[0]} --artist-id {args.artist_id}{extra} "
            f"--run --yes")
        if label != "unreachable":
            say(f"  The backup is taken automatically via {label}.")
        else:
            say("  ...or take the backup yourself and pass --backup-taken.")
    return {"artist": artist, "probe": probe,
            "known_ids": state["known_ids"],
            "blockers": blockers, "warnings": warnings}


def phase_run(args, checked: dict) -> dict:
    artist = checked["artist"]

    say("\n" + "=" * 72)
    say("DESTRUCTIVE PHASE")
    say("=" * 72)

    say("\n[1/5] Backup")
    ssh, label = server_route(args)
    backup_path = args.backup or f"{args.db_path}.pre62-{int(time.time())}.bak"
    if label != "unreachable":
        b = _exec(args.server_container, BACKUP,
                  {"DB_PATH": args.db_path, "BACKUP_PATH": backup_path},
                  label="backup", ssh=ssh, sudo=args.server_sudo)
        say(f"      {b['path']}  ({b['bytes']:,} bytes) via {label}")
        say("      restore = stop seekr, put this file back, start seekr — "
            "and read the\n      module docstring on what else that window "
            "rolls back")
    else:
        b = {"path": "(taken by the operator; not verified from here)"}
        say("      --backup-taken given, and the Seekr container is not "
            "reachable from\n      this host, so the backup is on your word")

    say(f"\n[2/5] DELETE /artists/{args.artist_id} (over the API)")
    d = _exec(args.agent_container, DELETE_ARTIST,
              {"ARTIST_ID": str(args.artist_id), "CLI": args.cli_path},
              label="delete artist")
    if d.get("failed"):
        die(f"delete failed: {d.get('response')!r} — nothing else was done")
    say(f"      {d.get('response')}")

    say("\n[3/5] Real scan of the probe root — this is the code under test")
    say(_indent(_summary_of(_run_scan(args.agent_container, args.probe_root,
                                      dry_run=False))))

    say("\n[4/5] Reading what the scan created")
    after = _exec(args.agent_container, READ_NEW_ROWS,
                  {"KNOWN_IDS": json.dumps(checked["known_ids"]),
                   "CLI": args.cli_path},
                  label="read new rows")
    rows = after.get("rows") or []
    if not rows:
        say("      NO NEW ROW. The scan did not add the artist back.")
        say("      That is a finding, not a crash — read the scan output "
            "above for which branch it took (a dedup against a same-named "
            "row, a refused add, or C70's empty verdict).")
    for r in rows:
        say(f"      {describe(r)}")

    say("\n[5/5] Gate tables")
    gate = None
    if label != "unreachable":
        gate = _exec(args.server_container, GATE_TABLES,
                     {"DB_PATH": args.db_path}, label="gate tables",
                     ssh=ssh, sudo=args.server_sudo, tolerate_failure=True)
    if gate:
        say(f"      anchor_disputes   {gate['anchor_disputes']}")
        say(f"      proved_collisions {gate['proved_collisions']}")
    else:
        say("      skipped — no API exposes them and the Seekr host is not "
            "reachable from here. Read them with:")
        say(f"      docker exec {args.server_container} python3 -c \"import "
            f"sqlite3;c=sqlite3.connect('file:{args.db_path}?mode=ro',uri=True);"
            f"print([c.execute('SELECT COUNT(*) FROM '+t).fetchone()[0] for t "
            f"in ('anchor_disputes','proved_collisions')])\"")

    say("\n" + "=" * 72)
    say("RESULT")
    say("=" * 72)
    before_ids = sum(1 for k in ID_COLUMNS if artist.get(k))
    say(f"  before: {before_ids} source ids, origins "
        f"{[artist.get(k + '_origin') for k in ID_COLUMNS]}")
    origins: list[str] = []
    if rows:
        r = rows[0]
        origins = [v for k, v in r.items() if k.endswith("_origin") and v]
        say(f"  after:  {sum(1 for k in ID_COLUMNS if r.get(k))} source ids, "
            f"origins {[r.get(k + '_origin') for k in ID_COLUMNS]}")
        say(f"          albums {r['albums']} (was {artist['albums']}), "
            f"owned {r['owned']} (was {artist.get('owned', 0)})")
    if "proved" in origins:
        say("\n  *** An origin reads 'proved'. No production row has ever "
            "carried one. A5 decided this identity on evidence. ***")
    else:
        say("\n  No 'proved' origin. Read the scan output for A3b's counters: "
            "'Artists Added With Reference Set' means the evidence was SENT "
            "and the server still declined to prove — a server-side verdict, "
            "which needs the Seekr log and not this script (§8.1).")
    return {"after": after, "backup": b["path"], "gate": gate}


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
    p.add_argument("--music-root", default="/music",
                   help="collection root INSIDE the agent container "
                        "(default: /music)")
    p.add_argument("--folder",
                   help="artist directory name, if it differs from the DB name")
    p.add_argument("--run", action="store_true",
                   help="perform the destructive test (default: check only)")
    p.add_argument("--yes", action="store_true",
                   help="required with --run; confirms the production mutation")
    p.add_argument("--agent-container", default="collection-agent",
                   help="container on THIS host holding the music and the CLI")
    p.add_argument("--server-ssh", metavar="USER@HOST",
                   help="ssh target for the Seekr host, so this can take the "
                        "backup and read the gate tables. Without it, --run "
                        "requires --backup-taken")
    p.add_argument("--backup-taken", action="store_true",
                   help="you have already taken a WAL-safe backup on the "
                        "Seekr host; proceed without --server-ssh")
    p.add_argument("--server-container", default="seekr",
                   help="container name on the Seekr host (with --server-ssh)")
    p.add_argument("--server-sudo", action="store_true",
                   help="prefix the remote docker call with sudo")
    p.add_argument("--db-path", default="/db/seekr.db",
                   help="SEEKR_DB_PATH inside the Seekr container. NOT "
                        "/data/seekr.db, which is a stale copy stuck at m015")
    p.add_argument("--cli-path", default="/usr/local/bin/seekr")
    p.add_argument("--probe-root", default=PROBE_ROOT)
    p.add_argument("--backup", help="where to write the .backup, on the Seekr "
                                    "host; default is alongside the DB")
    p.add_argument("--journal", help="write the before/after JSON here")
    p.add_argument("--keep-probe-root", action="store_true")
    args = p.parse_args()

    if args.run and not args.yes:
        die("--run mutates production (it DELETES an artist row and its "
            "albums). Re-run with --yes once you have read the check output.")
    if args.run and not (args.backup_taken
                         or server_route(args)[1] != "unreachable"):
        die(f"--run needs a backup, and the Seekr container "
            f"({args.server_container!r}) is not\n"
            "       running on this host. Either pass --server-ssh USER@HOST, "
            "name it with\n       --server-container, or take the backup "
            "yourself:\n"
            f"         docker exec {args.server_container} python3 -c "
            f"\"import sqlite3;s=sqlite3.connect('file:{args.db_path}?mode=ro',"
            f"uri=True);d=sqlite3.connect('{args.db_path}.pre62.bak');"
            f"s.backup(d)\"\n"
            "       ...and then re-run with --backup-taken.")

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
            _exec(args.agent_container, CLEANUP_PROBE_ROOT,
                  {"PROBE_ROOT": args.probe_root}, label="cleanup",
                  tolerate_failure=True)
        if args.journal:
            with open(args.journal, "w", encoding="utf-8") as fh:
                json.dump(record, fh, indent=2, default=str)
            say(f"\njournal: {args.journal}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
