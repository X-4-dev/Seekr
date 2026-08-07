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
import re
import sqlite3
import sys
import threading
import time
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_REPO_ROOT))

def _force_utf8_stdout() -> None:
    """Re-wrap stdout as UTF-8, for the half of this library that is
    unprintable on a cp1252 console.

    Called from `main()`, NOT at import. At import it replaces the
    interpreter's stdout for whatever else is running in the process — which
    made 33 unrelated tests fail with "I/O operation on closed file" the
    moment a test module imported this one, because the discarded wrapper
    closes the buffer the rest of the suite was still printing to.
    """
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
            # Present only when the caller loaded them. `_fill_track_signals`
            # reads these off the files; beets' `items` carries the same two
            # columns, and C77b established beets as a sound proxy in both
            # directions. A caller that does not supply them gets exactly the
            # old reference set, so the census stays reproducible.
            "track_titles": row.get("track_titles"),
            "track_durations": row.get("track_durations"),
            # P0.6's own-credit signal, in id form. beets' `mb_albumartistids`
            # is the same list `_read_artist_ids_from_file` reads off the
            # TXXX frame, in the same order, so `artist_id` above stays its
            # first entry and this records that there were others.
            "credited_artist_ids": row.get("credited_artist_ids"),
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
# refusals — four findings wearing one status
# ---------------------------------------------------------------------------

@dataclass
class Refusal:
    """Which refusal, and which ids it discarded.

    `kind` is None for anything that is not a refusal, so a caller can ask
    every verdict without branching first.
    """
    kind: str | None = None
    rival_ids: list = field(default_factory=list)


#: The four reasons `identityproof` can refuse for, longest-lived part first.
#: Matched by PREFIX because two of them append the ids they refused over.
_REFUSAL_PREFIXES = (
    ("no reference set", "no_reference_set"),
    ("no candidate answered", "no_answer"),
    ("no candidate is corroborated and none leads", "tie"),
    ("two candidates are corroborated", "collision"),
)

_RIVAL = re.compile(r"([a-z]+):([^,\s]+)")


def classify_refusal(reason: str) -> Refusal:
    """Split a refusal reason into a kind and the ids it threw away.

    The distinction is the whole point of asking. `no_answer` means nothing
    answered and the loss is whatever a name search would have attached;
    `tie` and `collision` mean a candidate DID answer and was discarded, which
    is the only population for which "should this have been provisional?" is
    even a coherent question.

    An unrecognised reason is `unknown`, never folded into a neighbour: a new
    refusal path silently counted as an old one is a finding that never
    surfaces.
    """
    text = (reason or "").strip()
    if not text:
        return Refusal()
    for prefix, kind in _REFUSAL_PREFIXES:
        if text.startswith(prefix):
            ids = [m.group(2) for m in _RIVAL.finditer(text[len(prefix):])]
            return Refusal(kind=kind, rival_ids=ids)
    return Refusal(kind="unknown")


# ---------------------------------------------------------------------------
# output — append-only, so a long run is resumable
# ---------------------------------------------------------------------------

_WRITE_LOCK = threading.Lock()


def append_row(path, row: dict) -> None:
    """One artist, one line, flushed.

    The whole-file rewrite this replaces is O(n^2) in bytes: at census scale
    it rewrote ~5 MB after every one of 18,000 artists. Append also survives
    a kill, which a rewrite does not.
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(row, ensure_ascii=False)
    with _WRITE_LOCK:
        with path.open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")
            fh.flush()


def already_done(path) -> set:
    """Artist names already measured, for resuming.

    A run killed mid-write leaves a half-written final line. That line is
    dropped and the rest kept — losing one artist is correct, losing the
    other 12,000 is not.
    """
    path = Path(path)
    if not path.exists():
        return set()
    done = set()
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue          # the truncated tail of a killed run
        name = row.get("artist")
        if name:
            done.add(name)
    return done


def read_rows(path) -> list:
    """Every complete row written so far. Partial reads are the point: a
    census is readable at any moment, not only when it finishes."""
    path = Path(path)
    if not path.exists():
        return []
    out = []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return out


def check_parallel_config(workers: int, proxy_url: str) -> None:
    """Refuse threads that have no proxy behind them.

    Every lane is throttled at the PER-IP floor, which is only a per-IP floor
    when a connection-bound sticky proxy gives each lane its own exit address.
    Without one, N workers leave from a single IP and breach that floor
    N-fold — not a faster probe, a banned token. Exits rather than warns: a
    warning scrolls past and the run keeps going.
    """
    if workers > 1 and not (proxy_url or "").strip():
        sys.exit(
            f"refusing {workers} workers with no PROXY_URL: every lane would "
            f"leave from the same IP and run {workers}x the per-IP floor. "
            f"Set --proxy-url (or PROXY_URL), or use --workers 1."
        )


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

    Every album is read in ONE pass and grouped in memory rather than with a
    query per artist. At census scale that is 18,000 round trips saved, and it
    matters more than it looks: the API work is about to run on 15 threads, and
    a sqlite connection cannot be shared across them. Reading everything up
    front keeps all DB access on this thread.

    The shuffle is kept for the census as well as for a sample, because a
    census is readable while it runs — so the first 2,000 rows of an
    unfinished run are an unbiased sample rather than an alphabetical one.
    `limit` of 0 means every artist.
    """
    c = sqlite3.connect(f"file:{beets_db}?mode=ro", uri=True)
    c.row_factory = sqlite3.Row
    by_artist = defaultdict(list)
    for row in c.execute("""
        SELECT al.albumartist, al.album, al.year, al.mb_albumartistid,
               al.mb_albumid, al.mb_releasegroupid, al.barcode, al.catalognum,
               al.label,
               (SELECT i.isrc FROM items i
                 WHERE i.album_id = al.id
                   AND TRIM(COALESCE(i.isrc,'')) <> ''
                 LIMIT 1) AS isrc
          FROM albums al
         WHERE TRIM(COALESCE(al.mb_albumartistid,'')) <> ''
           AND TRIM(COALESCE(al.albumartist,'')) <> ''
         ORDER BY al.year"""):
        by_artist[row["albumartist"]].append(dict(row))
    c.close()

    names = sorted(by_artist)
    random.Random(seed).shuffle(names)
    if limit:
        names = names[:limit]
    return [(name, by_artist[name]) for name in names]


