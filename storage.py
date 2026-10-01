"""Storage backends for the owned music collection.

The web serving layer (album/discography downloads and in-browser audition)
reads the collection through a Storage backend instead of touching the
filesystem directly. :class:`LocalStorage` serves a local read-only mount
exactly as the code always has; :class:`RemoteStorage` proxies a collection
host reached over the tailnet, with no change to the routes. A backend answers
three questions:

* **what files make up an album / discography** — the listing, returned as
  :class:`Member` tuples that already carry each file's size (and mtime), so
  size previews and Range responses never need a separate ``stat`` (and a
  remote backend never needs a per-file round-trip);
* **how to read a byte range of one file** — :meth:`Storage.open`, the single
  choke point every download and stream funnels its bytes through; and
* **what is actually on the collection** — :meth:`Storage.list_artist_dirs`
  and :meth:`Storage.inventory`, which the server-side scan walks to decide
  ownership. This is what lets one scan implementation cover both modes:
  ``collectionscan`` never learns which backend it is on, exactly as the
  download routes never do.

The DB stores album paths **root-relative** (``albums.path``), so a member's
``relpath`` is the stable locator both backends share; only the byte source
differs.

**Listing and serving fail differently, on purpose.** The serving methods
return ``[]`` or ``None`` for "not downloadable", because a page that hides a
broken link is behaving correctly. The describe methods raise ``OSError``,
because a scan that reads an unreachable collection as an empty one will
record signatures for folders it never looked at, and ``--incremental`` then
makes that miss permanent.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from pathlib import Path
from typing import Iterable, Iterator, NamedTuple, Optional, Protocol

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

import collectioninv
import pathsafe
import settings as settings_catalog

log = logging.getLogger("seekr.storage")

_CHUNK = 64 * 1024

# The active backend mode, fixed at startup. main.py's lifespan calls
# configure() with the boot-snapshotted SEEKR_COLLECTION_MODE so no request can
# straddle two backends and a mid-session settings edit waits for a restart
# (the setting is restart_required). Left None outside the server (tests, the
# CLI), where get_storage resolves the mode live and defaults to 'local' —
# preserving the historical local-only behavior.
_MODE: Optional[str] = None


def configure(mode: Optional[str]) -> None:
    """Pin the backend mode for the process lifetime (called once at startup)."""
    global _MODE
    _MODE = (mode or "local").strip().lower()


class Member(NamedTuple):
    """One file of an owned album, resolved for serving.

    ``arcname`` is the download/zip entry name (its prefix depends on whether
    the file is served as part of a single album or a whole discography);
    ``relpath`` is the POSIX path relative to the collection root that locates
    the bytes; ``size``/``mtime`` are captured at listing time so no ``stat``
    is needed at serve time.
    """

    arcname: str
    relpath: str
    size: int
    mtime: float


class CollectionUnavailable(OSError):
    """The collection could not be reached, and another attempt might work.

    The distinction exists for the collection scan, which retries an
    unreachable agent for minutes rather than losing a whole run to a blip
    (see collectionscan._with_agent_retry). That is only correct for failures
    time can fix: a transposed API key or an inventory-version mismatch
    between two separately-deployed containers will read the same on attempt
    one and attempt fifty, and spending the budget on them — once per artist
    folder — only delays the verdict.

    So: transport failures, timeouts, 5xx and unreadable bodies raise this;
    4xx and a version mismatch stay a plain OSError. It SUBCLASSES OSError
    deliberately, so every existing caller that catches OSError keeps working
    and only code that wants the distinction has to know about it.

    LocalStorage never raises it. A missing or wrong SEEKR_MUSIC_ROOT is not
    going to appear during the next five minutes, and failing in the first
    second is the useful answer.
    """


class CollectionReadTimeout(OSError):
    """The agent took the request and did not finish answering in time.

    Deliberately NOT a CollectionUnavailable, which is the retryable case.
    Nothing was refused here -- the connection was made and the agent is
    working -- so the failure is about the SIZE of what was asked for, and
    asking again identically produces the same answer at the same cost.

    Retrying it is worse than useless. Abandoning the request does not stop
    the agent walking the folder (a sync endpoint is not cancelled when the
    client hangs up), so each retry piles another concurrent full walk of the
    same folder onto its threadpool, and the folders around it start timing
    out too. Measured on the 2026-09-23 --index-tracks run: five attempts of
    exactly 60s each, 316s with the backoff, then the whole scan stopped.

    A plain OSError, so `_scan_one_dir` records one unreadable folder and the
    run carries on. It is not signature-cached, so the next run retries it.
    """


class _AgentMethodNotAllowed(OSError):
    """HTTP 405: the agent predates a route this server uses. The caller
    that sent it decides whether an older route will do."""


#: Agents already warned about lacking POST /inventory. A set add is atomic
#: under the GIL; a duplicate line from a race is harmless.
_warned_no_post: set = set()


class Storage(Protocol):
    """Read access to the owned collection, backend-agnostic."""

    def available(self) -> bool:
        """Whether the collection can currently be served. Always True for a
        local mount (get_storage already validated it); a cached reachability
        probe for a remote agent, so a page can hide download/play links when
        the collection host is offline instead of offering broken ones."""
        ...

    def list_album(self, album: dict) -> list[Member]:
        """Members of one owned album, or ``[]`` when it isn't downloadable."""
        ...

    def list_artist(
        self, albums: Iterable[dict]
    ) -> tuple[list[Member], int]:
        """(members, located-album-count) across an artist's owned albums,
        deduping collaboration rows that share a directory."""
        ...

    def open(
        self, relpath: str, offset: int = 0, length: Optional[int] = None
    ) -> Iterator[bytes]:
        """Yield up to ``length`` bytes of ``relpath`` starting at ``offset``
        (``length=None`` reads to EOF). Raises ``OSError`` if the file can't
        be opened, so a ZIP stream can skip a vanished member."""
        ...

    def list_artist_dirs(self) -> list:
        """The collection's top-level artist directory names, sorted.

        Raises ``OSError`` when the backend cannot answer. It must **not**
        return ``[]`` for a failure: the scan cannot then tell an empty
        collection from an unreachable one, and the difference is whether it
        records signatures for folders it never actually looked at — a miss
        that ``--incremental`` makes permanent.

        This is the one place the backend's contract is deliberately stricter
        than ``collectioninv``'s, which returns ``[]`` because it is the
        observer and reports only what it can see.
        """
        ...

    def inventory(self, artist_reldir: str, *,
                  with_track_signal: bool = True,
                  with_track_tags: bool = False,
                  known_signatures: Optional[dict] = None,
                  ) -> "collectioninv.ArtistInventory":
        """One artist directory as observed on disk: its album folders, their
        tags, change signatures and file manifests.

        Raises ``OSError`` when the backend cannot answer, for the same reason
        as :meth:`list_artist_dirs`. A directory that exists and simply holds
        no albums is an empty inventory, not an error — that is data.

        ``with_track_signal=False`` omits the per-track titles and durations,
        which is **87% of the cost of this call** (measured; see
        ``collectioninv.inventory_for_artist_dir``). Only a caller that knows
        nothing will read them may pass it: they are identity-proof stage 3's
        only evidence. The scan's main pass does, and re-asks with ``True``
        for the one folder in a thousand it is about to add an artist for.

        ``known_signatures`` (album reldir -> signature) is the incremental
        scan's cache: an album still at its known signature comes back as a
        stub (``unchanged=True``, nothing read but its signature) for the
        scan to skip. See ``collectioninv.inventory_for_artist_dir``.
        """
        ...


