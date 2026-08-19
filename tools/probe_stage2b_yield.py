#!/usr/bin/env python3
"""What does stage 2b actually decide, over every tie A5 refused?

C85 measured catalogue overlap on **16** ties by hand and got 63% decided. That
number sized the build; it is too small to deploy on. The census
(`verdict-census.jsonl`) recorded every refusal's REASON and the ids it
discarded, so the whole population is already named — **670 ties, 477 Deezer and
193 Discogs** — and stage 2b can be replayed over all of it without inventing a
sample.

This runs the SHIPPED function, `sync._stage2b_overlap`, not a restatement of
it. A second copy of the decision would measure the copy (matching.py is this
project's standing example), and the point of the exercise is to know what the
code about to be deployed does.

## The three things it answers

1. **Yield.** How many refusals become verdicts, split by whether the credit
   names one artist or several -- because §1.3 measured 60% of Deezer ties as
   composite credits, and they are a different population with a different fix.

2. **Precision, against the calibrated instrument.** Stage 2b's winner is
   cross-tabulated against the id production already holds, and that held id is
   adjudicated by `adjudicate_refusals`' owned-link signal (C80b: correct 96.3%
   / 89.3%, banded). Four cells, and only one is bad:

       winner == held, held is right     confirmation
       winner != held, held is wrong     stage 2b CORRECTING a wrong id
       winner != held, held is right     stage 2b WRONG -- the number that matters
       held undecidable                  the positive control fired; no verdict

   The signal cannot adjudicate a NEW id directly (no owned album carries an id
   whose catalogue was never fetched), so this is the strongest available
   check, not a perfect one. Read the `undecidable` count before the rest.

3. **Level 3's population, named.** Every tie stage 2b leaves undecided, with
   its reason. §8.2 of the refusal-adjudication hand-off asks for exactly this
   list before anything further is built, and it wanted it from a production
   log that does not exist yet because stage 2b has never been deployed. This
   produces it now.

## Cost

One catalogue fetch per rival, ~2.2 rivals per tie, so roughly 1,500 requests.
Bounded by `_OVERLAP_TITLE_PROBE` (100 albums, lazily) and
`_OVERLAP_CANDIDATE_CAP` (4 rivals). Over the proxy pool at 15 lanes that is
minutes, not hours. `check_parallel_config` still EXITS rather than warns if
you ask for workers without a proxy: that is not a faster probe, it is a banned
token.

    ./.venv/Scripts/python.exe tools/probe_stage2b_yield.py \\
        --workers 15 --proxy-url http://100.64.10.26:3128

Read-only on both databases. Appends JSONL and resumes, so an interrupted run
costs only what it had not measured.
"""

from __future__ import annotations

import argparse
import io
import json
import logging
import os
import sqlite3
import sys
import threading
import time
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_REPO_ROOT))


def _force_utf8_stdout() -> None:
    """Re-wrap stdout as UTF-8 for the half of this library that is
    unprintable on a cp1252 console.

    Called from `main()`, NEVER at import -- trap 4.1 of the hand-off. At
    import it replaces the interpreter's stdout for whatever else is running
    in the process, which made 33 unrelated tests fail with "I/O operation on
    closed file" the moment a test module imported a probe.
    """
    if hasattr(sys.stdout, "buffer"):
        sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8",
                                      errors="replace", line_buffering=True)


TARGETS = ("deezer", "discogs")

#: Separators that make a beets `albumartist` a COMPOSITE credit rather than
#: one artist. P0.6's finding, and §1.3's: `;` is the reliable marker of the
#: classical `Composer; Performers` convention, and those refuse at 5.4% truly
#: wrong against 19.5% for single-name refusals. Counted, never acted on.
_COMPOSITE_MARKERS = (
    # §1.3's three, which is all it reported against.
    ";", "&", ",",
    # Added after reading the FIRST run's output. The three above left
    # "Afrojack presents NLW", "John Coltrane / Frank Wess", "Marshmello x
    # Lil Peep", "Taylor Deupree + Marcus Fischer" and "Yellowman and
    # Fathead" in the SINGLE-artist bucket -- 6 of the 15 cases in the cell
    # that matters most, which made stage 2b look worse on ordinary artists
    # than it is. Caught by sampling the output, never by reading the code:
    # the same way P0.6's two wrong answers were caught.
    " presents", " pres.", " present ", "/", "+", " and ",
    "×", " x ", " meets ", " vs", " feat", " ft.", " featuring",
    " with ", " b2b ",
)


