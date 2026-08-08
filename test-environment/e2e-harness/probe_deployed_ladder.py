"""Does the DEPLOYED image run the whole ladder, and does it decide the same?

C73's lesson is that code can be present in a running image and never
reached, and §6.2's one-artist test only ever exercises the stage the one
artist happens to need. 10,000 Maniacs proves at stage 1, so four runs of
that method have never touched stages 2b/2c/3 or the deep-paging probe.

This drives the CONTAINER's own `sync.prove_identity` over reference sets
chosen to reach every stage, and compares each verdict against the answer the
HOST's copy of the same function produced in the B2' full run. Two questions,
one pass:

    coverage    which stages actually fire inside the deployed image
    agreement   does it decide what the host code decided, id for id

Nothing is written. `prove_identity` takes no database -- it returns a
Verdict -- so this cannot mutate the instance it runs against.

## Two phases, because the halves live in different places

    build   HOST.       Reads beets.db + the seekr snapshot (both
                        mode=ro&immutable=1) and writes reference sets as
                        JSON. NEVER point this at a container's /data/*.db.
    run     CONTAINER.  Reads that JSON and calls the real clients, so the
                        proxy rotator and the rate-limit profile are the
                        deployed ones. Needs -e PYTHONPATH=/app: a script run
                        from /tmp puts /tmp on sys.path, not /app.

## Selection, and why it is deliberately not a random sample

Stage frequencies over the B2' population are 7% (2b), 5% (2c), 2.5% (3) and
0.5% (the deep probe). A random 200 would expect ONE paging event and could
easily see none, so an empty result would mean nothing. Three strata instead:

    deep     the 34 Deezer ties deep-probe-verification.jsonl was measured on
             -- these are the rows that page, by construction
    refused  artists whose B2' columns refused: the ladder ran to the end
    agreed   artists that decided early: the stage-0/1 control

## Usage

    ./.venv/Scripts/python.exe test-environment/e2e-harness/probe_deployed_ladder.py \\
        build --limit 220 --out refsets.json
    docker cp refsets.json seekr:/tmp/refsets.json
    docker cp test-environment/e2e-harness/probe_deployed_ladder.py seekr:/tmp/
    docker exec -e PYTHONPATH=/app seekr python /tmp/probe_deployed_ladder.py \\
        run /tmp/refsets.json --workers 15 > deployed-ladder.jsonl
"""

from __future__ import annotations

import argparse
import json
import random
import sys
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

SOURCES = ("musicbrainz", "deezer", "discogs")
COLUMN_OF = {"musicbrainz": "mb_id", "deezer": "deezer_id",
             "discogs": "discogs_id"}


# ---------------------------------------------------------------------------
# build (host)
# ---------------------------------------------------------------------------

def build(args) -> int:
    sys.path.insert(0, ".")
    from tools.probe_b2prime_report import candidates

    b2 = {}
    for line in Path(args.b2prime).read_text(encoding="utf-8").splitlines():
        if line.strip():
            row = json.loads(line)
            b2[row["artist_id"]] = row

    deep_names = set()
    for line in Path(args.deep).read_text(encoding="utf-8").splitlines():
        if line.strip():
            deep_names.add(json.loads(line)["artist"])

    pool = candidates(args.seekr_db, args.beets_db)
    strata = defaultdict(list)
    for entry in pool:
        artist = entry["artist"]
        row = b2.get(artist["id"])
        if artist["name"] in deep_names:
            strata["deep"].append(entry)
        elif row is None or row.get("status") != "reported":
            continue
        elif len(row.get("columns") or ()) < len(row.get("examined") or ()):
            strata["refused"].append(entry)      # at least one column refused
        else:
            strata["agreed"].append(entry)

    rng = random.Random(args.seed)
    take = {"deep": len(strata["deep"]),
            "refused": int(args.limit * 0.7),
            "agreed": int(args.limit * 0.15)}
    out = []
    for name, n in take.items():
        rows = strata[name]
        rng.shuffle(rows)
        for entry in rows[:n]:
            out.append({"stratum": name,
                        "artist_id": entry["artist"]["id"],
                        "name": entry["artist"]["name"],
                        "artist": entry["artist"],
                        "held": {c: entry["artist"][c] for c in COLUMN_OF.values()},
                        "reference_set": entry["reference_set"],
                        "expected": _expected(b2.get(entry["artist"]["id"]))})
    # Written, never printed: this library is full of characters a cp1252
    # console cannot encode, and a redirect would die on the first one.
    Path(args.out).write_text(json.dumps(out, ensure_ascii=False),
                              encoding="utf-8")
    sizes = {k: len(v) for k, v in strata.items()}
    print(f"strata available {sizes}, selected {len(out)} -> {args.out}",
          file=sys.stderr)
    return 0


def _expected(row) -> dict:
    """What the HOST's copy concluded for this artist, per column."""
    if not row:
        return {}
    return {e["column"]: {"proved": e["proved"], "agrees": e["agrees"]}
            for e in (row.get("columns") or ())}


