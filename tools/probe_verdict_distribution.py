#!/usr/bin/env python3
"""What does A5 actually decide, over a real population?

`SEEKR_PROVE_IDENTITY`'s own description ends "Measure the verdict distribution
before turning it on." It has been on in production since 2026-08-05 and that
measurement has never been made. Task 9 measured *refusal* on 40 owned artists
with the gate off; C77 measured where `proved` is *reachable* (38% of
albumartists). Neither says what share of artists actually lose a cross-ref.

That matters because the trade is currently quantified on one side only.
C57/C58 measured what the gate removes — 11.6% of Deezer-sourced unowned albums
sit on a wrong-id row. Nobody has measured what it costs: how much correct
catalogue disappears with it. A refusal is the only verdict that loses
anything — `provisional` still attaches the id and fetches the albums — so the
number to want is the refusal share, per source, and how it varies with tag
richness.

## Method

Reference sets are synthesised from `beets.db` rather than read off every file,
because reading files means having them and the collection is remote. That is
legitimate only because C77b established beets is a sound proxy in BOTH
directions, and `tests/test_verdict_distribution_probe.py` pins the builder
against the one reference set we have ground truth for — 10,000 Maniacs, whose
file-derived set proved both cross-refs (C78).

Then `sync.prove_identity` runs for real, against the real APIs, exactly as the
add path calls it. **Nothing is written**: this reads beets, calls upstream, and
tallies. No Seekr database is touched, no artist is added or removed.

    ./.venv/Scripts/python.exe tools/probe_verdict_distribution.py --limit 60

Runs on the host: the repo carries `sync`, `sources` and `identityproof`, and
`.venv` has their dependencies. Credentials come from `.env`.

## Reading the output

Three verdicts, and only one is a loss:

    proved       id attached, catalogue normal
    provisional  id attached, catalogue fetched and flagged `quarantined` —
                 still visible, still wantable, just not evidence later
    refused      no id, so none of that source's catalogue

`stage` says which route answered: `stage0` (the tags already name the id),
`stage1` (a global key — barcode for Discogs, ISRC for Deezer), or `stage1b`
(a MusicBrainz URL relationship, worth exactly ONE fact and so never able to
prove on its own).
"""

from __future__ import annotations

import argparse
import io
import json
import os
import random
import sqlite3
import sys
import time
from collections import Counter
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_REPO_ROOT))

# Half this library's artist names are unprintable on a cp1252 console, and a
# UnicodeEncodeError 33 artists into a 25-minute run costs the run. Done here
# rather than left to PYTHONIOENCODING, because the tool should not depend on
# the caller remembering — this crashed twice before it was moved in-process.
if hasattr(sys.stdout, "buffer"):
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8",
                                  errors="replace", line_buffering=True)

import importlib.util  # noqa: E402
from importlib.machinery import SourceFileLoader  # noqa: E402

import referenceset  # noqa: E402


def _load_cli():
    """The `seekr` CLI, for `_classify_id`. Loaded rather than restated: the
    rule that decides whether an artist id belongs to MusicBrainz is the same
    one A3 applies when it builds the real thing, and a second copy would
    drift (matching.py is the standing example)."""
    loader = SourceFileLoader("_seekr_cli_probe", str(_REPO_ROOT / "seekr"))
    spec = importlib.util.spec_from_loader("_seekr_cli_probe", loader)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["_seekr_cli_probe"] = mod
    loader.exec_module(mod)
    return mod


_cli = _load_cli()

TARGETS = ("deezer", "discogs")
STATUSES = ("proved", "provisional", "refused")


# ---------------------------------------------------------------------------
# reference sets, from beets
# ---------------------------------------------------------------------------

