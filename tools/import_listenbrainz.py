"""
import_listenbrainz.py — one-off: load ListenBrainz's sitewide top albums into
Seekr as *wanted*.

ListenBrainz publishes a "top albums" chart of the most-scrobbled release-groups
(https://listenbrainz.org/statistics/top-albums/?range=all_time). Its API exposes
the same data — crucially, each entry carries MusicBrainz IDs (the artist MBID and
the release-group MBID), so we resolve everything by MBID for an exact match rather
than fuzzy title matching.

Seekr is artist-anchored: albums only enter the DB via a source-driven discography
sync. So for each artist we add+sync once (which creates its album rows from
MusicBrainz), then flip *only* the specific listed release-groups to wanted.

This talks to a *running* Seekr server over its HTTP API — the server stays the
sole DB writer and owns MB resolution/sync. It never imports db.py/sync.py.

Usage:

    # dry run (default): fetch + group + print, no writes
    python -m tools.import_listenbrainz --limit 5

    # validate the resolve->want flow on a small batch, write a report
    python -m tools.import_listenbrainz --limit 25 --apply --report lb.json

    # the full one-off, resumable via a checkpoint file
    python -m tools.import_listenbrainz --limit 1000 --apply \
        --report lb.json --checkpoint lb.ckpt

Config (env), same as the `seekr` host CLI:
    SEEKR_URL       API base URL (default http://localhost:8000)
    SEEKR_API_KEY   sent as the X-API-Key header

The chart's artist MBID is ListenBrainz's own name->id mapping, so each add
asks the server for its namesake check: where Seekr already holds an artist of
that name and MusicBrainz does not prove the MBID is it, nothing is added and
the album is reported as `namesake_refused` with who the MBID really is (e.g.
"$uicideboy$ (parody?)"). Those are not checkpointed, so an artist you add by
hand is picked up on a re-run.

Dry run is the default and touches nothing. The script is idempotent: re-running
re-uses existing artists (POST /artists 409) and re-flips already-wanted albums
harmlessly, so it can be safely resumed. Per-artist discography sync is slow —
watch server-side progress with `docker logs -f seekr`.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from typing import Any, Optional

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

# Artist/album names are full Unicode; a legacy Windows console (cp1252) would
# otherwise raise UnicodeEncodeError on the first non-ASCII name. Degrade to
# replacement chars instead of crashing.
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
    except (AttributeError, ValueError):
        pass

LB_ENDPOINT = "https://api.listenbrainz.org/1/stats/sitewide/release-groups"
LB_PAGE_SIZE = 100
LB_PAGE_SLEEP = 0.2
USER_AGENT = "seekr-listenbrainz-import/1.0 (+https://github.com/seekr)"

# Outcome tags recorded per album in the report.
OUT_WANTED = "wanted"
OUT_ALREADY_WANTED = "already_wanted"
OUT_ALREADY_OWNED = "already_owned"
OUT_NOT_RESOLVED = "album_not_resolved"
OUT_ADD_FAILED = "add_failed"
OUT_WANT_FAILED = "want_failed"
OUT_SKIPPED_NO_MBID = "skipped_no_mbid"
# The chart's artist MBID is ListenBrainz's own name->id mapping, and for a
# shared name it can point at an obscure namesake of an artist Seekr already
# holds -- "$uicideboy$" charted a bootleg credited to MusicBrainz's "parody?"
# entity. The server's namesake check refused it; nothing was added or wanted.
OUT_NAMESAKE_REFUSED = "namesake_refused"


def _stderr(msg: str) -> None:
    print(msg, file=sys.stderr)


# ---------------------------------------------------------------------------
# ListenBrainz fetch
# ---------------------------------------------------------------------------

def _lb_session() -> requests.Session:
    s = requests.Session()
    retry = Retry(
        total=5, connect=5, read=5,
        backoff_factor=0.5,
        status_forcelist=(429, 500, 502, 503, 504),
        allowed_methods=frozenset(["GET"]),
        respect_retry_after_header=True,
        raise_on_status=False,
    )
    adapter = HTTPAdapter(max_retries=retry)
    s.mount("https://", adapter)
    s.headers.update({"Accept": "application/json", "User-Agent": USER_AGENT})
    return s


def fetch_top_release_groups(limit: int, range_: str) -> list[dict]:
    """Return up to `limit` release-group entries, most-scrobbled first."""
    s = _lb_session()
    out: list[dict] = []
    try:
        offset = 0
        while len(out) < limit:
            count = min(LB_PAGE_SIZE, limit - offset)
            resp = s.get(
                LB_ENDPOINT,
                params={"range": range_, "count": count, "offset": offset},
                timeout=(10, 30),
            )
            if resp.status_code >= 400:
                _stderr(f"error: ListenBrainz GET {offset=} -> {resp.status_code}: "
                        f"{resp.text[:200]}")
                sys.exit(1)
            payload = resp.json().get("payload", {})
            page = payload.get("release_groups", []) or []
            if not page:
                break  # reached the end of the chart earlier than `limit`
            out.extend(page)
            offset += len(page)
            if len(page) < count:
                break
            time.sleep(LB_PAGE_SLEEP)
    finally:
        s.close()
    return out[:limit]


# ---------------------------------------------------------------------------
# Seekr API client (typed-failure wrapper, mirrors seekr:SeekrClient)
# ---------------------------------------------------------------------------

class RequestFailed:
    """Sentinel for HTTP failures. Falsey; carries status + parsed body
    (the 409 from POST /artists nests the existing artist_id)."""
    __slots__ = ("status_code", "detail", "body")

    def __init__(self, status_code: int = 0, detail: str = "", body: Optional[dict] = None):
        self.status_code = status_code
        self.detail = detail
        self.body = body or {}

    def __bool__(self) -> bool:
        return False


def failed(result: Any) -> bool:
    return isinstance(result, RequestFailed)


class SeekrClient:
    """Retrying, never-raises HTTP client for the Seekr API. POST is not
    auto-retried — POST /artists triggers a heavy discography sync."""

    def __init__(self, base_url: str, api_key: str = "", timeout: tuple[int, int] | int = 900):
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.session = requests.Session()
        retry = Retry(
            total=5, connect=5, read=5,
            backoff_factor=0.5,
            status_forcelist=(429, 500, 502, 503, 504),
            allowed_methods=frozenset(["GET", "DELETE"]),
            raise_on_status=False,
        )
        adapter = HTTPAdapter(max_retries=retry, pool_connections=8, pool_maxsize=8)
        self.session.mount("http://", adapter)
        self.session.mount("https://", adapter)
        self.session.headers.update({"Accept": "application/json", "User-Agent": USER_AGENT})
        if api_key:
            self.session.headers["X-API-Key"] = api_key

    def close(self) -> None:
        self.session.close()

    def _request(self, method: str, path: str, **kwargs) -> Any:
        url = f"{self.base_url}{path}"
        timeout = kwargs.pop("timeout", self.timeout)
        try:
            resp = self.session.request(method, url, timeout=timeout, **kwargs)
        except requests.RequestException as exc:
            return RequestFailed(status_code=0, detail=str(exc))
        if resp.status_code >= 400:
            parsed: Optional[dict] = None
            detail = ""
            try:
                parsed = resp.json()
                detail = parsed.get("detail", "") if isinstance(parsed, dict) else resp.text[:200]
            except Exception:
                detail = resp.text[:200]
            return RequestFailed(resp.status_code, str(detail), parsed if isinstance(parsed, dict) else None)
        if resp.status_code == 204:
            return {}
        try:
            return resp.json()
        except ValueError:
            return RequestFailed(resp.status_code, "non-JSON response")

    def get(self, path: str, **params) -> Any:
        return self._request("GET", path, params=params or None, timeout=(10, 60))

    def post(self, path: str, payload: Optional[dict] = None, *, timeout=None) -> Any:
        return self._request("POST", path, json=payload, timeout=timeout or self.timeout)


# ---------------------------------------------------------------------------
# Grouping
# ---------------------------------------------------------------------------

def group_by_artist(entries: list[dict]) -> tuple[list[dict], list[dict]]:
    """Group chart entries by their primary artist MBID (order-preserving).

    Returns (groups, skipped). Each group is
        {"artist_mbid", "artist_name", "albums": [entry, ...]}
    where every entry has a usable release_group_mbid. `skipped` collects
    entries missing an artist or release-group MBID.
    """
    groups: dict[str, dict] = {}
    order: list[str] = []
    skipped: list[dict] = []
    for e in entries:
        mbids = e.get("artist_mbids") or []
        rg = e.get("release_group_mbid")
        if not mbids or not rg:
            skipped.append(e)
            continue
        ambid = mbids[0]
        g = groups.get(ambid)
        if g is None:
            g = {"artist_mbid": ambid, "artist_name": e.get("artist_name", ""), "albums": []}
            groups[ambid] = g
            order.append(ambid)
        g["albums"].append(e)
    return [groups[a] for a in order], skipped


# ---------------------------------------------------------------------------
# Add + want
# ---------------------------------------------------------------------------

def _resolve_artist_id(client: SeekrClient,
                       group: dict) -> tuple[Optional[int], str, Optional[dict]]:
    """POST /artists for the group's artist; return (artist_id, note, refused).

    Handles the three success shapes: 200 ok / 200 exists (artist_id in body)
    and 409 cross-ref (artist_id nested under detail).

    `namesake_check` asks the server to treat the MBID as what it is -- the
    chart's guess, not an operator's choice. When Seekr already holds an
    artist of this name and MusicBrainz does not prove the MBID is it,
    nothing is added and `refused` carries the server's report (the MBID's
    MusicBrainz disambiguation and the rows already held). A 503 means
    MusicBrainz could not be asked; that is a failed add to retry, not a
    refusal."""
    payload = {
        "source": "musicbrainz",
        "source_artist_id": group["artist_mbid"],
        "mb_id": group["artist_mbid"],
        "name": group["artist_name"],
        "monitor_mode": "all",
        "want": "none",
        "namesake_check": True,
    }
    res = client.post("/artists", payload)
    if not failed(res):
        if res.get("status") == "namesake_refused":
            report = res.get("namesake") or {}
            return None, _namesake_note(group, report), report
        return res.get("artist_id"), res.get("status", "ok"), None
    if res.status_code == 409:
        # {"detail": {"detail": "...", "artist_id": N}}
        nested = res.body.get("detail") if isinstance(res.body, dict) else None
        if isinstance(nested, dict) and nested.get("artist_id"):
            return int(nested["artist_id"]), "exists(409)", None
    return (None,
            f"add failed ({res.status_code}): {res.detail or 'request failed'}",
            None)


def _namesake_note(group: dict, report: dict) -> str:
    """One line an operator can act on: who the chart's MBID really is, and
    which rows Seekr already holds under the name."""
    cand = (report.get("candidates") or [{}])[0]
    who = cand.get("name") or group["artist_name"]
    if cand.get("disambiguation"):
        who += f" ({cand['disambiguation']})"
    held = ", ".join(str(r.get("id")) for r in report.get("existing") or [])
    return (f"not added: the chart's MBID {group['artist_mbid']} is "
            f"MusicBrainz's {who}, not the {group['artist_name']!r} Seekr "
            f"already holds (artist {held or '?'}); add it by hand if it is "
            f"the one you want")


def _want_album(client: SeekrClient, albums: list[dict], rg_mbid: str) -> tuple[str, Optional[int], str]:
    """Find the album with this release-group MBID and flip it wanted.

    Returns (outcome, album_id, note)."""
    match = next((a for a in albums if a.get("mb_release_group_id") == rg_mbid), None)
    if match is None:
        return OUT_NOT_RESOLVED, None, "no album with this release_group_mbid after sync"
    aid = match["id"]
    if match.get("owned"):
        return OUT_ALREADY_OWNED, aid, "already owned"
    if match.get("wanted"):
        return OUT_ALREADY_WANTED, aid, "already wanted"
    res = client.post(f"/albums/{aid}/wanted", None, timeout=(10, 60))
    if failed(res):
        return OUT_WANT_FAILED, aid, f"POST wanted failed ({res.status_code}): {res.detail}"
    return OUT_WANTED, aid, ""


# ---------------------------------------------------------------------------
# Checkpoint
# ---------------------------------------------------------------------------

def _load_checkpoint(path: Optional[str]) -> set[str]:
    if not path or not os.path.exists(path):
        return set()
    try:
        with open(path, encoding="utf-8") as fh:
            return set(json.load(fh))
    except Exception as exc:
        _stderr(f"warning: could not read checkpoint {path}: {exc}")
        return set()


def _save_checkpoint(path: Optional[str], done: set[str]) -> None:
    if not path:
        return
    try:
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(sorted(done), fh)
    except Exception as exc:
        _stderr(f"warning: could not write checkpoint {path}: {exc}")


# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------

def main() -> None:
    ap = argparse.ArgumentParser(
        description="Import ListenBrainz sitewide top albums into Seekr as "
                    "wanted (via the HTTP API). Dry run by default.",
    )
    ap.add_argument("--limit", type=int, default=25, metavar="N",
                    help="how many top albums to import (default 25; the full chart is 1000)")
    ap.add_argument("--range", dest="range_", default="all_time", metavar="RANGE",
                    help="ListenBrainz stats range (default all_time)")
    ap.add_argument("--apply", action="store_true",
                    help="perform the add/want writes (default is a dry run)")
    ap.add_argument("--report", metavar="PATH",
                    help="write a JSON report of per-album outcomes")
    ap.add_argument("--checkpoint", metavar="PATH",
                    help="record completed artist MBIDs so a re-run resumes (implies --apply use)")
    args = ap.parse_args()

    if args.limit < 1:
        _stderr("error: --limit must be >= 1")
        sys.exit(2)

    base_url = os.environ.get("SEEKR_URL", "http://localhost:8000")
    api_key = os.environ.get("SEEKR_API_KEY", "")

    _stderr(f"fetching top {args.limit} release-groups from ListenBrainz ({args.range_})...")
    entries = fetch_top_release_groups(args.limit, args.range_)
    groups, skipped = group_by_artist(entries)
    _stderr(f"got {len(entries)} albums across {len(groups)} unique artists; "
            f"{len(skipped)} skipped (missing MBIDs)")

    # ---- dry run: print and stop -----------------------------------------
    if not args.apply:
        for i, e in enumerate(entries, 1):
            ambids = e.get("artist_mbids") or []
            print(f"{i:4d}. {e.get('artist_name','?')} — {e.get('release_group_name','?')}  "
                  f"[listens={e.get('listen_count','?')}] "
                  f"artist={ambids[0] if ambids else '-'} rg={e.get('release_group_mbid') or '-'}")
        print(f"\n(dry run) {len(entries)} albums, {len(groups)} artists, "
              f"{len(skipped)} skipped. Re-run with --apply to write.")
        return

    # ---- apply -----------------------------------------------------------
    client = SeekrClient(base_url, api_key=api_key)
    done = _load_checkpoint(args.checkpoint)
    report: list[dict] = []
    tally: dict[str, int] = {}

    def record(entry: dict, outcome: str, album_id: Optional[int], note: str) -> None:
        ambids = entry.get("artist_mbids") or []
        report.append({
            "artist_name": entry.get("artist_name"),
            "album_name": entry.get("release_group_name"),
            "artist_mbid": ambids[0] if ambids else None,
            "release_group_mbid": entry.get("release_group_mbid"),
            "listen_count": entry.get("listen_count"),
            "album_id": album_id,
            "outcome": outcome,
            "note": note,
        })
        tally[outcome] = tally.get(outcome, 0) + 1

    for e in skipped:
        record(e, OUT_SKIPPED_NO_MBID, None, "missing artist_mbid or release_group_mbid")

    try:
        for gi, g in enumerate(groups, 1):
            ambid = g["artist_mbid"]
            prefix = f"[{gi}/{len(groups)}] {g['artist_name']}"
            if ambid in done:
                _stderr(f"{prefix}: already in checkpoint, skipping")
                continue

            artist_id, note, refused = _resolve_artist_id(client, g)
            if refused is not None:
                # Not checkpointed: if the operator adds this artist by hand,
                # a row then holds the MBID, the check steps aside, and a
                # re-run picks the albums up. Re-asking costs one MB call.
                _stderr(f"{prefix}: {note}")
                for e in g["albums"]:
                    record(e, OUT_NAMESAKE_REFUSED, None, note)
                continue
            if artist_id is None:
                _stderr(f"{prefix}: {note}")
                for e in g["albums"]:
                    record(e, OUT_ADD_FAILED, None, note)
                continue

            albums_res = client.get(f"/artists/{artist_id}/albums")
            if failed(albums_res):
                # Don't checkpoint: recording these against an empty album
                # list would tag every entry album_not_resolved and a resumed
                # run would skip the artist forever. Leave it out of `done`
                # so the next run retries the listing.
                _stderr(f"{prefix}: could not list albums "
                        f"({albums_res.status_code}); will retry on re-run")
                for e in g["albums"]:
                    record(e, OUT_WANT_FAILED, None,
                           f"album listing failed ({albums_res.status_code})")
                continue
            albums = albums_res

            wanted_here = 0
            for e in g["albums"]:
                outcome, aid, n = _want_album(client, albums, e["release_group_mbid"])
                record(e, outcome, aid, n)
                if outcome == OUT_WANTED:
                    wanted_here += 1
            _stderr(f"{prefix}: artist_id={artist_id} ({note}); wanted {wanted_here}/"
                    f"{len(g['albums'])}")

            done.add(ambid)
            _save_checkpoint(args.checkpoint, done)
    finally:
        client.close()
        if args.report:
            try:
                with open(args.report, "w", encoding="utf-8") as fh:
                    json.dump(report, fh, indent=2, ensure_ascii=False)
                _stderr(f"wrote report: {args.report}")
            except Exception as exc:
                _stderr(f"warning: could not write report {args.report}: {exc}")

    # summary
    print("\n=== summary ===")
    for k in (OUT_WANTED, OUT_ALREADY_WANTED, OUT_ALREADY_OWNED, OUT_NOT_RESOLVED,
              OUT_WANT_FAILED, OUT_ADD_FAILED, OUT_NAMESAKE_REFUSED,
              OUT_SKIPPED_NO_MBID):
        if tally.get(k):
            print(f"  {k:20s} {tally[k]}")
    total = sum(tally.values())
    print(f"  {'total':20s} {total}")


if __name__ == "__main__":
    main()
