"""
diagnose_sync.py - realistic proxy test that reproduces a Seekr sync.

A plain `curl`/GET through the proxy is a poor proxy test: it opens one
short-lived connection to one host and pulls a tiny body. A real sync stresses
the proxy in four ways a single GET never does, and any one of them is enough
to make Seekr fail where a GET succeeds:

  1. PERSISTENT connections reused across many SEQUENTIAL requests. Each source
     paginates (100 items/page) and then fetches tracks on the SAME pinned
     connection. A proxy that silently drops or rotates a kept-alive connection
     mid-sequence breaks here but not on a one-shot GET.
  2. CONCURRENT lanes - one persistent connection per exit IP, all live at once
     (lane_count = PROXY_IP_COUNT). A proxy that can serve one connection but
     wedges under N simultaneous CONNECT tunnels breaks here.
  3. LARGE JSON bodies - a release page or tracklist is kilobytes, not an IP
     echo. Proxies with small response buffers or chunked-transfer bugs choke
     on these.
  4. THREE distinct TLS hosts - api.discogs.com, musicbrainz.org,
     api.deezer.com - each a fresh SNI/handshake. A proxy that mishandles one
     host's TLS fails only that source.

This script drives the REAL source clients (sources/, the same code the app
runs) against live, well-known artists through the configured proxy, so the
request shapes, headers, auth, keep-alive policy, rate limiter, urllib3 retry
budget, and the 429 Retry-After re-GET are all EXACTLY what a sync does. It
needs no database - only network + the proxy.

Subcommands:

  discogs | musicbrainz | deezer
      Exercise ONE source end-to-end for one artist: resolve by name ->
      paginate the full discography -> fetch tracks for the first K albums.
      Sequential, so per-source connection reuse (stickiness) and request
      counts are reported cleanly. Use this to isolate which host the proxy
      breaks on.

  sync
      The full thing: several artists across all three sources, run
      CONCURRENTLY the way `sync_all_artists` does (a worker pool sized to
      PROXY_IP_COUNT / MAX_WORKERS). This is the accurate end-to-end proxy
      test - it reproduces simultaneous lanes plus sticky pagination at once.

  retry
      Deliberately drive the retry paths THROUGH the proxy against an httpbin-
      style host: a 503 (urllib3 status retries + backoff), a forced read
      timeout (urllib3 read retries), and optionally a 429 (the app-level
      Retry-After sleep + re-GET on the same lane). Confirms the proxy passes
      RETRIED requests through cleanly rather than mangling them - a common
      reason a sync fails intermittently while a single GET looks fine.

  all
      discogs + musicbrainz + deezer + sync.

Config is read from the environment EXACTLY like the app (PROXY_URL,
RATE_LIMIT_PROFILE, PROXY_IP_COUNT, *_TOKEN, *_USER_AGENT, HTTP_*_TIMEOUT,
MAX_WORKERS). Pass --env-file to load a .env first so you can point this at
your production config. --proxy overrides PROXY_URL.
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from typing import Optional
from urllib.parse import urlsplit

# This script lives in diagnostics/ but imports seekr's source clients from
# the repo root. Put that root (this file's parent directory) on sys.path so
# the imports resolve when launched directly from any working directory. The
# sibling `diagnose_proxy` import below resolves via the script's own dir,
# which Python already places on sys.path[0].
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# Real app code - the whole point is to test what the app actually does.
from sources import BaseClient, RateLimiter
from sources.discogs import DiscogsError
from sources.musicbrainz import MusicBrainzError

# Reuse the proxy diagnostic's physical-connection counter and cred masker so
# the two tools stay consistent. Package import first (seekr-diag dispatch);
# bare-module fallback for direct `python diagnostics/diagnose_sync.py` runs,
# where the script's own dir is sys.path[0].
try:
    from diagnostics.diagnose_proxy import _ConnTracker, _mask_proxy
except ImportError:
    from diagnose_proxy import _ConnTracker, _mask_proxy

# Default test artists: large, well-known discographies that exist on all three
# sources, so pagination actually spans multiple pages (real stickiness stress).
DEFAULT_ARTISTS = ["Radiohead", "Daft Punk", "Miles Davis"]
DEFAULT_TRACK_ALBUMS = 3  # how many albums per source to pull tracks for

# Map an API host to its source name, for per-source request attribution under
# concurrency (where the connection counter can't attribute by source).
_HOST_SOURCE = {
    "api.discogs.com": "discogs",
    "musicbrainz.org": "musicbrainz",
    "api.deezer.com": "deezer",
}


# ---------------------------------------------------------------------------
# Trackers
# ---------------------------------------------------------------------------


_CONN = _ConnTracker()  # physical TCP/TLS connection opens (incl. CONNECT tunnels)


class RequestTracker:
    """Counts every HTTP request the clients make, WITHOUT touching project code.

    get_json is the single chokepoint all three sources route through. We wrap
    it on each throwaway CLIENT INSTANCE the test creates (an instance attribute
    that shadows the class method only for that object) rather than patching the
    BaseClient class - the real solution is left exactly as-is. Captures total
    requests, per-host requests, and how many returned None (a swallowed failure
    - timeout / HTTP>=400 / non-JSON). Per-host counts stay reliable even when
    lanes run in parallel, unlike physical-connection counts."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.requests = 0
        self.failures = 0  # get_json returned None
        self.per_host: dict[str, list[int]] = {}  # host -> [requests, failures]

    def _record(self, host: str, result: object) -> None:
        with self._lock:
            self.requests += 1
            bucket = self.per_host.setdefault(host, [0, 0])
            bucket[0] += 1
            if result is None:
                self.failures += 1
                bucket[1] += 1

    def wrap(self, client: BaseClient) -> None:
        """Shadow this one instance's get_json with a counting closure. The
        original BOUND method is captured, so the real method still runs; only
        this object's attribute lookup is affected, never the class."""
        orig = client.get_json  # bound method on this instance
        tracker = self

        def counted(url, *args, **kwargs):  # noqa: ANN001
            result = orig(url, *args, **kwargs)
            tracker._record(urlsplit(url).hostname or "?", result)
            return result

        client.get_json = counted  # instance attribute, shadows the class method

    def wrap_registry(self, reg) -> None:  # noqa: ANN001
        for client in (reg.discogs, reg.musicbrainz, reg.deezer):
            self.wrap(client)

    def reset(self) -> None:
        with self._lock:
            self.requests = 0
            self.failures = 0
            self.per_host.clear()


