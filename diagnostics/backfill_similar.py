"""
backfill_similar.py — fill the Related Artists similarity graph for the whole
library by driving POST /import/similar-backfill until nothing is stale.

Seekr's on-sync hook keeps each artist's Last.fm + ListenBrainz similar-artist
edges fresh as artists are synced, but a library that predates the feature (or
one whose edges have aged past SEEKR_SIMILAR_TTL_DAYS) needs a one-time fill.
The server does the work in resumable batches — each call fetches the next
`--batch` stale artists past a resume cursor (`after_id`, fed from the previous
response's `last_id`) and returns how many remain — so this script just loops
the endpoint, printing progress, until nothing stale is left or the cursor has
swept the whole library.

It talks to a *running* Seekr server over its HTTP API; the server stays the
sole DB writer and owns rate-limited source access. It never imports db.py/sync.py.

Usage:

    # fill the whole library (batches of 200), watching progress
    python -m diagnostics.backfill_similar

    # bigger batches, or a one-shot single batch
    python -m diagnostics.backfill_similar --batch 500
    python -m diagnostics.backfill_similar --once

    # force a re-fetch of everything regardless of edge age
    python -m diagnostics.backfill_similar --ttl-days 0

Config (env), same as the `seekr` host CLI:
    SEEKR_URL       API base URL (default http://localhost:8000)
    SEEKR_API_KEY   sent as the X-API-Key header

Idempotent and safe to interrupt: a completed batch is persisted server-side
(fetched_at stamps), so re-running resumes where it left off. Each batch makes
up to `batch` * 2 rate-limited source calls, so a large library takes a while —
watch server-side progress with `docker logs -f seekr`.
"""

from __future__ import annotations

import argparse
import os
import sys
import time
from typing import Any, Optional

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

# Artist names are full Unicode; degrade a legacy console instead of crashing.
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
    except (AttributeError, ValueError):
        pass

USER_AGENT = "seekr-similar-backfill/1.0 (+https://github.com/seekr)"


def _stderr(msg: str) -> None:
    print(msg, file=sys.stderr)


def _session(api_key: str) -> requests.Session:
    s = requests.Session()
    # Only GET/DELETE are auto-retried elsewhere; here every request is the
    # POST batch, which is expensive but idempotent (resumable), so retry it on
    # transient server/network errors rather than aborting a long fill.
    retry = Retry(
        total=5, connect=5, read=5,
        backoff_factor=1.0,
        status_forcelist=(429, 500, 502, 503, 504),
        allowed_methods=frozenset(["POST"]),
        raise_on_status=False,
    )
    adapter = HTTPAdapter(max_retries=retry)
    s.mount("http://", adapter)
    s.mount("https://", adapter)
    s.headers.update({"Accept": "application/json", "User-Agent": USER_AGENT})
    if api_key:
        s.headers["X-API-Key"] = api_key
    return s


def _run_batch(
    s: requests.Session, base_url: str, batch: int, ttl_days: Optional[int],
    after_id: int,
) -> dict[str, Any]:
    payload: dict[str, Any] = {"batch": batch, "after_id": after_id}
    if ttl_days is not None:
        payload["ttl_days"] = ttl_days
    # A batch fetches `batch` artists through the rate-limited proxy, so give
    # the server generous time (no read timeout) before considering it failed.
    resp = s.post(
        f"{base_url}/import/similar-backfill", json=payload, timeout=(10, None),
    )
    if resp.status_code >= 400:
        _stderr(f"error: POST /import/similar-backfill -> {resp.status_code}: "
                f"{resp.text[:300]}")
        sys.exit(1)
    try:
        return resp.json()
    except ValueError:
        _stderr("error: non-JSON response from server")
        sys.exit(1)


def main() -> None:
    ap = argparse.ArgumentParser(
        description="Fill the Related Artists similarity graph for the whole "
                    "library by looping POST /import/similar-backfill.",
    )
    ap.add_argument("--batch", type=int, default=200, metavar="N",
                    help="artists processed per server call (default 200)")
    ap.add_argument("--ttl-days", type=int, default=None, metavar="D",
                    help="override staleness window; 0 re-fetches everything "
                         "(default: use the SEEKR_SIMILAR_TTL_DAYS setting)")
    ap.add_argument("--once", action="store_true",
                    help="run a single batch and stop (default loops to 0)")
    ap.add_argument("--sleep", type=float, default=0.0, metavar="S",
                    help="seconds to pause between batches (default 0)")
    args = ap.parse_args()

    if args.batch < 1:
        _stderr("error: --batch must be >= 1")
        sys.exit(2)

    base_url = os.environ.get("SEEKR_URL", "http://localhost:8000").rstrip("/")
    api_key = os.environ.get("SEEKR_API_KEY", "")
    s = _session(api_key)

    total_processed = 0
    total_stored = 0
    after_id = 0
    try:
        while True:
            result = _run_batch(
                s, base_url, args.batch, args.ttl_days, after_id,
            )
            processed = int(result.get("processed", 0))
            stored = int(result.get("stored", 0))
            remaining = int(result.get("remaining", 0))
            total_processed += processed
            total_stored += stored
            _stderr(f"batch: processed {processed}, stored {stored} edges; "
                    f"{remaining} artists remaining "
                    f"(cumulative processed {total_processed})")
            if args.once:
                break
            if processed == 0:
                # The cursor is exhausted (every artist past after_id was
                # fresh) — or, if nothing was processed at all, the server's
                # SEEKR_BUILD_SIMILAR_GRAPH gate is off.
                if total_processed == 0:
                    _stderr("no artists processed — stopping "
                            "(is SEEKR_BUILD_SIMILAR_GRAPH enabled?)")
                break
            if remaining <= 0:
                break
            # Advance the resume cursor so the next batch starts past this
            # one — required for --ttl-days 0, where a just-refetched artist
            # still counts as stale and would otherwise be re-selected.
            last_id = result.get("last_id")
            if last_id is not None:
                after_id = int(last_id)
            if args.sleep > 0:
                time.sleep(args.sleep)
    finally:
        s.close()

    print(f"\n=== done ===\n  artists processed: {total_processed}\n"
          f"  edges stored:      {total_stored}")


if __name__ == "__main__":
    main()
