#!/usr/bin/env python3
#
# lyrics-gate.py - autotag.sh's helper for the post-import lyrics step.
#
# Usage: lyrics-gate.py query IDS_FILE
#        lyrics-gate.py check [--max-failed-pct P] [--min-items N]
#                             [--max-source-streak K] LOG_TSV
#
#   query  print the beets query, one argument per line, that selects exactly
#          the item ids in IDS_FILE (one id per line): consecutive ids become
#          one `id:a..b` range, ranges are joined by `,` (beets' OR).
#          Exit 1 when the file holds no ids.
#   check  read the TSV a `beet lyrics --log-file` run wrote and decide
#          whether the step passed. Exit 0 = passed, 1 = failed (the report
#          says why), 2 = the log could not be read. It fails when
#            - more than P% of the items it fetched for ended `failed`
#              (only judged once it fetched for at least N items), or
#            - one source failed on K items in a row: the sign of a source
#              that is down. Only that source answering breaks the run;
#              items it was never asked about (an earlier source found
#              them) leave the count as it was.
#
# Items logged `present`, `kept_synced` or `rewritten` were not fetched for,
# so they count towards neither figure. A `failed` row's detail lists each
# problem as "<source>: <why>" - an error, a timeout, the source cooling down
# after repeated errors, or a source pausing itself - which is how failures
# are put down to a source. "error: ..." (the item itself broke) and "out of
# time ... before <source>" (never asked) count only towards the P% figure.

import argparse
import csv
import re
import sys

FETCHED = {"found", "instrumental", "not_found", "failed"}
# "<source>: <why>". A source name is a plain lowercase word; "error" is the
# item-level failure, and "tag write: ..." has a space before its colon.
_SOURCE_PROBLEM = re.compile(r"^([a-z][a-z0-9_]*): ")
_NOT_A_SOURCE = {"error"}


def read_ids(path):
    ids = set()
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if line.isdigit():
                ids.add(int(line))
    return sorted(ids)


def query_terms(ids):
    """The beets query arguments selecting exactly ``ids`` (sorted)."""
    terms = []
    i = 0
    while i < len(ids):
        start = end = ids[i]
        while i + 1 < len(ids) and ids[i + 1] == end + 1:
            i += 1
            end = ids[i]
        if terms:
            terms.append(",")
        terms.append(f"id:{start}" if start == end else f"id:{start}..{end}")
        i += 1
    return terms


def failed_sources(detail):
    """The sources a `failed` row's detail puts a problem down to."""
    names = []
    for part in detail.split("; "):
        m = _SOURCE_PROBLEM.match(part)
        if m and m.group(1) not in _NOT_A_SOURCE and m.group(1) not in names:
            names.append(m.group(1))
    return names


def judge(rows, max_failed_pct, min_items, max_source_streak):
    """(passed, report lines) for the log rows (dicts), in log order."""
    counts = {}
    fetched = failed = 0
    streak = {}       # source -> current run of items it failed on
    worst = {}        # source -> longest such run
    total_fails = {}  # source -> items it failed on
    for row in rows:
        status = row.get("status", "")
        counts[status] = counts.get(status, 0) + 1
        if status not in FETCHED:
            continue
        fetched += 1
        if status == "failed":
            failed += 1
            for name in failed_sources(row.get("detail", "")):
                streak[name] = streak.get(name, 0) + 1
                worst[name] = max(worst.get(name, 0), streak[name])
                total_fails[name] = total_fails.get(name, 0) + 1
        elif status == "not_found":
            # Every source answered.
            streak.clear()
        elif row.get("source"):
            streak[row["source"]] = 0

    report = [
        "lyrics: " + (", ".join(f"{n} {s}" for s, n in sorted(counts.items()))
                      or "no items"),
    ]
    for name in sorted(total_fails):
        report.append(
            f"lyrics: {name} failed on {total_fails[name]} item(s),"
            f" at most {worst[name]} in a row"
        )
    reasons = []
    pct = 100.0 * failed / fetched if fetched else 0.0
    if fetched >= min_items and pct > max_failed_pct:
        reasons.append(
            f"{failed} of {fetched} fetched item(s) failed ({pct:.0f}%,"
            f" over {max_failed_pct:g}%)"
        )
    for name in sorted(worst):
        if worst[name] >= max_source_streak:
            reasons.append(
                f"{name} failed on {worst[name]} item(s) in a row"
                f" (limit {max_source_streak}) - it looks down"
            )
    if fetched and fetched < min_items:
        report.append(
            f"lyrics: {fetched} fetched item(s), under {min_items} - the"
            " failed share is not judged"
        )
    for reason in reasons:
        report.append(f"lyrics: FAILED: {reason}")
    return not reasons, report


def read_log(path):
    with open(path, encoding="utf-8", newline="") as fh:
        reader = csv.DictReader(fh, delimiter="\t", quoting=csv.QUOTE_NONE)
        if not reader.fieldnames or "status" not in reader.fieldnames:
            raise ValueError(f"{path}: no lyrics log header")
        return list(reader)


def main(argv=None):
    parser = argparse.ArgumentParser(prog="lyrics-gate.py")
    sub = parser.add_subparsers(dest="cmd", required=True)
    q = sub.add_parser("query")
    q.add_argument("ids_file")
    c = sub.add_parser("check")
    c.add_argument("--max-failed-pct", type=float, default=20.0)
    c.add_argument("--min-items", type=int, default=10)
    c.add_argument("--max-source-streak", type=int, default=5)
    c.add_argument("log")
    args = parser.parse_args(argv)

    if args.cmd == "query":
        terms = query_terms(read_ids(args.ids_file))
        if not terms:
            return 1
        print("\n".join(terms))
        return 0

    try:
        rows = read_log(args.log)
    except (OSError, ValueError) as exc:
        print(f"lyrics: cannot read the run's log: {exc}", file=sys.stderr)
        return 2
    passed, report = judge(
        rows, args.max_failed_pct, args.min_items, args.max_source_streak
    )
    print("\n".join(report))
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main())
