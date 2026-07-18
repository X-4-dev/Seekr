"""
seekr-diag doctor — quick, role-flavored health sweep (server + agent).

Triage, not diagnosis: every probe is cheap (one request per external
service, stat-level filesystem checks, seconds total) and each finding names
the deep command to run next. Source pings go through the real source
clients — same rate limiter and proxy config as sync — so a doctor run can
never upset the proxy rate-limit math.
"""

from __future__ import annotations

import os
import shutil
import sqlite3
import sys
import urllib.request
from typing import Optional

from . import Registry, fail, ok, skip, sweep_main, warn

sys.path.insert(0, os.path.dirname(os.path.dirname(
    os.path.dirname(os.path.abspath(__file__)))))

REGISTRY = Registry()

_TIMEOUT = 5  # seconds; doctor must finish fast — no retries, no ladders

# Free space on the data volume below this is a warning (signature cache,
# DB growth, art cache all live there).
_DISK_WARN_BYTES = 1 * 1024 ** 3


# ---------------------------------------------------------------------------
# Seams (patched in tests; trivial wrappers in production)
# ---------------------------------------------------------------------------

def _http_get(url: str, headers: Optional[dict] = None,
              proxy: Optional[str] = None,
              timeout: int = _TIMEOUT) -> tuple[int, bytes]:
    """One GET, no retries. Returns (status, body). Raises on transport
    errors; HTTP error statuses are returned, not raised."""
    request = urllib.request.Request(url, headers=headers or {})
    if proxy:
        request.set_proxy(proxy.split("://", 1)[-1], "http")
        request.set_proxy(proxy.split("://", 1)[-1], "https")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()


def _build_registry():
    """The real SourceRegistry, built exactly as the server builds it."""
    import sync
    return sync.build_sources_from_env()


# ---------------------------------------------------------------------------
# Context
# ---------------------------------------------------------------------------

def build_ctx() -> dict:
    path = os.environ.get("SEEKR_DB_PATH") or "./seekr.db"
    conn = None
    if os.path.exists(path):
        try:
            conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        except sqlite3.Error:
            conn = None
    return {"db_path": path, "conn": conn}


def _music_root() -> Optional[str]:
    return (os.environ.get("SEEKR_MUSIC_ROOT")
            or os.environ.get("SEEKR_COLLECTION_ROOT") or None)


# ---------------------------------------------------------------------------
# Server checks
# ---------------------------------------------------------------------------

@REGISTRY.check("db-quick", roles=("server",))
def db_quick(ctx):
    conn = ctx.get("conn")
    if conn is None:
        return fail(f"database unavailable at {ctx['db_path']} — "
                    f"run seekr-diag db once it's back")
    artists = conn.execute("SELECT COUNT(*) FROM artists").fetchone()[0]
    albums = conn.execute("SELECT COUNT(*) FROM albums").fetchone()[0]
    return ok(f"database reachable: {artists} artists, {albums} albums "
              f"(deep sweep: seekr-diag db)")


@REGISTRY.check("config", roles=("server",))
def config(ctx):
    problems = []
    profile = os.environ.get("RATE_LIMIT_PROFILE", "").strip().lower()
    if profile == "proxy" and not os.environ.get("PROXY_URL"):
        problems.append("RATE_LIMIT_PROFILE=proxy but PROXY_URL is unset — "
                        "sources run single-lane at 1x throughput")
    if not os.environ.get("DISCOGS_TOKEN"):
        problems.append("DISCOGS_TOKEN unset — Discogs runs anonymously "
                        "at reduced rate limits")
    if problems:
        return warn(f"{len(problems)} configuration smell(s)",
                    details=problems)
    return ok("no configuration smells")


@REGISTRY.check("sources", roles=("server",))
def sources(ctx):
    """One cheap request per source through the real clients."""
    registry = _build_registry()
    pings = [
        ("discogs", lambda: registry.discogs.search_artists(
            "radiohead", per_page=1)),
        ("musicbrainz", lambda: registry.musicbrainz.search_artists(
            "radiohead", limit=1)),
        ("deezer", lambda: registry.deezer.search_artists(
            "radiohead", limit=1)),
        ("lastfm", lambda: registry.lastfm.similar_artists(
            "Radiohead", limit=1)),
        ("listenbrainz", lambda: registry.listenbrainz.top_artists_sitewide(
            limit=1)),
    ]
    down = []
    details = []
    try:
        for name, ping in pings:
            try:
                ping()
                details.append(f"{name}: ok")
            except Exception as exc:
                down.append(name)
                details.append(f"{name}: {type(exc).__name__}: {exc}")
    finally:
        registry.close()
    if not down:
        return ok(f"all {len(pings)} sources reachable", details=details)
    return warn(f"source(s) unreachable: {', '.join(down)} — "
                f"seekr-diag sync for the full battery", details=details)


@REGISTRY.check("proxy", roles=("server",))
def proxy(ctx):
    proxy_url = os.environ.get("PROXY_URL")
    if not proxy_url:
        return skip("PROXY_URL unset — no proxy in use")
    try:
        status, body = _http_get("https://api.ipify.org", proxy=proxy_url)
    except Exception as exc:
        return fail(f"proxy unreachable ({type(exc).__name__}: {exc}) — "
                    f"seekr-diag proxy for stickiness/rotation analysis")
    if status != 200:
        return fail(f"proxy echo returned HTTP {status} — "
                    f"seekr-diag proxy for the full battery")
    return ok(f"proxy answers; exit IP {body.decode(errors='replace')[:64]}")