def is_composite(name: str) -> bool:
    """Does this credit name several artists?

    A crude test, and deliberately so: it is a REPORTING split, never a branch
    in the decision. It over-counts -- "Earth, Wind & Fire" and "Prince and
    The Revolution" are each one band and both read as composite -- and that
    error is in the safe direction here, because the claim being made is that
    the SINGLE bucket behaves better, so contaminating it with composites
    would understate the difference rather than manufacture it.
    """
    low = (name or "").lower()
    return any(marker in low for marker in _COMPOSITE_MARKERS)


# ---------------------------------------------------------------------------
# the population: every tie the census recorded
# ---------------------------------------------------------------------------

def ties_from_census(path: Path) -> list:
    """One work item per (artist, source) the census refused as a TIE.

    A tie is the only refusal with anything for stage 2b to weigh: `no_answer`
    has no candidate at all, and a COLLISION is left UNASKED by §5.8 -- two
    corroborated ids are two verified artists, and choosing between them on
    title overlap would fuse them.
    """
    items = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        row = json.loads(line)
        for source in TARGETS:
            if row.get(source) != "refused":
                continue
            if row.get(f"{source}_refusal") != "tie":
                continue
            rivals = [str(r) for r in (row.get(f"{source}_rivals") or [])]
            if len(rivals) < 2:
                # A tie by definition has rivals. If the reason parser could
                # not recover them the row is unmeasurable here, and dropping
                # it silently would overstate the yield.
                continue
            items.append({
                "artist": row.get("artist"),
                "mb_artist_id": row.get("mb_artist_id"),
                "source": source,
                "rivals": rivals,
            })
    return items


