#!/usr/bin/env python3
"""What does the ladder decide for MUSICBRAINZ? Nothing has ever asked.

The census measured two targets -- `TARGETS = ("deezer", "discogs")` -- so
there is no verdict distribution for MusicBrainz at all, and the one figure
that exists is not usable: A5 Task 9 reported **0.0% MB refusal** and recorded
in the same breath that it is **CIRCULAR**. Those rows were selected by
`mb_id`, and MB answers at stage 0 straight off the beets tag without a
request, so the tag was both the question and the answer.

**C111 made the question newly urgent.** `_catalogue_titles` coerced the
candidate id with `int()`, and an MB artist id is a UUID -- so it raised
before any request was made, the bare `except` read that as "the source did
not answer", and **stage 2b abstained on every MusicBrainz tie for free**
while logging that the probe had failed. That is fixed. Nothing sizes what
the arm now decides.

## The circularity is the measurement problem, so this splits on it

Every row here carries an MBID in its tags, so stage 0 always has something
to say. What matters is how much work it does:

- **>= 2 tagged releases** -> stage 0 corroborates itself and PROVES, with no
  request. This is the circular part, and it is reported SEPARATELY rather
  than folded into a headline. It says nothing about the ladder.
- **exactly 1 tagged release** -> stage 0 gives ONE fact, which is not proof.
  Stage 1 then asks MB about that release by ISRC / barcode / catno+label,
  and a second id answering is the tie that reaches stage 2b. **54.4% of the
  census (11,242 rows) is this shape**, so the population that can exercise
  the arm is not small.

## What it reports

1. **The verdict distribution**, split by whether stage 0 could prove it
   alone. Only the 1-release stratum is evidence about the ladder.
2. **How often a tie forms at all**, and what stage 2b then does with it --
   read from the shipped log lines, because a refusal writes nothing and a
   decision records only its winner.
3. **The C111 delta**, stated as a count rather than a rate: every tie stage
   2b now decides is one that abstained for free before the fix.

## Cost

MusicBrainz floors at 1 req/s per exit IP and `PROXY_URL` is empty here, so
this is single-lane by construction -- `check_parallel_config` bans workers
without a proxy. A >=2-release row costs ZERO requests, which is most of
them, so the real cost is roughly three lookups per single-release row.

    ./.venv/Scripts/python.exe tools/probe_musicbrainz_arm.py --n 600

Read-only on the beets DB. Appends JSONL and resumes.
"""

from __future__ import annotations

import argparse
import logging
import random
import sys
import threading
import time
from collections import Counter
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_REPO_ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import probe_verdict_distribution as census  # noqa: E402

OUT = "import-diagnostics/musicbrainz-arm.jsonl"


class _StageCapture(logging.Handler):
    """The later stages record what they did in a log line and nowhere else.

    A refusal writes nothing, so the log is the only trace a decision was
    reached at all. Re-deriving it here would be a second copy of the
    decision, which is what `probe_stage2b_yield` refused to do for the same
    reason. Keyed by thread even though this runs single-lane, so it stays
    correct if anyone ever gives it a proxy.
    """

    def __init__(self):
        super().__init__(level=logging.INFO)
        self._by_thread: dict = {}
        self._lock = threading.Lock()

    def emit(self, record):
        message = record.getMessage()
        if not any(tag in message for tag in
                   ("stage 2b", "stage 2c", "stage 3", "stage 1c")):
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


def measure(sources, sync, capture, name: str, albums: list) -> dict:
    rs = census.reference_set_for_albums(albums)
    releases = [r for r in (rs.get("releases") or []) if isinstance(r, dict)]
    # Releases stage 0 can actually speak for: an MBID in the MB namespace.
    tagged = [r for r in releases
              if r.get("source") == "musicbrainz" and r.get("artist_id")]
    rec = {
        "artist": name,
        "n_releases": len(releases),
        "n_tagged": len(tagged),
        # The split that keeps the circular half out of the headline. THREE
        # strata, not two: a row with NO tagged release is not a weaker
        # version of one that has a single tag, it is a different question --
        # stage 0 is silent and the whole verdict comes from stage 1.
        "stratum": ("stage0_provable" if len(tagged) >= 2
                    else "one_tag" if len(tagged) == 1
                    else "no_tag"),
        "n_isrc": sum(1 for r in releases if r.get("isrc")),
        "n_barcode": sum(1 for r in releases if r.get("barcode")),
    }
    capture.start()
    try:
        # proved_mb_id is NOT passed: stage 1b is never asked of MusicBrainz
        # about itself, and handing it one would corroborate a fact with
        # itself. The shipped code guards this too; not relying on that here
        # keeps the probe honest about what it exercised.
        verdict = sync.prove_identity(sources, rs, "musicbrainz", name=name)
        rec["status"] = verdict.status
        rec["stage"] = verdict.stage
        rec["artist_id"] = verdict.artist_id
        rec["corroboration"] = len(verdict.evidence)
        if verdict.status == "refused":
            refusal = census.classify_refusal(verdict.reason)
            rec["refusal"] = refusal.kind
            rec["rivals"] = refusal.rival_ids
    except Exception as exc:
        rec["status"] = "error"
        rec["error"] = ("%s: %s" % (type(exc).__name__, exc))[:200]
    rec["log"] = capture.take()

    # Did a tie reach stage 2b, and what did it do? A decision names its
    # winner; an abstention names its reason; neither is in the verdict.
    lines = " | ".join(rec["log"])
    rec["reached_2b"] = "stage 2b" in lines
    if "broke a tie" in lines:
        rec["stage2b"] = "decided"
    elif "abstained" in lines:
        rec["stage2b"] = "abstained"
    elif "refused for musicbrainz" in lines:
        rec["stage2b"] = "no_winner"
    elif rec["reached_2b"]:
        rec["stage2b"] = "other"
    return rec