class LocalStorage:
    """Serves the collection from a local directory tree (the read-only mount
    at ``SEEKR_MUSIC_ROOT``). This is the historical behavior, unchanged."""

    def __init__(self, root: Path) -> None:
        self.root = root

    def available(self) -> bool:
        return True

    def album_dir(self, album: dict) -> Optional[Path]:
        """Resolve an album row to its directory under the root, or ``None``
        when it isn't downloadable (not owned, no scan-reported path, the dir
        vanished, or a traversal attempt). The traversal checks repeat the
        API's write-time validation as defense in depth — a hostile value here
        means a tampered DB row, hence the warning."""
        rel = album.get("path")
        if not (album.get("owned") and rel):
            return None
        if not pathsafe.is_safe_rel(rel):
            log.warning("refusing suspicious album path: %r", rel)
            return None
        resolved = pathsafe.resolve_under(self.root, rel)
        if resolved is None:
            log.warning("album path escapes music root: %r", rel)
            return None
        if not resolved.is_dir():
            return None
        return resolved

    def list_album(self, album: dict) -> list[Member]:
        album_dir = self.album_dir(album)
        if album_dir is None:
            return []
        # The album's own directory name is the arc prefix (year intact),
        # e.g. 'Animals (1977)/01 Pigs.flac'.
        prefix = album["path"].rsplit("/", 1)[-1]
        return _walk(self.root, album_dir, prefix)

    def list_artist(
        self, albums: Iterable[dict]
    ) -> tuple[list[Member], int]:
        members: list[Member] = []
        seen: set[Path] = set()
        count = 0
        for album in albums:
            album_dir = self.album_dir(album)
            if album_dir is None or album_dir in seen:
                continue
            seen.add(album_dir)
            count += 1
            # Discography arcnames carry the artist folder too, so the prefix
            # is the album's full stored path, e.g. 'Pink Floyd/Animals (1977)'.
            members.extend(_walk(self.root, album_dir, album["path"]))
        return members, count

    def open(
        self, relpath: str, offset: int = 0, length: Optional[int] = None
    ) -> Iterator[bytes]:
        path = pathsafe.resolve_under(self.root, relpath)
        if path is None:
            raise FileNotFoundError(relpath)
        # Open eagerly so an unreadable file raises here (letting a ZIP stream
        # skip it before the entry is started) rather than mid-iteration.
        fh = open(path, "rb")
        return _read_chunks(fh, offset, length)

    def list_artist_dirs(self) -> list:
        if not self.root.is_dir():
            raise OSError(f"collection root is not a directory: {self.root}")
        return collectioninv.list_artist_dirs(self.root)

    def inventory(self, artist_reldir: str, *,
                  with_track_signal: bool = True,
                  with_track_tags: bool = False,
                  known_signatures: Optional[dict] = None,
                  ) -> collectioninv.ArtistInventory:
        # Through pathsafe, not a bare join: `albums.path` gets this treatment
        # at album_dir() above, and an artist reldir arriving from a listing is
        # no more trustworthy. Both refusals are OSError so the caller does not
        # have to tell "escaped the root" from "not there" — neither is a
        # directory this backend will describe.
        target = pathsafe.resolve_under(self.root, artist_reldir)
        if target is None or not target.is_dir():
            raise OSError(f"not an artist directory: {artist_reldir!r}")
        return collectioninv.inventory_for_artist_dir(
            self.root, artist_reldir, with_track_signal=with_track_signal,
            with_track_tags=with_track_tags,
            known_signatures=known_signatures)


