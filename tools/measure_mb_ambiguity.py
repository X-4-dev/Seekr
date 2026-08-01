"""
measure_mb_ambiguity.py — how many artists would an import now REFUSE to anchor?

Layer 1 of the MB resolution guard (sync._resolve_mb_anchor) stops an importer
anchoring a new row on a name MusicBrainz answers with more than one exact-name
entity. That is a real behaviour change: artists that imported yesterday get
reported instead. The plan requires the size of that change to be measured
before the branch merges, because if the rate is high the threshold needs
discussing first.

Nothing offline can answer it. The local database records artists that were
already added, not what MusicBrainz returns for a name today — and the whole
question is what MusicBrainz returns. So this walks a real import's artist list
and repeats only its FIRST step:

    musicbrainz.search_artist_candidates(name)   -> len(exact) >= 2 ?

**Read-only.** It opens no database, adds nothing, and calls nothing else. One
MusicBrainz request per name, at MB's 1 req/sec floor — so ~200 names is about
three and a half minutes. The client is the real `MusicBrainzClient`, so the
rate limiter, User-Agent and proxy settings are the production ones and this
cannot hit MB harder than a sync would.

Only names WITHOUT a supplied MBID are counted by default, because those are
the only ones that reach the guard: `_do` anchors on a feed-supplied MBID
directly. `--all-names` overrides that to sample a name distribution instead.

Usage:

    # ListenBrainz's sitewide chart — a real import path, no credentials
    python -m tools.measure_mb_ambiguity --source listenbrainz --limit 200

    # a real Last.fm tag import (needs LASTFM_API_KEY)
    python -m tools.measure_mb_ambiguity --source lastfm --tag shoegaze --limit 200

    # names from a file, one per line
    python -m tools.measure_mb_ambiguity --source file --names-file names.txt

    # keep the per-name detail for the report
    python -m tools.measure_mb_ambiguity --limit 200 --report ambiguity.json

Config (env), read exactly as the server reads it:
    MB_TOKEN, PROXY_URL, RATE_LIMIT_PROFILE, PROXY_IP_COUNT, LASTFM_API_KEY
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from typing import Iterable, Optional

import requests

# Import from the repo root, the same way the other tools do.
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import artistresolve                               # noqa: E402
from sources.lastfm import LastfmClient           # noqa: E402
from sources.musicbrainz import MusicBrainzClient  # noqa: E402

USER_AGENT = "seekr-mb-ambiguity-measure/1.0 (+https://github.com/seekr)"

# Matches sync._MB_CANDIDATE_PROBE_CAP.
PROBE_CAP = 5

# Same sitewide chart tools/import_listenbrainz.py loads, and one of the six
# importers that funnel through _import_artist_list._do — so its artists are a
# real import's artists, not a synthetic list. No auth.
LB_ENDPOINT = "https://api.listenbrainz.org/1/stats/sitewide/artists"


def _mb_client() -> MusicBrainzClient:
    return MusicBrainzClient(
        token=os.environ.get("MB_TOKEN", ""),
        user_agent=USER_AGENT,
        proxy_url=os.environ.get("PROXY_URL") or None,
        rate_limit_profile=os.environ.get("RATE_LIMIT_PROFILE", "default"),
        proxy_ip_count=int(os.environ.get("PROXY_IP_COUNT") or 1),
    )


def _from_listenbrainz(limit: int, offset: int) -> list[dict]:
    """[{name, mbid}] from the sitewide artist chart, newest data, no auth."""
    out: list[dict] = []
    while len(out) < limit:
        page = min(100, limit - len(out))
        r = requests.get(
            LB_ENDPOINT,
            params={"count": page, "offset": offset + len(out),
                    "range": "all_time"},
            headers={"User-Agent": USER_AGENT},
            timeout=30,
        )
        r.raise_for_status()
        artists = (r.json().get("payload") or {}).get("artists") or []
        if not artists:
            break
        for a in artists:
            name = (a.get("artist_name") or "").strip()
            if name:
                out.append({"name": name, "mbid": a.get("artist_mbid")})
    return out[:limit]


def _from_lastfm(tag: str, limit: int, offset: int) -> list[dict]:
    key = os.environ.get("LASTFM_API_KEY", "")
    if not key:
        raise SystemExit("LASTFM_API_KEY is not set — use --source listenbrainz")
    client = LastfmClient(
        api_key=key,
        user_agent=USER_AGENT,
        proxy_url=os.environ.get("PROXY_URL") or None,
        rate_limit_profile=os.environ.get("RATE_LIMIT_PROFILE", "default"),
        proxy_ip_count=int(os.environ.get("PROXY_IP_COUNT") or 1),
    )
    return list(client.top_artists_for_tag(tag, limit, offset=offset))


def _from_file(path: str, limit: int, offset: int) -> list[dict]:
    with open(path, encoding="utf-8") as fh:
        names = [ln.strip() for ln in fh if ln.strip()]
    return [{"name": n, "mbid": None} for n in names[offset:offset + limit]]


def _measure(
    artists: Iterable[dict], *, all_names: bool, verbose: bool,
) -> dict:
    mb = _mb_client()
    started = time.time()
    rows: list[dict] = []
    counts = {"searched": 0, "ambiguous": 0, "one_exact": 0,
              "no_exact": 0, "failed": 0, "skipped_has_mbid": 0,
              "settled_by_catalogue": 0}

    for artist in artists:
        name = artist["name"]
        if artist.get("mbid") and not all_names:
            # Anchored on the feed's own MBID; the guard is never consulted.
            counts["skipped_has_mbid"] += 1
            continue
        try:
            candidates = mb.search_artist_candidates(name)
        except Exception as exc:  # noqa: BLE001 - a failed probe is not a result
            counts["failed"] += 1
            rows.append({"name": name, "verdict": "failed", "error": str(exc)})
            continue

        counts["searched"] += 1
        # The guard's own rule, imported rather than restated: a measurement
        # that reimplements the thing it measures stops being a measurement
        # the moment either copy changes. narrow_by_punctuation is exactly
        # what sync._resolve_mb_anchor applies before counting.
        exact = artistresolve.narrow_by_punctuation(
            name, [c for c in candidates if c["exact"]])
        if len(exact) >= 2:
            # Same second step the guard takes: ask each candidate what it
            # has released. Costs one request per candidate and only on an
            # ambiguous name, which is exactly the production budget.
            probed = exact[:PROBE_CAP]
            rg_counts = {c["mb_id"]: mb.release_group_count(c["mb_id"])
                         for c in probed}
            winner, size_evidence = artistresolve.choose_by_catalogue_size(
                rg_counts)
            verdict = "one_exact" if winner else "ambiguous"
            if winner:
                counts["settled_by_catalogue"] += 1
        elif len(exact) == 1:
            verdict = "one_exact"
        else:
            verdict = "no_exact"
        counts[verdict] += 1

        row = {"name": name, "verdict": verdict, "exact": len(exact),
               "candidates": len(candidates)}
        if verdict == "ambiguous":
            row["release_groups"] = rg_counts
            # The disambiguation comments are what an operator would use to
            # pick by hand, so they are the interesting part of the report.
            row["entities"] = [
                {"mb_id": c["mb_id"], "name": c["name"], "score": c["score"],
                 "disambiguation": c["disambiguation"]}
                for c in exact
            ]
        rows.append(row)
        if verbose and verdict == "ambiguous":
            print(f"  ambiguous: {name!r} — " + "; ".join(
                f"{e['name']}"
                f"{' (' + e['disambiguation'] + ')' if e['disambiguation'] else ''}"
                for e in row["entities"]
            ), flush=True)

    searched = counts["searched"]
    return {
        "counts": counts,
        "rate": (counts["ambiguous"] / searched) if searched else 0.0,
        "elapsed_s": round(time.time() - started, 1),
        "rows": rows,
    }


def main(argv: Optional[list[str]] = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[1])
    p.add_argument("--source", choices=("listenbrainz", "lastfm", "file"),
                   default="listenbrainz")
    p.add_argument("--tag", default="shoegaze", help="lastfm source only")
    p.add_argument("--names-file", help="file source only")
    p.add_argument("--limit", type=int, default=200)
    p.add_argument("--offset", type=int, default=0)
    p.add_argument("--all-names", action="store_true",
                   help="also measure names the feed supplied an MBID for")
    p.add_argument("--report", help="write the full per-name JSON here")
    p.add_argument("-q", "--quiet", action="store_true")
    args = p.parse_args(argv)

    if args.source == "listenbrainz":
        artists = _from_listenbrainz(args.limit, args.offset)
    elif args.source == "lastfm":
        artists = _from_lastfm(args.tag, args.limit, args.offset)
    else:
        if not args.names_file:
            raise SystemExit("--source file needs --names-file")
        artists = _from_file(args.names_file, args.limit, args.offset)

    if not args.quiet:
        print(f"{len(artists)} artists from {args.source}; "
              f"searching MusicBrainz at 1 req/sec…", flush=True)

    result = _measure(artists, all_names=args.all_names,
                      verbose=not args.quiet)
    c = result["counts"]
    print(
        f"\nsearched {c['searched']} name(s) in {result['elapsed_s']}s\n"
        f"  settled by catalogue size (imports normally):  "
        f"{c['settled_by_catalogue']}\n"
        f"  ambiguous (would now be reported, not added): {c['ambiguous']}"
        f"  = {result['rate'] * 100:.1f}%\n"
        f"  exactly one exact match (unchanged):          {c['one_exact']}\n"
        f"  no exact match at all (unchanged):            {c['no_exact']}\n"
        f"  search failed (not a result):                 {c['failed']}\n"
        f"  skipped, feed supplied an MBID:               "
        f"{c['skipped_has_mbid']}"
    )
    if args.report:
        with open(args.report, "w", encoding="utf-8") as fh:
            json.dump(result, fh, indent=2, ensure_ascii=False)
        print(f"\nwrote {args.report}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
