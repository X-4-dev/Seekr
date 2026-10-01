"""Seekr collection agent — serves the music collection's bytes over the tailnet.

This is the byte source for a decoupled Seekr: it runs on the machine that holds
the collection and streams file contents (with HTTP Range) to the Seekr server,
which proxies them to the browser for downloads and audition. Seekr answers
*listings* and size previews from its own DB manifest (populated by ``seekr
scan``), so this agent only ever has to stream bytes — no directory walks, no
per-file metadata round trips. That's what keeps a 600k-track remote collection
responsive.

Deliberately lean: it imports only :mod:`pathsafe` (stdlib-only) and FastAPI, so
the collection-host image doesn't drag in the server's dependency set. It ships
in the same container as the ``seekr`` CLI (see ``collection-agent/``), both
pointed at the same read-only mount, so a scan runs next to the files.

Security: every data endpoint requires the shared ``X-API-Key`` (constant-time
compared); the agent fails closed if no key is configured unless
``SEEKR_COLLECTION_ALLOW_OPEN=1``. Path resolution reuses the same traversal
defense as the server (``pathsafe.resolve_under``): ``..``, absolute paths,
Windows backslashes, and symlink escapes are all refused. It is meant to sit
behind a tailnet ACL as defense in depth, bound to the tailnet/loopback only.
"""

from __future__ import annotations

import logging
import os
import re
import secrets
from pathlib import Path
from typing import Iterator, Optional

from fastapi import FastAPI, Header, Query, Request, Response, status
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

import collectioninv
import pathsafe

log = logging.getLogger("seekr.collection_agent")

#: The inventory payload shape this agent speaks, reported on /list and
#: /inventory. The server refuses a version it does not know rather than
#: reading a truncated inventory as "the collection shrank" — these are
#: separately deployed containers on different boxes and they WILL diverge.
_AGENT_API_VERSION = collectioninv.INVENTORY_VERSION

_CHUNK = 64 * 1024

# Audio the collection may hold; the agent doesn't restrict by type (the ZIP
# download carries cover art, cues and logs too), so there's no MIME whitelist
# here — the server decides what's playable. application/octet-stream is a safe
# default for a raw byte stream.
_DEFAULT_MEDIA_TYPE = "application/octet-stream"

app = FastAPI(title="seekr-collection-agent", version="1.0.0")


# --- configuration (env, resolved per request so tests can vary it) ---------

def _root() -> Path:
    """The collection directory this agent serves."""
    return Path(os.environ.get("SEEKR_COLLECTION_ROOT", "/music"))


def _configured_key() -> str:
    return os.environ.get("SEEKR_COLLECTION_KEY", "")


def _allow_open() -> bool:
    return os.environ.get("SEEKR_COLLECTION_ALLOW_OPEN", "") == "1"


# --- auth -------------------------------------------------------------------

def _auth_error(provided: Optional[str]) -> Optional[Response]:
    """None when the caller is authorized to reach a data endpoint, else the
    Response to return. Fails closed: a blank configured key denies everything
    (503) unless SEEKR_COLLECTION_ALLOW_OPEN=1 makes the open posture explicit."""
    key = _configured_key()
    if not key:
        if _allow_open():
            return None
        log.warning("refusing request: no SEEKR_COLLECTION_KEY configured")
        return Response(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content=b"collection key not configured",
        )
    # Compare as bytes: compare_digest on str raises TypeError for non-ASCII,
    # so a stray header (or a non-ASCII configured key) would 500 instead of 403.
    if not (provided and secrets.compare_digest(
            provided.encode("utf-8"), key.encode("utf-8"))):
        return Response(status_code=status.HTTP_403_FORBIDDEN)
    return None


# --- range parsing (mirrors web._parse_range) -------------------------------

_RANGE_RE = re.compile(r"bytes=(\d*)-(\d*)$")