def _walk(root: Path, album_dir: Path, prefix: str) -> list[Member]:
    """All regular files under ``album_dir`` as sorted :class:`Member`s.

    Everything in the folder rides along (cover art, cues, logs) — it's the
    user's own album dir. Symlinks are skipped so a planted link can't pull in
    files from outside the root. ``relpath`` is taken relative to ``root`` so
    it locates the bytes regardless of the arc ``prefix``.

    ``album_dir`` arrives resolved (pathsafe resolves it to check
    containment), so ``root`` is resolved here too: a root configured through
    a symlink, a ``..`` or an 8.3 short name is otherwise not a prefix of the
    files under it, and ``relative_to`` raises."""
    root = root.resolve()
    members: list[Member] = []
    for dirpath, dirnames, filenames in os.walk(album_dir, followlinks=False):
        dirnames.sort()
        for name in sorted(filenames):
            p = Path(dirpath) / name
            if p.is_symlink() or not p.is_file():
                continue
            try:
                st = p.stat()
            except OSError:
                continue
            within = p.relative_to(album_dir).as_posix()
            members.append(Member(
                arcname=f"{prefix}/{within}",
                relpath=p.relative_to(root).as_posix(),
                size=st.st_size,
                mtime=st.st_mtime,
            ))
    return members


