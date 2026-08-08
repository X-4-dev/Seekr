#!/usr/bin/env python3
"""Read the v1/v2 verdict censuses as a PAIRED comparison.

The hand-off's §1.1 carried this as a paste-in snippet. It is a file because
the census took two hours to produce and the next reader should not have to
retype the one comparison that is valid.

## The only valid comparison is paired

v1 holds 12,391 rows and v2 covers 20,678 artists. Their marginal
distributions are measured on different populations, so a difference between
them mixes "the ladder changed" with "the population changed". Pairing on the
intersection of (artist, mb_artist_id) holds the population fixed, and then
the ONLY thing that differs between the two files is the ladder — which is
the thing being measured.

`mb_artist_id` is derived from the beets reference set, not from the verdict,
so it is stable across the two runs and safe to key on.

    ./.venv/Scripts/python.exe tools/read_verdict_census.py

Reads only. Writes nothing, calls nothing upstream.
"""

from __future__ import annotations

import argparse
import collections
import io
import json
import sys
from pathlib import Path

STATUSES = ("proved", "provisional", "refused")
TARGETS = ("deezer", "discogs")


def load(path):
    """Rows by (artist, mb_artist_id). A truncated final line from a killed
    run is dropped rather than fatal — the same rule `already_done` uses."""
    out = {}
    p = Path(path)
    if not p.exists():
        sys.exit(f"missing: {path}")
    for line in io.open(p, encoding="utf-8", errors="replace"):
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        out[(row["artist"], row.get("mb_artist_id"))] = row
    return out


def pct(n, d):
    return round(n * 100.0 / d, 1) if d else 0.0


def paired(v1, v2):
    common = sorted(set(v1) & set(v2))
    n = len(common)
    print("=" * 70)
    print(f"PAIRED COMPARISON — n = {n:,} artists in both files")
    print("=" * 70)
    print(f"  v1 rows: {len(v1):,}   v2 rows: {len(v2):,}   "
          f"intersection: {n:,}")
    print("  (marginal distributions of the two files are NOT comparable)")

    for src in TARGETS:
        a = collections.Counter(v1[k][src] for k in common)
        b = collections.Counter(v2[k][src] for k in common)
        print(f"\n  {src}:")
        print(f"    {'status':<14}{'v1':>8}{'v2':>10}{'delta':>10}")
        for st in STATUSES:
            p1, p2 = pct(a[st], n), pct(b[st], n)
            print(f"    {st:<14}{p1:>7.1f}%{p2:>9.1f}%{p2 - p1:>+9.1f}")
        for st in set(list(a) + list(b)) - set(STATUSES):
            print(f"    {st:<14}{pct(a[st], n):>7.1f}%{pct(b[st], n):>9.1f}%"
                  f"   (not a verdict)")
        moved = collections.Counter(
            (v1[k][src], v2[k][src]) for k in common if v1[k][src] != v2[k][src])
        print(f"    moved: {sum(moved.values())} of {n}")
        for (was, now), c in moved.most_common():
            print(f"      {was:>12} -> {now:<12} {c:>5}")
    return common


def marginals(rows, label):
    """v2's own distribution, over its own population. Reported because the
    census question is 'what does A5 decide over the library', which the
    intersection cannot answer — but never printed next to v1's."""
    n = len(rows)
    print("\n" + "=" * 70)
    print(f"{label} — MARGINAL, over its own {n:,} artists")
    print("=" * 70)
    for src in TARGETS:
        c = collections.Counter(r[src] for r in rows.values())
        line = "  ".join(f"{st} {pct(c[st], n):.1f}%" for st in STATUSES)
        extra = {k: v for k, v in c.items() if k not in STATUSES}
        print(f"  {src:<9} {line}" + (f"   other: {dict(extra)}" if extra else ""))

        kinds = collections.Counter(
            r.get(f"{src}_refusal") for r in rows.values()
            if r[src] == "refused")
        tot = sum(kinds.values())
        print(f"    refusal kinds (n={tot:,}):", ", ".join(
            f"{k}={v:,} ({pct(v, tot)}%)" for k, v in kinds.most_common()))

        stages = collections.Counter(
            r.get(f"{src}_stage") for r in rows.values()
            if r[src] in ("proved", "provisional"))
        print("    stage of the attached:", ", ".join(
            f"{k}={v:,}" for k, v in stages.most_common()))


def regressions(v1, v2, common):
    """§1.4: rows that went BACKWARDS. A guard that abstains on a probe which
    did not answer turns a transient outage into a refusal, so these are the
    rows to hand-check before quoting anything."""
    print("\n" + "=" * 70)
    print("REGRESSIONS — proved -> refused / provisional, and "
          "provisional -> refused")
    print("=" * 70)
    bad = [("proved", "refused"), ("proved", "provisional"),
           ("provisional", "refused")]
    any_found = False
    for src in TARGETS:
        for was, now in bad:
            hits = [k for k in common
                    if v1[k][src] == was and v2[k][src] == now]
            if not hits:
                continue
            any_found = True
            print(f"\n  {src}: {was} -> {now}  ({len(hits)})")
            for k in hits[:40]:
                r1, r2 = v1[k], v2[k]
                print(f"    {r1['artist'][:44]:<44} mb={r1.get('mb_artist_id')}")
                print(f"      v1: stage={r1.get(f'{src}_stage')} "
                      f"corrob={r1.get(f'{src}_corroboration')} "
                      f"id={r1.get(f'{src}_artist_id')}")
                print(f"      v2: refusal={r2.get(f'{src}_refusal')} "
                      f"rivals={r2.get(f'{src}_rivals')} "
                      f"releases={r2.get('n_releases')} "
                      f"isrc={r2.get('n_isrc')} barcode={r2.get('n_barcode')}")
            if len(hits) > 40:
                print(f"    ... and {len(hits) - 40} more")
    if not any_found:
        print("  none")


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--v1", default="import-diagnostics/verdict-census.jsonl")
    p.add_argument("--v2", default="import-diagnostics/verdict-census-v2.jsonl")
    args = p.parse_args()
    if hasattr(sys.stdout, "buffer"):
        sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8",
                                      errors="replace", line_buffering=True)
    v1, v2 = load(args.v1), load(args.v2)
    common = paired(v1, v2)
    marginals(v2, "v2 (the finished ladder)")
    regressions(v1, v2, common)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