def measure_one(sources, sync, name: str, albums: list) -> dict:
    """One artist's verdict for both targets. Pure of any shared state except
    the source clients, whose LanePool is what makes it safe on a thread."""
    rs = reference_set_for_albums(albums)
    mb = mb_artist_id(rs)
    rec = {
        "artist": name,
        "mb_artist_id": mb,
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
            rec[f"{target}_artist_id"] = v.artist_id
            if v.status == "refused":
                # WHY it refused, which the first run did not record and
                # without which all four refusals look like one finding.
                refusal = classify_refusal(v.reason)
                rec[f"{target}_refusal"] = refusal.kind
                rec[f"{target}_rivals"] = refusal.rival_ids
        except Exception as exc:       # a source outage is not a verdict
            rec[target] = "error"
            rec[f"{target}_error"] = f"{type(exc).__name__}: {exc}"[:200]
    return rec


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
    p.add_argument("--limit", type=int, default=60,
                   help="0 = every artist (the census)")
    p.add_argument("--seed", type=int, default=20260806)
    p.add_argument("--out", default="import-diagnostics/verdict-census.jsonl",
                   help="JSONL, appended one line per artist")
    p.add_argument("--workers", type=int, default=1,
                   help="parallel artists; needs a proxy (one lane per IP)")
    p.add_argument("--proxy-url", default="",
                   help="overrides PROXY_URL for this run")
    args = p.parse_args()
    _force_utf8_stdout()

    _load_env(_REPO_ROOT / ".env")
    # Set BEFORE build_sources_from_env, which reads all three from the
    # environment. The host .env ships PROXY_URL empty, so without this the
    # registry silently builds one direct lane and --workers would be a ban.
    if args.proxy_url:
        os.environ["PROXY_URL"] = args.proxy_url
    if args.workers > 1:
        os.environ["RATE_LIMIT_PROFILE"] = "proxy"
        os.environ["PROXY_IP_COUNT"] = str(args.workers)
    check_parallel_config(args.workers, os.environ.get("PROXY_URL", ""))

    from main import build_sources_from_env  # noqa: E402
    import sync  # noqa: E402

    sources = build_sources_from_env({})
    artists = sample_artists(args.beets_db, args.limit, args.seed)

    done = already_done(args.out)
    todo = [(name, albums) for name, albums in artists if name not in done]
    print(f"{len(artists)} artists (seed {args.seed}), {len(done)} already "
          f"measured, {len(todo)} to go — {args.workers} worker(s)\n")

    started = time.time()
    n = 0

    def run_one(item):
        return measure_one(sources, sync, item[0], item[1])

    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        futures = {pool.submit(run_one, item): item[0] for item in todo}
        for future in as_completed(futures):
            name = futures[future]
            try:
                rec = future.result()
            except Exception as exc:
                # An artist that raises outside measure_one's own guard must
                # not take the census with it, but it must not vanish either.
                rec = {"artist": name,
                       "fatal": f"{type(exc).__name__}: {exc}"[:200]}
            append_row(args.out, rec)
            n += 1
            if n % 25 == 0 or n == len(todo):
                rate = n / max(time.time() - started, 1e-9)
                left = (len(todo) - n) / rate / 60 if rate else 0
                print(f"  [{n:>5}/{len(todo)}] {rate*60:5.1f} artists/min, "
                      f"~{left:.0f} min left   last: {name[:34]}")

    elapsed = time.time() - started
    print(f"\n{n} artists in {elapsed/60:.1f} min\n")
    report(read_rows(args.out))
    print(f"\nraw: {args.out}")
    return 0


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