def _read_chunks(fh, offset: int, length: Optional[int]) -> Iterator[bytes]:
    """Yield up to ``length`` bytes from ``fh`` starting at ``offset``.

    The ``length`` cap matches the Content-Length advertised from the listed
    size, so a file still being written to (a concurrent import/re-tag) can't
    overrun the declared length and kill the response mid-stream."""
    with fh:
        if offset:
            fh.seek(offset)
        remaining = length
        while remaining is None or remaining > 0:
            want = _CHUNK if remaining is None else min(_CHUNK, remaining)
            chunk = fh.read(want)
            if not chunk:
                break
            if remaining is not None:
                remaining -= len(chunk)
            yield chunk


# ---------------------------------------------------------------------------
# Remote backend: serve listings from the DB manifest, bytes from the agent
# ---------------------------------------------------------------------------

# Pooled sessions and cached health, keyed by agent base URL. A new RemoteStorage
# is built per request, so these must live at module scope to keep the tailnet
# connection warm and avoid a /health probe on every render.
_sessions: dict[str, requests.Session] = {}
_sessions_lock = threading.Lock()
_health: dict[str, tuple[float, bool]] = {}
_health_lock = threading.Lock()
_HEALTH_TTL = 15.0  # seconds a reachability result is trusted

#: Seconds to wait for the TCP connection itself. A host that is not there
#: answers in milliseconds, so this never needs to move with the read budget
#: below -- and must not: it is what makes a genuinely dead agent fail fast.
CONNECT_TIMEOUT_S = 5.0

#: Seconds to wait for an ordinary agent response. The scan's main pass reads
#: a folder lean (no track signal) at ~0.2s measured on the production
#: collection, so 60s is already two orders of magnitude of headroom.
READ_TIMEOUT_S = 60.0

#: Seconds to wait for an inventory read that is also building the track
#: index. A different order of work, not a slower version of the same one:
#: `track_tags` parses EVERY file in every album of the folder, where the
#: track signal it replaces stops at collectioninv.TRACK_SIGNAL_FILE_CAP (24)
#: files per album. A mega-folder -- "Compilations", a prolific artist -- is
#: thousands of files behind one request, and on 2026-09-23 it blew the 60s
#: budget on every attempt and stopped a production scan.
#:
#: Sized to be survivable rather than tight: the cost of being generous is a
#: stall on a folder that was never going to be read, and that folder alone.
#: Bounding the work per request instead -- one call per album -- is the
#: durable fix, and it needs the agent's API to change in step, so it is not
#: this one.
INDEXING_READ_TIMEOUT_S = 600.0


def _describe(exc: Exception) -> str:
    """A short, leak-free reason for a failed agent request. Mirrors
    downloader._describe: never echoes the exception text, which can carry the
    agent's tailnet URL into logs."""
    # ReadTimeout first: ConnectTimeout is BOTH a Timeout and a
    # ConnectionError, and the two say opposite things about the agent.
    if isinstance(exc, requests.ReadTimeout):
        return ("timed out waiting for the agent to answer; it accepted "
                "the connection")
    if isinstance(exc, requests.ConnectTimeout):
        return "timed out connecting"
    if isinstance(exc, requests.Timeout):
        return "timed out"
    if isinstance(exc, requests.ConnectionError):
        return "connection refused or host unreachable"
    return "request failed"