def reference_set_for_albums(rows) -> dict:
    """The wire-shape reference set for one artist's albums.

    Mirrors what `_scan_reference_set` reads off the files, field for field,
    and hands each release to `referenceset.normalize` so the scrubbing rules
    are the shipped ones rather than a second copy of them.

    `source` is set to 'musicbrainz' only when an MB artist id is present:
    stage0 skips a release whose source is unset, and claiming a namespace
    without an id from it would invent evidence.
    """
    releases = []
    for row in rows:
        raw = {
            "title": row.get("album"),
            "year": row.get("year"),
            "release_id": row.get("mb_albumid"),
            "release_group_id": row.get("mb_releasegroupid"),
            "isrc": row.get("isrc"),
            "barcode": row.get("barcode"),
            "catalognum": row.get("catalognum"),
            # beets writes the literal "[no label]" for a release with none.
            # NOT special-cased here: referenceset.normalize already scrubs it
            # via _SENTINEL_LABELS and then drops the catalognum left without
            # a label. A second copy of that rule is a second thing to drift.
            "label": row.get("label"),
        }
        artist_id = (row.get("mb_albumartistid") or "").strip()
        if artist_id:
            raw["artist_id"] = artist_id
            # Source is set ONLY for a real MBID. beets stores a Discogs or
            # Deezer artist id in this column for albums imported from those
            # sources, and a numeric id says Deezer OR Discogs without saying
            # which -- so A3 leaves `source` unset rather than guess
            # (seekr:3681). Guessing here sent numeric ids into MusicBrainz
            # url-rel lookups in the pilot run, producing SourceUnavailable
            # that would have been tallied as an outage.
            if _cli._classify_id(artist_id) == "musicbrainz":
                raw["source"] = "musicbrainz"
        releases.append(referenceset.normalize(raw))
    return {"version": 1, "origin": "files", "releases": releases}


# ---------------------------------------------------------------------------
# tallies
# ---------------------------------------------------------------------------

def mb_artist_id(reference_set: dict):
    """The MusicBrainz artist id to offer stage 1b, or None.

    Only ever a real MBID: stage 1b follows a PROVED MBID to an editor-curated
    link, and handing it a numeric id asks MusicBrainz about something that is
    not one of its identifiers.
    """
    for release in reference_set.get("releases") or []:
        if release.get("source") == "musicbrainz" and release.get("artist_id"):
            return release["artist_id"]
    return None


def tally(rows, target: str) -> Counter:
    """Verdict counts for one target over the sampled artists."""
    return Counter(r.get(target) for r in rows if r.get(target))


def shares(counts: Counter) -> dict:
    """Percentages over the artists actually asked. An empty tally yields {}
    without a guard: the comprehension has nothing to divide."""
    total = sum(counts.values())
    return {k: 100.0 * v / total for k, v in counts.items()}


# ---------------------------------------------------------------------------
# sampling
# ---------------------------------------------------------------------------

def sample_artists(beets_db: str, limit: int, seed: int) -> list:
    """Artists with an MB artist id, sampled uniformly.

    The MBID is required because it is the anchor the scan supplies and the
    input stage 1b follows; an artist without one is a different population
    (B0's) and would measure the tag gap rather than the gate.
    """
    c = sqlite3.connect(f"file:{beets_db}?mode=ro", uri=True)
    c.row_factory = sqlite3.Row
    names = [r[0] for r in c.execute("""
        SELECT DISTINCT albumartist FROM albums
         WHERE TRIM(COALESCE(mb_albumartistid,'')) <> ''
           AND TRIM(COALESCE(albumartist,'')) <> ''""")]
    random.Random(seed).shuffle(names)

    out = []
    for name in names:
        rows = [dict(r) for r in c.execute("""
            SELECT al.album, al.year, al.mb_albumartistid, al.mb_albumid,
                   al.mb_releasegroupid, al.barcode, al.catalognum, al.label,
                   (SELECT i.isrc FROM items i
                     WHERE i.album_id = al.id
                       AND TRIM(COALESCE(i.isrc,'')) <> ''
                     LIMIT 1) AS isrc
              FROM albums al WHERE al.albumartist = ?
             ORDER BY al.year""", (name,))]
        if rows:
            out.append((name, rows))
        if len(out) >= limit:
            break
    c.close()
    return out


def _load_env(path: Path) -> None:
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip())