_REQ = RequestTracker()


class LogCapture(logging.Handler):
    """Buckets the WARNING/retry log lines the HTTP layer emits, so the retry
    and failure behaviour that get_json hides (it logs then returns None) is
    visible in the summary.

    Sources are:
      - the `sources` logger (app): 429 sleeps, timeouts, HTTP>=400, non-JSON.
      - `urllib3.connectionpool`: "Retrying (...)" on broken connections
        (WARNING) and status-forcelist retries ("Retry: ", DEBUG)."""

    def __init__(self) -> None:
        super().__init__(level=logging.DEBUG)
        self._lock = threading.Lock()
        self.retries = 0          # urllib3 retried a request
        self.rate_limited = 0     # app hit a 429
        self.timeouts = 0         # connect/read timeout
        self.http_errors = 0      # HTTP >= 400 (non-429)
        self.non_json = 0         # 200 but unparseable body
        self.samples: list[str] = []  # a few representative lines

    def emit(self, record: logging.LogRecord) -> None:
        try:
            msg = record.getMessage().lower()
        except Exception:  # noqa: BLE001
            return
        with self._lock:
            hit = True
            if "retrying (" in msg or msg.startswith("retry:"):
                self.retries += 1
            elif "rate limited on" in msg:
                self.rate_limited += 1
            elif "timeout" in msg:
                self.timeouts += 1
            elif "returned non-json" in msg:
                self.non_json += 1
            elif "-> " in msg and "get " in msg:  # "GET <url> -> 503: ..."
                self.http_errors += 1
            else:
                hit = False
            if hit and len(self.samples) < 12:
                self.samples.append(record.getMessage())

    def install(self) -> None:
        for name in ("sources", "urllib3.connectionpool"):
            lg = logging.getLogger(name)
            lg.addHandler(self)
            # Drop the level so DEBUG status-retry lines reach us; the handler
            # filters to only the lines we care about.
            if lg.level == logging.NOTSET or lg.level > logging.DEBUG:
                lg.setLevel(logging.DEBUG)
        # Stop these from also propagating to a noisy root handler if one is set
        # up later; we are the consumer.
        logging.getLogger("urllib3.connectionpool").propagate = False

    def reset(self) -> None:
        with self._lock:
            self.retries = self.rate_limited = self.timeouts = 0
            self.http_errors = self.non_json = 0
            self.samples.clear()


