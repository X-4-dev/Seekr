"""Diff the old `seekr scan` against the new server-side scan.

Both scanners exist simultaneously exactly once — between P5 and P8 of the CLI
deprecation — and this is the only step that can distinguish "the new scan is
correct" from "the new scan is self-consistent".

**The expected result is ZERO differences.** The spec's §0 was corrected on
2026-09-09: the two matchers were measured behaviourally identical (nine of ten
shared functions AST-identical, the tenth differing only in a type-variable
name, and zero divergence over 40,000 randomised cases). So this run confirms
that the REST of the new scan — tier ordering, the observation shape, the
ownership decision, the manifest and genre writes — reproduces the CLI's
verdicts on real data at scale.

Read a non-zero result in this order, which is the reverse of what the original
plan assumed:

  1. A HARNESS BUG — the two sides were not given equivalent inputs.
  2. A BUG IN THE NEW SCAN — a tier ported wrong, or an observation field
     dropped between the agent and the server.
  3. A GENUINE MATCHER DIFFERENCE — only once the first two are excluded, and
     it would contradict a measurement of 40,000 randomised cases, so it needs
     its own evidence before it is believed.

A large result is a broken harness until proven otherwise.

**What this CANNOT compare.** The CLI's dry-run returns a synthetic
`artist_id = -1` for an artist it would add, so it cannot match albums under a
newly-added artist. Both sides therefore run with artist-adding OFF, and this
covers album matching for artists ALREADY in the database. Resolution is
compared instead by tests/test_resolution_differential.py, which drives both
implementations from one fixture world — that is the cover for the part this
run cannot reach.

Usage:

    python -m tools.scan_differential --music-root /music \\
        --subset subset.txt --db /data/seekr.db --out differential.json

`--subset` takes one artist directory name per line. Omit it to walk the whole
collection, which is a much longer exercise and not what gates deletion.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import sys
from collections import Counter
from importlib.machinery import SourceFileLoader
from pathlib import Path

_REPO = Path(__file__).resolve().parent.parent

#: Fields compared per album directory, and the difference `kind` each raises.
#: `genres` is compared as a SET: both sides read the same tag and only the
#: order they emit can differ, so ordering noise would bury the real findings.
_COMPARED = ("album_id", "tier", "owned", "file_count", "genres")


def _differs(field: str, left, right) -> bool:
    if field == "genres":
        return set(left or ()) != set(right or ())
    return left != right


def compare(cli: dict, server: dict) -> dict:
    """Diff two {album_reldir: verdict|None} maps.

    One album directory yields at most ONE difference, carrying every field
    that disagreed. A row differing in several fields is one finding to
    classify, not five.
    """
    reldirs = sorted(set(cli) | set(server))
    differences: list = []
    agreed = 0

    for reldir in reldirs:
        in_cli, in_server = reldir in cli, reldir in server
        if not in_server:
            differences.append({
                "reldir": reldir, "kind": "missing_from_server",
                "kinds": ["missing_from_server"],
                "cli": cli[reldir], "server": None,
            })
            continue
        if not in_cli:
            differences.append({
                "reldir": reldir, "kind": "missing_from_cli",
                "kinds": ["missing_from_cli"],
                "cli": None, "server": server[reldir],
            })
            continue

        left, right = cli[reldir], server[reldir]
        if left is None and right is None:
            agreed += 1
            continue
        if left is None or right is None:
            kind = "server_only" if left is None else "cli_only"
            differences.append({
                "reldir": reldir, "kind": kind, "kinds": [kind],
                "cli": left, "server": right,
            })
            continue

        kinds = [f for f in _COMPARED
                 if _differs(f, left.get(f), right.get(f))]
        if not kinds:
            agreed += 1
            continue
        differences.append({
            "reldir": reldir, "kind": kinds[0], "kinds": kinds,
            "cli": left, "server": right,
        })

    def _tiers(verdicts: dict) -> dict:
        counter = Counter(
            (v or {}).get("tier") or "(no match)" for v in verdicts.values())
        return dict(sorted(counter.items()))

    return {
        "compared": len(reldirs),
        "agreed": agreed,
        # A harness that looked at nothing must not report success. The whole
        # risk of this run is that a CLEAN report means the collector broke,
        # and "0 differences" reads identically either way.
        "empty": len(reldirs) == 0,
        "differences": differences,
        "tiers": {"cli": _tiers(cli), "server": _tiers(server)},
    }


def render(report: dict) -> str:
    """The report as text, for the findings document."""
    lines: list = []
    if report["empty"]:
        lines.append("NOTHING WAS COMPARED — the collectors returned no album")
        lines.append("directories at all. This is a harness failure, not a")
        lines.append("clean result. Check --subset and --music-root.")
        return "\n".join(lines)

    lines.append(f"{report['compared']} compared, {report['agreed']} agreed, "
                 f"{len(report['differences'])} differences")
    lines.append("")
    lines.append("Tier usage:")
    for side in ("cli", "server"):
        counts = ", ".join(f"{tier}={n}"
                           for tier, n in report["tiers"][side].items())
        lines.append(f"  {side:7} {counts or '(none)'}")

    if report["differences"]:
        lines.append("")
        lines.append("Differences:")
        by_kind = Counter(d["kind"] for d in report["differences"])
        for kind, n in sorted(by_kind.items()):
            lines.append(f"  {kind}: {n}")
        lines.append("")
        for d in report["differences"]:
            lines.append(f"  {d['reldir']}  [{', '.join(d['kinds'])}]")
            lines.append(f"      cli    {d['cli']}")
            lines.append(f"      server {d['server']}")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Collectors
# ---------------------------------------------------------------------------

def _load_cli():
    """Load the retired `seekr` CLI, if it has been restored.

    The CLI was deleted after this harness confirmed the two scanners agreed
    (578/578, 0 differences -- docs/scan-differential-findings-2026-09-09.md).
    Restoring it is one command:

        git checkout <sha-before-deletion> -- seekr

    What does NOT come back with it is comparability: the further the server
    moves from that commit, the more a difference means "the server changed"
    rather than "the port was wrong". Re-run soon or interpret carefully.
    """
    cli_path = _REPO / "seekr"
    if not cli_path.exists():
        raise SystemExit(
            "tools/scan_differential: the `seekr` CLI is not present. It was "
            "deleted after this harness confirmed the two scanners agreed. "
            "Restore it to compare again:\n"
            "    git checkout <sha-before-deletion> -- seekr")
    name = "_seekr_cli_differential"
    loader = SourceFileLoader(name, str(_REPO / "seekr"))
    spec = importlib.util.spec_from_loader(name, loader)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def _verdict(album_id, tier, owned, genres, file_count) -> dict:
    return {"album_id": album_id, "tier": tier, "owned": owned,
            "genres": sorted(genres or ()), "file_count": file_count}


def collect_server(db, storage_backend, subset) -> dict:
    """The new scan's verdicts, without writing anything.

    Runs the real tiers against the real inventory; the only thing it does not
    do is persist, which is what makes it safe against a snapshot of
    production.

    **THIS COLLECTOR HAS DRIFTED FROM THE SCAN AND A REVIVED RUN WOULD LIE.**
    It was written when `match_album` was the whole artist-scoped story. Since
    then the scan gained the `xref_bridge` and `global_id` tiers, the second
    rung of `tag_id`, the same-named narrowing (`_artist_ids_by_name` takes the
    folder's tag ids here and is called without them below) and the Mode-A tag
    identity override. None of that runs here.

    So "0 differences" out of this tool now means "the two agree on tier 1a and
    tier 2", not "the two agree". That was true and sufficient for P6, whose
    findings are in docs/scan-differential-findings-2026-09-09.md; it is not
    true of a comparison run today. Anyone reviving this has to bring the
    collector back level with `collectionscan._one_dir` first, or scope the
    claim to the tiers it actually drives.
    """
    import collectionscan

    out: dict = {}
    dirs = subset if subset else storage_backend.list_artist_dirs()
    for reldir in dirs:
        try:
            # Without the track signal: this collector reads titles,
            # years, ids, genres and the file count, and none of the tiers it
            # drives touch the per-track tracklists. Defaulting it to True is
            # how the same walk in scan_dryrun turned a three-minute count
            # into a ten-hour one.
            inv = storage_backend.inventory(reldir, with_track_signal=False)
        except OSError as exc:
            print(f"  ! {reldir}: {exc}", file=sys.stderr)
            continue
        if collectionscan.is_blocked_dir(db, inv.name):
            continue
        artist_ids = collectionscan._artist_ids_by_name(db, inv.name)
        candidates = {aid: db.get_albums_for_artist(aid) for aid in artist_ids}
        for obs in inv.albums:
            if obs.is_compilation:
                continue
            hit = None
            for aid in artist_ids:
                found = collectionscan.match_album(
                    obs, candidates.get(aid) or [])
                if found is not None:
                    row, tier = found
                    hit = _verdict(
                        row["id"], tier,
                        "already_owned" if row.get("owned") else "marked_owned",
                        obs.genres, len(obs.files))
                    break
            out[obs.reldir] = hit
    return out


def collect_cli(cli, client, music_root: Path, subset) -> dict:
    """The CLI's verdicts for the same directories.

    Uses the CLI's own AlbumMeta, its own tag reader and its own
    find_matching_album, driven through the same DB-backed candidate lists, so
    the only thing that can differ is the logic under test.
    """
    ID3, NoHeader, MutagenFile = cli._try_import_id3()
    out: dict = {}
    dirs = subset if subset else sorted(
        d.name for d in music_root.iterdir()
        if d.is_dir() and not d.name.startswith("."))

    for reldir in dirs:
        artist_dir = music_root / reldir
        if not artist_dir.is_dir():
            continue
        if cli._is_skippable_collection_dir(artist_dir.name.strip()):
            continue
        rows = client(artist_dir.name.strip())
        for album_dir in sorted(d for d in artist_dir.iterdir() if d.is_dir()):
            meta = cli._album_meta_from_dir(album_dir, ID3, NoHeader, MutagenFile)
            if meta is None:
                continue
            rel = album_dir.relative_to(music_root).as_posix()
            if meta.is_compilation:
                continue
            # The beets-unified tag_album_ids sub-tier is dropped on BOTH
            # sides, symmetrically. Resolving one costs a rate-limited upstream
            # call, which a differential against a production snapshot has no
            # business making -- and the CLI's tier would dereference a null
            # ctx to do it. The server collector passes no resolve_album_id for
            # the same reason, so neither side uses the sub-tier and the
            # comparison stays honest. Albums that would have bound only that
            # way appear as agreed no-matches, which is a known blind spot
            # rather than a silent one.
            meta.tag_album_ids = []
            matched = cli._match_album_by_tag_ids(None, meta, rows)
            tier = "tag_id" if matched is not None else None
            if matched is None:
                matched = cli.find_matching_album(meta.title, meta.year, rows)
                tier = "title" if matched is not None else None
            out[rel] = None if matched is None else _verdict(
                matched["id"], tier,
                "already_owned" if matched.get("owned") else "marked_owned",
                meta.genres, len(cli._read_album_files(album_dir)))
    return out



def suggest_subset(music_root: Path, per_shape: int = 12) -> list:
    """Artist folders chosen for SHAPE COVERAGE, not at random.

    A random sample of a large collection is mostly the easy case -- one
    artist, one album, a clean title -- and proves least about the parts that
    actually differ between two scanners. This picks folders that exercise each
    known hazard, so a small subset still covers them:

      collab      a folder name that parses into several credited artists
      multidisc   audio only in subdirectories (CD1/, Disc 2/)
      bucket      compilation / various-artists buckets
      yeardir     "Album (1997)" -- the year-in-folder-name split
      untagged    an album whose sample file carries no ids at all
      deep        an artist with many albums, where a mis-bind is expensive
      plain       ordinary folders, as the control

    Prints one name per line, ready to redirect into a subset file.
    """
    import collectioninv
    from matching import _CREDIT_LIST_SEP_RE

    buckets: dict = {k: [] for k in
                     ("collab", "multidisc", "bucket", "yeardir",
                      "untagged", "deep", "plain")}
    ID3, NoHeader, _t, MutagenFile = collectioninv.require_deps()

    for artist_dir in sorted(p for p in music_root.iterdir() if p.is_dir()):
        name = artist_dir.name.strip()
        if name.startswith("."):
            continue
        try:
            albums = [d for d in artist_dir.iterdir() if d.is_dir()]
        except OSError:
            continue
        if not albums:
            continue

        shape = "plain"
        lowered = name.casefold()
        if any(w in lowered for w in
               ("various", "compilation", "non-album", "v.a.", "verschied")):
            shape = "bucket"
        elif len([p for p in _CREDIT_LIST_SEP_RE.split(name) if p.strip()]) > 1:
            shape = "collab"
        elif len(albums) >= 25:
            shape = "deep"
        elif any(collectioninv.first_audio_file(a) is None
                 and collectioninv.album_signature(a) is not None
                 for a in albums):
            shape = "multidisc"
        elif any(collectioninv.YEAR_DIR_RE.match(a.name.strip())
                 for a in albums):
            shape = "yeardir"
        else:
            sample = collectioninv.first_audio_file(albums[0])
            if sample is not None:
                tags = collectioninv.read_file_tags(
                    sample, ID3, NoHeader, MutagenFile)
                if not (tags.artist_ids or tags.mb_release_group_ids
                        or tags.tag_album_ids):
                    shape = "untagged"

        if len(buckets[shape]) < per_shape:
            buckets[shape].append(name)
        if all(len(v) >= per_shape for v in buckets.values()):
            break

    for shape, names in buckets.items():
        for n in names:
            print(n)
        print(f"# {shape}: {len(names)}", file=sys.stderr)
    return [n for names in buckets.values() for n in names]


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--music-root", required=True, type=Path)
    parser.add_argument("--db", default=None,
                        help="the SNAPSHOT database — never production")
    parser.add_argument("--subset", type=Path,
                        help="one artist directory per line")
    parser.add_argument("--out", type=Path, default=Path("differential.json"))
    parser.add_argument(
        "--suggest-subset", type=int, metavar="N",
        help="print N artist folders per shape and exit, for a subset file")
    args = parser.parse_args(argv)

    if args.suggest_subset:
        sys.path.insert(0, str(_REPO))
        suggest_subset(args.music_root, args.suggest_subset)
        return 0

    sys.path.insert(0, str(_REPO))
    import storage
    from db import Database

    subset = None
    if args.subset:
        subset = [line.strip() for line in
                  args.subset.read_text(encoding="utf-8").splitlines()
                  if line.strip() and not line.startswith("#")]

    if not args.db:
        parser.error("--db is required unless --suggest-subset is given")
    db = Database(args.db)
    backend = storage.LocalStorage(args.music_root)

    def candidates_for(name: str) -> list:
        """The same candidate rows both sides match against, from one query."""
        import matching
        rows = db.artists_by_normalized_name(matching.normalize_title(name))
        if len(rows) != 1:
            return []
        return db.get_albums_for_artist(rows[0]["id"])

    print("collecting server verdicts…", file=sys.stderr)
    server = collect_server(db, backend, subset)
    print(f"  {len(server)} album directories", file=sys.stderr)

    print("collecting CLI verdicts…", file=sys.stderr)
    cli = collect_cli(_load_cli(), candidates_for, args.music_root, subset)
    print(f"  {len(cli)} album directories", file=sys.stderr)

    report = compare(cli, server)
    args.out.write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(render(report))
    # Non-zero when nothing was compared, so a broken collector cannot pass
    # for a clean run in a script.
    return 2 if report["empty"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
