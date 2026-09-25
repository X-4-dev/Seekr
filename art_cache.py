"""
art_cache.py - persistent disk cache for artwork images.

Images (artist pictures, album covers) live at source-CDN URLs that rot:
Discogs image links expire or get referer-throttled, Deezer reshuffles its
CDN, Cover Art Archive entries come and go. This cache downloads each image
once and serves it from disk forever after, so the UI never depends on a
third-party URL staying alive — and never leaks page views to source CDNs.

Layout: one directory of flat files keyed by SHA-256 of the source URL.
  <key>.<ext>   the image bytes; ext records the content type (jpg/png/...)
  <key>.miss    negative marker: the URL 404'd / errored / wasn't an image.
                Retried after NEGATIVE_TTL so a cover that later appears on
                the Cover Art Archive is eventually picked up.

Writes are atomic (tmp file + os.replace), so concurrent fetches of the
same URL are harmless — both download, one wins the rename, the bytes are
identical. No per-URL locking needed.

The default cache directory is `art-cache/` next to the SQLite database
(the same convention as .seekr_session_secret), which in the Docker image
lands inside the persisted /data volume. SEEKR_ART_CACHE_DIR overrides it.

Fetches happen on two paths with very different tempo — sync warming
(bulk, parallel workers) and browser-triggered fetch-through (sporadic) —
so a small global throttle paces actual downloads to stay polite to the
image CDNs. Cache hits never wait.

Stored images are recompressed on ingest: downscaled to the size class the
UI actually renders (album covers paint in 38px rows, the artist hero is
116px — see COVER_MAX_EDGE / ARTIST_MAX_EDGE) and re-encoded as WebP.
Sources serve far bigger files (Deezer XL is 1000×1000, Discogs primaries
are full-resolution scans), which at library scale adds up to tens of GB
of pixels no page ever shows. Callers pass their size class to fetch()/
warm(); art_migrate.py applies the same treatment to files cached before
recompression existed.
"""

from __future__ import annotations

import hashlib
import io
import ipaddress
import logging
import os
import socket
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Optional
from urllib.parse import urljoin, urlsplit

import requests
from PIL import Image
from requests.adapters import HTTPAdapter
from urllib3.exceptions import LocationParseError
from urllib3.util import parse_url

log = logging.getLogger(__name__)

DEFAULT_DIR_NAME = "art-cache"

# How long a negative marker suppresses re-fetching a failed URL. Long,
# because the common permanent case (CAA has no art for an obscure release
# group) shouldn't be re-probed every sync — but finite, so art that gets
# uploaded later is eventually found.
NEGATIVE_TTL_SECONDS = 30 * 86400

# Floor between actual downloads, shared across all threads. ~10 images/sec
# keeps a bulk warming pass polite to the source CDNs without meaningfully
# slowing it (the sync's API calls are paced far slower than this).
MIN_FETCH_INTERVAL = 0.1

# Refuse to store absurdly large bodies — covers are tens of KB; anything
# in the tens of MB is not the image we asked for.
MAX_IMAGE_BYTES = 20 * 1024 * 1024

# Size classes for ingest recompression, driven by what the UI renders.
# Album covers only ever paint in the 38px album-row box (114 device px at
# 3x DPR); the artist hero is 116px (348 at 3x). Both caps leave headroom
# over those, and images are never upscaled to reach them.
COVER_MAX_EDGE = 128
ARTIST_MAX_EDGE = 512

# WebP at this quality is visually transparent at these sizes and roughly
# halves what an equivalent JPEG would take.
WEBP_QUALITY = 80

_TIMEOUT = (10, 30)

# Redirect hops an art fetch follows, each one re-checked by the SSRF guard.
# CDNs redirect once or twice (CAA -> archive.org -> a mirror); requests'
# own default of 30 is for pages, not images.
_MAX_REDIRECTS = 5

# Only these image types are stored; anything else (HTML error pages served
# with 200, SVG, octet-stream) becomes a negative marker rather than a file
# we'd later serve as an image.
_EXT_BY_TYPE = {
    "image/jpeg": "jpg",
    "image/png": "png",
    "image/gif": "gif",
    "image/webp": "webp",
}
_TYPE_BY_EXT = {v: k for k, v in _EXT_BY_TYPE.items()}
# Extension probe order for lookup(): webp first, because ingest recompression
# stores virtually everything as .webp now, so the common hit is found on the
# first stat() instead of the fourth (and every warm pass re-stats the cache).
KNOWN_EXTS = ("webp", "jpg", "png", "gif")
# Stay in lockstep with the stored types if a new one is ever added above.
assert set(KNOWN_EXTS) == set(_EXT_BY_TYPE.values())

