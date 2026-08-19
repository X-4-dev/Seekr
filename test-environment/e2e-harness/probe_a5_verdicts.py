"""A5, Task 9 — what would the gate decide, before anyone turns it on?

Runs `sync.prove_identity` over real owned artists with the gate OFF, so
nothing is written, and reports what it *would* have concluded.

    "Nothing in Phase B runs until A5 passes, and 'passes' has to mean a
    number."

Two phases, because the two halves live in different places:

    build   HOST.       Reads beets.db (the file tags) and the seekr
                        snapshot (the ids the rows hold today) and writes a
                        JSON of reference sets. Both are opened
                        mode=ro&immutable=1 -- the one form that touches no
                        -wal/-shm sidecar. NEVER point this at /data/*.db.
    run     CONTAINER.  Reads that JSON and calls the real clients, so the
                        proxy rotator and rate-limit profile are the real
                        ones. Needs -e PYTHONPATH=/app: a script run from
                        /tmp puts /tmp on sys.path, not /app.

    ./.venv/Scripts/python.exe probe_a5_verdicts.py build 60 > rs.json
    docker cp rs.json seekr:/tmp/rs.json
    docker cp probe_a5_verdicts.py seekr:/tmp/
    docker exec -e PYTHONPATH=/app seekr python /tmp/probe_a5_verdicts.py \
        run /tmp/rs.json

WHAT THIS RUN CAN AND CANNOT SAY (read before quoting any figure).

Stage 3 is not built -- no client returns a candidate release's track
durations, see spec §5.7.1. So this measures stages 0, 1, 1b and 2 only, and
the refusal rate it reports is a **CEILING**, not the design's refusal rate.

That changes the plan's decision rule, which assumed every stage ran.
Applying it unchanged would condemn the design for missing code rather than
for anything the sources did:

    refusal <= 40%   the gate passes WITHOUT stage 3. The client-duration
                     work is optional, and this is the number that says so.
    refusal >  40%   NOT a stop. That gap is the population stage 3 would
                     serve, finally measured -- which is what decides whether
                     the client work is worth doing.

`proved_but_different` -- an id A5 proves that is NOT the one the row holds
today -- is the contamination A5 catches. It stays meaningful here as a
FLOOR: stage 3 could only add to it.

Every probe figure is a claim about the probe as well as about the route
(§13.26). This one's instrument is `sync.prove_identity` itself, which is the
point: it is the shipped decision, not a re-implementation of it.
"""

from __future__ import annotations

import json
import random
import re
import sqlite3
import sys
from collections import Counter, defaultdict

UUID_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)

SEEDED = 20260804
SOURCES = ("musicbrainz", "deezer", "discogs")


# ---------------------------------------------------------------------------
# build (host)
# ---------------------------------------------------------------------------