# ---------------------------------------------------------------------------
# run (container)
# ---------------------------------------------------------------------------

class _NoDatabase:
    """Every attribute access raises — the same assertion the B2' tool makes.

    `report_only=True` must reach no database. A stub that merely recorded
    calls would let a write pass in silence, inside a container holding a
    production copy.
    """

    def __getattr__(self, name):
        raise AssertionError(f"report-only reprove touched the database: db.{name}")


def _measure(sources, sync, strip, entry) -> dict:
    """One artist through the SAME entry point the host's B2' run used.

    Not `prove_identity` per source: `reprove_existing_artist` is what feeds
    a proved MusicBrainz id down to Deezer and Discogs, and stage 2c's
    composite-credit route hangs off those stage-1 answers. Calling the
    per-source function directly is a different ladder, and a first pass that
    did so reached stage 2c zero times in 195 artists.
    """
    from sources import SourceUnavailable

    result = {"artist_id": entry["artist_id"], "name": entry["name"],
              "stratum": entry["stratum"], "columns": {}}
    try:
        report = sync.reprove_existing_artist(
            sources, _NoDatabase(), entry["artist"], entry["reference_set"],
            name=strip(entry["name"]),
            report_name_origin=True, report_only=True)
    except SourceUnavailable as exc:
        result["status"] = "outage"
        result["detail"] = str(exc)[:120]
        return result
    except Exception as exc:                           # noqa: BLE001
        result["status"] = "error"
        result["detail"] = f"{type(exc).__name__}: {exc}"[:120]
        return result
    result["status"] = "reported"
    result["examined"] = report["examined"]
    for record in report["name_origin"]:
        result["columns"][record["column"]] = {
            "status": "decided",
            "proved": record["proved"],
            "agrees": record["agrees"],
        }
    return result


def run(args) -> int:
    import sync
    from matching import strip_disambiguation
    from main import build_sources_from_env

    entries = json.loads(Path(args.refsets).read_text(encoding="utf-8"))
    sources = build_sources_from_env({})
    done = 0
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        for result in pool.map(
                lambda e: _measure(sources, sync, strip_disambiguation, e),
                entries):
            print(json.dumps(result, ensure_ascii=False), flush=True)
            done += 1
            if done % 25 == 0:
                print(f"  [{done}/{len(entries)}]", file=sys.stderr, flush=True)
    return 0


# ---------------------------------------------------------------------------
# report (host)
# ---------------------------------------------------------------------------

def report(args) -> int:
    rows = [json.loads(line) for line
            in Path(args.results).read_text(encoding="utf-8").splitlines()
            if line.strip()]
    expected = {}
    for entry in json.loads(Path(args.refsets).read_text(encoding="utf-8")):
        expected[entry["artist_id"]] = entry["expected"]

    stages, statuses = Counter(), Counter()
    agree = disagree = 0
    mismatches = []
    for row in rows:
        statuses[row.get("status")] += 1
        for column, verdict in row["columns"].items():
            want = (expected.get(row["artist_id"]) or {}).get(column)
            if want is None:
                continue
            if str(want["proved"]) == str(verdict.get("proved")):
                agree += 1
            else:
                disagree += 1
                mismatches.append((row["name"], column, want["proved"],
                                   verdict.get("proved")))

    print(f"deployed-image ladder probe over {len(rows)} artist(s)\n")
    print("STAGES REACHED INSIDE THE CONTAINER")
    for stage, n in stages.most_common():
        print(f"  {stage:<16} {n}")
    print("\nverdict status")
    for status, n in statuses.most_common():
        print(f"  {str(status):<16} {n}")
    total = agree + disagree
    print(f"\nAGREEMENT with the host's B2' verdicts: {agree}/{total}"
          + (f"  ({100.0 * agree / total:.1f}%)" if total else ""))
    for name, column, want, got in mismatches[:15]:
        print(f"  ! {name[:32]:<32} {column:<11} host {want} vs image {got}")
    return 0


def main() -> int:
    p = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)

    b = sub.add_parser("build", help="host: write reference sets as JSON")
    b.add_argument("--seekr-db", default="beets-diagnostics/seekr.db")
    b.add_argument("--beets-db", default="beets-diagnostics/beets.db")
    b.add_argument("--b2prime", default="import-diagnostics/b2prime-full.jsonl")
    b.add_argument("--deep",
                   default="import-diagnostics/deep-probe-verification.jsonl")
    b.add_argument("--out", default="refsets.json")
    b.add_argument("--limit", type=int, default=220)
    b.add_argument("--seed", type=int, default=20260808)
    b.set_defaults(func=build)

    r = sub.add_parser("run", help="container: drive the real clients")
    r.add_argument("refsets")
    r.add_argument("--workers", type=int, default=15)
    r.set_defaults(func=run)

    s = sub.add_parser("report", help="host: read the results")
    s.add_argument("results")
    s.add_argument("--refsets", required=True)
    s.set_defaults(func=report)

    args = p.parse_args()
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