def _get_session(base_url: str) -> requests.Session:
    """A keep-alive session for one agent, built once and reused. Pools a few
    connections for the handful of concurrent users; retries connects only —
    a mid-stream read can't be safely replayed, and status handling is ours.

    `read=False`, not `read=0`. They look synonymous and are not: urllib3
    reads 0 as "the read-retry budget is exhausted" and raises MaxRetryError,
    which requests converts into ConnectionError — so every read timeout
    arrived dressed as a refused connection and _describe had no way to tell.
    `False` means "never retry a read, reraise it", which is what "can't be
    safely replayed" meant all along. See AgentReadTimeoutTransportTest."""
    with _sessions_lock:
        session = _sessions.get(base_url)
        if session is None:
            session = requests.Session()
            retry = Retry(
                total=2, connect=2, read=False, status=0,
                backoff_factor=0.3, raise_on_status=False,
                allowed_methods=frozenset(["GET"]),
            )
            adapter = HTTPAdapter(
                max_retries=retry, pool_connections=4, pool_maxsize=8,
            )
            session.mount("http://", adapter)
            session.mount("https://", adapter)
            _sessions[base_url] = session
        return session


def _members_from_manifest(
    db, album_id: int, album_path: str, prefix: str
) -> list[Member]:
    """Build members for one album from its DB file manifest. ``relpath`` is
    reconstructed root-relative (album_path + the dir-relative manifest path) so
    the agent can locate the bytes; ``arcname`` uses the context ``prefix``
    (album dir name for a single album, full path for a discography). The
    manifest read is already relpath-sorted, so member indices stay stable."""
    members: list[Member] = []
    for row in db.get_album_files(album_id):
        within = row["relpath"]
        members.append(Member(
            arcname=f"{prefix}/{within}",
            relpath=f"{album_path}/{within}",
            size=row["size"],
            mtime=row["mtime"],
        ))
    return members