_LOG = LogCapture()


def _reset_all() -> None:
    """Zero the trackers so each command reports its own section's numbers."""
    _CONN.reset()
    _REQ.reset()
    _LOG.reset()


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------


def _load_env_file(path: str) -> int:
    """Minimal .env loader (no dependency). Existing env vars win, so an
    explicit --proxy / shell export is not clobbered. Returns vars loaded."""
    loaded = 0
    try:
        with open(path, "r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, _, val = line.partition("=")
                key, val = key.strip(), val.strip().strip('"').strip("'")
                if key and key not in os.environ:
                    os.environ[key] = val
                    loaded += 1
    except OSError as exc:
        print(f"error: cannot read --env-file {path!r}: {exc}", file=sys.stderr)
        sys.exit(2)
    return loaded


@dataclass(slots=True)
class Config:
    proxy: Optional[str]
    profile: str
    ip_count: int
    workers: int


def _resolve_config(args: argparse.Namespace) -> Config:
    if getattr(args, "env_file", None):
        n = _load_env_file(args.env_file)
        print(f"loaded {n} var(s) from {args.env_file}")
    if getattr(args, "proxy", None):
        os.environ["PROXY_URL"] = args.proxy

    proxy = os.environ.get("PROXY_URL") or None

    def _int(name: str, default: int) -> int:
        raw = os.environ.get(name, "").strip()
        try:
            return max(1, int(raw)) if raw else default
        except ValueError:
            return default

    ip_count = _int("PROXY_IP_COUNT", 1)
    profile = os.environ.get("RATE_LIMIT_PROFILE", "default")
    workers = _int("MAX_WORKERS", ip_count if profile == "proxy" else 4)
    return Config(proxy=proxy, profile=profile, ip_count=ip_count, workers=workers)


def _banner(title: str, cfg: Config) -> None:
    print("=" * 72)
    print(title)
    print(f"  proxy        = {_mask_proxy(cfg.proxy) if cfg.proxy else '(none - DIRECT)'}")
    print(f"  profile      = {cfg.profile}")
    print(f"  proxy IPs    = {cfg.ip_count}  (= lanes per source in 'proxy' mode)")
    print(f"  sync workers = {cfg.workers}")
    have = [
        s for s, tok in (
            ("discogs", os.environ.get("DISCOGS_TOKEN")),
            ("musicbrainz", os.environ.get("MB_TOKEN")),
            ("deezer", os.environ.get("DEEZER_TOKEN")),
        ) if tok
    ]
    print(f"  tokens set   = {', '.join(have) or '(none - discogs may 401/throttle hard)'}")
    if cfg.profile == "proxy" and not cfg.proxy:
        print("  WARNING: profile=proxy but no proxy set - clients fall back to 1 lane.")
    print("=" * 72)


def _build_registry():
    """Construct the exact SourceRegistry the app builds from the environment.

    Imported lazily so `--env-file` can populate os.environ before sync.py
    reads it at import time (it computes DEFAULT_PARALLEL_ARTISTS on import)."""
    from sync import build_sources_from_env
    return build_sources_from_env()


# ---------------------------------------------------------------------------
# Per-source workloads (drive the real client methods)
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class Result:
    source: str
    artist: str
    resolved: Optional[str] = None
    albums: int = 0
    tracks_fetched: int = 0
    track_attempts: int = 0
    error: Optional[str] = None
    elapsed: float = 0.0


def _exercise_discogs(reg, artist: str, k: int) -> Result:
    r = Result(source="discogs", artist=artist)
    t0 = time.monotonic()
    try:
        hits = reg.discogs.search_artists(artist, per_page=5)
        if not hits:
            r.error = "artist not found via search"
            return r
        aid = hits[0]["discogs_id"]
        r.resolved = str(aid)
        masters: list[int] = []
        for album, master_id in reg.discogs.list_albums(aid):
            r.albums += 1
            if master_id:
                masters.append(master_id)
        for mid in masters[:k]:
            r.track_attempts += 1
            if reg.discogs.fetch_tracks(mid):
                r.tracks_fetched += 1
    except DiscogsError as exc:
        r.error = f"transport failure mid-pagination: {exc}"
    except Exception as exc:  # noqa: BLE001
        r.error = f"{type(exc).__name__}: {exc}"
    r.elapsed = time.monotonic() - t0
    return r


def _exercise_musicbrainz(reg, artist: str, k: int) -> Result:
    r = Result(source="musicbrainz", artist=artist)
    t0 = time.monotonic()
    try:
        mbid = reg.musicbrainz.resolve_artist(artist)
        if not mbid:
            r.error = "artist not resolved"
            return r
        r.resolved = mbid
        rgids: list[str] = []
        for album in reg.musicbrainz.list_albums(mbid):
            r.albums += 1
            if album.source_album_id:
                rgids.append(album.source_album_id)
        for rg in rgids[:k]:
            r.track_attempts += 1
            # Note: each MB track fetch is TWO requests (release-group ->
            # release), both on the same lane - extra sticky-reuse stress.
            if reg.musicbrainz.fetch_tracks(rg):
                r.tracks_fetched += 1
    except MusicBrainzError as exc:
        r.error = f"transport failure mid-pagination: {exc}"
    except Exception as exc:  # noqa: BLE001
        r.error = f"{type(exc).__name__}: {exc}"
    r.elapsed = time.monotonic() - t0
    return r


def _exercise_deezer(reg, artist: str, k: int) -> Result:
    r = Result(source="deezer", artist=artist)
    t0 = time.monotonic()
    try:
        did = reg.deezer.resolve_artist(artist)
        if not did:
            r.error = "artist not resolved"
            return r
        r.resolved = str(did)
        album_ids: list[int] = []
        for album, album_id in reg.deezer.list_albums_with_catalog(did):
            r.albums += 1
            if album_id:
                album_ids.append(album_id)
        for aid in album_ids[:k]:
            r.track_attempts += 1
            if reg.deezer.fetch_tracks(aid):
                r.tracks_fetched += 1
    except Exception as exc:  # noqa: BLE001
        r.error = f"{type(exc).__name__}: {exc}"
    r.elapsed = time.monotonic() - t0
    return r


_EXERCISE = {
    "discogs": _exercise_discogs,
    "musicbrainz": _exercise_musicbrainz,
    "deezer": _exercise_deezer,
}


def _print_result(r: Result, *, conns: Optional[int] = None) -> None:
    status = "OK   " if r.error is None else "FAIL "
    line = (
        f"  [{status}] {r.source:<11} {r.artist:<14} "
        f"albums={r.albums:<4} tracks={r.tracks_fetched}/{r.track_attempts:<3} "
        f"{r.elapsed:6.1f}s"
    )
    if conns is not None:
        line += f"  conns={conns}"
    print(line)
    if r.resolved:
        print(f"            resolved id = {r.resolved}")
    if r.error:
        print(f"            ERROR: {r.error}")


# ---------------------------------------------------------------------------
# Single-source commands (sequential - clean per-source conn attribution)
# ---------------------------------------------------------------------------


def _run_single(source: str, args: argparse.Namespace) -> int:
    cfg = _resolve_config(args)
    _banner(f"{source}: full discography + {args.albums} track fetch(es)", cfg)
    _reset_all()
    reg = _build_registry()
    _REQ.wrap_registry(reg)
    try:
        r = _EXERCISE[source](reg, args.artist, args.albums)
        conns = _CONN.count
        reqs = _REQ.requests
        fails = _REQ.failures
    finally:
        reg.close()

    print()
    _print_result(r, conns=conns)
    print("\n  ---- HTTP ----")
    print(f"  requests issued:    {reqs}")
    print(f"  swallowed failures: {fails}  (get_json returned None)")
    print(f"  new connections:    {conns}")
    if reqs:
        print(f"  reuse ratio:        {reqs / max(1, conns):.1f} requests/connection")
    _print_log_summary()
    print("\n  ---- verdict ----")
    return _verdict_single(r, reqs, fails, conns)


def _verdict_single(r: Result, reqs: int, fails: int, conns: int) -> int:
    if r.error:
        print(f"  FAIL: {r.source} sync did not complete - {r.error}")
        print("        This is a request shape the proxy could not carry. Re-run the")
        print("        plain-GET test against THIS host to compare:")
        print(f"          {_HOST_HINT.get(r.source, '')}")
        return 1
    if fails:
        print(f"  WARN: {r.source} completed but {fails} request(s) were silently")
        print("        dropped (timeout / 5xx / non-JSON after retries). A sync would")
        print("        get a truncated discography here and refuse to stamp synced_at.")
        return 1
    if conns and reqs > conns + 1:
        print(f"  PASS: {reqs} requests rode {conns} connection(s) - the proxy held the")
        print("        kept-alive connection across the whole paginated sequence.")
    else:
        print(f"  PASS: {r.source} completed, but {reqs} requests opened {conns} "
              "connection(s) -")
        print("        little reuse. If proxy mode expects sticky connections, check")
        print("        whether the proxy is forcing a close per request (diagnose_proxy")
        print("        sticky).")
    return 0


_HOST_HINT = {
    "discogs": "python diagnose_proxy.py sticky --echo-url https://api.discogs.com/  (expect a JSON hello)",
    "musicbrainz": "python diagnose_proxy.py sticky --echo-url https://musicbrainz.org/ws/2/?fmt=json",
    # Deezer leaves by this host under DEEZER_DIRECT (the default), so a 403
    # here is THIS machine's IP, not a rotator lane -- check the route before
    # probing the proxy, or you will diagnose a path Deezer never took.
    "deezer": "check DEEZER_DIRECT, then (proxied only): python diagnose_proxy.py sticky --echo-url https://api.deezer.com/",
}


# ---------------------------------------------------------------------------
# sync: concurrent multi-artist, all sources - the real bulk-sync shape
# ---------------------------------------------------------------------------


def cmd_sync(args: argparse.Namespace) -> int:
    cfg = _resolve_config(args)
    artists = [a.strip() for a in args.artists.split(",") if a.strip()]
    _banner(
        f"sync: {len(artists)} artist(s) x 3 sources, {cfg.workers} concurrent workers",
        cfg,
    )
    print(f"  artists: {', '.join(artists)}")
    _reset_all()
    reg = _build_registry()
    _REQ.wrap_registry(reg)

    # Mirror sync_all_artists: each (artist) is a worker; within it the three
    # sources run in priority order, exactly like sync_artist. Running artists
    # concurrently puts multiple lanes live at once - the simultaneous-
    # connection stress a single GET never produces.
    def _work(artist: str) -> list[Result]:
        out = []
        for src in ("discogs", "musicbrainz", "deezer"):
            out.append(_EXERCISE[src](reg, artist, args.albums))
        return out

    t0 = time.monotonic()
    results: list[Result] = []
    try:
        with ThreadPoolExecutor(
            max_workers=cfg.workers, thread_name_prefix="syncprobe"
        ) as ex:
            futures = {ex.submit(_work, a): a for a in artists}
            for fut in as_completed(futures):
                results.extend(fut.result())
    finally:
        reg.close()
    elapsed = time.monotonic() - t0

    print()
    for r in sorted(results, key=lambda x: (x.artist, x.source)):
        _print_result(r)

    fails = [r for r in results if r.error]
    print("\n  ---- HTTP (aggregate) ----")
    print(f"  wall time:          {elapsed:.1f}s")
    print(f"  requests issued:    {_REQ.requests}")
    print(f"  swallowed failures: {_REQ.failures}")
    print(f"  connections opened: {_CONN.count}")
    print("  per host:")
    for host, (n, f) in sorted(_REQ.per_host.items()):
        src = _HOST_SOURCE.get(host, host)
        print(f"    {host:<22} {n:>4} req  {f:>3} failed   [{src}]")
    _print_log_summary()

    print("\n  ---- verdict ----")
    if fails:
        srcs = sorted({r.source for r in fails})
        print(f"  FAIL: {len(fails)} source-run(s) failed, on: {', '.join(srcs)}.")
        print("        The proxy cannot carry a real sync even though a plain GET")
        print("        succeeds. Most likely one of: it drops kept-alive connections")
        print("        mid-pagination, wedges under concurrent CONNECT tunnels, or")
        print("        mishandles a specific host's TLS / large bodies. Re-run the")
        print("        failing source on its own (e.g. `diagnose_sync.py musicbrainz`)")
        print("        to isolate it, then compare with `diagnose_proxy sticky` /")
        print("        `concurrent` against that host.")
        return 1
    if _REQ.failures:
        print(f"  WARN: all runs returned, but {_REQ.failures} individual request(s)")
        print("        were silently dropped after retries - under a full sync those")
        print("        become truncated discographies and re-synced artists.")
        return 1
    print(f"  PASS: {len(results)} source-runs across {len(artists)} artists completed")
    print(f"        cleanly through the proxy at {cfg.workers}-way concurrency.")
    print("        This is the workload a real sync produces - the proxy handles it.")
    return 0


# ---------------------------------------------------------------------------
# retry: drive the retry paths through the proxy
# ---------------------------------------------------------------------------


def _bare_client(cfg: Config, read_timeout: float) -> BaseClient:
    """A BaseClient wired like the app (same retry budget, same proxy, same
    lane pooling) but with a no-op rate limiter, for hitting a status/echo
    host directly."""
    lane_count = cfg.ip_count if (cfg.profile == "proxy" and cfg.proxy) else 1
    return BaseClient(
        user_agent=os.environ.get("USER_AGENT", "seekr-sync-diag/1.0"),
        rate_limiter_factory=lambda: RateLimiter(min_sleep=0.0, max_sleep=0.0),
        lane_count=lane_count,
        proxy_url=cfg.proxy,
        read_timeout=read_timeout,
    )


def cmd_retry(args: argparse.Namespace) -> int:
    cfg = _resolve_config(args)
    base = args.retry_base.rstrip("/")
    _reset_all()
    _banner(f"retry: exercising the retry paths through the proxy ({base})", cfg)
    print("  Uses the SAME urllib3 Retry budget the sources use:")
    print("  total=8, connect=5, read=3, backoff=0.5s, forcelist=500/502/503/504,")
    print("  GET-only, respect Retry-After. 429 is handled in get_json (sleep+re-GET).\n")

    rc = 0

    # --- 503: status-forcelist retries (urllib3 retries then app sees 503) ---
    print("  [1] 503 Service Unavailable -> expect urllib3 to retry w/ backoff,")
    print("      then a swallowed failure (None). Proves retried GETs traverse the proxy.")
    rc |= _retry_probe(cfg, f"{base}/status/503", read_timeout=15, expect_none=True)

    # --- forced read timeout: read retries ---
    print("\n  [2] read timeout (GET /delay/5 with a 2s read timeout) -> expect urllib3")
    print("      read retries, then a swallowed timeout. Proves the proxy doesn't wedge")
    print("      on slow/retried reads.")
    rc |= _retry_probe(cfg, f"{base}/delay/5", read_timeout=2, expect_none=True)

    # --- 429: app-level Retry-After re-GET (opt-in; can sleep up to 60s) ---
    if args.with_429:
        print("\n  [3] 429 Too Many Requests -> app sleeps Retry-After (or 60s) and")
        print("      re-GETs ON THE SAME LANE. Proves the sticky re-GET path works.")
        print("      (this can block up to ~60s if the host sends no Retry-After)")
        rc |= _retry_probe(cfg, f"{base}/status/429", read_timeout=15, expect_none=True)
    else:
        print("\n  [3] 429 path skipped (pass --with-429 to test it; it may sleep ~60s).")

    print("\n  ---- verdict ----")
    if rc == 0:
        print("  PASS: every retried request reached the upstream and came back as a")
        print("        clean HTTP status - the proxy carries retries without mangling")
        print("        them. If a real sync still fails, the issue is load/concurrency")
        print("        or a specific source host, not the retry machinery (run `sync`).")
    else:
        print("  FAIL: a retry probe died with a transport error (connect/SSL/reset)")
        print("        rather than a clean upstream status. The proxy itself breaks on")
        print("        retried requests - that surfaces in a sync as intermittent")
        print("        timeouts/SSL errors under load. See the lines above.")
    return rc


def _retry_probe(cfg: Config, url: str, *, read_timeout: float, expect_none: bool) -> int:
    client = _bare_client(cfg, read_timeout)
    before_retries = _LOG.retries
    t0 = time.monotonic()
    try:
        result = client.get_json(url)
        elapsed = time.monotonic() - t0
        retried = _LOG.retries - before_retries
        ok_shape = (result is None) if expect_none else (result is not None)
        verdict = "as expected" if ok_shape else "UNEXPECTED shape"
        print(f"      -> {elapsed:5.1f}s  urllib3 retries={retried}  "
              f"result={'None' if result is None else 'JSON'}  ({verdict})")
        # A clean upstream status (even an error) means the proxy carried it.
        # We only FAIL the probe on a hard transport error, surfaced via logs.
        return 0
    except Exception as exc:  # noqa: BLE001
        elapsed = time.monotonic() - t0
        print(f"      -> {elapsed:5.1f}s  TRANSPORT ERROR: {type(exc).__name__}: {exc}")
        return 1
    finally:
        client.close()


# ---------------------------------------------------------------------------
# all
# ---------------------------------------------------------------------------


def cmd_all(args: argparse.Namespace) -> int:
    rc = 0
    for src in ("discogs", "musicbrainz", "deezer"):
        single_args = argparse.Namespace(**vars(args))
        single_args.artist = args.artists.split(",")[0].strip()
        rc |= _run_single(src, single_args)
        print()
    rc |= cmd_sync(args)
    return rc


# ---------------------------------------------------------------------------
# shared output
# ---------------------------------------------------------------------------


def _print_log_summary() -> None:
    print("  ---- retry / failure log ----")
    print(f"  urllib3 retries:    {_LOG.retries}   (broken-connection / 5xx retries)")
    print(f"  429 rate-limited:   {_LOG.rate_limited}")
    print(f"  timeouts:           {_LOG.timeouts}")
    print(f"  HTTP >=400 (non-429):{_LOG.http_errors}")
    print(f"  non-JSON bodies:    {_LOG.non_json}")
    if _LOG.samples:
        print("  sample lines:")
        for line in _LOG.samples[:6]:
            print(f"    - {line}")


# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------


def _add_common(sp: argparse.ArgumentParser) -> None:
    sp.add_argument("--proxy", default=None, help="override PROXY_URL")
    sp.add_argument("--env-file", default=None, help="load a .env file first")


def main(argv: Optional[list[str]] = None) -> int:
    # Install diagnostic-only instrumentation. _CONN counts urllib3 physical
    # connection opens and _LOG captures retry/failure log lines - neither
    # touches the project's classes. Per-request counting is attached to the
    # throwaway client INSTANCES the commands build (RequestTracker.wrap),
    # never to BaseClient itself.
    _CONN.install()
    _LOG.install()

    p = argparse.ArgumentParser(
        description=__doc__.splitlines()[1] if __doc__ else "",
    )
    sub = p.add_subparsers(dest="cmd", required=True)

    for name in ("discogs", "musicbrainz", "deezer"):
        sp = sub.add_parser(name, help=f"exercise {name} end-to-end for one artist")
        _add_common(sp)
        sp.add_argument("--artist", default=DEFAULT_ARTISTS[0], help="artist name to resolve")
        sp.add_argument("-k", "--albums", type=int, default=DEFAULT_TRACK_ALBUMS,
                        help="albums to fetch tracks for (default 3)")

    ps = sub.add_parser("sync", help="concurrent multi-artist, all sources (the real shape)")
    _add_common(ps)
    ps.add_argument("--artists", default=",".join(DEFAULT_ARTISTS),
                    help="comma-separated artist names")
    ps.add_argument("-k", "--albums", type=int, default=DEFAULT_TRACK_ALBUMS,
                    help="albums per source to fetch tracks for")

    pr = sub.add_parser("retry", help="drive the retry paths through the proxy")
    _add_common(pr)
    pr.add_argument("--retry-base", default="https://httpbin.org",
                    help="httpbin-style status/delay host (default httpbin.org)")
    pr.add_argument("--with-429", action="store_true",
                    help="also test the 429 re-GET path (may sleep ~60s)")

    pa = sub.add_parser("all", help="discogs + musicbrainz + deezer + sync")
    _add_common(pa)
    pa.add_argument("--artists", default=",".join(DEFAULT_ARTISTS),
                    help="comma-separated artist names")
    pa.add_argument("-k", "--albums", type=int, default=DEFAULT_TRACK_ALBUMS)

    args = p.parse_args(argv)

    if args.cmd in ("discogs", "musicbrainz", "deezer"):
        return _run_single(args.cmd, args)
    return {"sync": cmd_sync, "retry": cmd_retry, "all": cmd_all}[args.cmd](args)


if __name__ == "__main__":
    raise SystemExit(main())