@REGISTRY.check("art-cache", roles=("server",))
def art_cache_writable(ctx):
    import art_cache as art

    class _Shim:  # cache_dir_for only reads .path
        path = ctx["db_path"]

    root = art.cache_dir_for(_Shim)
    try:
        root.mkdir(parents=True, exist_ok=True)
        probe = root / ".diag-probe"
        probe.write_bytes(b"")
        probe.unlink()
    except OSError as exc:
        return warn(f"art cache dir {root} not writable ({exc}) — "
                    f"covers/artist images won't persist")
    return ok(f"art cache dir {root} writable")


@REGISTRY.check("collection", roles=("server",))
def collection(ctx):
    mode = (os.environ.get("SEEKR_COLLECTION_MODE") or "local").lower()
    if mode == "remote":
        url = os.environ.get("SEEKR_COLLECTION_URL")
        if not url:
            return fail("SEEKR_COLLECTION_MODE=remote but "
                        "SEEKR_COLLECTION_URL is unset")
        headers = {}
        key = os.environ.get("SEEKR_COLLECTION_KEY")
        if key:
            headers["X-API-Key"] = key
        try:
            status, _ = _http_get(url.rstrip("/") + "/health",
                                  headers=headers)
        except Exception as exc:
            return fail(f"collection agent unreachable at {url} "
                        f"({type(exc).__name__}: {exc}) — check the tailnet "
                        f"and the agent container")
        if status != 200:
            return fail(f"collection agent /health returned HTTP {status}")
        return ok(f"remote collection agent answers at {url}")
    root = _music_root()
    if root is None:
        return warn("local collection mode but no SEEKR_MUSIC_ROOT set — "
                    "downloads/scan have no library")
    if not os.path.isdir(root):
        return fail(f"SEEKR_MUSIC_ROOT {root} does not exist "
                    f"(unmounted volume?) — seekr-diag files once mounted")
    return ok(f"local collection at {root} "
              f"(deep sweep: seekr-diag files)")


# ---------------------------------------------------------------------------
# Agent checks
# ---------------------------------------------------------------------------

@REGISTRY.check("music-mount", roles=("agent",))
def music_mount(ctx):
    root = _music_root()
    if root is None:
        return fail("no collection root configured "
                    "(SEEKR_COLLECTION_ROOT unset)")
    if not os.path.isdir(root):
        return fail(f"collection root {root} does not exist — "
                    f"is the volume mounted?")
    try:
        entries = os.listdir(root)
    except OSError as exc:
        return fail(f"collection root {root} unreadable: {exc}")
    if not entries:
        return warn(f"collection root {root} is empty — wrong mount? "
                    f"(deep sweep: seekr-diag files)")
    return ok(f"{root} mounted, {len(entries)} top-level entries "
              f"(deep sweep: seekr-diag files)")


@REGISTRY.check("server-reach", roles=("agent",))
def server_reach(ctx):
    url = os.environ.get("SEEKR_URL")
    if not url:
        return warn("SEEKR_URL unset — the bundled seekr CLI (scan/sync) "
                    "has no server to talk to")
    base = url.rstrip("/")
    try:
        status, _ = _http_get(base + "/health")
    except Exception as exc:
        return fail(f"Seekr server unreachable at {url} "
                    f"({type(exc).__name__}: {exc})")
    if status != 200:
        return fail(f"Seekr /health returned HTTP {status}")
    key = os.environ.get("SEEKR_API_KEY", "")
    status, _ = _http_get(base + "/artists?limit=1",
                          headers={"X-API-Key": key})
    if status in (401, 403):
        return fail("Seekr reachable but the API key was rejected — "
                    "check SEEKR_API_KEY")
    return ok(f"Seekr server answers at {url}; API key accepted")


@REGISTRY.check("mutagen", roles=("agent",))
def mutagen_importable(ctx):
    try:
        import mutagen  # noqa: F401
    except ImportError:
        return warn("mutagen not importable — scan/resolution lose tag-based "
                    "identity (imprecise misrouted-vs-missing classification)")
    return ok("mutagen importable")


@REGISTRY.check("data-writable", roles=("agent",))
def data_writable(ctx):
    root = os.environ.get("XDG_CACHE_HOME") or "/data"
    probe = os.path.join(root, ".diag-probe")
    try:
        with open(probe, "wb"):
            pass
        os.remove(probe)
    except OSError as exc:
        return warn(f"{root} not writable ({exc}) — the incremental-scan "
                    f"signature cache won't survive restarts")
    return ok(f"{root} writable (incremental-scan cache persists)")


@REGISTRY.check("disk-space", roles=("agent",))
def disk_space(ctx):
    root = os.environ.get("XDG_CACHE_HOME") or "/data"
    target = root if os.path.exists(root) else "."
    usage = shutil.disk_usage(target)
    free_gb = usage.free / 1024 ** 3
    if usage.free < _DISK_WARN_BYTES:
        return warn(f"only {free_gb:.1f} GiB free on {target}")
    return ok(f"{free_gb:.1f} GiB free on {target}")


def main(argv: Optional[list[str]] = None) -> int:
    return sweep_main(REGISTRY, argv, prog="seekr-diag doctor",
                      description=__doc__, ctx_factory=build_ctx)


if __name__ == "__main__":
    raise SystemExit(main())