def _parse_range(header: Optional[str], size: int):
    """Interpret a Range header against a `size`-byte file: (start, end)
    inclusive for a single satisfiable range, the string 'unsatisfiable' when
    the syntax is valid but out of bounds (-> 416), or None when the header is
    absent, malformed, multi-range, or inverted (-> full 200). Mirrors
    web._parse_range so audition seeking behaves identically through the proxy."""
    if not header:
        return None
    m = _RANGE_RE.match(header.strip())
    if not m:
        return None
    start_s, end_s = m.groups()
    if start_s:
        start = int(start_s)
        if start >= size:
            return "unsatisfiable"
        end = min(int(end_s), size - 1) if end_s else size - 1
        if start > end:
            return None
        return start, end
    if end_s:  # suffix form bytes=-N: the last N bytes
        n = int(end_s)
        if n == 0:
            return "unsatisfiable"
        return max(0, size - n), size - 1
    return None  # "bytes=-"


def _read_chunks(fh, offset: int, length: int) -> Iterator[bytes]:
    """Yield exactly `length` bytes from `fh` starting at `offset`, then close.
    The cap matches the advertised Content-Length so a file being rewritten
    can't overrun it."""
    with fh:
        if offset:
            fh.seek(offset)
        remaining = length
        while remaining > 0:
            chunk = fh.read(min(_CHUNK, remaining))
            if not chunk:
                break
            remaining -= len(chunk)
            yield chunk


def _resolve(rel: str) -> Optional[Path]:
    """The absolute file path for a collection-relative request, or None when
    it's unsafe or not a regular file."""
    resolved = pathsafe.resolve_under(_root(), rel)
    if resolved is None or not resolved.is_file():
        return None
    return resolved


# --- endpoints --------------------------------------------------------------

@app.get("/health")
def health():
    """Unauthenticated liveness + readiness: whether the configured root is a
    directory the agent can serve. Used by the container healthcheck."""
    root = _root()
    return {"status": "ok", "root_present": root.is_dir()}


@app.get("/stat")
def stat(
    path: str = Query(...),
    x_api_key: Optional[str] = Header(default=None),
):
    """`{size, mtime}` for one collection file — a fallback/diagnostic; the
    server normally reads sizes from its own manifest."""
    denied = _auth_error(x_api_key)
    if denied is not None:
        return denied
    resolved = _resolve(path)
    if resolved is None:
        return Response(status_code=status.HTTP_404_NOT_FOUND)
    try:
        st = resolved.stat()
    except OSError:
        return Response(status_code=status.HTTP_404_NOT_FOUND)
    return {"size": st.st_size, "mtime": st.st_mtime}


def _resolve_dir(rel: str) -> Optional[Path]:
    """The absolute path for a collection-relative DIRECTORY request, or None
    when it is unsafe or not a directory.

    The twin of _resolve, which requires a regular file. Both go through the
    shared pathsafe.resolve_under, so the file and directory endpoints refuse
    the same class of hostile path and cannot drift apart."""
    resolved = pathsafe.resolve_under(_root(), rel)
    if resolved is None or not resolved.is_dir():
        return None
    return resolved


@app.get("/inventory")
def inventory(
    path: str = Query(...),
    track_signal: bool = Query(
        True,
        description=(
            "Include each album's per-track titles and durations. This is 87% "
            "of the cost of the call (measured), and the server suppresses it "
            "on the scan's main pass, re-asking with it only for a folder it "
            "is about to add an artist for. Defaults to TRUE so an older "
            "server that does not send it gets the old payload."
        ),
    ),
    track_tags: bool = Query(
        False,
        description=(
            "Include each album's per-file track index (title, artist, disc, "
            "track, duration), keyed by the same relpath the file manifest "
            "uses. Costs the same full parse track_signal does, which is why "
            "it is a separate switch: asking for both parses every file "
            "twice. Defaults to FALSE, unlike track_signal, so an older "
            "server that never sends it gets no index rather than paying for "
            "one nothing will read."
        ),
    ),
    x_api_key: Optional[str] = Header(default=None),
):
    """One artist directory's albums, tags, signatures and file manifests.

    The parse happens HERE, next to the files, not on the server. Two reasons,
    both measured: duration comes from the decoded audio header rather than a
    tag, and ID3v1/APEv2 live at the file TAIL, so a server reading file heads
    over Range GETs would parse some albums wrong in silence — and it would
    cost one request per file across the whole collection rather than one per
    artist directory.

    A missing directory is 404, never an empty inventory. The two must not look
    the same: an unmounted collection would otherwise read to the scan as an
    emptied one, and the scan would cache that as fact.

    Auth is checked before the path is resolved, so a wrong key cannot be used
    to probe which directories exist.
    """
    return _inventory(path, track_signal, track_tags, None, x_api_key)