# Concurrent download cap for the shared session's connection pool. Sync
# warming fans out over up to MAX_WORKERS (<=64) threads; the default
# requests pool (size 10) would discard and re-TLS-handshake connections past
# that, so size the pool to the worst-case warm concurrency.
_HTTP_POOL_SIZE = 64


def caa_release_group_url(mb_release_group_id: str, size: int = 250) -> str:
    """The Cover Art Archive's deterministic front-cover URL for a release
    group. No API call needed — it 404s when CAA has no art. Shared by the
    album-art route and the sync warmer so both cache under the same key."""
    return (
        "https://coverartarchive.org/release-group/"
        f"{mb_release_group_id}/front-{size}"
    )


def recompress(body: bytes, max_edge: int) -> Optional[tuple[bytes, str]]:
    """Shrink an image to fit max_edge×max_edge (never upscaling) and
    re-encode it as WebP; returns (bytes, media_type).

    None means "store the original": the bytes wouldn't decode, or the
    image is animated (a WebP re-encode would keep only the first frame).
    A decode quirk must never cost us the image itself.
    """
    try:
        img = Image.open(io.BytesIO(body))
        if getattr(img, "is_animated", False):
            return None
        # Palette/exotic modes resample badly and WebP won't take them —
        # normalize to RGB(A) first, keeping any transparency.
        if img.mode not in ("RGB", "RGBA"):
            has_alpha = "A" in img.getbands() or "transparency" in img.info
            img = img.convert("RGBA" if has_alpha else "RGB")
        if img.width > max_edge or img.height > max_edge:
            img.thumbnail((max_edge, max_edge), Image.Resampling.LANCZOS)
        out = io.BytesIO()
        img.save(out, "WEBP", quality=WEBP_QUALITY)
    except Exception:
        log.warning("image recompression failed (%d bytes); storing the "
                    "original", len(body), exc_info=True)
        return None
    return out.getvalue(), "image/webp"


# ---------------------------------------------------------------------------
# SSRF guard
#
# Image URLs reach this module from the DB (artist thumb/image, album cover).
# Most are server-derived from the sources, but the `thumb` on POST /artists
# and /ui/add is caller-supplied, so a low-privilege user could otherwise
# point an <img> at an internal address and have the server fetch it (the
# fetch is a direct outbound request — it does NOT ride the source proxy).
# Restrict outbound art fetches to http(s) URLs that resolve exclusively to
# public, routable addresses; anything pointing at loopback, link-local
# (incl. cloud metadata 169.254.169.254), private, or otherwise reserved
# space is refused before a connection is made.
#
# Residual risk: DNS rebinding (a name that passes this check then re-resolves
# to a private IP at connect time) is not fully closed here — requests resolves
# the name again itself. For an artwork cache that is an acceptable trade-off;
# the higher-value attacks (direct internal hostnames/IPs, metadata IPs) are
# blocked.
# ---------------------------------------------------------------------------


def _addr_is_public(host: str) -> bool:
    """True only if every address `host` resolves to is global/public.
    A literal IP is checked directly; a hostname is resolved and ALL of its
    A/AAAA records must be public (fail closed on resolution error)."""
    try:
        infos = socket.getaddrinfo(host, None, proto=socket.IPPROTO_TCP)
    except (socket.gaierror, UnicodeError, OSError):
        return False
    if not infos:
        return False
    for info in infos:
        sockaddr = info[4]
        try:
            ip = ipaddress.ip_address(sockaddr[0])
        except ValueError:
            return False
        # Unwrap IPv4-mapped IPv6 (::ffff:127.0.0.1) and other embedded-IPv4
        # forms (6to4, Teredo) to their IPv4 address: the category flags below
        # don't reliably classify the wrapper, so a mapped loopback/private
        # address could otherwise slip through. Re-check against the real IPv4.
        mapped = getattr(ip, "ipv4_mapped", None) or getattr(
            ip, "sixtofour", None
        ) or getattr(ip, "teredo", None)
        if mapped is not None:
            # teredo returns (server, client); the client is the routable host.
            ip = mapped[1] if isinstance(mapped, tuple) else mapped
        # is_global is the strict test; also reject the categories it doesn't
        # always cover, so reserved/loopback/link-local/private all fail.
        if (
            not ip.is_global
            or ip.is_private
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_multicast
            or ip.is_reserved
            or ip.is_unspecified
        ):
            return False
    return True