def main() -> int:
    p = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--beets-db", default="beets-diagnostics/beets.db")
    p.add_argument("--limit", type=int, default=60)
    p.add_argument("--seed", type=int, default=20260806)
    p.add_argument("--out", default="import-diagnostics/verdict-distribution.json")
    args = p.parse_args()

    _load_env(_REPO_ROOT / ".env")
    from main import build_sources_from_env  # noqa: E402
    import sync  # noqa: E402

    sources = build_sources_from_env({})
    artists = sample_artists(args.beets_db, args.limit, args.seed)
    print(f"sampled {len(artists)} artists (seed {args.seed})\n")

    rows, started = [], time.time()
    for i, (name, albums) in enumerate(artists, 1):
        rs = reference_set_for_albums(albums)
        mb = mb_artist_id(rs)
        rec = {
            "artist": name,
            "n_releases": len(rs["releases"]),
            "n_isrc": sum(1 for r in rs["releases"] if r.get("isrc")),
            "n_barcode": sum(1 for r in rs["releases"] if r.get("barcode")),
        }
        for target in TARGETS:
            try:
                v = sync.prove_identity(sources, rs, target, name=name,
                                        proved_mb_id=mb)
                rec[target] = v.status
                rec[f"{target}_stage"] = v.stage
                rec[f"{target}_corroboration"] = len(v.evidence)
            except Exception as exc:               # a source outage is not a verdict
                rec[target] = "error"
                rec[f"{target}_error"] = f"{type(exc).__name__}: {exc}"[:200]
        rows.append(rec)
        _write(args.out, args.seed, rows)   # after every artist, not at the end
        print(f"  [{i:>3}/{len(artists)}] {name[:38]:<38} "
              f"rel={rec['n_releases']:<3} isrc={rec['n_isrc']:<3} "
              f"bc={rec['n_barcode']:<3} "
              f"deezer={rec.get('deezer'):<12} discogs={rec.get('discogs')}")

    elapsed = time.time() - started
    print(f"\n{len(rows)} artists in {elapsed/60:.1f} min\n")
    report(rows)

    _write(args.out, args.seed, rows)
    print(f"\nraw: {args.out}")
    return 0


def _write(path: str, seed: int, rows) -> None:
    """Rewritten after every artist, so a failure late in a long run costs the
    last artist rather than all of them."""
    out = Path(path)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps({"seed": seed, "n": len(rows), "rows": rows},
                              indent=2, ensure_ascii=False), encoding="utf-8")


def report(rows) -> None:
    print("=" * 66)
    print("VERDICT DISTRIBUTION")
    print("=" * 66)
    for target in TARGETS:
        t = tally(rows, target)
        s = shares(t)
        print(f"\n  {target}:")
        for status in STATUSES + ("error",):
            if t.get(status):
                print(f"    {status:<12} {t[status]:>4}  ({s[status]:5.1f}%)")
        stages = Counter(r.get(f"{target}_stage") for r in rows
                         if r.get(f"{target}_stage"))
        if stages:
            print(f"    stages: {dict(stages)}")

    # Stratified PER TARGET, because the usable stage-1 key differs: Deezer
    # can only use an ISRC, Discogs only a barcode. A combined "keyed" bucket
    # mixes two populations and reads as though one key helped the other --
    # the pilot's strata did exactly that and showed 75% proved in a bucket
    # labelled "<2 keyed", which was barcodes rescuing an ISRC-poor stratum.
    print("\n  by the key that target can actually use:")
    for target, field in (("deezer", "n_isrc"), ("discogs", "n_barcode")):
        key_name = "ISRC" if target == "deezer" else "barcode"
        print(f"\n    {target} (stage 1 key: {key_name})")
        for label, pred in ((" 0 keyed releases", lambda r, f=field: r[f] == 0),
                            (" 1 keyed release ", lambda r, f=field: r[f] == 1),
                            (">=2 keyed        ", lambda r, f=field: r[f] >= 2)):
            sub = [r for r in rows if pred(r)]
            if not sub:
                continue
            s = shares(tally(sub, target))
            print(f"      {label} n={len(sub):<4} " + "  ".join(
                f"{k}={v:.0f}%" for k, v in sorted(s.items())))

    single = [r for r in rows if r["n_releases"] < 2]
    print(f"\n  single-release artists: {len(single)} of {len(rows)} "
          f"({100.0*len(single)/max(len(rows),1):.0f}%) — these can never "
          f"reach MIN_CORROBORATION=2")


if __name__ == "__main__":
    sys.exit(main())