class RemoteStorage:
    """Serves the collection from a remote collection agent over the tailnet:
    listings and sizes come from the DB manifest (populated by the collection
    scan),
    so only the *bytes* cross the network — one Range GET per file, no directory
    walks or per-file metadata round trips."""

    def __init__(self, db, base_url: str, key: str) -> None:
        self._db = db
        self._base = base_url.rstrip("/")
        self._key = key
        self._session = _get_session(self._base)

    def available(self) -> bool:
        """Cached reachability probe (GET /health). Never raises — an offline
        agent reads as unavailable so the UI degrades gracefully."""
        now = time.monotonic()
        with _health_lock:
            cached = _health.get(self._base)
            if cached and now - cached[0] < _HEALTH_TTL:
                return cached[1]
        ok = False
        try:
            resp = self._session.get(f"{self._base}/health", timeout=(3, 5))
            ok = resp.status_code == 200
            resp.close()
        except requests.RequestException as exc:
            log.debug("collection agent health probe failed: %s", _describe(exc))
        with _health_lock:
            _health[self._base] = (now, ok)
        return ok

    def _get_json(self, path: str, params: Optional[dict] = None,
                  *, read_timeout: Optional[float] = None,
                  body: Optional[dict] = None) -> dict:
        """One authenticated GET to the agent, returning parsed JSON. A POST
        of `body` instead, when one is given.

        Every failure becomes OSError -- transport, non-200, unparseable body,
        or a version this server does not speak. Returning a default from any
        of them would let an unreachable agent read as an empty collection, and
        the scan would then record signatures for folders it never looked at,
        poisoning --incremental for every run after.

        `read_timeout` lets one caller buy a bigger budget for work that is
        genuinely bigger (the indexing inventory read). It does not move the
        CONNECT budget, which is what keeps a dead agent failing fast.

        The version check is not defensive padding: the server and the agent
        are separately deployed containers on different boxes, and they WILL be
        different versions in practice. A payload shaped differently from what
        inventory_from_json expects would come back as albums silently missing,
        which reads exactly like a collection that shrank.
        """
        headers = {"X-API-Key": self._key} if self._key else {}
        read = READ_TIMEOUT_S if read_timeout is None else read_timeout
        try:
            session = _get_session(self._base)
            if body is not None:
                resp = session.post(
                    f"{self._base}{path}", json=body,
                    headers=headers, timeout=(CONNECT_TIMEOUT_S, read))
            else:
                resp = session.get(
                    f"{self._base}{path}", params=params,
                    headers=headers, timeout=(CONNECT_TIMEOUT_S, read))
        except requests.ReadTimeout as exc:
            # Connected and then ran out of patience. Not the same event as an
            # agent that is gone, and retried on the same budget it would take
            # the scan down. See CollectionReadTimeout.
            raise CollectionReadTimeout(
                f"collection agent too slow for {path} after {read:.0f}s: "
                f"{_describe(exc)}")
        except Exception as exc:
            raise CollectionUnavailable(
                f"collection agent unreachable: {_describe(exc)}")
        try:
            if resp.status_code != 200:
                # 5xx is the agent having a bad moment; 4xx is us asking for
                # something it will refuse just as firmly next time.
                kind = (CollectionUnavailable if resp.status_code >= 500
                        else _AgentMethodNotAllowed
                        if resp.status_code == 405 else OSError)
                raise kind(
                    f"collection agent returned HTTP {resp.status_code} "
                    f"for {path}")
            try:
                payload = resp.json()
            except Exception:
                raise CollectionUnavailable(
                    f"collection agent returned an unreadable body for {path}")
        finally:
            close = getattr(resp, "close", None)
            if close is not None:
                close()
        got = payload.get("version")
        if got != collectioninv.INVENTORY_VERSION:
            raise OSError(
                f"collection agent speaks inventory version {got!r}, this "
                f"server speaks {collectioninv.INVENTORY_VERSION} — upgrade "
                f"the lagging side rather than scanning across the mismatch")
        return payload

    def list_artist_dirs(self) -> list:
        return list(self._get_json("/list").get("dirs") or [])

    def inventory(self, artist_reldir: str, *,
                  with_track_signal: bool = True,
                  with_track_tags: bool = False,
                  known_signatures: Optional[dict] = None,
                  ) -> collectioninv.ArtistInventory:
        # `track_signal` is sent on EVERY call, not only when suppressing it,
        # and it needs no INVENTORY_VERSION bump in either direction: an older
        # agent ignores the parameter and returns the signal, which is correct
        # and merely slow, while an older server never sends it and a newer
        # agent defaults to including it. The two containers are deployed
        # separately and this has to survive them being out of step.
        # Indexing parses every file in the folder rather than 24 per album,
        # which is what put a production scan past the 60s default on its
        # mega-folders.
        read_timeout = INDEXING_READ_TIMEOUT_S if with_track_tags else None
        if known_signatures:
            # A body, because the map is one entry per album and a
            # mega-folder is thousands of them. An agent older than the POST
            # route 405s it; the GET below is what it understands, and is
            # correct -- it re-reads the known albums' tags -- merely slow.
            try:
                return collectioninv.inventory_from_json(self._get_json(
                    "/inventory", read_timeout=read_timeout, body={
                        "path": artist_reldir,
                        "track_signal": with_track_signal,
                        "track_tags": with_track_tags,
                        "known_signatures": {
                            rel: list(sig)
                            for rel, sig in known_signatures.items()},
                    }))
            except _AgentMethodNotAllowed:
                # Once per agent, not once per folder: 25k identical lines.
                if self._base not in _warned_no_post:
                    _warned_no_post.add(self._base)
                    log.warning("collection agent predates POST /inventory; "
                                "upgrade it or every scan re-reads every "
                                "album's tags")
        return collectioninv.inventory_from_json(
            self._get_json("/inventory", {
                "path": artist_reldir,
                "track_signal": "1" if with_track_signal else "0",
                # Unlike track_signal this defaults to FALSE on the agent, so
                # an older agent that ignores the parameter simply returns no
                # tags and indexing is a no-op until both containers are new.
                # That is the safe direction: the alternative would have an
                # old agent silently returning an empty index that the scan
                # would then treat as "read, and there is nothing there".
                "track_tags": "1" if with_track_tags else "0",
            }, read_timeout=read_timeout))

    def _owned_rel(self, album: dict) -> Optional[str]:
        rel = album.get("path")
        if not (album.get("owned") and rel and pathsafe.is_safe_rel(rel)):
            return None
        return rel

    def list_album(self, album: dict) -> list[Member]:
        rel = self._owned_rel(album)
        if rel is None:
            return []
        prefix = rel.rsplit("/", 1)[-1]
        return _members_from_manifest(self._db, album["id"], rel, prefix)

    def list_artist(
        self, albums: Iterable[dict]
    ) -> tuple[list[Member], int]:
        members: list[Member] = []
        seen: set[str] = set()
        count = 0
        for album in albums:
            rel = self._owned_rel(album)
            if rel is None or rel in seen:
                continue
            album_members = _members_from_manifest(
                self._db, album["id"], rel, rel)
            if not album_members:
                continue
            seen.add(rel)
            count += 1
            members.extend(album_members)
        return members, count

    def open(
        self, relpath: str, offset: int = 0, length: Optional[int] = None
    ) -> Iterator[bytes]:
        # A zero-length read (a zero-size manifest entry) needs no request —
        # and must not make one: "bytes=0--1" is malformed, so the agent would
        # ignore it and stream the whole file against a declared length of 0.
        # Local storage yields no bytes here; match it.
        if length == 0:
            return iter(())
        headers = {}
        if self._key:
            headers["X-API-Key"] = self._key
        if length is not None:
            headers["Range"] = f"bytes={offset}-{offset + length - 1}"
        elif offset:
            headers["Range"] = f"bytes={offset}-"
        # stream=True returns once the response headers (and status) are in, so
        # a connection failure or bad status raises here — letting a ZIP stream
        # skip a vanished member and a single-file response 404 — while the body
        # streams lazily. Raise OSError (with a scrubbed reason) so callers can
        # treat it exactly like a failed local open().
        try:
            resp = self._session.get(
                f"{self._base}/read",
                params={"path": relpath},
                headers=headers, stream=True,
                timeout=(CONNECT_TIMEOUT_S, READ_TIMEOUT_S),
            )
        except requests.RequestException as exc:
            raise OSError(_describe(exc)) from exc
        if resp.status_code not in (200, 206):
            code = resp.status_code
            resp.close()
            raise OSError(f"collection agent returned HTTP {code}")
        return _drain_response(resp)