def albums_by_artist(beets_db: str) -> dict:
    """Every beets album grouped by `albumartist`, in ONE pass.

    Same query and same reason as the census probe: the API work runs on 15
    threads and a sqlite connection cannot be shared across them, so all DB
    access happens here, before the pool starts.
    """
    conn = sqlite3.connect(f"file:{beets_db}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row

    # Tracklists, for STAGE 3. Until the 2026-08-07 change to
    # `_fill_track_signals` the reference set carried none of these for any
    # tie artist (C96), so a replay without them measures stage 2b alone and
    # would report stage 3 as worthless rather than as unreached.
    tracks: dict = defaultdict(lambda: ([], []))
    for row in conn.execute("""
        SELECT album_id, title, length FROM items
         WHERE album_id IS NOT NULL AND length > 0
           AND TRIM(COALESCE(title,'')) <> ''
         ORDER BY album_id, disc, track"""):
        titles, durations = tracks[row["album_id"]]
        titles.append(row["title"])
        # int, to match RemoteTrack.duration_s and m029 -- comparing a float
        # against an int through a `<=` tolerance would put the rounding
        # inside the threshold P0.3 derived.
        durations.append(int(round(row["length"])))

    grouped = defaultdict(list)
    for row in conn.execute("""
        SELECT al.id, al.albumartist, al.album, al.year, al.mb_albumartistid,
               al.mb_albumartistids,
               al.mb_albumid, al.mb_releasegroupid, al.barcode, al.catalognum,
               al.label,
               (SELECT i.isrc FROM items i
                 WHERE i.album_id = al.id
                   AND TRIM(COALESCE(i.isrc,'')) <> ''
                 LIMIT 1) AS isrc
          FROM albums al
         WHERE TRIM(COALESCE(al.albumartist,'')) <> ''
         ORDER BY al.year"""):
        record = dict(row)
        # beets stores a multi-value field as backslash + U+2400. Split here
        # rather than in the shared builder: the builder takes a list, and a
        # separator is a beets storage detail, not part of the wire schema.
        raw_ids = (row["mb_albumartistids"] or "").split("\␀")
        record["credited_artist_ids"] = [i for i in (x.strip() for x in raw_ids) if i]
        titles, durations = tracks.get(row["id"], ([], []))
        record["track_titles"] = list(titles)
        record["track_durations"] = list(durations)
        grouped[row["albumartist"]].append(record)
    conn.close()
    return grouped


# ---------------------------------------------------------------------------
# capturing WHY it abstained
# ---------------------------------------------------------------------------

class _ReasonCapture(logging.Handler):
    """Stage 2b records its abstention reason in a log line and nowhere else.

    That is correct for production -- a refusal writes nothing, so the log is
    the only record a decision was made at all -- but it means a probe has to
    read the log to classify the outcome. The alternative was to re-derive the
    reason by calling `_catalogue_titles` and `choose_by_overlap` here, which
    is a second copy of the decision and would drift from the one that ships.

    Keyed by thread, because the pool runs 15 of these at once and an
    unkeyed buffer would hand one artist's reason to another.
    """

    def __init__(self):
        super().__init__(level=logging.INFO)
        self._by_thread: dict[int, list] = {}
        self._lock = threading.Lock()

    def emit(self, record):
        message = record.getMessage()
        # Every stage that can speak. Omitting one makes it look like it never
        # fired: "stage 2c" was missing from this list for one run and was
        # reported as 0 of 670 while it was in fact deciding hundreds.
        if not any(tag in message for tag in
                   ("stage 2b", "stage 2c", "stage 3")):
            return
        with self._lock:
            self._by_thread.setdefault(
                threading.get_ident(), []).append(message)

    def start(self):
        with self._lock:
            self._by_thread[threading.get_ident()] = []

    def take(self) -> list:
        with self._lock:
            return self._by_thread.pop(threading.get_ident(), [])


def classify_outcome(winner, lines) -> str:
    """One of five outcomes, from the shipped log lines.

    `unanswered` is new and is the whole reason this probe exists at this
    moment: before the outage guard, a rival whose catalogue did not answer
    scored zero and CONCEDED the tie, so these cases were silently decided.
    Counting them says how often that was about to happen in production.
    """
    if winner is not None:
        return "decided"
    text = " ".join(lines)
    if "did not answer" in text:
        return "abstained_unanswered"
    if "read only to the" in text:
        # The truncation guard: a winner existed, but a LOSER's catalogue was
        # read only to the cap, so its count is a floor rather than a loss.
        return "abstained_truncated"
    if "stage 3 refused" in text:
        # "N of M matched" -- and N is the finding, not a detail. N >= 2 is
        # §5.8's "never a silent pick" firing on a tie that is REAL: both
        # artists genuinely hold our record (a split release, a collaboration,
        # a compilation). N == 0 is the ordinary refusal. Folding them
        # together reads as "level 3 does not work" when the commoner case is
        # level 3 working and reporting that no catalogue can decide this.
        import re as _re
        m = _re.search(r"stage 3 refused for \w+: (\d+) of", text)
        if m and int(m.group(1)) >= 2:
            return "abstained_stage3_both_match"
        return "abstained_stage3_neither_match"
    if "stage 3 skipped" in text:
        return "abstained_no_reference_tracklist"
    if "stage 2c" in text:
        return "decided_by_composite_credit"
    if "no_overlap" in text:
        return "abstained_no_overlap"
    if "tie" in text:
        return "abstained_equal_overlap"
    if "no_anchor_titles" in text:
        return "abstained_no_anchor"
    return "abstained_other"


# ---------------------------------------------------------------------------
# one tie
# ---------------------------------------------------------------------------

def measure_one(sources, sync, probe_mod, capture, item, albums) -> dict:
    """Replay stage 2b for one tie. Nothing is written to any Seekr DB."""
    rs = probe_mod.reference_set_for_albums(albums)
    releases = [r for r in rs.get("releases") or [] if isinstance(r, dict)]
    rec = {
        "artist": item["artist"],
        "mb_artist_id": item["mb_artist_id"],
        "source": item["source"],
        "composite": is_composite(item["artist"]),
        "rivals": item["rivals"],
        "n_releases": len(releases),
    }
    capture.start()
    started = time.time()
    try:
        if item.get("whole_ladder"):
            # THE WHOLE LADDER, through the entry point production uses.
            # `_stage2b_overlap` is the right unit to replay when the question
            # is "what does catalogue overlap decide", and the wrong one the
            # moment a stage runs BEFORE it: stage 2c is pure and lives in
            # `prove_identity`, so calling 2b directly cannot see it and would
            # report it as having no effect.
            proved_mb = probe_mod.mb_artist_id({"releases": releases})
            verdict = sync.prove_identity(
                sources, rs, item["source"], name=item["artist"],
                proved_mb_id=proved_mb)
            rec["status"] = verdict.status
            rec["stage"] = verdict.stage
            rec["winner"] = verdict.artist_id
            rec["seconds"] = round(time.time() - started, 2)
            lines = capture.take()
            rec["log"] = lines[-1] if lines else ""
            rec["log_all"] = lines
            rec["outcome"] = ("decided" if verdict.status != "refused"
                              else classify_outcome(None, lines))
            return rec
        verdict = sync._stage2b_overlap(
            sources, item["source"], releases, item["rivals"])
    except Exception as exc:
        # `_stage2b_overlap` is documented never to raise -- every probe
        # failure is caught inside `_catalogue_titles`. If one escapes, that
        # is a finding about the function, so it is recorded rather than
        # folded into an abstention.
        rec["fatal"] = f"{type(exc).__name__}: {exc}"[:200]
        rec["outcome"] = "error"
        capture.take()
        return rec
    lines = capture.take()
    rec["seconds"] = round(time.time() - started, 2)
    rec["winner"] = verdict.artist_id if verdict is not None else None
    rec["stage"] = verdict.stage if verdict is not None else None
    rec["outcome"] = classify_outcome(rec["winner"], lines)
    # Every stage-2b/3 line, not just the last: a decision can be preceded by
    # the level-1 tie that produced it, and keeping only the tail loses which
    # level actually answered.
    rec["log"] = lines[-1] if lines else ""
    rec["log_all"] = lines
    return rec


# ---------------------------------------------------------------------------
# adjudicating the winners against the id production holds
# ---------------------------------------------------------------------------

def cross_tab(rows, adj, db_path: str) -> list:
    """For every DECIDED tie, is stage 2b's winner the id production holds?

    Reuses `adjudicate_refusals` rather than restating its SQL, because the
    owned-link signal is calibrated (C80b) and a fresh copy of it would be an
    uncalibrated one wearing the same name.
    """
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA cache_size=-200000")
    out = []
    for row in rows:
        if row.get("outcome") != "decided" or not row.get("mb_artist_id"):
            continue
        for artist_id in adj.seekr_rows_for_mb(conn, row["mb_artist_id"]):
            facts = adj.catalogue_facts(conn, artist_id, row["source"])
            out.append({
                **row,
                "seekr_artist_id": artist_id,
                "held_id": str(facts.held_id) if facts.held_id else None,
                "agreement": adj.overturn(row["winner"], facts.held_id),
                "held_adjudication": adj.adjudicate(facts),
                "owned_total": facts.owned_total,
            })
    conn.close()
    return out


# ---------------------------------------------------------------------------
# reporting
# ---------------------------------------------------------------------------

def _pct(n, total) -> str:
    return f"{100.0 * n / total:5.1f}%" if total else "    - "


def report(rows) -> None:
    print("\n=== STAGE 2b YIELD, over every tie the census recorded ===\n")
    for source in TARGETS:
        subset = [r for r in rows if r["source"] == source]
        if not subset:
            continue
        counts = Counter(r.get("outcome") for r in subset)
        total = len(subset)
        print(f"{source}  n={total}")
        for outcome, n in counts.most_common():
            print(f"    {outcome:<24} {n:>5}  {_pct(n, total)}")
        decided = counts.get("decided", 0)
        print(f"    {'-> DECIDED':<24} {decided:>5}  {_pct(decided, total)}")
        by_stage = Counter(r.get("stage") for r in subset
                           if r.get("outcome") == "decided")
        for stage, n in by_stage.most_common():
            label = {"overlap": "by level 1 (titles)",
                     "tracklist": "by level 3 (tracklists)"}.get(stage, stage)
            print(f"       {label:<28} {n:>5}  {_pct(n, total)}")
        print()

    print("--- split by whether the credit names one artist or several ---\n")
    print(f"{'source':<9} {'credit':<11} {'n':>5} {'decided':>8} {'rate':>7}")
    for source in TARGETS:
        for composite in (False, True):
            subset = [r for r in rows
                      if r["source"] == source and r["composite"] == composite]
            if not subset:
                continue
            decided = sum(1 for r in subset if r.get("outcome") == "decided")
            print(f"{source:<9} {'composite' if composite else 'single':<11} "
                  f"{len(subset):>5} {decided:>8} {_pct(decided, len(subset)):>7}")

    times = [r["seconds"] for r in rows if r.get("seconds")]
    if times:
        times.sort()
        print(f"\nmedian {times[len(times)//2]:.1f}s per tie, "
              f"{sum(times)/60:.0f} min of probe time over {len(times)} ties")


def undecided_report(rows) -> None:
    """Level 3's population, named. §8.2 asked for this list."""
    left = [r for r in rows if r.get("outcome", "").startswith("abstained")]
    print(f"\n=== WHAT LEVEL 1 LEAVES UNDECIDED: {len(left)} ties ===\n")
    by_reason = Counter(r["outcome"] for r in left)
    for reason, n in by_reason.most_common():
        composite = sum(1 for r in left
                        if r["outcome"] == reason and r["composite"])
        print(f"  {reason:<24} {n:>5}   of which composite credits: "
              f"{composite} ({_pct(composite, n).strip()})")
    print("\n  first 15, as a worked list:")
    for row in left[:15]:
        print(f"    {row['source']:<8} {(row['artist'] or '')[:34]:<34} "
              f"{row['outcome']:<24} rivals={','.join(row['rivals'][:3])}")


def precision_report(tabbed) -> None:
    print("\n=== PRECISION: stage 2b's winner vs the id production holds ===\n")
    if not tabbed:
        print("  no decided tie could be joined to a Seekr row.")
        return
    for source in TARGETS:
        subset = [r for r in tabbed if r["source"] == source]
        if not subset:
            continue
        print(f"{source}  n={len(subset)} decided ties joined to a row")
        cells = Counter((r["agreement"], r["held_adjudication"])
                        for r in subset)
        for (agreement, adjudication), n in sorted(cells.items()):
            verdict = {
                ("agrees", "id_is_right"): "CONFIRMS a right id",
                ("agrees", "id_is_wrong"): "agrees with a WRONG id",
                ("overturns", "id_is_wrong"): "CORRECTS a wrong id",
                ("overturns", "id_is_right"): "*** OVERTURNS a RIGHT id ***",
            }.get((agreement, adjudication), "")
            print(f"    {agreement:<11} held={adjudication:<13} {n:>5}  "
                  f"{verdict}")
        print()
    print("  Read `undecidable` first: it is C58's positive control firing, "
          "and those\n  rows say nothing either way (§4.2).")


# ---------------------------------------------------------------------------

def append_row(path: Path, row: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(row, ensure_ascii=False) + "\n")


def read_rows(path: Path) -> list:
    """Load the JSONL, RECOMPUTING `composite` from the stored name.

    `composite` is derived, not measured -- it is a reading of the credit
    string, and the marker list was widened once already after the first run's
    output showed six mis-binned rows in the cell that mattered. Replaying the
    stored flag would mean a corrected reading only ever applies to ties
    measured after the correction, so an old run and a new one would be split
    by different rules and silently averaged. The API results are the
    measurement; this is not.
    """
    if not path.exists():
        return []
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        row = json.loads(line)
        row["composite"] = is_composite(row.get("artist"))
        if row.get("log") or row.get("winner"):
            # `outcome` is derived too, from the winner and the log line, and
            # it went stale the same way `composite` did: a run measured
            # before `abstained_truncated` existed stored 61 of them as
            # `abstained_other`. The API result is the measurement; the
            # bucket is a reading of it, so re-read it.
            row["outcome"] = classify_outcome(
                row.get("winner"),
                row.get("log_all") or [row.get("log") or ""])
        out.append(row)
    return out


def already_done(path: Path) -> set:
    return {(r.get("artist"), r.get("source")) for r in read_rows(path)}


def _load_env(path: Path) -> None:
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


def main() -> int:
    p = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--census",
                   default="import-diagnostics/verdict-census.jsonl")
    p.add_argument("--beets-db", default="beets-diagnostics/beets.db")
    p.add_argument("--db", default="beets-diagnostics/seekr.db",
                   help="Seekr DB copy, for the held-id cross-tab")
    p.add_argument("--out", default="import-diagnostics/stage2b-yield.jsonl")
    p.add_argument("--limit", type=int, default=0, help="0 = every tie")
    p.add_argument("--workers", type=int, default=1)
    p.add_argument("--proxy-url", default="")
    p.add_argument("--report-only", action="store_true",
                   help="re-read the JSONL and reprint, spending nothing")
    p.add_argument("--whole-ladder", action="store_true",
                   help="replay sync.prove_identity rather than stage 2b "
                        "alone -- the only way to see a stage that runs "
                        "BEFORE catalogue overlap (stage 2c)")
    args = p.parse_args()
    _force_utf8_stdout()

    out_path = Path(args.out)
    import tools.adjudicate_refusals as adj          # noqa: E402

    if args.report_only:
        rows = read_rows(out_path)
        report(rows)
        undecided_report(rows)
        precision_report(cross_tab(rows, adj, args.db))
        return 0

    _load_env(_REPO_ROOT / ".env")
    # Set BEFORE build_sources_from_env, which reads all three from the
    # environment. The host .env ships PROXY_URL empty, so without this the
    # registry builds one direct lane and --workers is a ban, not a speed-up.
    if args.proxy_url:
        os.environ["PROXY_URL"] = args.proxy_url
    if args.workers > 1:
        os.environ["RATE_LIMIT_PROFILE"] = "proxy"
        os.environ["PROXY_IP_COUNT"] = str(args.workers)

    import tools.probe_verdict_distribution as probe  # noqa: E402
    probe.check_parallel_config(args.workers, os.environ.get("PROXY_URL", ""))

    from main import build_sources_from_env          # noqa: E402
    import sync                                      # noqa: E402

    capture = _ReasonCapture()
    logging.getLogger(sync.__name__).addHandler(capture)
    logging.getLogger(sync.__name__).setLevel(logging.INFO)

    sources = build_sources_from_env({})
    ties = ties_from_census(Path(args.census))
    grouped = albums_by_artist(args.beets_db)
    done = already_done(out_path)
    todo = [t for t in ties if (t["artist"], t["source"]) not in done
            and grouped.get(t["artist"])]
    if args.limit:
        todo = todo[:args.limit]
    for item in todo:
        item["whole_ladder"] = args.whole_ladder

    print(f"{len(ties)} ties in the census, {len(done)} already measured, "
          f"{len(todo)} to go — {args.workers} worker(s)\n")

    started = time.time()
    n = 0
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        futures = {
            pool.submit(measure_one, sources, sync, probe, capture, item,
                        grouped[item["artist"]]): item
            for item in todo
        }
        for future in as_completed(futures):
            item = futures[future]
            try:
                rec = future.result()
            except Exception as exc:
                rec = {"artist": item["artist"], "source": item["source"],
                       "composite": is_composite(item["artist"]),
                       "rivals": item["rivals"], "outcome": "error",
                       "fatal": f"{type(exc).__name__}: {exc}"[:200]}
            append_row(out_path, rec)
            n += 1
            if n % 25 == 0 or n == len(todo):
                rate = n / max(time.time() - started, 1e-9)
                print(f"  [{n:>4}/{len(todo)}] {rate*60:5.1f} ties/min  "
                      f"last: {(item['artist'] or '')[:34]}")

    print(f"\n{n} ties in {(time.time()-started)/60:.1f} min")
    rows = read_rows(out_path)
    report(rows)
    undecided_report(rows)
    precision_report(cross_tab(rows, adj, args.db))
    print(f"\nraw: {out_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