class InventoryRequest(BaseModel):
    """POST /inventory's body: GET's parameters plus the scan's cache."""

    path: str
    track_signal: bool = True
    track_tags: bool = False
    #: album reldir -> signature the server already holds tags for. An album
    #: still at it comes back as a stub (`unchanged`, nothing read but its
    #: signature); see collectioninv.inventory_for_artist_dir.
    known_signatures: dict[str, list[int]] = {}


@app.post("/inventory")
def inventory_post(body: InventoryRequest,
                   x_api_key: Optional[str] = Header(default=None)):
    """GET /inventory with the incremental scan's signature cache.

    A body rather than a parameter because the map is one entry per album,
    and a mega-folder is thousands of albums -- no URL survives that. GET
    stays, unchanged, for a server that predates this.

    Albums still at their known signature come back as stubs. An older
    server copes without knowing it: its change filter drops every one of
    them on the signature before reading any other field, and the payload
    version is unchanged, so the two images may be deployed in either order.
    """
    return _inventory(body.path, body.track_signal, body.track_tags,
                      body.known_signatures, x_api_key)


def _inventory(path: str, track_signal: bool, track_tags: bool,
               known_signatures: Optional[dict], x_api_key: Optional[str]):
    denied = _auth_error(x_api_key)
    if denied is not None:
        return denied
    if _resolve_dir(path) is None:
        return Response(status_code=status.HTTP_404_NOT_FOUND)
    return collectioninv.inventory_to_json(
        collectioninv.inventory_for_artist_dir(
            _root(), path, with_track_signal=track_signal,
            with_track_tags=track_tags, known_signatures=known_signatures))


@app.get("/list")
def list_dirs(x_api_key: Optional[str] = Header(default=None)):
    """The collection's top-level artist directories.

    The server's scan enumerates the collection with this and then asks for one
    /inventory per entry, so a full remote scan costs roughly one request per
    artist directory rather than one per album or one per file.

    An unreadable root comes back as an empty list here — the observer reports
    what it can see. Telling an empty collection from an unreachable one is the
    SERVER's job (storage.RemoteStorage raises OSError on a non-200 or a
    transport failure), because that is where the consequence lands: a scan
    that cannot tell them apart records signatures for folders it never looked
    at, and the miss is then permanent.
    """
    denied = _auth_error(x_api_key)
    if denied is not None:
        return denied
    return {
        "version": _AGENT_API_VERSION,
        "dirs": collectioninv.list_artist_dirs(_root()),
    }


@app.get("/read")
def read(
    request: Request,
    path: str = Query(...),
    x_api_key: Optional[str] = Header(default=None),
):
    """Stream a collection file, honoring a single Range request (206/200/416)
    so the server can pass an `<audio>` element's seeks straight through. The
    body is served as an opaque byte stream; the server sets the user-facing
    Content-Type/Disposition from the album manifest."""
    denied = _auth_error(x_api_key)
    if denied is not None:
        return denied
    resolved = _resolve(path)
    if resolved is None:
        return Response(status_code=status.HTTP_404_NOT_FOUND)
    try:
        size = resolved.stat().st_size
    except OSError:
        return Response(status_code=status.HTTP_404_NOT_FOUND)

    rng = _parse_range(request.headers.get("range"), size)
    if rng == "unsatisfiable":
        return Response(
            status_code=status.HTTP_416_RANGE_NOT_SATISFIABLE,
            headers={"Content-Range": f"bytes */{size}"},
        )
    start, end = rng if rng else (0, size - 1)
    length = end - start + 1

    try:
        fh = open(resolved, "rb")
    except OSError:
        return Response(status_code=status.HTTP_404_NOT_FOUND)

    headers = {
        "Accept-Ranges": "bytes",
        "Content-Length": str(length),
    }
    if rng:
        headers["Content-Range"] = f"bytes {start}-{end}/{size}"
    return StreamingResponse(
        _read_chunks(fh, start, length),
        status_code=(status.HTTP_206_PARTIAL_CONTENT if rng
                     else status.HTTP_200_OK),
        media_type=_DEFAULT_MEDIA_TYPE,
        headers=headers,
    )