def _ro(path: str) -> sqlite3.Connection:
    """immutable=1 is the one form that touches no -wal/-shm sidecar.

    Opening a live /data/*.db from Windows unlinks them and makes the file
    unreadable to every other process until restart. It has produced two
    false "production bug" reports; these are snapshots, and stay read-only.
    """
    conn = sqlite3.connect(f"file:{path}?mode=ro&immutable=1", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def build(n: int, beets_db: str, seekr_db: str) -> dict:
    beets = _ro(beets_db)

    # One reference release per album, in referenceset's wire shape.
    #
    # `source` is set ONLY for a UUID artist id. A3 leaves it unset for a
    # numeric one because numeric means Deezer OR Discogs and the tag does
    # not say which -- and stage 0 must never guess a namespace (§13.28).
    albums = beets.execute(
        """
        SELECT id, albumartist, album, year, mb_albumartistid, mb_albumid,
               mb_releasegroupid, discogs_artistid, barcode, catalognum, label
          FROM albums
         WHERE albumartist IS NOT NULL AND albumartist != ''
        """
    ).fetchall()

    by_artist: dict[str, list] = defaultdict(list)
    for album in albums:
        by_artist[album["albumartist"]].append(album)

    # Artists with at least two albums first: corroboration needs two
    # independent reference releases, so a one-album artist can only ever be
    # PROVISIONAL and sampling them uniformly would measure the library's
    # album-count distribution rather than the gate.
    names = sorted(n_ for n_, rows in by_artist.items() if len(rows) >= 2)
    random.seed(SEEDED)
    sample = random.sample(names, min(n, len(names)))

    seekr = _ro(seekr_db)
    out = []
    for name in sample:
        releases = []
        for album in by_artist[name][:8]:      # 8 is plenty for two-release
            item = beets.execute(              # corroboration
                "SELECT isrc FROM items WHERE album_id = ? AND isrc != '' "
                "LIMIT 1", (album["id"],)).fetchone()
            mb_artist = (album["mb_albumartistid"] or "").strip()
            release = {
                "title": album["album"],
                "year": album["year"],
                "isrc": (item["isrc"] if item else None),
                "barcode": album["barcode"] or None,
                "catalognum": album["catalognum"] or None,
                "label": album["label"] or None,
                "release_id": (album["mb_albumid"] or None),
                "release_group_id": (album["mb_releasegroupid"] or None),
            }
            if UUID_RE.match(mb_artist):
                release["source"] = "musicbrainz"
                release["artist_id"] = mb_artist
            release = {k: v for k, v in release.items() if v}
            if release:
                releases.append(release)

        if not releases:
            continue

        # What the row holds TODAY, so a proved id can be compared with it.
        # HOW the row was found is recorded, because it decides whether the
        # comparison against it means anything. Matching on mb_id and then
        # reporting that the proved mb_id "agrees" is circular -- the row was
        # SELECTED by the value being checked. The deezer_id and discogs_id
        # comparisons on such a row are still sound; the mb_id one is not,
        # and the report suppresses it rather than printing a 100% that is a
        # property of the query.
        mb_ids = {r.get("artist_id") for r in releases if r.get("artist_id")}
        row, matched_by = None, None
        if len(mb_ids) == 1:
            row = seekr.execute(
                "SELECT id, name, mb_id, deezer_id, discogs_id FROM artists "
                "WHERE mb_id = ?", (next(iter(mb_ids)),)).fetchone()
            matched_by = "mb_id" if row else None
        if row is None:
            row = seekr.execute(
                "SELECT id, name, mb_id, deezer_id, discogs_id FROM artists "
                "WHERE name = ? COLLATE NOCASE LIMIT 1", (name,)).fetchone()
            matched_by = "name" if row else None

        out.append({
            "name": name,
            "held": (dict(row) if row else None),
            "matched_by": matched_by,
            "reference_set": {"version": 1, "origin": "files",
                              "releases": releases},
        })
    return {"seed": SEEDED, "artists": out}


# ---------------------------------------------------------------------------
# run (in the container)
# ---------------------------------------------------------------------------

def run(path: str) -> None:
    import identityproof
    import referenceset
    import sync
    from sources import SourceUnavailable

    payload = json.load(open(path, encoding="utf-8"))
    artists = payload["artists"]
    registry = sync.build_sources_from_env()

    # Scrub through the REAL normalizer rather than trusting the raw tags.
    # Caught by looking at the built file: beets writes catalognum "[none]"
    # beside a real label, and un-normalized that would send the literal
    # string "[none]" to a live catno lookup. normalize drops sentinel
    # labels, drops a catno with no label, and drops tracklists whose
    # durations do not line up -- so skipping it would measure a reference
    # set the shipped path never builds. A probe's figure is a claim about
    # the probe (§13.26).
    for entry in artists:
        entry["reference_set"] = referenceset.build(
            entry["reference_set"].get("origin") or "files",
            entry["reference_set"]["releases"])

    verdicts: dict[str, Counter] = {s: Counter() for s in SOURCES}
    stages: dict[str, Counter] = {s: Counter() for s in SOURCES}
    differs: dict[str, list] = {s: [] for s in SOURCES}
    agrees: dict[str, int] = {s: 0 for s in SOURCES}
    outages = Counter()
    held_column = {"musicbrainz": "mb_id", "deezer": "deezer_id",
                   "discogs": "discogs_id"}

    for i, entry in enumerate(artists, 1):
        reference_set = entry["reference_set"]
        held = entry["held"] or {}
        proved_mb = None

        # MusicBrainz first: stage 1b follows a PROVED MBID to its siblings
        # and is most of Deezer's reach, so the order here is the same order
        # add_and_sync_artist uses. Measuring it any other way would report a
        # Deezer rate the shipped code never produces.
        for source in SOURCES:
            try:
                verdict = sync.prove_identity(
                    registry, reference_set, source,
                    name=entry["name"], proved_mb_id=proved_mb)
            except SourceUnavailable as exc:
                # An outage is NOT a refusal. Counting it as one is §13.26
                # exactly, and it is the difference between "the sources
                # don't have it" and "the sources were flaky while we asked".
                outages[source] += 1
                print(f"  [{i}] {entry['name']}: {source} OUTAGE: {exc}",
                      file=sys.stderr)
                continue

            verdicts[source][verdict.status] += 1
            if verdict.status != identityproof.REFUSED:
                stages[source][verdict.stage or "?"] += 1
            if verdict.is_proved:
                if source == "musicbrainz":
                    proved_mb = verdict.artist_id
                current = held.get(held_column[source])
                if (source == "musicbrainz"
                        and entry.get("matched_by") == "mb_id"):
                    # Circular: this row was SELECTED by its mb_id, so it
                    # agrees by construction. Reporting that as agreement
                    # would be a property of the query, not of the gate.
                    verdicts[source]["circular_skipped"] += 1
                elif current is None:
                    verdicts[source]["proved_where_row_held_nothing"] += 1
                elif str(current) != str(verdict.artist_id):
                    differs[source].append({
                        "name": entry["name"], "held": str(current),
                        "proved": str(verdict.artist_id),
                        "evidence": verdict.evidence})
                else:
                    agrees[source] += 1

        if i % 10 == 0:
            print(f"  ... {i}/{len(artists)}", file=sys.stderr)

    _report(artists, verdicts, stages, differs, agrees, outages)


def _report(artists, verdicts, stages, differs, agrees, outages) -> None:
    total = len(artists)
    print(f"\nA5 verdict distribution over {total} owned artists")
    print("STAGES 0/1/1b/2 ONLY -- stage 3 is not built (spec 5.7.1), so "
          "every refusal rate below is a CEILING.\n")

    print(f"{'source':<13} {'proved':>7} {'provis':>7} {'refused':>8} "
          f"{'refusal%':>9} {'outages':>8}")
    for source in SOURCES:
        counted = verdicts[source]
        answered = (counted[identityproof_PROVED] + counted["provisional"]
                    + counted["refused"])
        refusal = (100.0 * counted["refused"] / answered) if answered else 0.0
        print(f"{source:<13} {counted['proved']:>7} "
              f"{counted['provisional']:>7} {counted['refused']:>8} "
              f"{refusal:>8.1f}% {outages[source]:>8}")

    print("\nwhich stage decided (non-refusals):")
    for source in SOURCES:
        if stages[source]:
            print(f"  {source:<12} " + "  ".join(
                f"{k}={v}" for k, v in sorted(stages[source].items())))

    print("\nproved id vs the id the row holds today:")
    for source in SOURCES:
        n_diff, n_same = len(differs[source]), agrees[source]
        checked = n_diff + n_same
        share = (100.0 * n_diff / checked) if checked else 0.0
        circular = verdicts[source]["circular_skipped"]
        print(f"  {source:<12} agrees={n_same:<5} DIFFERS={n_diff:<5} "
              f"({share:.1f}% of {checked} comparable)  "
              f"proved-where-row-held-nothing="
              f"{verdicts[source]['proved_where_row_held_nothing']}"
              + (f"  [{circular} excluded as circular]" if circular else ""))

    for source in SOURCES:
        for row in differs[source][:10]:
            print(f"    ! {source} {row['name']}: held {row['held']}, "
                  f"proved {row['proved']} via {row['evidence'][:2]}")

    if sum(outages.values()):
        print("\nWARNING: outages occurred. An outage is not a refusal; if "
              "the count is non-trivial, re-run rather than reporting the "
              "refusal rates above.")


identityproof_PROVED = "proved"


if __name__ == "__main__":
    mode = sys.argv[1] if len(sys.argv) > 1 else "build"
    if mode == "build":
        count = int(sys.argv[2]) if len(sys.argv) > 2 else 60
        print(json.dumps(build(
            count,
            sys.argv[3] if len(sys.argv) > 3
            else "beets-diagnostics/beets.db",
            sys.argv[4] if len(sys.argv) > 4
            else "beets-diagnostics/seekr.db"), indent=1))
    elif mode == "run":
        run(sys.argv[2])
    else:
        raise SystemExit(__doc__)