def report(rows: list) -> None:
    print("=" * 70)
    print("THE MUSICBRAINZ ARM -- first measurement of a target the census")
    print("never asked about")
    print("=" * 70)
    n = len(rows)
    if not n:
        print("\n  nothing measured yet")
        return
    print("\n  artists measured: %d" % n)

    for stratum, label in (
        ("stage0_provable",
         ">=2 TAGGED RELEASES -- stage 0 proves it with no request.\n"
         "     CIRCULAR: the tag is both question and answer. Reported so it\n"
         "     is visible, and excluded from every conclusion below."),
        ("one_tag",
         "EXACTLY 1 TAGGED RELEASE -- stage 0 gives one fact, not proof,\n"
         "     so stage 1 has to work. THIS is where a tie can form, and\n"
         "     it is the only stratum that is evidence about the ladder."),
        ("no_tag",
         "NO TAGGED RELEASE -- stage 0 is silent and the verdict is\n"
         "     stage 1's alone. Not circular at all, and a different\n"
         "     question again."),
    ):
        sub = [r for r in rows if r.get("stratum") == stratum]
        if not sub:
            continue
        print("\n  %s" % label)
        print("     n = %d (%.1f%% of the sample)" % (len(sub), 100.0 * len(sub) / n))
        counts = Counter(r.get("status") for r in sub)
        for status in ("proved", "provisional", "refused", "error"):
            if counts.get(status):
                print("       %-12s %4d  (%5.1f%%)"
                      % (status, counts[status], 100.0 * counts[status] / len(sub)))
        stages = Counter(r.get("stage") for r in sub if r.get("stage"))
        if stages:
            print("       stages: %s" % dict(stages))
        refusals = Counter(r.get("refusal") for r in sub if r.get("refusal"))
        if refusals:
            print("       refusal reasons: %s" % dict(refusals))

    ladder = [r for r in rows
              if r.get("stratum") in ("one_tag", "no_tag")]
    print("\n  " + "-" * 66)
    print("  DID A TIE EVER REACH STAGE 2B? (the C111 question)")
    print("  " + "-" * 66)
    reached = [r for r in rows if r.get("reached_2b")]
    print("     reached stage 2b: %d of %d (%.1f%%)"
          % (len(reached), n, 100.0 * len(reached) / n))
    if ladder:
        lr = [r for r in ladder if r.get("reached_2b")]
        print("       of the strata that can form one: %d of %d (%.1f%%)"
              % (len(lr), len(ladder), 100.0 * len(lr) / len(ladder)))
    if reached:
        print("     what it did: %s"
              % dict(Counter(r.get("stage2b") for r in reached)))
        decided = [r for r in reached if r.get("stage2b") == "decided"]
        print("\n     DECIDED: %d -- every one of these abstained for free"
              % len(decided))
        print("     before C111, because int() on a UUID raised before any")
        print("     request was made.")
        for r in decided[:20]:
            print("       %-40s -> %s" % (r["artist"][:40], r.get("artist_id")))
    else:
        print("\n     NONE. On this sample the C111 fix changes no verdict:")
        print("     MB resolves off the tag before a tie can form. That is a")
        print("     real answer, and it bounds the fix's value rather than")
        print("     leaving it unknown.")

    errs = [r for r in rows if r.get("status") == "error"]
    if errs:
        print("\n  errors -- NOT refusals, exclude from any denominator: %d"
              % len(errs))
        for r in errs[:5]:
            print("     %s: %s" % (r["artist"][:40], r.get("error")))


def main() -> int:
    p = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--beets-db", default="beets-diagnostics/beets.db")
    p.add_argument("--out", default=OUT)
    p.add_argument("--n", type=int, default=600, help="0 = every artist")
    p.add_argument("--seed", type=int, default=20260808)
    p.add_argument("--report-only", action="store_true")
    args = p.parse_args()
    census._force_utf8_stdout()

    if args.report_only:
        report(census.read_rows(args.out))
        return 0

    census._load_env(_REPO_ROOT / ".env")
    census.check_parallel_config(1, "")

    from main import build_sources_from_env  # noqa: E402
    import sync  # noqa: E402

    capture = _StageCapture()
    logging.getLogger(sync.__name__).addHandler(capture)
    logging.getLogger(sync.__name__).setLevel(logging.INFO)

    sources = build_sources_from_env({})
    # sample_artists already shuffles on the seed, so an interrupted run is
    # an unbiased sample rather than an alphabetical prefix.
    artists = census.sample_artists(args.beets_db, 0, args.seed)
    done = census.already_done(args.out)
    todo = [(name, rows) for name, rows in artists if name not in done]
    if args.n:
        todo = todo[:args.n]
    print("%d artists in the beets DB, %d already measured, %d to go\n"
          % (len(artists), len(done), len(todo)))

    started = time.time()
    for i, (name, albums) in enumerate(todo, 1):
        try:
            rec = measure(sources, sync, capture, name, albums)
        except Exception as exc:
            rec = {"artist": name,
                   "fatal": ("%s: %s" % (type(exc).__name__, exc))[:200]}
        census.append_row(args.out, rec)
        if i % 25 == 0 or i == len(todo):
            rate = i / max(time.time() - started, 1e-9)
            print("  [%4d/%d] %5.1f/min, ~%.0f min left   last: %s -> %s"
                  % (i, len(todo), rate * 60,
                     (len(todo) - i) / rate / 60 if rate else 0,
                     name[:30], rec.get("status") or rec.get("fatal")))

    print("\n%d artists in %.1f min\n"
          % (len(todo), (time.time() - started) / 60))
    report(census.read_rows(args.out))
    print("\nraw: %s" % args.out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