def _drain_response(resp) -> Iterator[bytes]:
    """Yield the agent response body in chunks, closing it when done or on a
    client disconnect (the response's connection returns to the pool)."""
    try:
        for chunk in resp.iter_content(_CHUNK):
            if chunk:
                yield chunk
    finally:
        resp.close()


def get_storage(db) -> Optional[Storage]:
    """The active collection backend, or ``None`` when serving is disabled
    (no valid source configured — downloads/audition hidden). Resolved per
    request so a settings edit to the source location applies live; the *mode*
    is fixed at startup (see :func:`configure`).

    'local' -> LocalStorage over SEEKR_MUSIC_ROOT (None when unset/not a dir).
    'remote' -> RemoteStorage over SEEKR_COLLECTION_URL/_KEY (None when the URL
    is unset), listing from the DB manifest and streaming bytes from the agent.
    """
    mode = _MODE
    if mode is None:
        mode = settings_catalog.resolve_typed(db, "SEEKR_COLLECTION_MODE") \
            or "local"
    if mode == "remote":
        url = settings_catalog.resolve_typed(db, "SEEKR_COLLECTION_URL")
        if not url:
            return None
        key = settings_catalog.resolve_typed(db, "SEEKR_COLLECTION_KEY") or ""
        return RemoteStorage(db, url, key)
    raw = settings_catalog.resolve_typed(db, "SEEKR_MUSIC_ROOT")
    if not raw:
        return None
    root = Path(raw)
    if not (root.is_absolute() and root.is_dir()):
        return None
    return LocalStorage(root)