def is_fetchable_url(url: str) -> bool:
    """Whether `url` is safe for the server to fetch: an http(s) URL whose
    host resolves only to public addresses (see the SSRF-guard note above)."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    if parts.scheme not in ("http", "https"):
        return False
    host = parts.hostname
    if not host:
        return False
    # The host checked must be the host requests connects to. urlsplit and
    # urllib3 disagree on a backslash: 'http://localhost\@cdn.example/' is
    # cdn.example to urlsplit and localhost to urllib3, so it passed this
    # guard and the fetch went to localhost. Image URLs never need userinfo,
    # a backslash or whitespace, and urllib3 must agree on the host so a
    # differential nobody has listed yet fails closed. (fleet.py's
    # validate_checkin_base_url closes the same hole.)
    if "@" in parts.netloc or any(
            c == "\\" or c.isspace() or ord(c) < 0x20 for c in url):
        return False
    try:
        connect_host = (parse_url(url).host or "").strip("[]").lower()
    except LocationParseError:
        return False
    if connect_host != host:
        return False
    return _addr_is_public(host)


@dataclass(slots=True)
class CachedArt:
    """A cache hit: the file on disk and the content type to serve it as."""

    path: Path
    media_type: str


class ArtCache:
    def __init__(self, root: Path | str, *, user_agent: str = "seekr/2.0 art-cache"):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self._session = requests.Session()
        self._session.headers["User-Agent"] = user_agent
        # Size the connection pool to the warm concurrency so parallel sync
        # warming reuses keep-alive connections instead of churning TLS
        # handshakes once it exceeds the default pool size of 10.
        adapter = HTTPAdapter(
            pool_connections=_HTTP_POOL_SIZE, pool_maxsize=_HTTP_POOL_SIZE,
        )
        self._session.mount("http://", adapter)
        self._session.mount("https://", adapter)
        # Global download pacing (see MIN_FETCH_INTERVAL). Lock guards only
        # the schedule bookkeeping; the sleep happens outside it.
        self._pace_lock = threading.Lock()
        self._next_fetch_at = 0.0

    # ------------------------------------------------------------------
    # Disk layout
    # ------------------------------------------------------------------

    @staticmethod
    def _key(url: str) -> str:
        return hashlib.sha256(url.encode("utf-8")).hexdigest()

    def lookup(self, url: str) -> Optional[CachedArt]:
        """Pure disk check — never touches the network."""
        key = self._key(url)
        for ext in KNOWN_EXTS:
            path = self.root / f"{key}.{ext}"
            if path.exists():
                return CachedArt(path=path, media_type=_TYPE_BY_EXT[ext])
        return None

    def _miss_marker(self, url: str) -> Path:
        return self.root / f"{self._key(url)}.miss"

    def _negative_fresh(self, url: str) -> bool:
        marker = self._miss_marker(url)
        try:
            age = time.time() - marker.stat().st_mtime
        except OSError:
            return False
        return age < NEGATIVE_TTL_SECONDS

    def _record_miss(self, url: str) -> None:
        try:
            self._miss_marker(url).touch()
        except OSError:
            pass  # a failed marker only costs a retry later

    # ------------------------------------------------------------------
    # Fetch-through
    # ------------------------------------------------------------------

    def _pace(self) -> None:
        with self._pace_lock:
            now = time.monotonic()
            wait = self._next_fetch_at - now
            self._next_fetch_at = max(now, self._next_fetch_at) + MIN_FETCH_INTERVAL
        if wait > 0:
            time.sleep(wait)

    @staticmethod
    def _read_capped(resp: requests.Response) -> Optional[bytes]:
        """Read a streamed response body, aborting once it passes
        MAX_IMAGE_BYTES. Returns the bytes, or None if the cap was exceeded —
        so a server that lies about (or omits) Content-Length still can't make
        a warming thread buffer an unbounded body."""
        buf = bytearray()
        for chunk in resp.iter_content(chunk_size=65536):
            buf.extend(chunk)
            if len(buf) > MAX_IMAGE_BYTES:
                return None
        return bytes(buf)

    def _get_guarded(self, url: str) -> Optional[requests.Response]:
        """GET `url`, following redirects by hand so every hop passes the
        SSRF guard. None when a hop is refused or there are too many.

        requests follows redirects itself by default, and it checks nothing:
        a public URL answering 302 to http://169.254.169.254/ or a loopback
        admin port was fetched, and cached if it looked like an image. Only
        the first URL was ever guarded.

        stream=True so the caller can reject by status/type/size before
        pulling the whole body into memory (warming runs this on many threads
        at once — an unbounded body per thread is the real memory hazard).
        """
        for _ in range(_MAX_REDIRECTS + 1):
            resp = self._session.get(
                url, timeout=_TIMEOUT, stream=True, allow_redirects=False)
            if not resp.is_redirect:
                return resp
            target = urljoin(url, resp.headers.get("Location", ""))
            resp.close()
            if not is_fetchable_url(target):
                log.warning("art fetch refused a redirect from %s to "
                            "non-public/invalid %s", url, target)
                return None
            url = target
        log.warning("art fetch gave up after %d redirects at %s",
                    _MAX_REDIRECTS, url)
        return None

    def fetch(self, url: str, *, max_edge: Optional[int] = None) -> Optional[CachedArt]:
        """Return the cached image for `url`, downloading it on first use.

        `max_edge` is the caller's size class (COVER_MAX_EDGE /
        ARTIST_MAX_EDGE): new downloads are recompressed to it before
        storage. None stores the original bytes. Already-cached files are
        served as-is either way — resizing them is art_migrate.py's job.

        None means "no image": a previous failure within NEGATIVE_TTL, or a
        download that failed / didn't return a supported image type (which
        writes the negative marker). Never raises.
        """
        hit = self.lookup(url)
        if hit is not None:
            return hit
        if self._negative_fresh(url):
            return None

        # SSRF guard: never let the server fetch a non-public/non-http(s)
        # target. The URL can be caller-influenced (the `thumb` on add), and
        # this fetch is a direct outbound request, not proxied. Negative-mark
        # it so a poisoned row isn't re-checked (and re-resolved) every render.
        if not is_fetchable_url(url):
            log.warning("art fetch refused for non-public/invalid URL: %s", url)
            self._record_miss(url)
            return None

        self._pace()
        try:
            resp = self._get_guarded(url)
        except requests.RequestException as exc:
            log.warning("art fetch failed for %s: %s", url, exc)
            self._record_miss(url)
            return None
        if resp is None:
            self._record_miss(url)
            return None

        with resp:
            ctype = (resp.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            ext = _EXT_BY_TYPE.get(ctype)
            if resp.status_code != 200 or ext is None:
                # 404s (e.g. CAA has no art) are routine — log quietly. The
                # body is left undrained; the `with` closes the connection.
                log.debug(
                    "art fetch miss for %s (status=%s, type=%r)",
                    url, resp.status_code, ctype,
                )
                self._record_miss(url)
                return None
            # Reject an oversize image on its declared length before reading a
            # single byte, where the server is honest about Content-Length.
            declared = resp.headers.get("Content-Length")
            if declared is not None and declared.isdigit() and int(declared) > MAX_IMAGE_BYTES:
                log.warning(
                    "art fetch for %s declares %s bytes — over the %d cap; "
                    "treating as a miss", url, declared, MAX_IMAGE_BYTES,
                )
                self._record_miss(url)
                return None
            body = self._read_capped(resp)

        if body is None:
            log.warning(
                "art fetch for %s exceeded the %d byte cap mid-stream; "
                "treating as a miss", url, MAX_IMAGE_BYTES,
            )
            self._record_miss(url)
            return None
        if not body:
            log.debug("art fetch for %s returned an empty body", url)
            self._record_miss(url)
            return None

        media_type = ctype
        if max_edge is not None:
            packed = recompress(body, max_edge)
            if packed is not None:
                body, media_type = packed
                ext = "webp"

        key = self._key(url)
        final = self.root / f"{key}.{ext}"
        tmp = self.root / f"{key}.tmp-{os.getpid()}-{threading.get_ident()}"
        try:
            tmp.write_bytes(body)
            os.replace(tmp, final)
        except OSError as exc:
            log.warning("could not store art for %s at %s: %s", url, final, exc)
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
            return None
        # A stale negative marker from before the art existed is now moot.
        try:
            self._miss_marker(url).unlink(missing_ok=True)
        except OSError:
            pass
        return CachedArt(path=final, media_type=media_type)

    def warm(
        self,
        urls: Iterable[Optional[str]],
        *,
        max_edge: Optional[int] = None,
    ) -> int:
        """Ensure every URL is cached (or negative-marked); returns how many
        were newly downloaded. Nones and duplicates are tolerated so callers
        can pass raw column values. Never raises."""
        fetched = 0
        for url in {u for u in urls if u}:
            try:
                if self.lookup(url) is None and not self._negative_fresh(url):
                    if self.fetch(url, max_edge=max_edge) is not None:
                        fetched += 1
            except Exception:
                log.exception("art warming failed for %s", url)
        return fetched

    def close(self) -> None:
        self._session.close()


# ---------------------------------------------------------------------------
# Shared instances
#
# Both the web routes and the sync warmer reach the cache through
# cache_for(db), keyed on the resolved directory, so they share one session
# and one pacing schedule per cache location. The directory derives from the
# database path (art-cache/ alongside it — inside the Docker /data volume)
# unless SEEKR_ART_CACHE_DIR overrides it.
# ---------------------------------------------------------------------------

_instances: dict[str, ArtCache] = {}
_instances_lock = threading.Lock()


def cache_dir_for(db) -> Path:
    override = os.environ.get("SEEKR_ART_CACHE_DIR", "").strip()
    if override:
        return Path(override)
    return Path(db.path).resolve().parent / DEFAULT_DIR_NAME


def cache_for(db) -> ArtCache:
    root = cache_dir_for(db)
    key = str(root)
    with _instances_lock:
        instance = _instances.get(key)
        if instance is None:
            instance = ArtCache(root)
            _instances[key] = instance
        return instance
