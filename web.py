"""web.py - server-rendered web UI (HTMX + Jinja2).

Mounted by main.py under /ui (+ /login, /logout, /static) alongside the
JSON API and served by the same uvicorn process. Auth is a username/password
login against the users table (see webauth for hashing and the per-role
allowlists) that establishes a signed-cookie session; request gating lives
in webauth.auth_outcome and the SessionMiddleware in main.py. The DB and
SourceRegistry are read from app.state so this module never imports main
(which would be an import cycle).

State-changing routes verify a per-session CSRF token: HTMX requests send
it as the X-CSRF-Token header (set once on <body> via hx-headers), while
plain form posts carry it in a hidden field.

The add-artist flow calls sync.add_and_sync_artist — the same pipeline
main.add_artist uses — so this module never imports main (which would be
an import cycle) yet shares one implementation of dedup/resolve/add/sync.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import mimetypes
import os
import queue
import re
import secrets
import signal
import contextlib
import sqlite3
import threading
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from itertools import groupby
from pathlib import Path
from collections.abc import Callable
from typing import Optional

from fastapi import (
    APIRouter,
    BackgroundTasks,
    Form,
    Query,
    Request,
    Response,
    status,
)
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import (
    FileResponse,
    HTMLResponse,
    JSONResponse,
    PlainTextResponse,
    RedirectResponse,
    StreamingResponse,
)
from fastapi.templating import Jinja2Templates

import art_cache
import artistmerge
import artistquery
import artistsplit
import downloader
import fleet
import collectionscan
import mailer
import settings as settings_catalog
import storage
import webauth
import zipstream
from db import LastAdminError, album_year_sort_key
from matching import display_name, normalize_title, strip_disambiguation
from sourcelookup import InvalidSourceId
from webauth import ROLE_ADMIN, ROLE_USER, ROLES

from sources import SourceUnavailable, spotify_scrape
from sources.lastfm import SIMILAR_MAX
from sources.listenbrainz import (
    DEFAULT_FRESH_SORT,
    DEFAULT_SITEWIDE_RANGE,
    FRESH_SORTS,
    MAX_FRESH_DAYS,
    SITEWIDE_RANGES,
)
from sources.listenbrainz import MAX_LIMIT as LB_CHART_DEPTH
from sync import (
    MAX_IMPORT_COUNT,
    add_and_sync_artist,
    backfill_similar_graph,
    default_parallel_artists,
    enrich_library_genres,
    fetch_tracks_for_single_album,
    fetch_tracks_only_for_artist,
    import_chosen_artist,
    import_lastfm_similar,
    import_lastfm_tag,
    import_listenbrainz_chart,
    import_listenbrainz_fresh,
    import_listenbrainz_releases_chart,
    import_listenbrainz_similar_from_library,
    import_spotify_playlist,
    parse_duration,
    resolve_rate_floors,
    summarize_sync_reports,
    sync_all_artists,
    sync_artist,
    want_popular_for_artist,
)

log = logging.getLogger(__name__)

# A throwaway hash verified against unknown usernames so a failed login costs
# the same PBKDF2 work whether or not the account exists (no user-enumeration
# timing side channel). Computed once at import.
_DUMMY_HASH = webauth.hash_password(secrets.token_urlsafe(16))

# Failed-login throttle (per-username + global sliding windows; see
# webauth.LoginThrottle). Module-level like _DUMMY_HASH; the route tests
# replace it per test so failures don't bleed between cases.
_login_throttle = webauth.LoginThrottle()
# The public listener (SEEKR_PUBLIC_PORT) counts its failures separately, so a
# spray from the internet -- which trips the GLOBAL window -- can't lock the
# tailnet's admins out of signing in, and per-name guessing of "admin" there
# can't throttle the real admin's tailnet login.
_public_login_throttle = webauth.LoginThrottle()
# Current-password checks on My account (email, password) and the forced
# set-password page. A signed-in session could otherwise test guesses at its
# account's password as fast as PBKDF2 allows. Its own instance, keyed by the
# account's username, so a block here never locks anyone out of signing in.
_account_pw_throttle = webauth.LoginThrottle()
# Forgot-password request caps, one per listener for the same reason: an
# internet flood must not stop the tailnet from asking for a link. Global
# windows, deliberately not keyed by client IP (every peer is the Docker
# bridge; per-IP blocking is the edge's job).
_reset_limiter = webauth.ResetRequestLimiter()
_public_reset_limiter = webauth.ResetRequestLimiter()

templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))


def _rel_age(iso: Optional[str]) -> str:
    """Compact age of a stored ISO timestamp for list scanning: 'today',
    '3d', '2w', '8mo', '1y' — or 'never' for a missing value. Timestamps
    are stored naive-UTC; treat them as such."""
    if not iso:
        return "never"
    try:
        dt = datetime.fromisoformat(iso)
    except (TypeError, ValueError):
        return ""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    days = (datetime.now(timezone.utc) - dt).days
    if days < 1:
        return "today"
    if days < 14:
        return f"{days}d"
    if days < 70:
        return f"{days // 7}w"
    if days < 730:
        return f"{days // 30}mo"
    return f"{days // 365}y"


templates.env.filters["rel_age"] = _rel_age


def _initial(name: Optional[str]) -> str:
    """First-letter bucket for the library's drawer dividers: an uppercase
    A–Z, or '#' for names that fold to anything else (digits, symbols,
    non-Latin scripts).

    Bucketed on the `normalize_title` fold, not the raw first character,
    because that is the column both the A–Z rail and the listing's sort use
    (`migrations.ARTIST_ORDER_BY`) — so all three agree by construction.
    Reading the raw character instead put "Ágætis" under '#' while the rail
    and the sort both said A, opening a stray band mid-run.
    """
    if name:
        folded = normalize_title(name)
        ch = folded[:1].upper()
        if "A" <= ch <= "Z":
            return ch
    return "#"


templates.env.filters["initial"] = _initial


# See matching.display_name: bucket folders like '#Compilations' print (and
# file) under their plain name. db.get_artists sorts on the same table, so
# the row lands in the C run rather than ahead of A.
templates.env.filters["display_name"] = display_name


def _mmss(seconds) -> str:
    """Seconds as m:ss, or an empty string when unknown.

    NOT "0:00" for unknown: an unindexed track has no duration, and a zero
    would read as a real one — the same distinction m041 keeps by storing
    NULL rather than 0.
    """
    if not seconds:
        return ""
    total = int(seconds)
    return f"{total // 60}:{total % 60:02d}"


templates.env.filters["mmss"] = _mmss

_STATIC_DIR = Path(__file__).parent / "static"
_static_ver_cache: dict[str, tuple[float, str]] = {}


def static_url(name: str) -> str:
    """Cache-busting URL for a static asset: '/static/app.css?v=<hash>'.

    The version is a short hash of the file's contents, so the URL changes
    only when the file does — a no-op rebuild keeps the browser cache warm,
    but an edited stylesheet is fetched fresh without a manual hard refresh.
    Hashing is memoised on (path, mtime) so renders don't re-read the file.
    On any error (missing file, etc.) fall back to the bare URL."""
    url = f"/static/{name}"
    try:
        path = _STATIC_DIR / name
        mtime = path.stat().st_mtime
        cached = _static_ver_cache.get(name)
        if cached is None or cached[0] != mtime:
            digest = hashlib.md5(path.read_bytes()).hexdigest()[:8]
            cached = (mtime, digest)
            _static_ver_cache[name] = cached
        return f"{url}?v={cached[1]}"
    except OSError:
        return url


templates.env.globals["static_url"] = static_url

# Outbound links to a source's own artist page, and the source's display
# name. Both delegate to artistquery: it already knows how to take these
# URLs apart, and a builder that disagrees with its parser is a bug waiting
# for a paste. Registered as globals rather than filters because the call
# reads as a function of two things, not a transformation of one.
templates.env.globals["source_artist_url"] = artistquery.artist_url
templates.env.globals["source_label"] = artistquery.label

router = APIRouter()

_SEE_OTHER = status.HTTP_303_SEE_OTHER
_MONITOR_MODES = ("all", "selected", "none")
# What an add/import marks Wanted per artist: the whole discography, only
# the albums containing the artist's top-N most-streamed tracks, or nothing.
_WANT_SCOPES = ("all", "popular", "none")

# Related-artists lists: how many owned neighbours to show on an artist page,
# and the page size for the discovery (recommendations) list.
_RELATED_OWNED_LIMIT = 60
_RECOMMENDATIONS_PAGE = 60


def _popular_default(db) -> int:
    """Resolved SEEKR_POPULAR_TRACKS_DEFAULT — prefills the top-N number
    inputs on the add/import pages."""
    return settings_catalog.resolve_typed(db, "SEEKR_POPULAR_TRACKS_DEFAULT") or 10


def _clamp_popular_top_n(value: int) -> Optional[int]:
    """Form convention for the top-N input: anything outside 1–100 (including
    the unposted-field default 0) means 'use the setting default' (None)."""
    return value if 1 <= value <= 100 else None

# Importer job state is module-level (like _DUMMY_HASH) rather than
# app.state: only the routes below touch it, so keeping it here avoids a
# wiring dependency on main.py — a status route can never 500 because a
# main.py from a different version didn't populate app.state.

class _PanelRun:
    """Lock + last-run state for one background job — the private default.

    A panel that is the ONLY door onto its job owns one of these. The scan is
    the exception and is handed `collectionscan.SCAN_RUN` instead, because
    `POST /scan` is a second door onto the same runner.

    `cancelled` is None here and an Event on the scan's run: an importer
    finishes in seconds to minutes and has nothing to interrupt, while a scan
    can walk a collection for hours. Stating it as None rather than leaving
    the attribute off is what lets the renderer ask without sniffing.
    """

    cancelled = None

    def __init__(self, *, cancellable: bool = False):
        self.lock = threading.Lock()
        self.state: dict = {"summary": None, "error": None}
        #: An Event when the job can be interrupted, None when it cannot.
        #: An Event rather than a bool because the request thread sets it
        #: and the job thread reads it. Mirrors ScanRun.cancelled, so
        #: _ImportPanel never has to ask which kind of run it holds.
        self.cancelled = threading.Event() if cancellable else None

    def begin(self) -> bool:
        """Claim the run, clearing any stale cancel. False when one is
        already in flight. Mirrors ScanRun.begin -- the two are the only
        things an _ImportPanel is ever handed, and start() calls this
        without knowing which it holds.

        Cleared on the way IN, not on the way out, for the reason ScanRun
        gives: a cancel landing in the gap between one run finishing and the
        next starting must not stop a run the operator never saw.
        """
        if not self.lock.acquire(blocking=False):
            return False
        if self.cancelled is not None:
            self.cancelled.clear()
        return True

    def request_cancel(self) -> bool:
        """Ask this run to stop at its next boundary. False when it is idle
        or cannot be interrupted. Mirrors ScanRun.request_cancel so a caller
        never has to ask which kind of run it is holding."""
        if self.cancelled is None or not self.lock.locked():
            return False
        self.cancelled.set()
        return True


class _ImportPanel:
    """Lock + last-run state + render bundle for one background importer.

    Every importer panel follows the same choreography: the POST handler
    validates its form and calls start(), which refuses to double-start
    (non-blocking lock acquire), runs the import in a background task that
    stores its outcome and releases the lock; the GET partial polls every 2s
    while running (204 mid-run so htmx skips the swap) and renders the
    stored outcome once idle. Handlers keep their bespoke form parsing —
    this class owns everything after validation.

    Like the module-level dicts it replaces, `state` is replaced wholesale
    (never mutated) so readers always see a consistent snapshot.

    `extra_ctx` maps template variable -> state key for panel-specific
    context (e.g. the chart panel renders `chart_range` from state["range"]).

    `run` shares the lock and the state with another surface onto the SAME
    job, instead of the panel owning a private pair. Only the scan needs it,
    and it needs it badly: `POST /scan` is a second door onto one runner, and
    while each door held its own lock "one scan at a time" was true of each
    and false between them -- two runs writing ownership, manifests, genres
    and signatures for overlapping album ids, each recording a signature cache
    reflecting work the other had partly done. Every importer panel keeps its
    own, which is right: they are the only door onto their job, and any pair
    of them may legitimately run at once.
    """

    def __init__(self, template: str,
                 extra_ctx: Optional[dict[str, str]] = None,
                 run=None, cancellable: bool = False,
                 fail_message: str = "Import failed — check the server logs."):
        self._run = (run if run is not None
                     else _PanelRun(cancellable=cancellable))
        self._template = template
        self._extra_ctx = extra_ctx or {}
        #: What a crashed run tells the operator. A default rather than a
        #: required argument because six of the nine panels really are
        #: imports; the scan and the Fill discographies sweep are not, and
        #: telling someone who pressed "Scan collection" that an import
        #: failed sends them looking for an import that never ran.
        self._fail_message = fail_message

    # The lock and the state live on `_run` so a shared one is shared in
    # earnest -- delegating rather than copying is what stops the two surfaces
    # drifting back apart the moment one of them reassigns `state`.
    @property
    def lock(self):
        return self._run.lock

    @property
    def state(self) -> dict:
        return self._run.state

    @state.setter
    def state(self, value: dict) -> None:
        self._run.state = value

    def request_cancel(self) -> bool:
        """Ask this panel's job to stop. False when it is idle, or when the
        job is not the kind that can be interrupted."""
        return self._run.request_cancel()

    def _claim(self) -> bool:
        """Take the lock for a new run, clearing any stale cancel first.

        False when a run is already in flight.

        Delegated to the run rather than done here, so the clear-on-the-way-in
        policy has ONE statement. Both kinds of run own it (_PanelRun.begin
        and ScanRun.begin), and the scan's is reached by main.py's JSON
        `POST /scan` as well -- a copy of the rule in the panel is a copy
        that can drift from the door next to it.

        The clear is the whole point of routing every start through here.
        Only `POST /scan` used to call begin(); the UI reached the runner
        through start() below, which acquired the lock directly. So a scan
        cancelled from /ui/scan left the Event set, and the NEXT scan
        started from the page saw should_stop() true on its first folder and
        stopped at once, reporting a cancellation nobody asked for.
        """
        return self._run.begin()

    @property
    def should_stop(self):
        """The predicate the job polls to learn whether a stop was asked for.

        Handed to the job the same way `progress` is, so a panel with a
        substituted run (a test's, say) drives its own job rather than the
        module-level one. Always false for a job that cannot be cancelled.
        """
        cancel = self._run.cancelled
        return cancel.is_set if cancel is not None else (lambda: False)

    def _extra(self, state: dict) -> dict:
        return {var: state.get(key)
                for var, key in self._extra_ctx.items()}

    def _render(self, request: Request, *, running: bool,
                summary: Optional[dict] = None,
                error: Optional[str] = None, **extra) -> Response:
        # The settings this panel's import ran with, so a one-click add from
        # the ambiguity list can reproduce them exactly. First-class rather
        # than per-panel extra_ctx: every importer that reaches
        # _import_artist_list has all three, so mapping them seven times
        # would be seven chances to forget one.
        #
        # The defaults are the SAFE reading of "this panel never recorded
        # them", not the common one: monitor everything, want nothing. A
        # default of want_scope="all" would turn a missing key into a
        # library-wide download.
        state = self.state
        cancel = self._run.cancelled
        return templates.TemplateResponse(
            request, self._template,
            _ctx(request, running=running, summary=summary, error=error,
                 # None for every job that cannot be interrupted, so a template
                 # can offer the button only where it means something. Only
                 # meaningful mid-run, like `progress`.
                 cancellable=cancel is not None,
                 cancelling=bool(running and cancel is not None
                                 and cancel.is_set()),
                 # Only meaningful mid-run: an idle panel renders its summary,
                 # and a stale count beside a finished result would read as an
                 # import still in flight.
                 progress=state.get("progress") if running else None,
                 import_monitor_mode=state.get("monitor_mode") or "all",
                 import_want_scope=state.get("want_scope") or "none",
                 import_popular_top_n=state.get("popular_top_n"),
                 import_fetch_genres=bool(state.get("fetch_genres")),
                 **extra),
        )

    def error_response(self, request: Request, msg: str) -> Response:
        """A rejected submit (stale CSRF, bad input): show the error while
        reporting the real lock state, so a running panel keeps polling."""
        running = self.lock.locked()
        state = self.state
        if running:
            # Remembered, not just rendered. This message has to stay visible
            # for the rest of the run, and the progress counter swaps the
            # panel every time the count moves — a message that lived only in
            # this one response would be gone within 2s. Cleared for free when
            # the run replaces the state with its summary.
            self.state = state = {**state, "form_error": msg}
        return self._render(request, running=running, error=msg,
                            **self._extra(state))

    def poll_response(self, request: Request, poll: int,
                      seen: int = -1) -> Response:
        # Lock first, then state: read the other way around, a run finishing
        # between the two reads would render idle with the stale pre-run
        # state (blank summary) and, with no poll attribute on the idle
        # panel, the finished result would never appear without a reload.
        running = self.lock.locked()
        state = self.state
        if poll and running:
            # Mid-run 2s poll. 204 makes htmx skip the swap, so the aria-live
            # region isn't re-announced (and the pulse animation isn't
            # restarted) every 2s for the length of the run.
            #
            # `seen` is the count the polling panel currently displays, so
            # that saving survives the progress counter: the swap happens
            # only when the number has actually moved, not every tick. A run
            # that has reported no count yet (the importer's pre-phase —
            # playlist scrape, chart fetch) compares -1 to the client's
            # default -1 and 204s exactly as it always did.
            progress = state.get("progress")
            done = progress["done"] if progress else -1
            if done == seen:
                return Response(status_code=204)
        return self._render(
            request, running=running,
            # While running, the state holds no outcome yet; gate anyway so
            # a stale read can't flash the previous run's result mid-import.
            summary=None if running else state.get("summary"),
            # Mid-run the only error that can exist is a rejected submit
            # (see error_response); the run's own error belongs to the idle
            # panel that reports its outcome.
            error=state.get("form_error") if running else state.get("error"),
            **self._extra(state),
        )

    def start(self, background_tasks: BackgroundTasks, request: Request,
              run_state: dict,
              # progress is (done, total, label=None) since the sweep began
              # naming the artist in flight; `...` because the six importers
              # still call it with two arguments and both shapes are correct.
              job: Callable[[Callable[..., None]], dict],
              fail_log: str,
              friendly_error: Optional[
                  Callable[[Exception], Optional[str]]] = None,
              busy_response: Optional[Callable[[], Response]] = None,
              ) -> Response:
        """Begin a run, or show the already-running panel if one is active.

        `job` is handed a `progress(done, total)` callback to pass to whatever
        importer it calls. Handing it in rather than letting the route close
        over one is what keeps the counter a property of the panel: every
        panel gets the same wiring, and an importer that forgets to forward it
        fails a test rather than silently rendering a static panel forever.

        `friendly_error` maps an expected exception to a user-facing message
        (logged at WARNING, not as a traceback); return None to fall through
        to the generic failed-run handling. The Spotify importer uses it for
        SpotifyScrapeError.

        `busy_response` replaces the default already-running render. The six
        importer panels want the default: they have one form, the response
        lands in the panel itself, and showing the running import's status is
        exactly right. The one-click add does not — its response replaces the
        individual button that was clicked, so naming the *running* add there
        would tell the operator a different artist is being added in place of
        the one they chose. Taken inside the failed acquire, so there is no
        window between testing the lock and answering.
        """
        if not self._claim():
            if busy_response is not None:
                return busy_response()
            # An import is already running; show its status and keep polling.
            return self._render(request, running=True,
                                **self._extra(self.state))
        self.state = {**run_state, "summary": None, "error": None}

        def _progress(done: int, total: int,
                      label: Optional[str] = None) -> None:
            # Replaced wholesale, never mutated — the same discipline every
            # other write to `state` follows, so a poll can never catch a
            # half-updated snapshot. Called only from the importer's
            # collection loop, so there is one writer.
            # form_error is carried across: a rejected submit's message must
            # survive the counter's own updates, which is the whole reason
            # error_response stores it rather than only rendering it.
            # `label` is optional and defaults to None: the six importer
            # panels call this with two arguments and must keep working.
            self.state = {**run_state, "summary": None, "error": None,
                          "form_error": self.state.get("form_error"),
                          "progress": {"done": done, "total": total,
                                       "label": label}}

        def _run() -> None:
            try:
                summary = job(_progress)
                self.state = {**run_state, "summary": summary, "error": None}
            except Exception as exc:
                msg = friendly_error(exc) if friendly_error else None
                if msg is not None:
                    log.warning("%s: %s", fail_log, exc)
                else:
                    log.exception(fail_log)
                    msg = self._fail_message
                self.state = {**run_state, "summary": None, "error": msg}
            finally:
                self.lock.release()

        background_tasks.add_task(_run)
        return self._render(request, running=True, **self._extra(run_state))


# One panel per importer — each with its own lock, so any pair can run
# independently without clobbering the other's status panel (the same
# single-running-job-per-kind contract the hand-rolled quartets enforced).
_lastfm_panel = _ImportPanel("_lastfm_status.html",
                             extra_ctx={"tag": "tag"})
_lastfm_similar_panel = _ImportPanel("_lastfm_similar_status.html",
                                     extra_ctx={"seed_artist": "seed_artist"})
_lb_library_panel = _ImportPanel("_listenbrainz_library_status.html")
_lb_chart_panel = _ImportPanel("_listenbrainz_chart_status.html",
                               extra_ctx={"chart_range": "range"})
_lb_releases_chart_panel = _ImportPanel(
    "_listenbrainz_releases_chart_status.html",
    extra_ctx={"chart_range": "range"})
_lb_fresh_panel = _ImportPanel("_listenbrainz_fresh_status.html",
                               extra_ctx={"fresh_days": "days"})
_spotify_panel = _ImportPanel("_spotify_status.html",
                              extra_ctx={"playlist": "playlist"})
# One-click add of a candidate an importer refused to choose between. Its own
# lock, so it neither blocks nor is blocked by a running import — the operator
# works through the refusal list while the next import runs.
_ambiguous_add_panel = _ImportPanel("_ambiguous_add_status.html",
                                    extra_ctx={"added_name": "name"})
# Fill discographies — the inward-facing counterpart to the importers above.
# Its own lock, like every other panel: the per-source rate budget is enforced
# at the lane pool (sources/_lanes.py), not here, so there is no reason to
# make a member's sweep mutually exclusive with an admin's manual sync. The
# empty-artists sweep takes _artist_sync_lock for historical reasons; this one
# deliberately does not.
# cancellable: unlike the six importers, this job has no upper bound. A
# member can ask it to sweep every thin artist in the library, each one a
# rate-limited network fetch, so "stop" has to mean something short of
# restarting the container.
# extra_ctx carries `fill_total` alone: _fill_status.html needs the size the
# run STARTED with to say "stopped after 12 of 400", which the summary does
# not record. max_owned was mapped here too and read nowhere -- the summary
# line describes the run by what it did, not by the filter that chose it.


def _new_fill_panel() -> _ImportPanel:
    """Build the Fill discographies panel.

    A factory, alone among the nine, because this is the one panel the tests
    rebuild: the lock and the last-run state are module-level, so a run left
    behind by one test makes the next one's start() refuse, and each class
    that drives a sweep replaces the global with a fresh one.

    Rebuilding it by hand meant re-typing the arguments at every such site,
    and every argument is load-bearing in a way a copy silently drops.
    `cancellable=True` already went missing from one fixture, which handed
    every test in that class a panel whose should_stop was a constant False
    and which rendered no Stop button -- web.py could have lost the flag
    outright and those tests would still have passed. A fixture that calls
    this gets whatever the shipped panel gets.
    """
    return _ImportPanel("_fill_status.html", cancellable=True,
                        extra_ctx={"fill_total": "total"},
                        fail_message="Sweep failed — check the server logs. "
                                     "Anything already marked wanted stays "
                                     "marked.")


_fill_panel = _new_fill_panel()
# The Lock objects under their historical names — tests hold these.
_lastfm_import_lock = _lastfm_panel.lock
_lastfm_similar_import_lock = _lastfm_similar_panel.lock
_lb_library_import_lock = _lb_library_panel.lock
_lb_chart_import_lock = _lb_chart_panel.lock
_lb_releases_chart_import_lock = _lb_releases_chart_panel.lock
_lb_fresh_import_lock = _lb_fresh_panel.lock
_spotify_import_lock = _spotify_panel.lock
_ambiguous_add_lock = _ambiguous_add_panel.lock

# ListenBrainz library-wide genre backfill — admin-only, one job at a time.
# progress holds {done, total, albums_tagged} while running.
_lb_genres_import_lock = threading.Lock()
_lb_genres_import_state: dict = {
    "summary": None, "error": None, "progress": None,
}

# Similar-artist graph backfill (the Discover page's empty-state action) —
# admin-only, one job at a time. sync.backfill_similar_graph does a single
# resumable batch, so filling a whole library is a loop over it fed by each
# batch's `last_id` cursor (the same driver tools/backfill_similar.py runs from
# the host). That walks every monitored artist through the rate-limited
# sources, so it can never run inside a request. progress holds
# {processed, stored, remaining} and is updated after every batch.
_similar_backfill_lock = threading.Lock()
_similar_backfill_state: dict = {
    "summary": None, "error": None, "progress": None,
}
# Artists per batch. Matches tools/backfill_similar.py's default: big enough
# that the per-batch DB round trips are noise against the source fetches,
# small enough that the progress counter moves visibly.
_SIMILAR_BACKFILL_BATCH = 200

# Library is paged so a 15k-artist collection renders a bounded slice up
# front and streams the rest in on scroll (HTMX `revealed` sentinel) instead
# of laying out the whole list — and zero cover images, to spare source
# bandwidth. PAGE_SIZE rows land per request.
PAGE_SIZE = 120
_ALPHABET = [*"ABCDEFGHIJKLMNOPQRSTUVWXYZ", "#"]


def _norm_letter(value: str) -> str:
    """Validate the A–Z jump-rail param; anything off the rail means 'all'."""
    v = (value or "").strip().upper()
    return v if v in _ALPHABET else ""


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _ui_enabled(db) -> bool:
    """The UI is usable once at least one account exists. main bootstraps an
    `admin` from SEEKR_UI_PASSWORD on startup, so a configured password yields
    a usable UI; accounts created via the Users page keep it usable even if
    the env password is later cleared."""
    return db.count_users() > 0


def _csrf_value_ok(request: Request, token: str) -> bool:
    expected = request.session.get("csrf", "")
    # Compare as bytes: compare_digest on str raises TypeError for non-ASCII,
    # and the token is caller-supplied — a stray value must fail, not 500.
    return bool(expected) and secrets.compare_digest(
        (token or "").encode("utf-8"), expected.encode("utf-8")
    )


def _csrf_header_ok(request: Request) -> bool:
    """CSRF check for HTMX requests, which carry the token as a header."""
    return _csrf_value_ok(request, request.headers.get("X-CSRF-Token", ""))


def _role(request: Request) -> str:
    """Current session role. Login always stores one and the middleware
    revokes sessions it can't validate, so the admin default applies only to
    requests authorised without a session at all — i.e. X-API-Key callers
    hitting UI paths, who are full-trust like the rest of the keyed API."""
    return request.session.get("role") or ROLE_ADMIN


def _is_admin(request: Request) -> bool:
    return _role(request) == ROLE_ADMIN


def _is_member(request: Request) -> bool:
    """True for the full-feature groups (admin + user) — i.e. everyone who
    sees the whole discography and may mark things wanted, as opposed to a
    downloader who is pinned to owned albums."""
    return _role(request) in (ROLE_ADMIN, ROLE_USER)


def _caps(request: Request) -> dict:
    """Permission flags for the templates, derived from the session role.

    Three groups:
      - admin       — everything (is_admin).
      - user        — see all albums, mark wanted, use Add/Last.fm/Wanted;
                      but no own/un-want/monitor/sync/delete/settings.
      - downloader  — owned albums + downloads only.
    Admin-only controls just test `is_admin`; the rest use the named flags."""
    admin = _is_admin(request)
    member = _is_member(request)
    return {
        "role": _role(request),
        "is_admin": admin,
        # admin + user
        "can_want": member,
        "can_add": member,
        "can_lastfm": member,
        "can_spotify": member,
        "can_wanted": member,
        "can_imports": member,
        "can_recommendations": member,
        "show_all_albums": member,
        # admin only
        "can_own": admin,
        "can_unwant": admin,
        "can_monitor": admin,
        "can_sync": admin,
        "can_delete_artist": admin,
    }


# What a blocked artist's page may offer, on top of whatever the role allows.
# Withdrawn rather than tested again in each template: one decision covers the
# sync panel, both want buttons and the monitor-mode control, and a capability
# that is False can only ever narrow what a role could already do.
#
# `can_unwant` is withdrawn too — a frozen page shows no unowned releases, so
# an "Un-want all" button on it acts on nothing the operator can see. Its ROUTE
# is deliberately left unguarded, unlike the others: un-wanting is the repair
# action for rows wanted before the block landed, and it becomes reachable
# again the moment the block is deleted.
_FROZEN_CAPS = {
    "can_want": False,
    "can_wanted": False,
    "can_unwant": False,
    "can_sync": False,
    "can_monitor": False,
}


def _ctx(request: Request, **extra) -> dict:
    """Template context with the session CSRF token and role/permission flags
    always available (for the <body> hx-headers, hidden form fields, and the
    permission gating in base.html and the artist templates)."""
    ctx = {
        "csrf": request.session.get("csrf", ""),
        "name": request.session.get("name", ""),
    }
    ctx.update(_caps(request))
    ctx.update(extra)
    return ctx


# Sort keys exposed by the album table's column headers, mapped to a
# Python sort key over the album dicts. Year sorts albums without a year
# last (in ascending order); ties fall back to title for a stable view.
_ALBUM_SORTS = {
    # Shared with db.next_owned_album so the player's "next album" and this
    # page can never disagree about year order.
    "year": album_year_sort_key,
    "title": lambda a: (a["title"] or "").lower(),
    "type": lambda a: ((a["release_type"] or "").lower(), (a["title"] or "").lower()),
}
_OWNED_FILTERS = ("all", "owned", "missing")
# Rows per scroll-in page. Keeps the first paint small — unpaged, The Rolling
# Stones' 2,125 releases rendered as 36,245 DOM nodes and 2.4 MB of HTML in
# 4.9 s — while being enough that an ordinary discography arrives whole in one
# or two pages.
_ALBUM_PAGE = 100
# Canonical display order for the release-type filter dropdown — the common
# types first, then the rest. Only types actually present on the artist are
# offered, so the menu never lists an option that filters to nothing.
_RELEASE_TYPE_ORDER = (
    "Album", "EP", "Single", "Compilation", "Live",
    "Soundtrack", "Remix", "Mixtape", "Demo", "Other",
)


@dataclass(frozen=True)
class AlbumPage:
    """One page of an artist's albums plus the state needed to render around it.

    A dataclass rather than a tuple because this grew to nine values consumed
    positionally at seven sites, and two tests were already reading the wrong
    field via tail-relative `*_` slicing without failing.

    `albums` is the requested slice. `total` is the count after filtering but
    before slicing, and `has_more` says whether rows follow the slice — the
    scroll sentinel needs both. `release_types` and `has_downloadable` describe
    the artist's *whole* discography, not the page: the type dropdown must not
    empty itself as you filter with it, and ?owned=missing must not hide the
    download button. The rest is the caller's own request, normalised.
    """

    albums: list[dict]
    sort: str
    direction: str
    owned: str
    rtype: str
    release_types: list[str]
    has_downloadable: bool
    total: int
    has_more: bool
    # Counts for the artist's WHOLE discography, unaffected by any filter or by
    # paging. The hero describes the artist, not the current view, so it must
    # not use len(albums) — that silently became the page size once paging
    # landed and the hero started claiming "100 releases" for a 2,125-release
    # artist.
    total_all: int
    owned_all: int


def _prepare_albums(
    db,
    artist_id: int,
    sort: str,
    direction: str,
    owned: str,
    rtype: str = "all",
    q: str = "",
    offset: int = 0,
    limit: int | None = None,
    owned_only: bool = False,
) -> AlbumPage:
    """Fetch an artist's albums, apply the requested owned / release-type /
    title filters and the column sort, and return one page of the result.

    See :class:`AlbumPage` for what comes back.

    The slice happens in Python, after the sort, because the sort keys are
    Python callables (``_ALBUM_SORTS``) rather than SQL. The win is not the
    fetch — it is not *rendering* 2,125 rows: unpaged, The Rolling Stones' page
    was 36,245 DOM nodes and 2.4 MB of HTML. If the fetch itself later becomes
    the bottleneck, that is a db.py change, not a change here.

    ``owned_only`` is what a blocked artist's page passes. Its unowned
    discography is hidden rather than deleted, and ``total_all`` / ``owned_all``
    are computed from what comes back here — so the filter has to happen at the
    fetch, not as one more entry in ``_OWNED_FILTERS`` below, or the hero would
    describe releases the page refuses to show.
    """
    if sort not in _ALBUM_SORTS:
        sort = "year"
    if direction not in ("asc", "desc"):
        direction = "asc"
    if owned not in _OWNED_FILTERS:
        owned = "all"

    albums = db.get_albums_for_artist(artist_id, owned_only=owned_only)
    # Release types present on the artist, in canonical order — the options
    # the dropdown offers. Computed before any filtering so the menu is stable
    # regardless of the active owned/type/title filter.
    present = {a["release_type"] for a in albums if a["release_type"]}
    release_types = [t for t in _RELEASE_TYPE_ORDER if t in present]
    if rtype not in present:
        rtype = "all"
    # Likewise computed over the full list, before the filters below prune it.
    has_downloadable = any(a["owned"] and a.get("path") for a in albums)
    total_all = len(albums)
    owned_all = sum(1 for a in albums if a["owned"])

    if owned == "owned":
        albums = [a for a in albums if a["owned"]]
    elif owned == "missing":
        albums = [a for a in albums if not a["owned"]]
    if rtype != "all":
        albums = [a for a in albums if a["release_type"] == rtype]
    needle = (q or "").strip().casefold()
    if needle:
        albums = [a for a in albums if needle in (a["title"] or "").casefold()]
    albums.sort(key=_ALBUM_SORTS[sort], reverse=(direction == "desc"))

    total = len(albums)
    offset = max(0, offset)
    page = albums[offset:] if limit is None else albums[offset:offset + limit]
    return AlbumPage(
        albums=page,
        sort=sort,
        direction=direction,
        owned=owned,
        rtype=rtype,
        release_types=release_types,
        has_downloadable=has_downloadable,
        total=total,
        has_more=offset + len(page) < total,
        total_all=total_all,
        owned_all=owned_all,
    )


def _tracks_ctx(db, albums: list[dict], tracks: str) -> dict:
    """Context for the albums table's expand-all-tracks state: the normalized
    `tracks` flag plus, when expanded, every listed album's panel content —
    the audition variant (playable on-disk files) for owned albums with
    streamable audio, the stored track listing from one bulk query for the
    rest. The expand-all control re-renders the fragment with ?tracks=all
    instead of firing one /tracks request per album row — the state rides the
    fragment params exactly like sort and the filters, so it survives
    filter/sort changes for free."""
    tracks = "all" if tracks == "all" else "none"
    if tracks != "all":
        return {"tracks": tracks, "tracks_by_album": {},
                "audition_by_album": {}}
    audition = {}
    store = storage.get_storage(db)
    if store is not None and store.available():
        # One read for the page, not one per row: expand-all renders a whole
        # table of albums, which is why get_tracks_for_albums exists beside
        # get_album_tracks and why this needs the same treatment.
        tag_map = db.get_album_track_tags_bulk(
            [a["id"] for a in albums if a["owned"]])
        for a in albums:
            if not a["owned"]:
                continue
            files = _audition_files(store.list_album(a),
                                    tag_map.get(a["id"]))
            if any(f["playable"] for f in files):
                # The token is fresh but deliberately NOT stashed: expanding
                # all tracks would otherwise push one plan per owned album
                # into the shared cache, evicting pending download plans
                # (_PLAN_MAX). The stream endpoint's cache-miss self-heal
                # re-walks and stashes under this token on the first track
                # actually played, so only auditioned albums occupy slots.
                audition[a["id"]] = {
                    "files": files,
                    "stream_base": (f"/ui/albums/{a['id']}/stream"
                                    f"?plan={secrets.token_urlsafe(16)}"),
                }
    tracks_by_album = db.get_tracks_for_albums(
        [a["id"] for a in albums if a["id"] not in audition])
    return {"tracks": tracks, "tracks_by_album": tracks_by_album,
            "audition_by_album": audition}


def _albums_fragment(
    request: Request,
    db,
    artist: dict,
    sort: str = "year",
    direction: str = "asc",
    owned: str = "all",
    rtype: str = "all",
    tracks: str = "none",
    q: str = "",
    offset: int = 0,
) -> Response:
    """Render the albums table — the HTMX swap target shared by the sort
    headers, the owned/type/title filters, the expand-all-tracks toggle, and
    the monitor-mode and want-all actions.

    offset 0 renders the whole table (chrome plus the first page); a positive
    offset renders rows only, because that request comes from the scroll
    sentinel appending to a table already on the page.
    """
    offset = max(0, offset)
    # Same freeze as artist_detail — this fragment is the same table, reached
    # by a sort header or the scroll sentinel, and it must not become the way
    # back to a hidden release or a want button.
    blocked = bool(artist.get("blocked"))
    if blocked:
        owned = "owned"
    page = _prepare_albums(
        db, artist["id"], sort, direction, owned, rtype,
        q=q, offset=offset, limit=_ALBUM_PAGE, owned_only=blocked,
    )
    return templates.TemplateResponse(
        request,
        "_albums_page.html" if offset else "_albums_table.html",
        {
            "artist": artist,
            **_albums_ctx(page, q, offset),
            "downloads_enabled": _downloads_enabled(request),
            **_tracks_ctx(db, page.albums, tracks),
            **_caps(request),
            **(_FROZEN_CAPS if blocked else {}),
        },
    )


def _albums_ctx(page: AlbumPage, q: str, offset: int) -> dict:
    """The album-table template context derived from an :class:`AlbumPage`.

    Shared by every site that renders the table or a page of it — the artist
    page, the fragment endpoint, and the sync-status out-of-band refresh — so
    the sentinel's `offset`/`has_more` and the filter's `q` can't be wired up
    correctly in one place and forgotten in another.
    """
    return {
        "albums": page.albums,
        "sort": page.sort,
        "dir": page.direction,
        "owned": page.owned,
        "rtype": page.rtype,
        "release_types": page.release_types,
        "q": q,
        "offset": offset,
        "total": page.total,
        "has_more": page.has_more,
        "next_offset": offset + len(page.albums),
        "total_all": page.total_all,
        "owned_all": page.owned_all,
    }


# ---------------------------------------------------------------------------
# Auth
# ---------------------------------------------------------------------------


@router.get("/", include_in_schema=False)
def root() -> RedirectResponse:
    return RedirectResponse("/ui", status_code=_SEE_OTHER)


@router.get("/login", include_in_schema=False)
def login_form(request: Request):
    if request.session.get("authed"):
        return RedirectResponse("/ui", status_code=_SEE_OTHER)
    db = request.app.state.db
    return templates.TemplateResponse(
        request,
        "login.html",
        {"ui_enabled": _ui_enabled(db), "error": None,
         "mail_enabled": _mail_enabled(db),
         "reset_done": request.query_params.get("reset") == "done"},
    )


@router.post("/login", include_in_schema=False)
def login_submit(
    request: Request,
    username: str = Form(""),
    password: str = Form(""),
):
    db = request.app.state.db
    if not _ui_enabled(db):
        return templates.TemplateResponse(
            request,
            "login.html",
            {"ui_enabled": False, "error": None},
            status_code=status.HTTP_403_FORBIDDEN,
        )
    username = username.strip()
    public = webauth.is_public_listener(request)
    throttle = _public_login_throttle if public else _login_throttle
    retry = throttle.retry_after(username)
    if retry:
        return templates.TemplateResponse(
            request,
            "login.html",
            {
                "ui_enabled": True,
                "error": "Too many failed attempts — try again in "
                         f"{retry} seconds.",
                "mail_enabled": _mail_enabled(db),
            },
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            headers={"Retry-After": str(retry)},
        )
    user = db.get_user_by_username(username)
    # Verify even when the user is missing, against a throwaway hash, so the
    # response time doesn't reveal whether a username exists.
    stored = user["password_hash"] if user else _DUMMY_HASH
    password_ok = webauth.verify_password(password, stored)
    # A disabled account is rejected exactly like a wrong password — same
    # generic message, same throttle record — so the response doesn't reveal
    # to an outside caller (even one holding the right password) that the
    # account exists but is suspended. The password is verified first either
    # way, so timing can't separate the two cases.
    # On the public listener only PUBLIC_LISTENER_ROLES may sign in. Refused
    # with the same generic message as a wrong password: saying "use the
    # tailnet" would confirm to an internet caller that they hold a valid
    # admin/user password. The operator gets the real reason in the log.
    role_refused = (
        public and password_ok and user is not None
        and user["role"] not in webauth.PUBLIC_LISTENER_ROLES
    )
    if role_refused:
        log.warning(
            "refused public-listener sign-in for %r: role %r may only sign "
            "in over the private listener", user["username"], user["role"])
    # A temporary password left unused past its lifetime stops working. Same
    # generic refusal as a wrong password (the caller might not be its owner);
    # the operator gets the reason in the log, the owner asks for a new one
    # or resets by email.
    temp_expired = (
        password_ok and user is not None and not user["disabled"]
        and not role_refused
        and webauth.temp_password_expired(user, mailer.temp_password_days(db))
    )
    if temp_expired:
        log.warning("refused sign-in for %r: temporary password expired",
                    username)
    if (not password_ok or user is None or user["disabled"] or role_refused
            or temp_expired):
        throttle.record_failure(username)
        return templates.TemplateResponse(
            request,
            "login.html",
            {"ui_enabled": True, "error": "Incorrect username or password.",
             "mail_enabled": _mail_enabled(db)},
            status_code=status.HTTP_401_UNAUTHORIZED,
        )
    throttle.record_success(username)
    request.session.clear()
    request.session["authed"] = True
    request.session["user_id"] = user["id"]
    request.session["name"] = user["name"]
    request.session["role"] = user["role"]
    # Password-hash fingerprint: the auth middleware re-checks it on every
    # request, so a password reset revokes this session immediately.
    request.session["pwfp"] = webauth.hash_fingerprint(user["password_hash"])
    request.session["csrf"] = secrets.token_urlsafe(32)
    if user["must_change_password"]:
        return RedirectResponse(webauth.MUST_CHANGE_PATH, status_code=_SEE_OTHER)
    return RedirectResponse("/ui", status_code=_SEE_OTHER)


def _after_password_change(request: Request, user: dict, new_hash: str) -> None:
    """Bookkeeping after `user`'s password became `new_hash`.

    Refreshes this session's fingerprint when the account is the session's
    own, so changing your password doesn't sign you out mid-page (every
    OTHER session of the account is revoked on its next request by the
    middleware's check). Then sends the password-changed notice, when mail is
    configured and the account has an email on file -- in the background, so
    a slow relay never holds up the response."""
    if user["id"] == request.session.get("user_id"):
        request.session["pwfp"] = webauth.hash_fingerprint(new_hash)
    email = user.get("email")
    if not email:
        return
    cfg = mailer.load_config(request.app.state.db)
    if cfg is None:
        return
    subject, body = mailer.password_changed_message(user["username"])
    mailer.send_in_background(cfg, email, subject, body)


def _session_user(request: Request) -> Optional[dict]:
    """The signed-in account's live row, or None for no session (an API-key
    caller) or a vanished row. Reuses the row the auth middleware loaded for
    this request (request.state.session_user) when it is the same account."""
    user_id = request.session.get("user_id")
    if user_id is None:
        return None
    cached = getattr(request.state, "session_user", None)
    if cached is not None and cached["id"] == user_id:
        return cached
    return request.app.state.db.get_user(user_id)


def _set_password_page(request: Request, error: Optional[str] = None,
                       status_code: int = status.HTTP_200_OK,
                       headers: Optional[dict] = None):
    return templates.TemplateResponse(
        request,
        "set_password.html",
        {"csrf": request.session.get("csrf", ""), "error": error,
         "min_len": _MIN_PASSWORD_LEN},
        status_code=status_code,
        headers=headers,
    )


_TOO_MANY = status.HTTP_429_TOO_MANY_REQUESTS


def _too_many_attempts(retry: int) -> tuple[str, dict]:
    """The 429 copy and header for a blocked current-password check."""
    return (f"Too many attempts — try again in {retry} seconds.",
            {"Retry-After": str(retry)})


@router.get(webauth.MUST_CHANGE_PATH, include_in_schema=False)
def set_password_form(request: Request):
    user = _session_user(request)
    if user is None or not user["must_change_password"]:
        return RedirectResponse("/ui", status_code=_SEE_OTHER)
    return _set_password_page(request)


@router.post(webauth.MUST_CHANGE_PATH, include_in_schema=False)
def set_password_submit(
    request: Request,
    password: str = Form(""),
    confirm: str = Form(""),
    csrf: str = Form(""),
):
    if not _csrf_value_ok(request, csrf):
        return Response(status_code=status.HTTP_403_FORBIDDEN)
    user = _session_user(request)
    if user is None or not user["must_change_password"]:
        return RedirectResponse("/ui", status_code=_SEE_OTHER)
    _BAD = status.HTTP_400_BAD_REQUEST
    if len(password) < _MIN_PASSWORD_LEN:
        return _set_password_page(
            request,
            error=f"Password must be at least {_MIN_PASSWORD_LEN} characters.",
            status_code=_BAD,
        )
    if password != confirm:
        return _set_password_page(
            request, error="The two passwords don't match.", status_code=_BAD)
    # The same-as-temporary check is a verify against the account's hash, so
    # it shares My account's throttle; a rejected (same) password counts as a
    # failed attempt.
    refused = _throttled_password_check(
        user["username"],
        failed=lambda: webauth.verify_password(password,
                                               user["password_hash"]),
        error="Choose a password different from the temporary one.",
        page=lambda **kw: _set_password_page(request, **kw))
    if refused is not None:
        return refused
    new_hash = webauth.hash_password(password)
    request.app.state.db.update_user_password(user["id"], new_hash,
                                              temporary=False)
    _after_password_change(request, user, new_hash)
    return RedirectResponse("/ui", status_code=_SEE_OTHER)


def _notify_email_change(db, user: dict, new_email: Optional[str]) -> None:
    """Tell the OLD address that the account's email changed, when mail is
    configured and the old address is set and really differs (compared
    case-insensitively) from the new one. Background send, never raises."""
    old = user.get("email")
    if not old or (new_email and old.lower() == new_email.lower()):
        return
    cfg = mailer.load_config(db)
    if cfg is None:
        return
    subject, body = mailer.email_changed_message(user["username"], new_email)
    mailer.send_in_background(cfg, old, subject, body)


def _account_page(request: Request, user: dict, *,
                  error: Optional[str] = None, saved: str = "",
                  status_code: int = status.HTTP_200_OK,
                  headers: Optional[dict] = None):
    # The email resets the password only where the forgot flow serves this
    # account: a public-listener role, with mail configured.
    email_resets = (user["role"] in webauth.PUBLIC_LISTENER_ROLES
                    and _mail_enabled(request.app.state.db))
    return templates.TemplateResponse(
        request,
        "account.html",
        _ctx(request, nav_active="account", account=user, error=error,
             saved=saved, min_len=_MIN_PASSWORD_LEN,
             email_resets=email_resets),
        status_code=status_code,
        headers=headers,
    )


def _throttled_password_check(username: str, *, failed: Callable[[], bool],
                              error: str,
                              page: Callable[..., Response]
                              ) -> Optional[Response]:
    """A password verify behind _account_pw_throttle. None when `failed()`
    is false (recorded as a success); otherwise `page(error=, status_code=,
    headers=)` -- 429 while blocked, checked before any verify, or 400 with
    `error` for a failed check, counted."""
    throttle = _account_pw_throttle
    retry = throttle.retry_after(username)
    if retry:
        msg, headers = _too_many_attempts(retry)
        return page(error=msg, status_code=_TOO_MANY, headers=headers)
    if failed():
        throttle.record_failure(username)
        return page(error=error, status_code=status.HTTP_400_BAD_REQUEST)
    throttle.record_success(username)
    return None


def _current_password_ok(request: Request, user: dict,
                         current_password: str) -> Optional[Response]:
    """Check My account's current-password field (_throttled_password_check).
    None when it is right; otherwise the page to return."""
    return _throttled_password_check(
        user["username"],
        failed=lambda: not webauth.verify_password(current_password,
                                                   user["password_hash"]),
        error="Current password is incorrect.",
        page=lambda **kw: _account_page(request, user, **kw))


@router.get("/ui/account", include_in_schema=False)
def account_page(request: Request, saved: str = ""):
    user = _session_user(request)
    if user is None:
        return RedirectResponse("/login", status_code=_SEE_OTHER)
    return _account_page(request, user,
                         saved=saved if saved in ("email", "password") else "")


@router.post("/ui/account/email", include_in_schema=False)
def account_email_submit(
    request: Request,
    email: str = Form(""),
    current_password: str = Form(""),
    csrf: str = Form(""),
):
    if not _csrf_value_ok(request, csrf):
        return Response(status_code=status.HTTP_403_FORBIDDEN)
    user = _session_user(request)
    if user is None:
        return RedirectResponse("/login", status_code=_SEE_OTHER)
    _BAD = status.HTTP_400_BAD_REQUEST
    refused = _current_password_ok(request, user, current_password)
    if refused is not None:
        return refused
    new_email = webauth.normalize_email(email)
    if new_email is not None and not webauth.valid_email(new_email):
        return _account_page(request, user,
                             error="Enter a valid email address.",
                             status_code=_BAD)
    db = request.app.state.db
    try:
        db.update_user_email(user["id"], new_email)
    except sqlite3.IntegrityError:
        return _account_page(
            request, user,
            error="That email is already used by another account.",
            status_code=status.HTTP_409_CONFLICT)
    _notify_email_change(db, user, new_email)
    return RedirectResponse("/ui/account?saved=email", status_code=_SEE_OTHER)


@router.post("/ui/account/password", include_in_schema=False)
def account_password_submit(
    request: Request,
    current_password: str = Form(""),
    password: str = Form(""),
    confirm: str = Form(""),
    csrf: str = Form(""),
):
    if not _csrf_value_ok(request, csrf):
        return Response(status_code=status.HTTP_403_FORBIDDEN)
    user = _session_user(request)
    if user is None:
        return RedirectResponse("/login", status_code=_SEE_OTHER)
    _BAD = status.HTTP_400_BAD_REQUEST
    refused = _current_password_ok(request, user, current_password)
    if refused is not None:
        return refused
    if len(password) < _MIN_PASSWORD_LEN:
        return _account_page(
            request, user,
            error=f"Password must be at least {_MIN_PASSWORD_LEN} characters.",
            status_code=_BAD)
    if password != confirm:
        return _account_page(request, user,
                             error="The two passwords don't match.",
                             status_code=_BAD)
    new_hash = webauth.hash_password(password)
    request.app.state.db.update_user_password(user["id"], new_hash,
                                              temporary=False)
    _after_password_change(request, user, new_hash)
    return RedirectResponse("/ui/account?saved=password",
                            status_code=_SEE_OTHER)


@router.post("/logout", include_in_schema=False)
def logout(request: Request, csrf: str = Form("")):
    if not _csrf_value_ok(request, csrf):
        return RedirectResponse("/ui", status_code=_SEE_OTHER)
    request.session.clear()
    return RedirectResponse("/login", status_code=_SEE_OTHER)


# ---------------------------------------------------------------------------
# Forgot password / reset link
#
# Unauthenticated and reachable from the internet (both are PUBLIC_PATHS), so
# the rules are: the forgot response never depends on the account (same body,
# same status, and no lookup on the request thread, so the same timing); a GET
# of the link never spends the token (mail scanners prefetch links); and the
# pages carrying a token can't leak it through a Referer header or a cache.
# No session CSRF on these forms: the emailed token is the secret.
# ---------------------------------------------------------------------------

_RESET_TOKEN_MINUTES = 60
# Longest identifier worth looking up: a username or an RFC 5321 address.
_MAX_IDENTIFIER_LEN = 320


def _mail_enabled(db) -> bool:
    return mailer.load_config(db) is not None


def _guarded(fn: Callable[[], None]) -> Callable[[], None]:
    """`fn` wrapped so an exception is logged, never raised: the background
    work of a request must not die silently or take anything down with it.
    The log carries the exception text only; nothing here holds the SMTP
    password (MailConfig's repr omits it)."""
    def run() -> None:
        try:
            fn()
        except Exception:                                # noqa: BLE001
            log.exception("background task failed")
    return run


def _run_in_background(fn: Callable[[], None]) -> threading.Thread:
    """Run `fn` on a daemon thread, exceptions logged (see _guarded). The
    route tests replace this with a synchronous runner."""
    t = threading.Thread(target=_guarded(fn), name="seekr-reset", daemon=True)
    t.start()
    return t


def _no_leak(response: Response) -> Response:
    """Headers for every page of the reset flow: the token in the URL or the
    form must not travel in a Referer or sit in a shared/browser cache."""
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["Cache-Control"] = "no-store"
    return response


def _forgot_page(request: Request, *, sent: bool = False,
                 error: Optional[str] = None,
                 status_code: int = status.HTTP_200_OK):
    return _no_leak(templates.TemplateResponse(
        request, "forgot_password.html", {"sent": sent, "error": error},
        status_code=status_code))


def _reset_page(request: Request, *, token: str = "", invalid: bool = False,
                error: Optional[str] = None,
                status_code: int = status.HTTP_200_OK):
    return _no_leak(templates.TemplateResponse(
        request, "reset_password.html",
        {"token": token, "invalid": invalid, "error": error,
         "min_len": _MIN_PASSWORD_LEN},
        status_code=status_code))


def _may_reset_by_email(user: Optional[dict]) -> bool:
    """The account may use a reset link: it exists, is enabled, and holds a
    role the email flow serves. consume_reset_token re-checks this inside its
    write; the pages check it so a dead-in-practice link reads as dead."""
    return (user is not None and not user["disabled"]
            and user["role"] in webauth.PUBLIC_LISTENER_ROLES)


def _reset_invalid(request: Request):
    return _reset_page(request, invalid=True,
                       status_code=status.HTTP_400_BAD_REQUEST)


def _send_reset_link(db, cfg, identifier: str) -> None:
    """The account-dependent half of a forgot request. Runs off the request
    thread; every way it can end (no such account, no email, disabled, a role
    that can't sign in publicly, the per-account hourly cap, an SMTP failure)
    is invisible to the requester."""
    if not identifier or len(identifier) > _MAX_IDENTIFIER_LEN:
        return
    user = db.get_user_by_login(identifier)
    if (user is None or user["disabled"] or not user.get("email")
            or user["role"] not in webauth.PUBLIC_LISTENER_ROLES):
        return
    raw = secrets.token_urlsafe(32)
    if not db.issue_reset_token(user["id"], webauth.hash_reset_token(raw),
                                ttl_seconds=_RESET_TOKEN_MINUTES * 60):
        log.info("reset link for %r not sent: hourly cap reached",
                 user["username"])
        return
    subject, body = mailer.reset_message(
        user["username"], f"{cfg.base_url}/reset-password?token={raw}",
        minutes=_RESET_TOKEN_MINUTES)
    # Already off the request thread (_run_in_background), so send inline;
    # a failure is logged by _guarded.
    mailer.send(cfg, user["email"], subject, body)
    log.info("reset link sent for %r", user["username"])


@router.get("/forgot-password", include_in_schema=False)
def forgot_password_form(request: Request):
    if mailer.load_config(request.app.state.db) is None:
        return Response(status_code=status.HTTP_404_NOT_FOUND)
    return _forgot_page(request)


@router.post("/forgot-password", include_in_schema=False)
def forgot_password_submit(request: Request, identifier: str = Form("")):
    db = request.app.state.db
    cfg = mailer.load_config(db)
    if cfg is None:
        return Response(status_code=status.HTTP_404_NOT_FOUND)
    limiter = (_public_reset_limiter if webauth.is_public_listener(request)
               else _reset_limiter)
    if not limiter.allow():
        return _forgot_page(
            request, error="Too many requests, try again in a few minutes.",
            status_code=status.HTTP_429_TOO_MANY_REQUESTS)
    # Nothing account-dependent happens on this thread -- not even the
    # lookup -- so the response time says nothing about the account.
    ident = identifier.strip()
    _run_in_background(lambda: _send_reset_link(db, cfg, ident))
    return _forgot_page(request, sent=True)


@router.get("/reset-password", include_in_schema=False)
def reset_password_form(request: Request, token: str = ""):
    db = request.app.state.db
    if mailer.load_config(db) is None:
        return Response(status_code=status.HTTP_404_NOT_FOUND)
    # Read-only check: a link scanner's prefetch must leave the token usable.
    row = (db.get_valid_reset_token(webauth.hash_reset_token(token))
           if token else None)
    if row is None or not _may_reset_by_email(db.get_user(row["user_id"])):
        return _reset_invalid(request)
    return _reset_page(request, token=token)


@router.post("/reset-password", include_in_schema=False)
def reset_password_submit(
    request: Request,
    token: str = Form(""),
    password: str = Form(""),
    confirm: str = Form(""),
):
    db = request.app.state.db
    if mailer.load_config(db) is None:
        return Response(status_code=status.HTTP_404_NOT_FOUND)
    token_hash = webauth.hash_reset_token(token) if token else ""
    row = db.get_valid_reset_token(token_hash) if token else None
    if row is None:
        return _reset_invalid(request)
    _BAD = status.HTTP_400_BAD_REQUEST
    if len(password) < _MIN_PASSWORD_LEN:
        return _reset_page(
            request, token=token, status_code=_BAD,
            error=f"Password must be at least {_MIN_PASSWORD_LEN} characters.")
    if password != confirm:
        return _reset_page(request, token=token, status_code=_BAD,
                           error="The two passwords don't match.")
    # Re-check the account as it is NOW: disabled, or promoted out of a
    # public-listener role since the link was issued, and the link is dead.
    user = db.get_user(row["user_id"])
    if not _may_reset_by_email(user):
        return _reset_invalid(request)
    new_hash = webauth.hash_password(password)
    # Atomic: a concurrent second submit of the same token gets None here,
    # and so does an account disabled or moved out of a public role since
    # the check above (consume re-reads the row in its write transaction).
    if db.consume_reset_token(
            token_hash, new_hash,
            allowed_roles=webauth.PUBLIC_LISTENER_ROLES) is None:
        return _reset_invalid(request)
    # The reset does not sign anyone in. If this browser was signed in as the
    # account, drop that session too (the pwfp check would anyway), so the
    # notice below never refreshes a fingerprint for it.
    if request.session.get("user_id") == user["id"]:
        request.session.clear()
    _after_password_change(request, user, new_hash)
    return _no_leak(RedirectResponse("/login?reset=done",
                                     status_code=_SEE_OTHER))


# ---------------------------------------------------------------------------
# Library
# ---------------------------------------------------------------------------


def _artist_page(db, q: str, genres: list[int], letter: str, offset: int):
    """Fetch one library page. Asks for PAGE_SIZE+1 rows so the caller knows
    whether a 'load more' sentinel is needed without a second COUNT query."""
    rows = db.get_artists(
        q.strip() or None,
        genre_ids=genres or None,
        letter=letter or None,
        limit=PAGE_SIZE + 1,
        offset=offset,
        slim=True,  # the index renders only id/name; skip bios and URLs
        # Badged, never hidden: a blocked artist holding albums is still part
        # of the collection, and the index is the only way to reach it.
        with_blocked=True,
    )
    has_more = len(rows) > PAGE_SIZE
    page = rows[:PAGE_SIZE]
    # Per-artist release/owned tallies for the index, attached here so both
    # the full page and every infinite-scroll partial carry them.
    db.attach_release_counts(page)
    return page, has_more


@router.get("/ui", include_in_schema=False)
def library(
    request: Request,
    q: str = "",
    genres: list[int] = Query(default=[]),
    letter: str = "",
):
    db = request.app.state.db
    letter = _norm_letter(letter)
    rows, has_more = _artist_page(db, q, genres, letter, 0)
    return templates.TemplateResponse(
        request,
        "library.html",
        _ctx(
            request,
            nav_active="library",
            # The Random-album control needs it; every other play control
            # lives on a page that already sets it.
            downloads_enabled=_downloads_enabled(request),
            artists=rows,
            q=q,
            letter=letter,
            offset=0,
            has_more=has_more,
            next_offset=PAGE_SIZE,
            total=db.count_artists(
                q.strip() or None, genre_ids=genres or None, letter=letter or None
            ),
            filtered=bool(q or genres or letter),
            alphabet=_ALPHABET,
            all_genres=db.get_all_genres(),
            stats=db.collection_stats(),
            selected_genres=set(genres),
        ),
    )


@router.get("/ui/partials/status-strip", include_in_schema=False)
def partial_status_strip(request: Request):
    """Things that want the operator's attention, above the library index.

    Renders empty when there is nothing to say — an always-present strip that
    usually reads "all fine" is chrome, and chrome that is always there stops
    being read. Every source is optional: an unreachable or older downloader
    contributes what it can and nothing else, and an outright failure of any
    probe renders nothing rather than breaking the page it decorates.
    """
    if not _is_member(request):
        return HTMLResponse("")
    try:
        alerts = _status_strip_alerts(request)
    except Exception:
        # The strip is decoration on the library index. Losing it is a far
        # better outcome than 500ing the fragment that carries it.
        log.exception("status strip probe failed")
        return HTMLResponse("")
    if not alerts:
        return HTMLResponse("")
    return templates.TemplateResponse(
        request, "_status_strip.html", _ctx(request, alerts=alerts),
    )


def _status_strip_alerts(request: Request) -> list[dict]:
    """The alert list, worst first. Each carries the page that can fix it —
    an alert you cannot act on from where it appears is just noise.

    Only faults qualify. A downloader that was never configured, and one too
    old to serve /api/queue, are deployment facts rather than alerts: reporting
    them on every library view would be exactly the chrome this strip avoids.

    The dead-at-source count is affordable here only because of m022's partial
    index — before it, the same query was a 65-88 ms scan of `artists` and this
    alert was left out for that reason. See `db.count_dead_at_source()`.
    """
    db = request.app.state.db
    # The whole fleet, so a partly-down pool does not read here as a total
    # outage; fleet.queue's error names how many stacks are gone.
    live = fleet.queue(db, settings_catalog)
    alerts: list[dict] = []
    if live.get("configured") and not live.get("reachable"):
        alerts.append({
            "kind": "err",
            "text": f"Downloader unreachable: {live.get('error')}",
            "href": "/ui/downloader",
        })
    if live.get("stale"):
        # Reachable and answering, but serving a snapshot too old to believe —
        # the daemon writes that file and the API server only serves it, so this
        # is what a dead or wedged daemon looks like from here. Silent by
        # nature: the queue just stops advancing, and the stalled-album alert
        # below cannot catch it because a stale snapshot carries no albums.
        alerts.append({
            "kind": "err",
            "text": "Downloader stopped reporting its queue",
            "href": "/ui/downloader",
        })
    stalled = [a for a in live.get("albums") or []
               if a.get("state") == "stalled"]
    if stalled:
        alerts.append({
            "kind": "warn",
            "text": f"{len(stalled)} album(s) stalled in the queue",
            "href": "/ui/queue",
        })
    dead = db.count_dead_at_source()
    if dead:
        alerts.append({
            "kind": "warn",
            "text": f"{dead} artist(s) synced but returned no releases",
            "href": "/ui/empty-artists",
        })
    return alerts


@router.get("/ui/partials/artists", include_in_schema=False)
def partial_artists(
    request: Request,
    q: str = "",
    genres: list[int] = Query(default=[]),
    letter: str = "",
    offset: int = 0,
    prev_initial: str = "",
):
    db = request.app.state.db
    letter = _norm_letter(letter)
    offset = max(0, offset)
    rows, has_more = _artist_page(db, q, genres, letter, offset)
    # Only a fresh filter (offset 0) refreshes the header tally via an
    # out-of-band swap; scroll-in pages (offset > 0) just append rows.
    count = (
        db.count_artists(q.strip() or None, genre_ids=genres or None, letter=letter or None)
        if offset == 0
        else None
    )
    return templates.TemplateResponse(
        request,
        "_artist_list.html",
        {
            "artists": rows,
            "q": q,
            "letter": letter,
            "offset": offset,
            "has_more": has_more,
            "next_offset": offset + PAGE_SIZE,
            "filtered": bool(q or genres or letter),
            "count": count,
            "prev_initial": prev_initial,
        },
    )


# How many of each kind the search panel shows. Deliberately small: this is a
# jump-to affordance, not a browse surface — the library index and the artist
# page are where you browse.
_SEARCH_LIMIT = 8


@router.get("/ui/partials/search", include_in_schema=False)
def partial_search(request: Request):
    """Topbar search results. Both kinds come from one db call; a blank query
    renders the resting prompt rather than an empty result, so opening the
    panel never looks like a failed search."""
    db = request.app.state.db
    q = (request.query_params.get("q") or "").strip()
    # A downloader sees owned albums only (see artist_detail), and this panel
    # is on its allowlist, so it must not be the one place an unowned title
    # reaches that role.
    results = (
        db.search_catalogue(q, limit=_SEARCH_LIMIT,
                            owned_only=not _is_member(request))
        if q else {"artists": [], "albums": []}
    )
    # Owned tracks, from the m041 index. A third section because the first
    # two answer "take me somewhere" and this one answers "play this" — a
    # different intent, and the rarer one until the collection has been
    # indexed at all. Hidden entirely when the collection is unreachable,
    # the same way every other play control is.
    tracks = (db.search_tracks(q, limit=_SEARCH_LIMIT)
              if q and _downloads_enabled(request) else [])
    return templates.TemplateResponse(
        request,
        "_search_results.html",
        _ctx(request, q=q, artists=results["artists"],
             albums=results["albums"], tracks=tracks),
    )


@router.get("/ui/genres", include_in_schema=False)
def genres_page(request: Request):
    """The genre picker, now its own subpage (reached from the library's A–Z
    rail) instead of a chip row stamped onto the library. Each genre links
    back to the library with that genre's filter applied."""
    db = request.app.state.db
    return templates.TemplateResponse(
        request,
        "genres.html",
        _ctx(
            request,
            nav_active="library",
            downloads_enabled=_downloads_enabled(request),
            all_genres=db.get_all_genres(),
            alphabet=_ALPHABET,
        ),
    )


# ---------------------------------------------------------------------------
# Add artist
# ---------------------------------------------------------------------------


@router.get("/ui/add", include_in_schema=False)
def add_page(request: Request):
    return templates.TemplateResponse(
        request, "add.html",
        _ctx(
            request,
            nav_active="add",
            monitor_modes=_MONITOR_MODES,
            popular_default=_popular_default(request.app.state.db),
            # Status-panel state rendered inline (no page-load probe), so a
            # revisit mid-add immediately shows the running import.
            **_add_status_ctx(),
        ),
    )


@router.get("/ui/partials/artist-search", include_in_schema=False)
def partial_artist_search(request: Request, q: str = ""):
    """The Add box. A name runs the three-source cascade; a source id, URL or
    prefix resolves exactly one artist.

    The two paths treat failure differently on purpose. A name is a question
    ("who is called this?") and an empty answer is a real answer, so the
    cascade keeps swallowing errors and showing "No matches". An id is an
    assertion ("this artist exists, fetch it") and a failure to honour it is
    news — three different pieces of news, which "No matches" would collapse
    into one misleading sentence.
    """
    q = q.strip()
    results = None
    ref = None
    if q:
        try:
            ref = artistquery.parse_artist_query(q)
        except InvalidSourceId as exc:
            return _artist_search_response(request, error=str(exc))
        if ref is not None:
            try:
                row = artistquery.lookup_artist(request.app.state.sources, ref)
            except SourceUnavailable:
                log.warning("%s lookup failed for %r", ref.source, q)
                return _artist_search_response(
                    request,
                    error=f"{artistquery.label(ref.source)} didn't answer. "
                          f"Try again.",
                )
            if row is None:
                return _artist_search_response(
                    request,
                    error=f"{artistquery.label(ref.source)} has no artist "
                          f"{ref.source_artist_id}.",
                )
            results = [row]
        else:
            results = _search_artists_by_name(request, q)
    if results:
        # A blocked name must not be offered as something to add: pressing Add
        # on it would only mint a placeholder, which is not what the button
        # means. Folded on both sides (normalize_title), the same comparison
        # every other door makes — and the same rule on both paths, because
        # how the row was found does not change what Add would do.
        keys, _ = request.app.state.db.blocked_artist_keys()
        kept = [r for r in results
                if normalize_title(r.get("name") or "") not in keys]
        # Dropping the only row an id named leaves "No matches." — the one
        # sentence this endpoint exists to avoid, and on the most confusing
        # case of all: the source answered, the id was right, and seekr
        # shrugs. A name that matched only blocked artists keeps the shrug,
        # because there "nothing to offer you" is the whole truth.
        if ref is not None and results and not kept:
            return _artist_search_response(
                request,
                error=f"{results[0]['name']} is on the blocked list, so it "
                      f"can't be added. Unblock it first.",
            )
        results = kept
    return _artist_search_response(request, results=results)


def _artist_search_response(request: Request, *, results=None,
                            error: Optional[str] = None) -> Response:
    return templates.TemplateResponse(
        request, "_artist_results.html",
        _ctx(request, results=results, error=error),
    )


def _search_artists_by_name(request: Request, q: str) -> list:
    """The three-source cascade, unchanged: Discogs, then MusicBrainz, then
    Deezer, each tried only when the one before it found nothing. Every
    failure is logged and swallowed — an empty answer to a name is a real
    answer, and a source being down must not abort the other two."""
    sources = request.app.state.sources
    results: list = []
    try:
        raw = sources.discogs.search_artists(q)
        results = [
            {**r, "source": "discogs", "source_artist_id": str(r["discogs_id"]),
             "detail_parts": []}
            for r in raw
        ]
    except Exception:
        log.exception("Discogs search failed for %r", q)
        results = []
    if not results:
        try:
            results = sources.musicbrainz.search_artists(q)
        except Exception:
            log.exception("MusicBrainz search failed for %r", q)
    if not results:
        try:
            results = sources.deezer.search_artists(q)
        except Exception:
            log.exception("Deezer search failed for %r", q)
    return results or []


# Add-artist job state, same shape and rationale as the Last.fm import
# state: the lock marks "running", the dict holds the latest outcome and is
# replaced wholesale so readers always see a consistent snapshot. The add's
# initial sync can run for minutes on a prolific artist — far past browser
# timeouts — which is why it's a background task and not an inline call.
_add_lock = threading.Lock()
_add_state: dict = {"name": None, "result": None, "error": None}


def _add_status_ctx(*, error: Optional[str] = None) -> dict:
    """Template context for the add-status panel. A passed `error` is a
    transient validation problem (bad CSRF) and overrides the stored one."""
    running = _add_lock.locked()
    state = _add_state
    return {
        "running": running,
        "add_name": state.get("name"),
        # While running, the state still holds the previous add; gate it so
        # a stale read can't flash the last result mid-run.
        "result": None if running else state.get("result"),
        "error": error if error else (None if running else state.get("error")),
    }


def _add_status_response(request: Request, *, error: Optional[str] = None) -> Response:
    return templates.TemplateResponse(
        request, "_add_status.html", _add_status_ctx(error=error),
    )


@router.post("/ui/add", include_in_schema=False)
def add_artist(
    request: Request,
    background_tasks: BackgroundTasks,
    source: str = Form("discogs"),
    source_artist_id: str = Form(...),
    name: str = Form(...),
    thumb: str = Form(""),
    monitor_mode: str = Form("all"),
    want_scope: str = Form("all"),
    popular_top_n: int = Form(0),
    csrf: str = Form(""),
):
    """Start adding an artist (from any source) in the background and return
    the polling status panel.

    add_and_sync_artist owns the whole pipeline — dedup by cross-ref,
    cross-ref resolution for the other two sources by name, add, initial
    sync, and rollback on sync failure. This handler parks its outcome in
    _add_state for the status partial: "exists" renders as a link to the
    known record, "ok" as the added artist's summary.
    """
    global _add_state
    if not _csrf_value_ok(request, csrf):
        return _add_status_response(
            request, error="Session expired — reload and try again.",
        )
    # Only admins choose the monitor mode; the "user" group's form hides the
    # control, so pin it to the default rather than trust a posted value.
    if not _is_admin(request) or monitor_mode not in _MONITOR_MODES:
        monitor_mode = "all"
    # Marking the discography Wanted is a member capability; pin the scope to
    # "none" for a role that can't want (the downloader form never shows the
    # control, so its posts fall back to the Form default — which must not
    # start wanting things for that role).
    if not _is_member(request) or want_scope not in _WANT_SCOPES:
        want_scope = "none"
    popular_top_n = _clamp_popular_top_n(popular_top_n)

    # Validate the posted source/id at the HTTP boundary, before taking the
    # lock. source/source_artist_id are free-text hidden form fields, so a
    # malformed value (unknown source, or a non-numeric id for the integer
    # sources) must surface as the friendly status panel — not a 500 — and
    # must not leak _add_lock, which would wedge every future add.
    source = source.strip()
    source_artist_id = source_artist_id.strip()
    if source not in ("discogs", "musicbrainz", "deezer") or not source_artist_id:
        return _add_status_response(
            request, error="Invalid artist selection — reload and try again.",
        )
    # Derive typed cross-ref IDs from whichever source anchors this add.
    # The other two are left None so add_and_sync_artist resolves them by name.
    try:
        discogs_id: Optional[int] = (
            int(source_artist_id) if source == "discogs" else None
        )
        mb_id: Optional[str] = source_artist_id if source == "musicbrainz" else None
        deezer_id: Optional[int] = (
            int(source_artist_id) if source == "deezer" else None
        )
    except ValueError:
        return _add_status_response(
            request, error="Invalid artist selection — reload and try again.",
        )

    if not _add_lock.acquire(blocking=False):
        # An add is already running; show its status and keep polling.
        return _add_status_response(request)

    _add_state = {"name": name, "result": None, "error": None}
    sources = request.app.state.sources
    db = request.app.state.db

    def _run() -> None:
        global _add_state
        try:
            result = add_and_sync_artist(
                sources, db,
                source=source,
                source_artist_id=source_artist_id,
                name=name,
                thumb=thumb or None,
                discogs_id=discogs_id,
                mb_id=mb_id,
                deezer_id=deezer_id,
                monitor_mode=monitor_mode,
            )
            # Drop albums straight onto the Wanted list when asked — the whole
            # discography or just the popular slice, per want_scope — both for
            # a fresh add ("ok") and for a re-submit of an artist that's
            # already known ("exists"), so re-adding is the natural way to
            # (re-)want someone. A fresh add just synced tracks, but an
            # existing artist may never have had them fetched; mirror
            # mark_all_wanted and fill them first so the Wanted view has them.
            # Unlike the importers, no monitor mode is forced here: the
            # chosen mode is respected and unmonitored albums stay unmarked.
            artist_id = result.get("artist_id")
            if want_scope != "none" and result.get("status") in ("ok", "exists") \
                    and artist_id:
                if want_scope == "all":
                    if db.artist_needs_track_sync(artist_id):
                        try:
                            fetch_tracks_only_for_artist(sources, db, artist_id)
                        except Exception:
                            log.exception("track fetch failed for %s", name)
                    db.set_wanted_for_artist(artist_id, True)
                    result = {**result, "wanted": True}
                else:  # popular
                    stats = want_popular_for_artist(
                        sources, db, artist_id, top_n=popular_top_n,
                    )
                    result = {
                        **result,
                        "wanted": stats["albums_marked"] > 0,
                        "popular": stats,
                    }
            _add_state = {"name": name, "result": result, "error": None}
        except Exception:
            log.exception("add + initial sync failed for %s", name)
            _add_state = {
                "name": name, "result": None,
                "error": f"Adding {name} failed — check the server logs. "
                         "Nothing was kept.",
            }
        finally:
            _add_lock.release()

    background_tasks.add_task(_run)
    return _add_status_response(request)


@router.get("/ui/partials/add-status", include_in_schema=False)
def partial_add_status(request: Request, poll: int = 0):
    if poll and _add_lock.locked():
        # Mid-run 2s poll — 204 makes htmx skip the swap so the aria-live
        # wrapper only announces the start and the finish.
        return Response(status_code=204)
    return _add_status_response(request)


# ---------------------------------------------------------------------------
# Last.fm tag importer
# ---------------------------------------------------------------------------


@router.get("/ui/lastfm", include_in_schema=False)
def lastfm_page(request: Request):
    return templates.TemplateResponse(
        request,
        "lastfm.html",
        _ctx(request, nav_active="lastfm", monitor_modes=_MONITOR_MODES,
             popular_default=_popular_default(request.app.state.db)),
    )


@router.post("/ui/lastfm", include_in_schema=False)
def lastfm_import(
    request: Request,
    background_tasks: BackgroundTasks,
    tag: str = Form(...),
    count: int = Form(25),
    skip: int = Form(0),
    monitor_mode: str = Form("all"),
    want_scope: str = Form("all"),
    popular_top_n: int = Form(0),
    resync_existing: str = Form(""),
    csrf: str = Form(""),
):
    """Start a tag import in the background and return the polling panel.

    The import itself (add + initial sync per artist) runs for minutes on
    larger counts — far past browser/proxy timeouts — so it runs as a
    background task guarded by the panel lock, with the outcome parked in
    the panel state for the status partial. Mirrors the full-sync
    start/poll pattern.
    """
    # Posted from a plain form, so the token rides in a hidden field. A bad
    # token renders the status panel with an error rather than silently
    # doing nothing (the form target is the result panel, not a redirect).
    if not _csrf_value_ok(request, csrf):
        return _lastfm_panel.error_response(
            request, "Session expired — reload and try again.",
        )

    tag = tag.strip()
    # Only admins choose the monitor mode (see add_artist); pin it otherwise.
    if not _is_admin(request) or monitor_mode not in _MONITOR_MODES:
        monitor_mode = "all"
    # "all" is today's implicit behavior; junk falls back to it.
    if want_scope not in _WANT_SCOPES:
        want_scope = "all"
    popular_top_n = _clamp_popular_top_n(popular_top_n)
    count = max(1, min(count, MAX_IMPORT_COUNT))
    # Skip the first N by popularity. Bounded only by MAX_IMPORT_COUNT: the
    # tag ranking paginates as deep as the tag goes (measured: 126,339 artists
    # for "rock"), so a skip of 5,000 reaches real artists rather than the end
    # of a truncated list.
    skip = max(0, min(skip, MAX_IMPORT_COUNT))
    # Unchecked checkboxes aren't posted at all; a checked one sends "on".
    resync = resync_existing.strip().lower() in ("on", "true", "1", "yes")
    if not tag:
        return _lastfm_panel.error_response(request, "Enter a tag to import.")

    sources = request.app.state.sources
    db = request.app.state.db
    return _lastfm_panel.start(
        background_tasks, request, {
            "tag": tag, "monitor_mode": monitor_mode,
            "want_scope": want_scope, "popular_top_n": popular_top_n},
        job=lambda progress: import_lastfm_tag(
            sources, db, tag, count,
            monitor_mode=monitor_mode,
            offset=skip,
            want_scope=want_scope, popular_top_n=popular_top_n,
            resync_existing=resync,
            progress=progress,
        ),
        fail_log=f"Last.fm tag import failed for {tag!r}",
    )


@router.get("/ui/partials/lastfm-status", include_in_schema=False)
def partial_lastfm_status(request: Request, poll: int = 0, seen: int = -1):
    return _lastfm_panel.poll_response(request, poll, seen)


# ---------------------------------------------------------------------------
# Last.fm similar-artists importer
#
# A near-mirror of the tag importer above, seeded by an artist name instead of
# a tag (sources.lastfm.similar_artists / sync.import_lastfm_similar). It runs
# under its own lock/state so the two importers don't share a status panel.
# ---------------------------------------------------------------------------


@router.get("/ui/lastfm-similar", include_in_schema=False)
def lastfm_similar_page(request: Request):
    return templates.TemplateResponse(
        request,
        "lastfm_similar.html",
        _ctx(request, nav_active="lastfm-similar", monitor_modes=_MONITOR_MODES,
             popular_default=_popular_default(request.app.state.db)),
    )


@router.post("/ui/lastfm-similar", include_in_schema=False)
def lastfm_similar_import(
    request: Request,
    background_tasks: BackgroundTasks,
    artist: str = Form(...),
    count: int = Form(25),
    skip: int = Form(0),
    monitor_mode: str = Form("all"),
    want_scope: str = Form("all"),
    popular_top_n: int = Form(0),
    resync_existing: str = Form(""),
    include_listenbrainz: str = Form(""),
    csrf: str = Form(""),
):
    """Start a similar-artists import in the background and return the polling
    panel. Mirrors lastfm_import, seeded by an artist name."""
    if not _csrf_value_ok(request, csrf):
        return _lastfm_similar_panel.error_response(
            request, "Session expired — reload and try again.",
        )

    artist = artist.strip()
    # Only admins choose the monitor mode (see add_artist); pin it otherwise.
    if not _is_admin(request) or monitor_mode not in _MONITOR_MODES:
        monitor_mode = "all"
    # "all" is today's implicit behavior; junk falls back to it.
    if want_scope not in _WANT_SCOPES:
        want_scope = "all"
    popular_top_n = _clamp_popular_top_n(popular_top_n)
    count = max(1, min(count, MAX_IMPORT_COUNT))
    # Skip the first N by similarity, capped one short of the deepest rank
    # that exists. Last.fm serves at most SIMILAR_MAX (250, measured) similar
    # artists per seed and ignores `page`, so a larger skip does not reach
    # lesser-known artists — it reaches nothing at all, and the panel would
    # say "0 artists returned" with no hint that the number was the problem.
    # Unlike `count`, over-asking here is not harmless: it is the difference
    # between a short result and an empty one.
    skip = max(0, min(skip, SIMILAR_MAX - 1))
    # Unchecked checkboxes aren't posted at all; a checked one sends "on".
    resync = resync_existing.strip().lower() in ("on", "true", "1", "yes")
    include_lb = include_listenbrainz.strip().lower() in (
        "on", "true", "1", "yes",
    )
    if not artist:
        return _lastfm_similar_panel.error_response(
            request, "Enter an artist to import.",
        )

    sources = request.app.state.sources
    db = request.app.state.db
    return _lastfm_similar_panel.start(
        background_tasks, request, {
            "seed_artist": artist, "monitor_mode": monitor_mode,
            "want_scope": want_scope, "popular_top_n": popular_top_n},
        job=lambda progress: import_lastfm_similar(
            sources, db, artist, count,
            monitor_mode=monitor_mode,
            offset=skip,
            want_scope=want_scope, popular_top_n=popular_top_n,
            resync_existing=resync,
            include_listenbrainz=include_lb,
            progress=progress,
        ),
        fail_log=f"Last.fm similar import failed for {artist!r}",
    )


@router.get("/ui/partials/lastfm-similar-status", include_in_schema=False)
def partial_lastfm_similar_status(request: Request, poll: int = 0, seen: int = -1):
    return _lastfm_similar_panel.poll_response(request, poll, seen)


# ---------------------------------------------------------------------------
# Seed-from-library importer (ListenBrainz similarity over owned artists)
#
# Shares the similar-artists page (a second panel) but runs under its own
# lock/state and background job — same single-running-job-per-kind contract as
# the importers above.
# ---------------------------------------------------------------------------


@router.post("/ui/listenbrainz-library", include_in_schema=False)
def listenbrainz_library_import(
    request: Request,
    background_tasks: BackgroundTasks,
    per_seed: int = Form(5),
    max_seeds: int = Form(0),
    monitor_mode: str = Form("all"),
    want_scope: str = Form("all"),
    popular_top_n: int = Form(0),
    resync_existing: str = Form(""),
    fetch_genres: str = Form(""),
    csrf: str = Form(""),
):
    """Start a seed-from-library import in the background and return the polling
    panel. Mirrors lastfm_similar_import but takes no seed artist — the seeds
    are the artists you already own."""
    if not _csrf_value_ok(request, csrf):
        return _lb_library_panel.error_response(
            request, "Session expired — reload and try again.",
        )

    # Only admins choose the monitor mode (see add_artist); pin it otherwise.
    if not _is_admin(request) or monitor_mode not in _MONITOR_MODES:
        monitor_mode = "all"
    if want_scope not in _WANT_SCOPES:
        want_scope = "all"
    popular_top_n = _clamp_popular_top_n(popular_top_n)
    # Neighbours requested per seed; capped like the source's rank ceiling.
    per_seed = max(1, min(per_seed, 100))
    # 0 (blank field) means "use every owned artist as a seed"; else cap it.
    max_seeds_val = None if max_seeds <= 0 else min(max_seeds, 100000)
    resync = resync_existing.strip().lower() in ("on", "true", "1", "yes")
    genres = fetch_genres.strip().lower() in ("on", "true", "1", "yes")

    sources = request.app.state.sources
    db = request.app.state.db
    return _lb_library_panel.start(
        background_tasks, request, {
            "monitor_mode": monitor_mode, "want_scope": want_scope,
            "popular_top_n": popular_top_n, "fetch_genres": genres},
        job=lambda progress: import_listenbrainz_similar_from_library(
            sources, db,
            per_seed=per_seed,
            max_seeds=max_seeds_val,
            monitor_mode=monitor_mode,
            want_scope=want_scope,
            popular_top_n=popular_top_n,
            resync_existing=resync,
            fetch_genres=genres,
            progress=progress,
        ),
        fail_log="ListenBrainz seed-from-library import failed",
    )


@router.get("/ui/partials/listenbrainz-library-status", include_in_schema=False)
def partial_lb_library_status(request: Request, poll: int = 0, seen: int = -1):
    return _lb_library_panel.poll_response(request, poll, seen)


# ---------------------------------------------------------------------------
# ListenBrainz discovery page (sitewide top-artists chart importer)
#
# A dedicated page for ListenBrainz's own discovery surfaces (as opposed to the
# similarity-driven imports on the Similar page). The chart importer mirrors the
# Last.fm-tag trio — artist-centric, want_scope alone decides wanting.
# ---------------------------------------------------------------------------


@router.get("/ui/listenbrainz", include_in_schema=False)
def listenbrainz_page(request: Request):
    return templates.TemplateResponse(
        request,
        "listenbrainz.html",
        _ctx(request, nav_active="listenbrainz", monitor_modes=_MONITOR_MODES,
             popular_default=_popular_default(request.app.state.db),
             lb_ranges=SITEWIDE_RANGES, lb_range_default=DEFAULT_SITEWIDE_RANGE,
             lb_sorts=FRESH_SORTS, lb_sort_default=DEFAULT_FRESH_SORT,
             lb_fresh_max=MAX_FRESH_DAYS),
    )


@router.post("/ui/listenbrainz-chart", include_in_schema=False)
def listenbrainz_chart_import(
    request: Request,
    background_tasks: BackgroundTasks,
    range: str = Form(DEFAULT_SITEWIDE_RANGE),
    count: int = Form(25),
    skip: int = Form(0),
    monitor_mode: str = Form("all"),
    want_scope: str = Form("all"),
    popular_top_n: int = Form(0),
    resync_existing: str = Form(""),
    fetch_genres: str = Form(""),
    csrf: str = Form(""),
):
    """Start a sitewide top-artists import in the background and return the
    polling panel. Mirrors lastfm_import, seeded by a time range."""
    if not _csrf_value_ok(request, csrf):
        return _lb_chart_panel.error_response(
            request, "Session expired — reload and try again.",
        )

    # Unknown range coerces to the source default (the client guards too).
    if range not in SITEWIDE_RANGES:
        range = DEFAULT_SITEWIDE_RANGE
    # Only admins choose the monitor mode (see add_artist); pin it otherwise.
    if not _is_admin(request) or monitor_mode not in _MONITOR_MODES:
        monitor_mode = "all"
    if want_scope not in _WANT_SCOPES:
        want_scope = "all"
    popular_top_n = _clamp_popular_top_n(popular_top_n)
    count = max(1, min(count, MAX_IMPORT_COUNT))
    # Skip the first N by listen count, capped one short of LB's ranking depth
    # for the same reason as the similar-artists import: LB computes a top
    # LB_CHART_DEPTH (1000, measured — offset=999 returns one row, offset=1000
    # returns none) and serves nothing past it, so a deeper skip is an empty
    # panel rather than a deeper slice.
    skip = max(0, min(skip, LB_CHART_DEPTH - 1))
    resync = resync_existing.strip().lower() in ("on", "true", "1", "yes")
    genres = fetch_genres.strip().lower() in ("on", "true", "1", "yes")

    sources = request.app.state.sources
    db = request.app.state.db
    return _lb_chart_panel.start(
        background_tasks, request, {
            "range": range, "monitor_mode": monitor_mode,
            "want_scope": want_scope, "popular_top_n": popular_top_n,
            "fetch_genres": genres},
        job=lambda progress: import_listenbrainz_chart(
            sources, db, count,
            range_=range,
            offset=skip,
            monitor_mode=monitor_mode,
            want_scope=want_scope, popular_top_n=popular_top_n,
            resync_existing=resync,
            fetch_genres=genres,
            progress=progress,
        ),
        fail_log=f"ListenBrainz chart import failed for {range!r}",
    )


@router.get("/ui/partials/listenbrainz-chart-status", include_in_schema=False)
def partial_lb_chart_status(request: Request, poll: int = 0, seen: int = -1):
    return _lb_chart_panel.poll_response(request, poll, seen)


@router.post("/ui/listenbrainz-releases-chart", include_in_schema=False)
def listenbrainz_releases_chart_import(
    request: Request,
    background_tasks: BackgroundTasks,
    range: str = Form(DEFAULT_SITEWIDE_RANGE),
    count: int = Form(25),
    skip: int = Form(0),
    monitor_mode: str = Form("all"),
    want_scope: str = Form("none"),
    popular_top_n: int = Form(0),
    resync_existing: str = Form(""),
    fetch_genres: str = Form(""),
    csrf: str = Form(""),
):
    """Start a sitewide top-albums import in the background and return the
    polling panel. Release-centric: the artist hook wants the charting albums."""
    if not _csrf_value_ok(request, csrf):
        return _lb_releases_chart_panel.error_response(
            request, "Session expired — reload and try again.",
        )

    # Unknown range coerces to the source default (the client guards too).
    if range not in SITEWIDE_RANGES:
        range = DEFAULT_SITEWIDE_RANGE
    # Only admins choose the monitor mode (see add_artist); pin it otherwise.
    # Under the default "all" the hook re-asserts monitor-all and wants the
    # charting release-groups; a non-"all" mode leaves them unmonitored (and
    # unmarked), matching the other importers' contract.
    if not _is_admin(request) or monitor_mode not in _MONITOR_MODES:
        monitor_mode = "all"
    # Album-chart imports default to want_scope "none" (only the charting
    # release-groups are wanted, via the hook); a widened scope also wants the
    # discography.
    if want_scope not in _WANT_SCOPES:
        want_scope = "none"
    popular_top_n = _clamp_popular_top_n(popular_top_n)
    count = max(1, min(count, MAX_IMPORT_COUNT))
    # Skip the first N by listen count. Same ListenBrainz ranking depth as the
    # artist chart, so the same cap: past it there are no albums to reach.
    skip = max(0, min(skip, LB_CHART_DEPTH - 1))
    resync = resync_existing.strip().lower() in ("on", "true", "1", "yes")
    genres = fetch_genres.strip().lower() in ("on", "true", "1", "yes")

    sources = request.app.state.sources
    db = request.app.state.db
    return _lb_releases_chart_panel.start(
        background_tasks, request, {
            "range": range, "monitor_mode": monitor_mode,
            "want_scope": want_scope, "popular_top_n": popular_top_n,
            "fetch_genres": genres},
        job=lambda progress: import_listenbrainz_releases_chart(
            sources, db, count,
            range_=range,
            offset=skip,
            monitor_mode=monitor_mode,
            want_scope=want_scope, popular_top_n=popular_top_n,
            resync_existing=resync,
            fetch_genres=genres,
            progress=progress,
        ),
        fail_log=f"ListenBrainz album-chart import failed for {range!r}",
    )


@router.get("/ui/partials/listenbrainz-releases-chart-status",
            include_in_schema=False)
def partial_lb_releases_chart_status(request: Request, poll: int = 0, seen: int = -1):
    return _lb_releases_chart_panel.poll_response(request, poll, seen)


@router.post("/ui/listenbrainz-fresh", include_in_schema=False)
def listenbrainz_fresh_import(
    request: Request,
    background_tasks: BackgroundTasks,
    days: int = Form(7),
    sort: str = Form(DEFAULT_FRESH_SORT),
    future: str = Form(""),
    monitor_mode: str = Form("all"),
    want_scope: str = Form("none"),
    popular_top_n: int = Form(0),
    resync_existing: str = Form(""),
    fetch_genres: str = Form(""),
    csrf: str = Form(""),
):
    """Start a fresh-releases import in the background and return the polling
    panel. Release-centric: the artist hook wants the specific new albums."""
    if not _csrf_value_ok(request, csrf):
        return _lb_fresh_panel.error_response(
            request, "Session expired — reload and try again.",
        )

    if sort not in FRESH_SORTS:
        sort = DEFAULT_FRESH_SORT
    # Only admins choose the monitor mode (see add_artist); pin it otherwise.
    # Under the default "all" the fresh hook re-asserts monitor-all and wants
    # the fresh release-groups; a non-"all" mode leaves them unmonitored (and
    # unmarked), matching the other importers' contract.
    if not _is_admin(request) or monitor_mode not in _MONITOR_MODES:
        monitor_mode = "all"
    # Fresh imports default to want_scope "none" (only the fresh release-groups
    # are wanted, via the hook); a widened scope also wants the discography.
    if want_scope not in _WANT_SCOPES:
        want_scope = "none"
    popular_top_n = _clamp_popular_top_n(popular_top_n)
    days = max(1, min(days, MAX_FRESH_DAYS))
    future_flag = future.strip().lower() in ("on", "true", "1", "yes")
    resync = resync_existing.strip().lower() in ("on", "true", "1", "yes")
    genres = fetch_genres.strip().lower() in ("on", "true", "1", "yes")

    sources = request.app.state.sources
    db = request.app.state.db
    return _lb_fresh_panel.start(
        background_tasks, request, {
            "days": days, "monitor_mode": monitor_mode,
            "want_scope": want_scope, "popular_top_n": popular_top_n,
            "fetch_genres": genres},
        job=lambda progress: import_listenbrainz_fresh(
            sources, db,
            days=days, sort=sort, past=True, future=future_flag,
            monitor_mode=monitor_mode,
            want_scope=want_scope, popular_top_n=popular_top_n,
            resync_existing=resync,
            fetch_genres=genres,
            progress=progress,
        ),
        fail_log="ListenBrainz fresh-releases import failed",
    )


@router.get("/ui/partials/listenbrainz-fresh-status", include_in_schema=False)
def partial_lb_fresh_status(request: Request, poll: int = 0, seen: int = -1):
    return _lb_fresh_panel.poll_response(request, poll, seen)


def _lb_genres_status_response(
    request: Request,
    *,
    running: bool = False,
    progress: Optional[dict] = None,
    summary: Optional[dict] = None,
    error: Optional[str] = None,
) -> Response:
    """Render the genre-backfill status panel (admin-only surface)."""
    return templates.TemplateResponse(
        request, "_listenbrainz_genres_status.html",
        _ctx(request, running=running, progress=progress, summary=summary,
             error=error),
    )


@router.post("/ui/listenbrainz-genres", include_in_schema=False)
def listenbrainz_genres_import(
    request: Request,
    background_tasks: BackgroundTasks,
    limit: int = Form(0),
    overwrite_owned: str = Form(""),
    csrf: str = Form(""),
):
    """Start the library-wide genre backfill in the background. Admin-only."""
    global _lb_genres_import_state

    if not _is_admin(request):
        return _lb_genres_status_response(
            request, running=_lb_genres_import_lock.locked(),
            error="Admins only.",
        )
    if not _csrf_value_ok(request, csrf):
        return _lb_genres_status_response(
            request, running=_lb_genres_import_lock.locked(),
            error="Session expired — reload and try again.",
        )

    limit_val = None if limit <= 0 else limit
    overwrite = overwrite_owned.strip().lower() in ("on", "true", "1", "yes")

    if not _lb_genres_import_lock.acquire(blocking=False):
        return _lb_genres_status_response(request, running=True)

    _lb_genres_import_state = {"summary": None, "error": None, "progress": None}
    sources = request.app.state.sources
    db = request.app.state.db

    def _progress(done: int, total: int, tagged: int) -> None:
        global _lb_genres_import_state
        _lb_genres_import_state = {
            "summary": None, "error": None,
            "progress": {"done": done, "total": total, "albums_tagged": tagged},
        }

    def _run() -> None:
        global _lb_genres_import_state
        try:
            summary = enrich_library_genres(
                sources, db, limit=limit_val, overwrite_owned=overwrite,
                progress=_progress,
            )
            _lb_genres_import_state = {
                "summary": summary, "error": None, "progress": None,
            }
        except Exception:
            log.exception("ListenBrainz genre backfill failed")
            _lb_genres_import_state = {
                "summary": None, "progress": None,
                "error": "Backfill failed — check the server logs.",
            }
        finally:
            _lb_genres_import_lock.release()

    background_tasks.add_task(_run)
    return _lb_genres_status_response(request, running=True)


@router.get("/ui/partials/listenbrainz-genres-status", include_in_schema=False)
def partial_lb_genres_status(request: Request, poll: int = 0):
    # Lock before state: the job writes its final state and only then releases,
    # so a not-running read here guarantees the state read below is the final
    # summary/error — the reverse order can catch a finishing job and render a
    # blank, no-longer-polling panel.
    running = _lb_genres_import_lock.locked()
    state = _lb_genres_import_state
    return _lb_genres_status_response(
        request,
        running=running,
        progress=state.get("progress") if running else None,
        summary=None if running else state.get("summary"),
        error=None if running else state.get("error"),
    )


# ---------------------------------------------------------------------------
# Spotify playlist importer
#
# Same start/poll shape as the two Last.fm importers above, seeded by a public
# playlist URL (sync.import_spotify_playlist — anonymous web-player scrape, no
# Spotify account). Two modes: add every credited artist, or track-level (add
# primary artists, mark only the albums containing the playlist's tracks
# wanted).
# ---------------------------------------------------------------------------


@router.get("/ui/spotify", include_in_schema=False)
def spotify_page(request: Request):
    return templates.TemplateResponse(
        request,
        "spotify.html",
        _ctx(request, nav_active="spotify", monitor_modes=_MONITOR_MODES,
             popular_default=_popular_default(request.app.state.db)),
    )


@router.post("/ui/spotify", include_in_schema=False)
def spotify_import(
    request: Request,
    background_tasks: BackgroundTasks,
    playlist: str = Form(...),
    mode: str = Form("artists"),
    want_scope: str = Form("none"),
    popular_top_n: int = Form(0),
    monitor_mode: str = Form("all"),
    resync_existing: str = Form(""),
    csrf: str = Form(""),
):
    """Start a playlist import in the background and return the polling panel.

    Mirrors lastfm_import. The playlist reference is validated up front so a
    junk URL never launches the capture browser."""
    if not _csrf_value_ok(request, csrf):
        return _spotify_panel.error_response(
            request, "Session expired — reload and try again.",
        )

    if mode not in ("artists", "tracks"):
        mode = "artists"
    # Only admins choose the monitor mode (see add_artist); pin it otherwise.
    # Track-level wants are invisible on unmonitored albums, so tracks mode
    # always monitors everything regardless of the select.
    if not _is_admin(request) or monitor_mode not in _MONITOR_MODES \
            or mode == "tracks":
        monitor_mode = "all"
    # "none" matches the old unchecked mark_wanted checkbox; junk falls back
    # to it. (Tracks mode ignores the scope — it wants matched albums itself.)
    if want_scope not in _WANT_SCOPES:
        want_scope = "none"
    popular_top_n = _clamp_popular_top_n(popular_top_n)
    # Unchecked checkboxes aren't posted at all; a checked one sends "on".
    resync = resync_existing.strip().lower() in ("on", "true", "1", "yes")

    pid = spotify_scrape.parse_playlist_id(playlist)
    if pid is None:
        return _spotify_panel.error_response(
            request,
            "That doesn't look like a Spotify playlist URL or id.",
        )

    sources = request.app.state.sources
    db = request.app.state.db
    return _spotify_panel.start(
        background_tasks, request, {
            "playlist": pid, "monitor_mode": monitor_mode,
            "want_scope": want_scope, "popular_top_n": popular_top_n},
        job=lambda progress: import_spotify_playlist(
            sources, db, pid,
            mode=mode, want_scope=want_scope, popular_top_n=popular_top_n,
            monitor_mode=monitor_mode, resync_existing=resync,
            progress=progress,
        ),
        fail_log=f"Spotify playlist import failed for {pid!r}",
        # SpotifyScrapeError is an expected outcome (bad/private playlist,
        # capture failure): user-facing message + WARNING, not a traceback.
        friendly_error=lambda exc: (
            f"Couldn't read the playlist — {exc}"
            if isinstance(exc, spotify_scrape.SpotifyScrapeError) else None
        ),
    )


@router.get("/ui/partials/spotify-status", include_in_schema=False)
def partial_spotify_status(request: Request, poll: int = 0, seen: int = -1):
    return _spotify_panel.poll_response(request, poll, seen)


# ---------------------------------------------------------------------------
# Fill discographies
#
# Every importer above points outward — tags, charts, playlists, related
# artists — and brings in artists the library does not have. This one points
# inward: artists already owned, but represented by one or two albums.
#
# It imports nothing. sync already pulled each artist's whole discography into
# `albums` with owned = 0, so the candidates are rows that exist; the "add" is
# flipping albums.wanted. Naming that an import would be misleading about both
# what it costs and what can go wrong.
# ---------------------------------------------------------------------------

#: Inclusive ceiling on the owned-albums threshold. 10 is well past useful —
#: it is a guard on a hand-rolled POST, not a considered limit.
_FILL_MAX_OWNED_CEILING = 10


def _fill_int(value, default: int) -> int:
    """An int from whatever the wire supplied, or `default`.

    The filters reach the preview as QUERY parameters, so they are whatever
    someone typed into the address bar. Declaring them `int` on the route
    hands the rejection to FastAPI, which answers 422 BEFORE the handler
    runs — and a 422 renders an htmx error toast in place of the panel whose
    whole job is telling the operator how big the run will be. Parsing here
    instead is what makes the fall-back promise below actually true for a
    stray letter, not only for a number out of range.
    """
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return default


def _fill_filters(max_owned, genre_id, exclude_wanted: str) -> dict:
    """Settle the three filter fields into thin_artists kwargs.

    Shared by the preview and the sweep so the two cannot disagree: the
    operator is shown a count by one and the run is built by the other, and a
    drift between them is a lie about what is about to happen.

    Every field falls back rather than 400s. These arrive from a form that may
    have been open in a tab across a restart, or from a hand-edited URL, and
    the fallbacks are all the narrow reading — the cheap end of each axis.
    """
    max_owned = _fill_int(max_owned, 1)
    genre_id = _fill_int(genre_id, 0)
    if not 1 <= max_owned <= _FILL_MAX_OWNED_CEILING:
        max_owned = 1
    return {
        "max_owned": max_owned,
        # 0 is the select's "every genre" option and the unposted-field
        # default; both mean no genre predicate at all.
        "genre_id": genre_id if genre_id > 0 else None,
        # Unchecked checkboxes aren't posted; the absent field must read as
        # "no". Same parse as empty_artists_want's resync box.
        "exclude_wanted": exclude_wanted.strip().lower()
        in ("on", "true", "1", "yes"),
    }


def _fill_batch(batch, total: Optional[int] = None) -> int:
    """The Random batch field as a run size: 0 means "every match".

    Shared by the preview and the sweep for the same reason _fill_filters is.
    The filters decide WHICH artists qualify and this decides how many of
    them get swept, so a preview that read the filters but not this one
    printed the match count as though it were the run size — set a batch of
    25 against 4,000 matches and the line above the button still promised
    4,000.

    `total` collapses a batch at or above the match count back to 0: the
    sweep applies it as a LIMIT, and a LIMIT wider than the set is every
    row. Saying "a random 100 of 40" would be a distinction the run does not
    actually make.
    """
    batch = _fill_int(batch, 0)
    if batch <= 0:
        return 0
    if total is not None and batch >= total:
        return 0
    return batch


#: How many matching artists the preview lists. The COUNT is always the whole
#: set — this caps only the sample, so the panel stays a fixed size whether it
#: matched six artists or six thousand.
_FILL_PREVIEW_ROWS = 50


@router.get("/ui/thin-artists", include_in_schema=False)
def thin_artists_page(request: Request):
    if not _is_member(request):
        return Response(status_code=status.HTTP_403_FORBIDDEN)
    db = request.app.state.db
    return templates.TemplateResponse(
        request,
        "thin_artists.html",
        _ctx(request, nav_active="thin-artists",
             all_genres=db.get_all_genres(),
             popular_default=_popular_default(db),
             max_owned_ceiling=_FILL_MAX_OWNED_CEILING),
    )


@router.get("/ui/partials/thin-artists-preview", include_in_schema=False)
def partial_thin_artists_preview(
    request: Request,
    # Declared `str`, not `int`: these are query parameters off a URL a
    # person may have edited, and `int` would let FastAPI 422 the render
    # before _fill_filters ever got the chance to fall back. See _fill_int.
    max_owned: str = "1",
    genre_id: str = "0",
    exclude_wanted: str = "",
    # Not a filter — it does not change WHICH artists qualify — but it does
    # change how many of them the run touches, so the panel has to know it
    # or the number it prints is not the size of the run. The form already
    # sends it (hx-include names the whole form); it was simply not read.
    batch: str = "0",
):
    """The match count and a sample of the matches, re-rendered whenever a
    filter changes. Read-only, and every parameter falls back rather than
    failing — these arrive from a URL, and a junk value must not 500 a panel
    whose whole job is telling the operator how big the run will be."""
    if not _is_member(request):
        return Response(status_code=status.HTTP_403_FORBIDDEN)
    db = request.app.state.db
    filters = _fill_filters(max_owned, genre_id, exclude_wanted)
    # One scan, not two. `total` is every artist that matches; `artists` is
    # the capped sample shown. Asking separately cost a second full grouped
    # scan of `albums` on every filter change (~0.6s each at 1.2M albums)
    # and let the number shown drift from the list under it.
    artists, total = db.thin_artists_with_total(
        **filters, limit=_FILL_PREVIEW_ROWS)
    return templates.TemplateResponse(
        request,
        "_thin_artists_preview.html",
        _ctx(request, total=total, artists=artists,
             preview_rows=_FILL_PREVIEW_ROWS,
             # The sweep's own reading of the field: 0 or less means "every
             # match", and a batch at or above the match count is every
             # match too, because it becomes a LIMIT wider than the set.
             # Normalised here so the template states the run size rather
             # than re-deriving the rule.
             batch=_fill_batch(batch, total)),
    )


@router.post("/ui/thin-artists", include_in_schema=False)
def thin_artists_sweep(
    request: Request,
    background_tasks: BackgroundTasks,
    max_owned: int = Form(1),
    genre_id: int = Form(0),
    exclude_wanted: str = Form(""),
    want_scope: str = Form("popular"),
    popular_top_n: int = Form(0),
    batch: int = Form(0),
    csrf: str = Form(""),
):
    """Resolve the filters to a concrete artist list and sweep it.

    The list is resolved HERE, not inside the background job: the operator was
    shown a count for this filter set, and the job must act on the set that
    count described rather than re-query a database the job itself is
    mutating.
    """
    # The same guard the page, the preview, the status poll and the cancel
    # all carry. The webauth allowlist is the boundary that actually stops a
    # downloader here, but this is the one route of the five that STARTS
    # work, so it is the last one that should depend on a single list entry
    # staying correct.
    if not _is_member(request):
        return Response(status_code=status.HTTP_403_FORBIDDEN)
    if not _csrf_value_ok(request, csrf):
        return _fill_panel.error_response(
            request, "Session expired — reload and try again.",
        )
    # Before the scan below, not after it. Resolving the filters is a full
    # grouped scan of `albums` -- seconds on a real library -- and a
    # double-clicked submit would pay for a whole one only to be told a
    # sweep is already running. start() still makes the authoritative claim;
    # this is the cheap read that keeps the common accident cheap. Answered
    # with the same panel the cancel route uses, so there is no second
    # already-running render to drift.
    if _fill_panel.lock.locked():
        return _fill_panel.poll_response(request, 0)
    db = request.app.state.db
    filters = _fill_filters(max_owned, genre_id, exclude_wanted)
    # A stale form or a hand-rolled POST falls back to the cheaper scope
    # rather than flooding the Wanted page off an unrecognised value.
    scope = want_scope if want_scope in _EMPTY_WANT_SCOPES else "popular"
    # Resolved here rather than down in want_popular_for_artist so the status
    # panel can name the number it actually used.
    top_n = _clamp_popular_top_n(popular_top_n) or _popular_default(db)
    # 0 (and anything negative) means "every match"; a positive number is a
    # random sample of that size. Through _fill_batch, which is what the
    # preview reads too, so the size it printed is the size that runs.
    size = _fill_batch(batch)
    limit = size or None
    rows = db.thin_artists(**filters, limit=limit, shuffle=limit is not None)
    if not rows:
        # Not an error in the run — an empty filter. Starting a sweep over
        # nothing would render "processed 0 artists", which reads like the
        # sweep failed rather than like the filters matched nobody.
        return _fill_panel.error_response(
            request,
            "No artists match those filters — try a higher album count, "
            "a different genre, or clear the wanted filter.",
        )
    ids = [row["id"] for row in rows]
    sources = request.app.state.sources
    return _fill_panel.start(
        background_tasks, request,
        {"total": len(ids), "max_owned": filters["max_owned"],
         "want_scope": scope, "popular_top_n": top_n},
        job=lambda progress: _run_empty_sweep(
            sources, db, ids, resync=False, want_scope=scope,
            popular_top_n=top_n, progress=progress,
            # Read through the panel, not captured as a bool: the operator
            # presses Stop long after this lambda was built.
            should_stop=_fill_panel.should_stop,
        ),
        fail_log=f"fill-discographies sweep failed over {len(ids)} artists",
    )


@router.post("/ui/thin-artists/cancel", include_in_schema=False)
def thin_artists_cancel(request: Request, csrf: str = Form("")):
    """Ask the running sweep to stop at the next artist.

    Answers with the panel either way: a stop that arrives just as the run
    finishes is a race, not an error, and re-rendering is what tells the
    operator which of the two happened. Mirrors scan_cancel.
    """
    if not _is_member(request):
        return Response(status_code=status.HTTP_403_FORBIDDEN)
    if not _csrf_value_ok(request, csrf):
        return _fill_panel.error_response(
            request, "Session expired — reload and try again.",
        )
    _fill_panel.request_cancel()
    return _fill_panel.poll_response(request, 0)


@router.get("/ui/partials/thin-artists-status", include_in_schema=False)
def partial_thin_artists_status(request: Request, poll: int = 0,
                                seen: int = -1):
    if not _is_member(request):
        return Response(status_code=status.HTTP_403_FORBIDDEN)
    return _fill_panel.poll_response(request, poll, seen)


# ---------------------------------------------------------------------------
# One-click add from an importer's ambiguity report
#
# Shared by every panel above, because the report they render is the same one.
# When a name is ambiguous the importer refuses to guess and lists the
# candidates instead; these two routes are what turn that list from something
# the operator must retype MusicBrainz ids out of into something they can
# click.
# ---------------------------------------------------------------------------


@router.post("/ui/imports/add-candidate", include_in_schema=False)
def imports_add_candidate(
    request: Request,
    background_tasks: BackgroundTasks,
    csrf: str = Form(""),
    mb_id: str = Form(""),
    name: str = Form(""),
    monitor_mode: str = Form("all"),
    want_scope: str = Form("none"),
    popular_top_n: int = Form(0),
    fetch_genres: str = Form(""),
    label: str = Form(""),
):
    """Add one candidate the importer refused to choose between.

    The importer stopped because the NAME was ambiguous; the operator has now
    resolved that by picking an MBID off the list. Handing that id back to
    _import_artist_list as a one-artist list is what makes this identical to
    the import that would have happened otherwise: _do takes the supplied-mbid
    branch, anchors on MusicBrainz, applies the same monitor/want settings,
    and records the origin as 'supplied' — which it is, a human chose it.

    Deliberately NOT a re-run of the ambiguous resolve: nothing here consults
    the name again, so the guard cannot refuse the operator's own decision.
    """
    if not _is_member(request):
        return Response(status_code=status.HTTP_403_FORBIDDEN)
    if not _csrf_value_ok(request, csrf):
        return Response(status_code=status.HTTP_403_FORBIDDEN)
    mb_id = (mb_id or "").strip()
    name = (name or "").strip()
    if not mb_id or not name:
        return _ambiguous_add_panel.error_response(
            request, "Nothing to add — reload the page and try again.")

    # Form values are operator-supplied and reach sync directly, so they are
    # clamped here exactly as the import handlers clamp their own.
    if not _is_admin(request) or monitor_mode not in _MONITOR_MODES:
        monitor_mode = "all"
    # Junk falls back to "none", as the release-oriented importers do, not to
    # the "all" the four artist-oriented ones use. Their fallback restates a
    # choice the operator made at a visible form control; this value arrives
    # from a hidden field, so an unreadable one is a bug rather than a choice,
    # and the safe reading of a bug is to want nothing.
    if want_scope not in _WANT_SCOPES:
        want_scope = "none"
    top_n = _clamp_popular_top_n(popular_top_n)
    # Unchecked checkboxes aren't posted at all; the macro sends "1" or "".
    genres = fetch_genres.strip().lower() in ("on", "true", "1", "yes")

    sources = request.app.state.sources
    db = request.app.state.db

    def _busy() -> Response:
        """One add at a time — but say so about the RIGHT artist.

        This response replaces the button that was clicked, so it re-renders
        that button (the operator can retry once the running add finishes)
        with the refusal beside it, and it never polls: a polling element
        here would resolve to the other add's outcome in this candidate's
        place, reporting an artist as added that was not.
        """
        return templates.TemplateResponse(
            request, "_ambiguous_add_busy.html",
            _ctx(request, mb_id=mb_id, add_name=name,
                 candidate_label=label or name,
                 import_monitor_mode=monitor_mode,
                 import_want_scope=want_scope,
                 import_popular_top_n=top_n,
                 import_fetch_genres=genres),
        )

    return _ambiguous_add_panel.start(
        background_tasks, request,
        {"name": name, "monitor_mode": monitor_mode,
         "want_scope": want_scope, "popular_top_n": top_n,
         "fetch_genres": genres},
        job=lambda progress: import_chosen_artist(
            sources, db, name=name, mb_id=mb_id,
            monitor_mode=monitor_mode,
            want_scope=want_scope, popular_top_n=top_n,
            fetch_genres=genres,
            progress=progress,
        ),
        fail_log=f"one-click add failed for {name!r} ({mb_id})",
        busy_response=_busy,
    )


@router.post("/ui/imports/dismiss-candidate", include_in_schema=False)
def imports_dismiss_candidate(request: Request, csrf: str = Form("")):
    """Remove one refused name from the panel. View-only, by construction.

    There is nothing to record: the artist was never added, and the panel's
    state is replaced wholesale by the next run anyway. This exists so an
    operator working down an eleven-name list can clear the ones they have
    handled. It returns an empty body, which htmx swaps in place of the row.

    Still CSRF-gated. It changes nothing, but it is a POST, and leaving one
    route in the set unguarded is how the next one written beside it ends up
    unguarded too.
    """
    if not _is_member(request):
        return Response(status_code=status.HTTP_403_FORBIDDEN)
    if not _csrf_value_ok(request, csrf):
        return Response(status_code=status.HTTP_403_FORBIDDEN)
    return Response("", media_type="text/html")


@router.get("/ui/partials/ambiguous-add-status", include_in_schema=False)
def partial_ambiguous_add_status(request: Request, poll: int = 0, seen: int = -1):
    if not _is_member(request):
        return Response(status_code=status.HTTP_403_FORBIDDEN)
    return _ambiguous_add_panel.poll_response(request, poll, seen)


# ---------------------------------------------------------------------------
# Artwork
#
# Every <img> in the UI points here rather than at a source CDN. The routes
# resolve the image URL from the DB row (so no caller-supplied URL is ever
# fetched — no SSRF surface) and serve it through the persistent disk cache:
# first request downloads and stores, every later request is a local file
# read, in perpetuity. With SEEKR_ART_CACHE off they fall back to a redirect
# to the source URL, so the templates never need to know the difference.
# ---------------------------------------------------------------------------

# Cacheable for a week client-side. The endpoint URL is stable per row, so
# this must stay finite: after a meta refresh swaps an artist's image, the
# browser picks the new one up on the next expiry.
_ART_HEADERS = {"Cache-Control": "public, max-age=604800"}


def _serve_art(request: Request, url: Optional[str], max_edge: int) -> Response:
    """`max_edge` is the route's size class (cover vs artist hero) — first
    downloads are recompressed to it before they hit the disk cache."""
    if not url:
        return Response(status_code=status.HTTP_404_NOT_FOUND)
    db = request.app.state.db
    if not settings_catalog.resolve_typed(db, "SEEKR_ART_CACHE"):
        return RedirectResponse(url, status_code=status.HTTP_307_TEMPORARY_REDIRECT)
    art = art_cache.cache_for(db).fetch(url, max_edge=max_edge)
    if art is None:
        return Response(status_code=status.HTTP_404_NOT_FOUND)
    return FileResponse(art.path, media_type=art.media_type, headers=_ART_HEADERS)


@router.get("/ui/art/artist/{artist_id}/{kind}", include_in_schema=False)
def artist_art(request: Request, artist_id: int, kind: str):
    """An artist's image. `kind` picks the preferred size ('image' = the
    full-size hero, 'thumb' = the small one); either falls back to the
    other so a half-populated row still shows something."""
    if kind not in ("thumb", "image"):
        return Response(status_code=status.HTTP_404_NOT_FOUND)
    artist = request.app.state.db.get_artist_art(artist_id)
    if artist is None:
        return Response(status_code=status.HTTP_404_NOT_FOUND)
    if kind == "image":
        url = artist.get("image") or artist.get("thumb")
    else:
        url = artist.get("thumb") or artist.get("image")
    return _serve_art(request, url, art_cache.ARTIST_MAX_EDGE)


@router.get("/ui/art/album/{album_id}", include_in_schema=False)
def album_art(request: Request, album_id: int):
    """An album's cover: the merged source thumb, else the Cover Art
    Archive's deterministic URL for MB-only albums (404 when CAA has no
    art — the template's onerror reveals the placeholder)."""
    album = request.app.state.db.get_album_art(album_id)
    # Downloaders only ever see owned albums (see album_tracks) — keep their
    # reachable artwork consistent with that.
    if album is None or (not _is_member(request) and not album["owned"]):
        return Response(status_code=status.HTTP_404_NOT_FOUND)
    url = album.get("thumb")
    if not url and album.get("mb_release_group_id"):
        url = art_cache.caa_release_group_url(album["mb_release_group_id"])
    return _serve_art(request, url, art_cache.COVER_MAX_EDGE)


# ---------------------------------------------------------------------------
# Downloads
#
# ZIP exports of owned albums, served straight from the music library mount
# (SEEKR_MUSIC_ROOT) at the per-album directories the collection scan
# recorded in
# albums.path. Archives are streamed as they're built (zipstream.zip_stream:
# STORED entries, ~one chunk in memory, no temp files), so even a
# multi-gigabyte discography starts downloading immediately. The trade-off
# is no Content-Length — browsers show indeterminate progress and can't
# resume. Each active download occupies one thread of Starlette's sync
# threadpool for its duration; fine for the single-user deployment model.
# ---------------------------------------------------------------------------

_FILENAME_BAD_RE = re.compile(r'[\x00-\x1f"\\/:*?<>|]')


def _downloads_enabled(request: Request) -> bool:
    """Whether to show download/audition links: a backend is configured AND
    currently reachable. For a remote collection this hides the links (and the
    audition player) while the collection host is offline, rather than offering
    ones that would fail — a cached probe keeps it cheap. Local is always
    reachable once configured."""
    store = storage.get_storage(request.app.state.db)
    return store is not None and store.available()


def _safe_filename(name: str) -> str:
    """Strip characters illegal in a filename (never empty)."""
    return _FILENAME_BAD_RE.sub("", name).strip().strip(".") or "download"


def _content_disposition(filename: str, *, disposition: str = "attachment") -> str:
    """A Content-Disposition value that forces a download saved as `filename`
    (already sanitized, extension included). ASCII fallback plus RFC 5987
    filename* so non-ASCII names survive. The audition stream passes
    disposition='inline' so the browser plays rather than saves."""
    ascii_name = filename.encode("ascii", "ignore").decode().strip()
    if not ascii_name.lstrip("."):
        ascii_name = "download"
    elif ascii_name.startswith("."):
        # A fully non-ASCII stem leaves only the extension; keep it usable
        # (e.g. '北京.flac' -> 'download.flac', not a hidden '.flac').
        ascii_name = "download" + ascii_name
    utf8_name = urllib.parse.quote(filename, safe="")
    return (
        f'{disposition}; filename="{ascii_name}"; '
        f"filename*=UTF-8''{utf8_name}"
    )


def _zip_headers(stem: str) -> dict:
    """Content-Disposition for a ZIP named after `stem`."""
    return {"Content-Disposition": _content_disposition(f"{_safe_filename(stem)}.zip")}


def _file_download_name(arcname: str) -> str:
    """A single, descriptive filename for one member of an unzipped download.
    The arcname carries the album (and, for a discography, the artist) folder
    as path segments; flatten them to a ' - ' separated name so the loose files
    stay grouped and sorted in a phone's download folder, then strip anything
    illegal in a filename. e.g. 'Animals (1977)/01 Pigs.flac' ->
    'Animals (1977) - 01 Pigs.flac'."""
    return _safe_filename(arcname.replace("/", " - "))


# User-Agent strings are unbounded; cap what we persist so a hostile client
# can't bloat the download_log row.
_USER_AGENT_MAX = 400


def _client_ip(request: Request) -> str:
    """The end user's IP for audit logging. seekr binds to loopback behind
    Caddy (the only thing that can reach it), which sets X-Forwarded-For; the
    original client is that header's left-most entry. Trusting it is safe
    precisely because nothing but Caddy can connect. Fall back to the immediate
    peer when the header is absent (a direct/local request)."""
    xff = request.headers.get("x-forwarded-for", "")
    if xff:
        first = xff.split(",")[0].strip()
        if first:
            return first
    return request.client.host if request.client else ""


def _user_agent(request: Request) -> str:
    return request.headers.get("user-agent", "")[:_USER_AGENT_MAX]


def _counting_stream(source, on_done):
    """Yield from `source` while tallying the bytes sent, then call
    on_done(bytes_sent, status, ended_at) exactly once when the stream ends:
    'completed' on a clean drain, 'aborted' when the client disconnects
    (GeneratorExit), 'error' on any other failure. `ended_at` is when it
    ended (db._now()'s format), taken here because an aborted stream's
    on_done runs later, on the writer thread. on_done failures are
    swallowed so best-effort logging can never break the response."""
    sent, final = 0, "aborted"  # default: client vanished mid-stream
    try:
        for chunk in source:
            sent += len(chunk)
            yield chunk
        final = "completed"
    except GeneratorExit:
        raise  # client disconnect -> status stays 'aborted'
    except Exception:
        final = "error"
        raise
    finally:
        # A clock read and a string: no lock, so safe from a finalizer too.
        ended = datetime.now(timezone.utc).isoformat()
        if final == "aborted":
            # Possibly a GC finalizer: never write from here. See
            # _stream_done_queue.
            _stream_done_queue.put((on_done, (sent, final, ended)))
        else:
            try:
                on_done(sent, final, ended)
            except Exception:
                log.exception("download-log finish failed")


# A stream's close reaches its generator as GeneratorExit -- from a
# disconnect, or from the garbage collector finalizing an abandoned one. The
# collector runs at an arbitrary allocation on whatever thread triggered it,
# including one inside Database._tx holding the non-reentrant _write_lock; the
# log write from `finally` then waited on its own lock forever, and so did
# every writer in the process (py-spy, 2026-09-24: event loop in
# player_position_save -> json.loads -> [GC] _counting_stream -> _tx).
# Aborted streams therefore hand their accounting to one writer thread.
# SimpleQueue.put is reentrant (safe from finalizers); nothing on this path
# may take a lock, which is why the worker starts here, at import.
# Completed and failed streams stay synchronous: they finish inside an
# ordinary next() on a threadpool worker that holds no lock.
_stream_done_queue: "queue.SimpleQueue" = queue.SimpleQueue()


def _stream_done_worker() -> None:
    while True:
        fn, args = _stream_done_queue.get()
        try:
            fn(*args)
        except Exception:
            log.exception("download-log finish failed")


threading.Thread(target=_stream_done_worker, name="stream-log-writer",
                 daemon=True).start()


def _flush_stream_logs(timeout: float = 5.0) -> bool:
    """Wait until every deferred stream write queued so far has run (tests)."""
    done = threading.Event()
    _stream_done_queue.put((done.set, ()))
    return done.wait(timeout)


# Coalescing window for audition stream logging. One track is many HTTP
# requests -- the browser re-requests with a Range on every seek -- so
# without this a player skipping an album writes a row per skip plus a row
# per scrub, and the Downloads page drowns the very signal the
# account-sharing monitor is there to read. Longer than a track, shorter
# than a listening session.
_STREAM_LOG_TTL = 1800.0          # seconds
_STREAM_LOG_MAX = 512             # bounded: this is a cache, not a ledger
_stream_log_lock = threading.Lock()
#: (user_id, album_id, relpath) -> (log_id, monotonic deadline)
_stream_logs: "dict[tuple, tuple[int, float]]" = {}


def _stream_log_id(key: tuple) -> Optional[int]:
    """The open log row for `key`, or None when the window has closed.

    In-process by design. A restart simply starts a new row: this is
    best-effort accounting on top of a log that is already best-effort, and
    the alternative -- a durable coalescing table -- would put a write on
    the stream path to save rows on the read path.
    """
    now = time.monotonic()
    with _stream_log_lock:
        for k, (_lid, deadline) in list(_stream_logs.items()):
            if deadline <= now:
                _stream_logs.pop(k, None)
        hit = _stream_logs.get(key)
        return hit[0] if hit else None


def _forget_stream_log(key: tuple, log_id: int) -> None:
    """Drop `key`, if it still points at `log_id`. A late write for a row
    that has vanished must not take a newer row's key with it (writes for
    aborted streams land late, on the writer thread)."""
    with _stream_log_lock:
        hit = _stream_logs.get(key)
        if hit is not None and hit[0] == log_id:
            del _stream_logs[key]


def _remember_stream_log(key: tuple, log_id: int) -> None:
    now = time.monotonic()
    with _stream_log_lock:
        if len(_stream_logs) >= _STREAM_LOG_MAX:
            # Evict the nearest-to-expiry rather than clearing: a burst of
            # distinct tracks must not throw away the one being played.
            oldest = min(_stream_logs, key=lambda k: _stream_logs[k][1])
            _stream_logs.pop(oldest, None)
        _stream_logs[key] = (log_id, now + _STREAM_LOG_TTL)


def _start_download_log(
    request: Request,
    *,
    kind: str,
    target_id: int,
    title: str,
    file_count: int,
    planned_bytes: int,
    detail: str,
    coalesce_key: Optional[tuple] = None,
):
    """Open a download_log row and return the on_done callback that closes it
    (fed to _counting_stream). Shared by the ZIP, loose-file and stream
    responses so the audit fields the account-sharing monitor reads can't
    drift between them. Logging is best-effort — every DB call is guarded so
    it can never break the download itself. `detail` is the free-form tail of
    the audit log line (e.g. 'files=12' or the single file's name).

    `coalesce_key` folds repeat requests for the same thing onto one row
    within _STREAM_LOG_TTL: the audition stream passes (user, album,
    relpath), so a seek adds bytes to the track's row instead of opening
    another. Callers that pass None behave exactly as they always have.
    """
    db = request.app.state.db
    ip = _client_ip(request)
    # The session carries the display name (not the login handle); store it as
    # the who-snapshot so the row stays legible after the account is deleted.
    who = request.session.get("name", "") or ""

    def _accumulator(row_id: int):
        def _accumulate(sent: int, final: str,
                        ended_at: Optional[str] = None) -> None:
            try:
                if not db.add_download_log_bytes(row_id, sent, final,
                                                 ended_at):
                    # The row is gone -- prune_download_log swept past
                    # it. Drop the key so the next request opens a
                    # fresh row instead of accumulating into nothing
                    # for the rest of the window.
                    _forget_stream_log(coalesce_key, row_id)
                    log.warning(
                        "download-log row %s vanished mid-window; "
                        "%d bytes not recorded", row_id, sent)
            except Exception:
                log.exception("download-log accumulate failed")
        return _accumulate

    if coalesce_key is not None:
        existing = _stream_log_id(coalesce_key)
        if existing is not None:
            return _accumulator(existing)

    log_id: Optional[int] = None
    try:
        log_id = db.start_download_log(
            user_id=request.session.get("user_id"),
            username=who,
            role=request.session.get("role", "") or "",
            ip=ip,
            user_agent=_user_agent(request),
            kind=kind,
            target_id=target_id,
            title=title,
            file_count=file_count,
            planned_bytes=planned_bytes,
        )
    except Exception:
        log.exception("download-log start failed")
    if coalesce_key is not None and log_id is not None:
        _remember_stream_log(coalesce_key, log_id)
    log.info(
        "download user=%s id=%s ip=%s kind=%s target=%s %s bytes=%d",
        who or "?", request.session.get("user_id"), ip,
        kind, target_id, detail, planned_bytes,
    )

    if coalesce_key is not None and log_id is not None:
        # ADD, like every later request on the row: an aborted stream's
        # write is deferred (see _stream_done_queue), so a seek's request
        # can finish first, and a SET here would wipe its bytes.
        return _accumulator(log_id)

    def _done(sent: int, final: str,
              ended_at: Optional[str] = None) -> None:
        if log_id is not None:
            db.finish_download_log(log_id, sent, final, ended_at)

    return _done


def _logged_zip_response(
    request: Request,
    store: storage.Storage,
    stem: str,
    members: list[storage.Member],
    *,
    kind: str,
    target_id: int,
    title: str,
) -> StreamingResponse:
    """Stream `members` as a ZIP while recording the download in download_log:
    a row opens here with the estimated size, then closes with the actual bytes
    delivered and a final status when the stream ends or the client disconnects.
    Bytes come from `store` (a local file or a remote proxy) via the opener."""
    file_count, planned_bytes = _download_summary(members)
    done = _start_download_log(
        request, kind=kind, target_id=target_id, title=title,
        file_count=file_count, planned_bytes=planned_bytes,
        detail=f"files={file_count}",
    )

    def _opener(m: storage.Member):
        return store.open(m.relpath, 0, m.size)

    return StreamingResponse(
        _counting_stream(zipstream.zip_stream(members, _opener), done),
        media_type="application/zip",
        headers=_zip_headers(stem),
    )


def _logged_file_response(
    request: Request,
    store: storage.Storage,
    member: storage.Member,
    download_name: str,
    *,
    kind: str,
    target_id: int,
    title: str,
) -> Response:
    """Stream a single loose file as an attachment while recording it in
    download_log, mirroring _logged_zip_response. Unlike the ZIP stream a lone
    file's length is known up front (from the listing), so this sends
    Content-Length — a phone then shows a real progress bar. Backs the unzipped
    (loose-file) option, so the per-file bytes still land in the activity log
    and can't be used to slip under the account-sharing monitor. `kind` is
    suffixed '-file' so the log distinguishes these from a single-archive ZIP
    download."""
    try:
        source = store.open(member.relpath, 0, member.size)
    except OSError:
        return Response(status_code=status.HTTP_404_NOT_FOUND)
    size = member.size
    done = _start_download_log(
        request, kind=kind, target_id=target_id, title=title,
        file_count=1, planned_bytes=size, detail=f"file={download_name}",
    )
    media_type = (
        mimetypes.guess_type(download_name)[0] or "application/octet-stream"
    )
    return StreamingResponse(
        _counting_stream(source, done),
        media_type=media_type,
        headers={
            "Content-Disposition": _content_disposition(download_name),
            "Content-Length": str(size),
        },
    )


# --- Download confirmation: size preview + single-walk plan cache -----------
#
# Clicking a download first GETs a /preview endpoint that walks the album
# dir(s) once, reports the size/counts in a modal, and stashes the resolved
# file list under a token in app.state.download_plans. The confirmed download
# carries that token and reuses the list instead of walking again; a cache miss
# (expired, direct URL, mismatch) falls back to a fresh walk so it self-heals.

_PLAN_TTL = 300.0   # seconds a stashed plan stays usable after the preview
_PLAN_MAX = 64      # cap on concurrent plans before the oldest are evicted

# Sync route handlers run in Starlette's threadpool, so concurrent requests can
# touch app.state.download_plans on different threads at once. Guard every
# read-modify-write of that dict with this lock (mirrors _full_sync_lock etc.).
_download_plans_lock = threading.Lock()


def _human_bytes(n) -> str:
    """Binary-prefixed size, one decimal past KB (e.g. '2.4 GB', '900 KB')."""
    if n is None:
        return "—"
    step = 1024.0
    size = float(n)
    for unit in ("bytes", "KB", "MB", "GB", "TB"):
        if size < step or unit == "TB":
            if unit == "bytes":
                return f"{int(size)} bytes"
            return f"{size:.1f} {unit}"
        size /= step
    return f"{size:.1f} TB"  # unreachable; keeps the type checker happy


def _download_summary(members: list[storage.Member]) -> tuple[int, int]:
    """(file_count, total_bytes) for a member list. Sizes come from the listing
    the backend already produced (a local walk or the remote manifest), so the
    preview needs no per-file stat or round-trip."""
    return len(members), sum(m.size for m in members)


def _stash_plan(
    app, kind: str, target_id: int, members: list[storage.Member],
    token: Optional[str] = None,
) -> str:
    """Cache a resolved member list and return its token (fresh unless given).
    Prunes expired entries and evicts the oldest once over the cap. The
    per-file endpoints pass `token` to re-stash a fresh walk under the plan id
    the client is already iterating, so one cache miss doesn't turn into a
    re-walk on every remaining file of the run."""
    plans: dict = app.state.download_plans
    now = time.monotonic()
    token = token or secrets.token_urlsafe(16)
    with _download_plans_lock:
        for tok in [t for t, e in plans.items() if now - e["created"] > _PLAN_TTL]:
            plans.pop(tok, None)
        while len(plans) >= _PLAN_MAX:
            oldest = min(plans, key=lambda t: plans[t]["created"])
            plans.pop(oldest, None)
        plans[token] = {
            "kind": kind,
            "target_id": target_id,
            "members": members,
            "created": now,
        }
    return token


def _load_plan(
    app, token: Optional[str], kind: str, target_id: int, *, consume: bool
) -> Optional[list[storage.Member]]:
    """The member list stashed under `token` iff it exists, is fresh, and
    matches the kind/target; None on any miss (the caller walks fresh). With
    `consume` the entry is popped (one-shot, for the single ZIP download);
    without it the entry stays and its TTL clock restarts, so the many
    per-file requests of one unzipped run keep the plan alive for as long as
    the run is actually progressing."""
    if not token:
        return None
    now = time.monotonic()
    with _download_plans_lock:
        plans = app.state.download_plans
        entry = plans.pop(token, None) if consume else plans.get(token)
        if entry is None:
            return None
        if entry["kind"] != kind or entry["target_id"] != target_id:
            return None
        if now - entry["created"] > _PLAN_TTL:
            return None
        if not consume:
            entry["created"] = now
    return entry["members"]


def _take_plan(
    app, token: Optional[str], kind: str, target_id: int
) -> Optional[list[storage.Member]]:
    """Pop and return the member list for `token` (see _load_plan)."""
    return _load_plan(app, token, kind, target_id, consume=True)


def _peek_plan(
    app, token: Optional[str], kind: str, target_id: int
) -> Optional[list[storage.Member]]:
    """Like _take_plan but leaves the plan in place and slides its TTL, for
    the per-file requests of an unzipped download (see _load_plan)."""
    return _load_plan(app, token, kind, target_id, consume=False)


def _artist_members(
    db, store: storage.Storage, artist_id: int
) -> tuple[list[storage.Member], int]:
    """(members, album_count) across every located owned album of the artist,
    deduping collaboration rows that share a directory."""
    return store.list_artist(db.get_albums_for_artist(artist_id))


def _download_confirm(
    request: Request,
    *,
    title: str,
    download_url: str,
    files_url: Optional[str],
    album_count: int,
    members: list[storage.Member],
    download_label: str = "ZIP",
) -> Response:
    """Render the size-confirmation modal fragment for a pending download.
    `download_url` starts the single ZIP; `files_url` is the per-file endpoint
    (the modal's JS appends &index=N) for the unzipped loose-file option, or
    None for single-file downloads where the ZIP/Files split makes no sense
    (the sole action then reads `download_label` instead of 'ZIP')."""
    file_count, total_bytes = _download_summary(members)
    return templates.TemplateResponse(
        request,
        "_download_confirm.html",
        _ctx(
            request,
            title=title,
            download_url=download_url,
            files_url=files_url,
            album_count=album_count,
            file_count=file_count,
            size=_human_bytes(total_bytes),
            download_label=download_label,
        ),
    )


@router.get("/ui/albums/{album_id}/download/preview", include_in_schema=False)
def album_download_preview(request: Request, album_id: int):
    """Confirmation modal for one album: walk once, report size, stash the plan."""
    db = request.app.state.db
    store = storage.get_storage(db)
    album = db.get_album(album_id)
    if store is None or album is None:
        return Response(status_code=status.HTTP_404_NOT_FOUND)
    members = store.list_album(album)
    if not members:
        return Response(status_code=status.HTTP_404_NOT_FOUND)
    token = _stash_plan(request.app, "album", album_id, members)
    artist = db.get_artist(album["artist_id"])
    artist_name = strip_disambiguation(artist["name"]) if artist else "Unknown"
    return _download_confirm(
        request,
        title=f"{artist_name} — {album['title']}",
        download_url=f"/ui/albums/{album_id}/download?plan={token}",
        files_url=f"/ui/albums/{album_id}/download/file?plan={token}",
        album_count=1,
        members=members,
    )


@router.get("/ui/albums/{album_id}/download/track/preview",
            include_in_schema=False)
def album_track_download_preview(
    request: Request,
    album_id: int,
    index: int = Query(..., ge=0),
):
    """Confirmation modal for one track of an owned album — the same flow as
    the album/discography previews (walk once, report size, stash the plan)
    scoped to a single member, whose confirmed download is the loose-file
    endpoint (one file, so nothing to zip)."""
    db = request.app.state.db
    store = storage.get_storage(db)
    album = db.get_album(album_id)
    if store is None or album is None:
        return Response(status_code=status.HTTP_404_NOT_FOUND)
    members = store.list_album(album)
    if index >= len(members):
        return Response(status_code=status.HTTP_404_NOT_FOUND)
    token = _stash_plan(request.app, "album", album_id, members)
    artist = db.get_artist(album["artist_id"])
    artist_name = strip_disambiguation(artist["name"]) if artist else "Unknown"
    arcname = members[index].arcname
    return _download_confirm(
        request,
        title=(f"{artist_name} — {album['title']} — "
               f"{arcname.split('/', 1)[-1]}"),
        download_url=(f"/ui/albums/{album_id}/download/file"
                      f"?plan={token}&index={index}"),
        files_url=None,
        album_count=1,
        members=[members[index]],
        download_label="Download",
    )


@router.get("/ui/artists/{artist_id}/download/preview", include_in_schema=False)
def artist_download_preview(request: Request, artist_id: int):
    """Confirmation modal for the discography: walk once, report size, stash."""
    db = request.app.state.db
    store = storage.get_storage(db)
    artist = db.get_artist(artist_id)
    if store is None or artist is None:
        return Response(status_code=status.HTTP_404_NOT_FOUND)
    members, album_count = _artist_members(db, store, artist_id)
    if not members:
        return Response(status_code=status.HTTP_404_NOT_FOUND)
    token = _stash_plan(request.app, "artist", artist_id, members)
    return _download_confirm(
        request,
        title=strip_disambiguation(artist["name"]),
        download_url=f"/ui/artists/{artist_id}/download?plan={token}",
        files_url=f"/ui/artists/{artist_id}/download/file?plan={token}",
        album_count=album_count,
        members=members,
    )


@router.get("/ui/albums/{album_id}/download", include_in_schema=False)
def album_download(request: Request, album_id: int, plan: Optional[str] = None):
    """One owned album as a ZIP. Member names sit under the album's own
    directory name (year intact), e.g. 'Animals (1977)/01 Pigs.flac'.

    Reuses the file list a preview stashed under `plan` when present and fresh;
    otherwise walks the dir afresh, so direct (tokenless) URLs still work."""
    db = request.app.state.db
    store = storage.get_storage(db)
    album = db.get_album(album_id)
    if store is None or album is None:
        return Response(status_code=status.HTTP_404_NOT_FOUND)
    members = _take_plan(request.app, plan, "album", album_id)
    if members is None:
        members = store.list_album(album)
    if not members:
        return Response(status_code=status.HTTP_404_NOT_FOUND)
    artist = db.get_artist(album["artist_id"])
    artist_name = strip_disambiguation(artist["name"]) if artist else "Unknown"
    title = f"{artist_name} — {album['title']}"
    return _logged_zip_response(
        request, store, f"{artist_name} - {album['title']}", members,
        kind="album", target_id=album_id, title=title,
    )


@router.get("/ui/artists/{artist_id}/download", include_in_schema=False)
def artist_download(request: Request, artist_id: int, plan: Optional[str] = None):
    """Every downloadable (owned, located) album of the artist in one ZIP,
    laid out as the stored paths, e.g. 'Pink Floyd/Animals (1977)/01.flac'.
    Albums whose directory vanished are skipped rather than failing the
    whole archive; 404 only when nothing at all is downloadable.

    Reuses the file list a preview stashed under `plan` when present and fresh;
    otherwise walks afresh, so direct (tokenless) URLs still work."""
    db = request.app.state.db
    store = storage.get_storage(db)
    artist = db.get_artist(artist_id)
    if store is None or artist is None:
        return Response(status_code=status.HTTP_404_NOT_FOUND)
    members = _take_plan(request.app, plan, "artist", artist_id)
    if members is None:
        # Collaboration rows can share one directory; list_artist dedups on
        # the resolved dir so the archive doesn't carry the same files twice.
        members, _count = _artist_members(db, store, artist_id)
    if not members:
        return Response(status_code=status.HTTP_404_NOT_FOUND)
    artist_name = strip_disambiguation(artist["name"])
    return _logged_zip_response(
        request, store, artist_name, members,
        kind="artist", target_id=artist_id, title=artist_name,
    )


# --- Unzipped downloads: one loose file per request -------------------------
#
# The "Download files" option in the confirm modal fetches each member as its
# own attachment (the modal's JS walks index=0..file_count-1) so the tracks
# land directly in a phone's download folder with nothing to unzip. Each
# request reuses the same stashed plan via _peek_plan (which, unlike _take_plan,
# doesn't consume it and slides its TTL so an in-progress run never expires)
# and indexes into that deterministic member list; a cache miss re-lists and
# re-stashes under the same token, and the listing's sort keeps the index
# meaning the same file.


@router.get("/ui/albums/{album_id}/download/file", include_in_schema=False)
def album_download_file(
    request: Request,
    album_id: int,
    index: int = Query(..., ge=0),
    plan: Optional[str] = None,
):
    """One file of an owned album, served loose (not zipped). `index` selects
    the member from the listing the preview stashed under `plan`; a cache miss
    re-lists so tokenless/expired requests still resolve."""
    db = request.app.state.db
    store = storage.get_storage(db)
    album = db.get_album(album_id)
    if store is None or album is None:
        return Response(status_code=status.HTTP_404_NOT_FOUND)
    members = _peek_plan(request.app, plan, "album", album_id)
    if members is None:
        members = store.list_album(album)
        if plan and members:
            _stash_plan(request.app, "album", album_id, members, token=plan)
    if index >= len(members):
        return Response(status_code=status.HTTP_404_NOT_FOUND)
    member = members[index]
    artist = db.get_artist(album["artist_id"])
    artist_name = strip_disambiguation(artist["name"]) if artist else "Unknown"
    return _logged_file_response(
        request, store, member, _file_download_name(member.arcname),
        kind="album-file", target_id=album_id,
        title=f"{artist_name} — {album['title']}",
    )


@router.get("/ui/artists/{artist_id}/download/file", include_in_schema=False)
def artist_download_file(
    request: Request,
    artist_id: int,
    index: int = Query(..., ge=0),
    plan: Optional[str] = None,
):
    """One file of an artist's discography, served loose (not zipped)."""
    db = request.app.state.db
    store = storage.get_storage(db)
    artist = db.get_artist(artist_id)
    if store is None or artist is None:
        return Response(status_code=status.HTTP_404_NOT_FOUND)
    members = _peek_plan(request.app, plan, "artist", artist_id)
    if members is None:
        members, _count = _artist_members(db, store, artist_id)
        if plan and members:
            _stash_plan(request.app, "artist", artist_id, members, token=plan)
    if index >= len(members):
        return Response(status_code=status.HTTP_404_NOT_FOUND)
    member = members[index]
    artist_name = strip_disambiguation(artist["name"])
    return _logged_file_response(
        request, store, member, _file_download_name(member.arcname),
        kind="artist-file", target_id=artist_id, title=artist_name,
    )


# --- Audition streaming: in-browser playback of an owned album's files ------
#
# The tracks panel (GET .../tracks) renders an owned album's on-disk audio
# files as play rows; the stream endpoint serves one of them inline with
# single-range support (browsers need Range for <audio> seeking). Reuses
# the download plan cache under its own "album-listen" kind so an audition
# never consumes or collides with a pending download plan. Every stream
# request logs a download_log row (kind "album-stream") with the bytes
# actually delivered — streaming a FLAC album moves the same gigabytes as
# downloading it, so it must stay visible to the account-sharing monitor.

# Formats modern browsers decode natively, with the MIME types the <audio>
# element expects (mimetypes is unreliable for .flac/.opus across platforms).
_STREAM_TYPES = {
    ".mp3": "audio/mpeg",
    ".flac": "audio/flac",
    ".ogg": "audio/ogg",
    ".oga": "audio/ogg",
    ".opus": "audio/ogg",
    ".m4a": "audio/mp4",
    ".aac": "audio/aac",
    ".wav": "audio/wav",
}

# Audio a collection may hold but browsers can't decode; the panel lists
# these greyed-out (rather than silently omitting them) and the stream
# endpoint refuses them.
_UNSTREAMABLE_AUDIO = {
    ".aif", ".aiff", ".ape", ".dff", ".dsf", ".mpc",
    ".shn", ".tak", ".tta", ".wma", ".wv",
}

_RANGE_RE = re.compile(r"bytes=(\d*)-(\d*)$")


def _parse_range(header: Optional[str], size: int):
    """Interpret a Range header against a `size`-byte file: (start, end)
    inclusive for a single satisfiable range, the string 'unsatisfiable'
    when the syntax is valid but out of bounds (-> 416), or None when the
    header is absent, malformed, multi-range, or inverted — RFC 9110 lets a
    server ignore Range entirely, so those all fall back to a full 200."""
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


def _audition_files(members: list[storage.Member],
                    tags: Optional[dict] = None) -> list[dict]:
    """The audio members of an album listing as track rows.

    Carries the member index (the legacy stream selector, kept so an open
    page's URLs keep working), the relpath (the selector the PLAYER uses —
    see album_stream), a display name, whether a browser can decode it,
    and, where the album has been indexed, its m041 title/artist/duration
    and disc/track numbers.

    Sorted by (disc, track, relpath), with relpath as BOTH the tiebreak and
    the fallback, so an unindexed album comes out in exactly the order this
    has always produced. The index is only ever a *display* ordinal — the
    stream selector is the relpath, so re-tagging can reorder the rows
    without changing what any one of them plays.
    """
    tags = tags or {}
    files = []
    for i, m in enumerate(members):
        ext = Path(m.arcname).suffix.lower()
        if ext not in _STREAM_TYPES and ext not in _UNSTREAMABLE_AUDIO:
            continue  # cover art, cues, logs — not part of a listing
        # Drop the arc prefix (the album dir itself); keep any deeper
        # segments so multi-disc layouts stay legible ('CD1/01 ….flac').
        relpath = m.arcname.split("/", 1)[-1]
        tag = tags.get(relpath) or {}
        files.append({
            "index": i,
            "path": relpath,
            "name": tag.get("title") or relpath,
            "title": tag.get("title"),
            "track_artist": tag.get("track_artist"),
            "duration_s": tag.get("duration_s"),
            "disc_no": tag.get("disc_no"),
            "track_no": tag.get("track_no"),
            "playable": ext in _STREAM_TYPES,
        })
    # COALESCE semantics, not `or`: a track legitimately tagged 0 (a hidden
    # or intro track) is a NUMBER, and `f["track_no"] or 999999` would turn
    # it into the sentinel and sort it last. queue_tracks orders the very
    # same rows in SQL with COALESCE(t.track_no, 999999), which keeps the 0
    # and sorts it FIRST -- so the album seed and the artist/genre seeds put
    # such a track at opposite ends of the same album. Only None is missing.
    def _order(f):
        disc = f["disc_no"] if f["disc_no"] is not None else 1
        track = f["track_no"] if f["track_no"] is not None else 999999
        return (disc, track, f["path"])

    files.sort(key=_order)
    return files


@router.get("/ui/albums/{album_id}/stream", include_in_schema=False)
def album_stream(
    request: Request,
    album_id: int,
    index: Optional[int] = Query(None, ge=0),
    path: Optional[str] = None,
    plan: Optional[str] = None,
):
    """One audio file of an owned album, served inline for the player.

    Two selectors. `index` is the member's position in the listing the
    tracks panel stashed under `plan` — the original, kept working because
    an open page may still hold those URLs. `path` is the member's relpath
    within the album, and it is what the PLAYER uses: a queue outlives the
    page it was built on, and any re-scan that adds or removes a file
    renumbers every index after it, so an index-selected queue entry would
    silently start playing the wrong track. `path` cannot drift that way.

    When both arrive, `path` wins and `index` is ignored — a stale bookmark
    carrying both should play rather than 400.

    `path` is resolved by MEMBERSHIP of this album's own listing, not by
    sanitising the string: the value must equal a member's listing-relative
    name exactly. There is no path arithmetic here, so there is no traversal
    surface to defend; a value that is not in the listing is simply absent.

    A cache miss re-lists, so tokenless or expired requests still resolve.
    Non-streamable members 404 — this endpoint is strictly the
    playable-audio surface, the download endpoints serve everything else.
    """
    db = request.app.state.db
    store = storage.get_storage(db)
    album = db.get_album(album_id)
    if store is None or album is None:
        return Response(status_code=status.HTTP_404_NOT_FOUND)
    members = _peek_plan(request.app, plan, "album-listen", album_id)
    if members is None:
        members = store.list_album(album)
        if plan and members:
            _stash_plan(request.app, "album-listen", album_id, members,
                        token=plan)

    member = None
    if path is not None:
        for m in members:
            # The same spelling _audition_files renders and album_files
            # stores: the arcname with the album-dir prefix dropped.
            if m.arcname.split("/", 1)[-1] == path:
                member = m
                break
    elif index is not None and index < len(members):
        member = members[index]
    if member is None:
        return Response(status_code=status.HTTP_404_NOT_FOUND)

    media_type = _STREAM_TYPES.get(Path(member.arcname).suffix.lower())
    if media_type is None:
        return Response(status_code=status.HTTP_404_NOT_FOUND)
    size = member.size

    rng = _parse_range(request.headers.get("range"), size)
    if rng == "unsatisfiable":
        return Response(
            status_code=status.HTTP_416_RANGE_NOT_SATISFIABLE,
            headers={"Content-Range": f"bytes */{size}"},
        )
    start, end = rng if rng else (0, size - 1)
    length = end - start + 1

    # Open eagerly so a member that vanished since it was listed 404s here
    # rather than erroring mid-stream.
    try:
        source = store.open(member.relpath, offset=start, length=length)
    except OSError:
        return Response(status_code=status.HTTP_404_NOT_FOUND)

    artist = db.get_artist(album["artist_id"])
    artist_name = strip_disambiguation(artist["name"]) if artist else "Unknown"
    name = _file_download_name(member.arcname)
    done = _start_download_log(
        request, kind="album-stream", target_id=album_id,
        title=f"{artist_name} — {album['title']}",
        file_count=1, planned_bytes=length,
        detail=f"file={name} range={start}-{end}/{size}",
        # Keyed on the TRACK, so a seek adds bytes to the row this track
        # already has instead of opening another one.
        coalesce_key=(request.session.get("user_id"), album_id,
                      member.arcname.split("/", 1)[-1]),
    )
    headers = {
        "Accept-Ranges": "bytes",
        "Content-Length": str(length),
        "Content-Disposition": _content_disposition(name, disposition="inline"),
    }
    if rng:
        headers["Content-Range"] = f"bytes {start}-{end}/{size}"
    return StreamingResponse(
        _counting_stream(source, done),
        status_code=(status.HTTP_206_PARTIAL_CONTENT if rng
                     else status.HTTP_200_OK),
        media_type=media_type,
        headers=headers,
    )


# --- Player queue seeds ----------------------------------------------------


def _queue_row(album_id: int, relpath: str, title, artist: str, album: str,
               duration_s) -> dict:
    """One queue entry, in the shape player.js consumes.

    Built in exactly one place so the album seed (which reads the storage
    listing) and the other seeds (which read the DB manifest) cannot drift
    into two different shapes.
    """
    return {
        "albumId": album_id,
        "path": relpath,
        # Filename stem when the album is unindexed: a queue must be
        # legible before anyone has paid for an indexing scan.
        "title": title or Path(relpath).stem,
        "artist": artist,
        "album": album,
        "durationS": duration_s,
        "artUrl": f"/ui/art/album/{album_id}",
    }


def _album_queue_rows(request: Request, db, album_id: int,
                      limit: int) -> list[dict]:
    """One album's playable tracks, from the same listing the tracks panel
    renders, annotated with the m041 index where it exists."""
    album = db.get_album(album_id)
    store = storage.get_storage(db)
    if album is None or store is None or not album["owned"]:
        return []
    tags = db.get_album_track_tags(album_id)
    # Resolved ONCE, not inside the loop: an unindexed album has no
    # track_artist on any row, so the fallback used to fire per file and
    # issue one get_artist query per track.
    album_artist = _queue_artist_name(db, album)
    rows: list[dict] = []
    for f in _audition_files(store.list_album(album), tags):
        if not f["playable"]:
            continue
        rows.append(_queue_row(
            album_id, f["path"], f.get("title"),
            f.get("track_artist") or album_artist,
            album["title"], f.get("duration_s")))
    return rows[:limit]


def _queue_artist_name(db, album: dict) -> str:
    artist = db.get_artist(album["artist_id"])
    return strip_disambiguation(artist["name"]) if artist else "Unknown"


# seed=next (spec 2026-09-24 §2): how many candidate albums the route tries
# when a candidate turns out to have nothing playable (every file in
# _UNSTREAMABLE_AUDIO, or a stale manifest). Bounded, or a collection of
# unplayable rips would walk every album on the host.
_NEXT_ALBUM_ATTEMPTS = 5
# The client sends at most 50 (spec §2.3); this bounds the SQL parameter
# list for a client that does not.
_NEXT_ALBUM_EXCLUDE_MAX = 50


def _parse_exclude(raw: Optional[str]) -> set[int]:
    """seed=next's `exclude`: comma-separated positive album ids. Anything
    else is skipped rather than refused -- a bad token must not stop the
    music."""
    ids: set[int] = set()
    for token in (raw or "").split(","):
        token = token.strip()
        # ASCII digits only: str.isdigit() also accepts "²", which int()
        # refuses. At most 19 of them, so below SQLite's integer ceiling (a
        # longer id is a Python int NOT IN (...) cannot bind) -- and checked
        # BEFORE int(), which refuses more than 4300 digits outright. Any of
        # those used to 500.
        if (token.isascii() and token.isdigit() and len(token) <= 19
                and int(token) < 2 ** 63):
            ids.add(int(token))
        if len(ids) >= _NEXT_ALBUM_EXCLUDE_MAX:
            break
    return ids


@router.get("/ui/player/queue", include_in_schema=False)
def player_queue(
    request: Request,
    seed: str,
    album_id: Optional[int] = None,
    artist_id: Optional[int] = None,
    genre: Optional[str] = None,
    limit: int = Query(500, ge=1, le=2000),
    shuffle: int = 0,
    exclude: Optional[str] = None,
):
    """Queue rows for one seed, as JSON for the player.

    ONE route for every seed rather than one per seed: a single allowlist
    entry is a smaller security surface than five, and a genre name in a
    path segment is an allowlist regex nobody wants to own.

    Returns an empty queue — not an error — when the collection backend is
    unreachable, so the player degrades the way the download links already
    do rather than surfacing a failure the operator cannot act on.
    """
    if not _downloads_enabled(request):
        return JSONResponse({"tracks": []})
    db = request.app.state.db

    if seed == "album" and album_id is not None:
        # The album seed reads the STORAGE LISTING, not the DB manifest,
        # because it has to agree with the tracks panel exactly — the panel
        # is what the operator is looking at when they press Play, and
        # LocalStorage.list_album always walks the disk rather than reading
        # album_files. A collection scanned before m017, or not scanned
        # since a re-rip, would otherwise show a full panel beside an empty
        # queue. The multi-album seeds below cannot afford a walk per album
        # and use the manifest, which is also the only thing remote mode
        # has.
        rows = _album_queue_rows(request, db, album_id, limit)
        return JSONResponse({"tracks": rows})

    if seed == "next" and album_id is not None:
        # Auto-continue (spec §2.1). Rows come from the same storage listing
        # the album seed uses, so what is appended agrees with the tracks
        # panel. A candidate with nothing playable is excluded and the next
        # one tried, up to _NEXT_ALBUM_ATTEMPTS.
        skip = _parse_exclude(exclude)
        for _ in range(_NEXT_ALBUM_ATTEMPTS):
            candidate = db.next_owned_album(album_id, skip)
            if candidate is None:
                break
            rows = _album_queue_rows(request, db, candidate, limit)
            if rows:
                return JSONResponse({"tracks": rows})
            skip.add(candidate)
        return JSONResponse({"tracks": []})

    kwargs: dict = {"limit": limit}
    if seed == "artist" and artist_id is not None:
        kwargs["artist_id"] = artist_id
    elif seed == "genre" and genre:
        kwargs["genre"] = genre
    elif seed == "similar" and artist_id is not None:
        kwargs["similar_to"] = artist_id
    elif seed == "random":
        kwargs["random_albums"] = 1
    else:
        return JSONResponse({"error": "unknown seed"},
                            status_code=status.HTTP_400_BAD_REQUEST)

    # In the QUERY, before its LIMIT — see queue_tracks. Shuffling the
    # returned list instead would only ever reorder the first `limit` rows
    # in album-id order, so a genre or discography bigger than the limit
    # could never reach its later albums at all.
    rows = db.queue_tracks(shuffle=bool(shuffle), **kwargs)
    tracks = [_queue_row(r["album_id"], r["relpath"], r["title"],
                         # The album seed strips the "(2)" disambiguation
                         # suffix; this path must too, or the same artist
                         # reads differently depending on which control
                         # started the queue. It only ever removes a
                         # trailing parenthesised integer.
                         strip_disambiguation(r["artist"]),
                         r["album"], r["duration_s"])
              for r in rows]
    return JSONResponse({"tracks": tracks})


# --- Player state (m044, spec 2026-09-24 §4) -------------------------------

_PLAYER_QUEUE_MAX = 2000
_PLAYER_LOOPS = ("off", "queue", "track")
_PLAYER_STATE_MAX_BYTES = 1_000_000
_PLAYER_POSITION_MAX_BYTES = 4096


def _clean_position(value) -> Optional[float]:
    """A playing position in seconds: a finite, non-negative number. bool is
    an int subclass and is refused explicitly."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        value = float(value)
    except OverflowError:       # a JSON integer literal too big for a float
        return None
    if not math.isfinite(value) or value < 0:
        return None
    return value


def _clean_player_state(raw) -> Optional[dict]:
    """The saved player state, well-formed, or None to refuse it.

    Keeps the blob in the one shape player.js reads back. It is NOT an
    authorisation check -- a forged entry grants nothing, because the stream
    route authorises every request on its own. Unknown keys are dropped, and
    artUrl is rebuilt from albumId rather than stored as sent: player.js puts
    it into a CSS url(), and nothing a client sends should end up there.
    """
    if not isinstance(raw, dict) or raw.get("v") != 1:
        return None
    queue = raw.get("queue")
    if not isinstance(queue, list) or len(queue) > _PLAYER_QUEUE_MAX:
        return None
    clean = []
    for e in queue:
        if not isinstance(e, dict):
            return None
        album_id, path = e.get("albumId"), e.get("path")
        if type(album_id) is not int or not isinstance(path, str) or not path:
            return None
        duration = e.get("durationS")
        if isinstance(duration, bool) or not isinstance(duration, (int, float)):
            duration = None
        else:
            try:
                if not math.isfinite(duration):
                    duration = None
            except OverflowError:   # an integer literal too big for a float
                duration = None
        clean.append({
            "albumId": album_id,
            "path": path,
            "title": e.get("title") if isinstance(e.get("title"), str) else None,
            "artist": e.get("artist") if isinstance(e.get("artist"), str) else None,
            "album": e.get("album") if isinstance(e.get("album"), str) else None,
            "durationS": duration,
            "artUrl": f"/ui/art/album/{album_id}",
            "auto": e.get("auto") is True,
        })
    index = raw.get("index")
    if type(index) is not int:
        return None
    if clean and not 0 <= index < len(clean):
        return None
    if not clean and index != -1:
        return None
    if raw.get("loop") not in _PLAYER_LOOPS:
        return None
    if not isinstance(raw.get("closed"), bool):
        return None
    return {"v": 1, "queue": clean, "index": index, "loop": raw["loop"],
            "closed": raw["closed"]}


async def _read_capped_body(request: Request, cap: int) -> Optional[bytes]:
    """The request body, or None when it is larger than `cap` bytes.

    Content-Length is checked first so an honest oversized request is
    refused unread; the stream is still counted, because the header is
    optional (chunked) and a client can lie about it.
    """
    declared = request.headers.get("content-length")
    if declared is not None:
        try:
            if int(declared) > cap:
                return None
        except ValueError:
            return None
    buf = bytearray()
    async for chunk in request.stream():
        buf += chunk
        if len(buf) > cap:
            return None
    return bytes(buf)


async def _player_json_body(request: Request, cap: int):
    """Shared front half of the two player POSTs: session, CSRF, size, JSON.
    Returns (user_id, parsed_body, None) or (None, None, error_response).

    The session check comes FIRST: an API-key caller has no user to key
    on, and should hear 401, not a CSRF 403."""
    user_id = request.session.get("user_id")
    if user_id is None:
        return None, None, Response(status_code=status.HTTP_401_UNAUTHORIZED)
    if not _csrf_header_ok(request):
        return None, None, Response(status_code=status.HTTP_403_FORBIDDEN)
    raw = await _read_capped_body(request, cap)
    if raw is None:
        # A bare 413: Starlette renamed the constant (REQUEST_ENTITY_TOO_LARGE
        # is deprecated, CONTENT_TOO_LARGE is too new for the unpinned
        # fastapi>=0.111 floor), and the number is the same under either.
        return None, None, Response(status_code=413)
    try:
        return user_id, json.loads(raw), None
    except ValueError:
        return None, None, Response(status_code=status.HTTP_400_BAD_REQUEST)


@router.get("/ui/player/state", include_in_schema=False)
def player_state_load(request: Request):
    """The signed-in user's saved queue. Loaded once per full page load --
    a boosted navigation never re-executes player.js."""
    user_id = request.session.get("user_id")
    if user_id is None:
        return Response(status_code=status.HTTP_401_UNAUTHORIZED)
    row = request.app.state.db.get_player_state(user_id)
    if row is None:
        return JSONResponse({"state": None, "position_s": 0, "revision": 0})
    return JSONResponse({"state": row["state"],
                         "position_s": row["position_s"],
                         "revision": row["revision"]})


@router.post("/ui/player/state", include_in_schema=False)
async def player_state_save(request: Request):
    """Replace the user's queue. Always wins (last write wins across tabs
    and devices, spec §4.4) and bumps the revision."""
    user_id, body, error = await _player_json_body(
        request, _PLAYER_STATE_MAX_BYTES)
    if error is not None:
        return error
    if not isinstance(body, dict):
        return Response(status_code=status.HTTP_400_BAD_REQUEST)
    state = _clean_player_state(body.get("state"))
    position = _clean_position(body.get("position_s", 0))
    if state is None or position is None:
        return Response(status_code=status.HTTP_400_BAD_REQUEST)
    # Off the event loop: a write there holds db._write_lock on the one
    # thread every request needs, so any stall in it (see
    # _stream_done_queue) froze /health too, not just the writers.
    revision = await run_in_threadpool(
        request.app.state.db.save_player_state, user_id, state, position)
    return JSONResponse({"revision": revision})


@router.post("/ui/player/position", include_in_schema=False)
async def player_position_save(request: Request):
    """The heartbeat: playing index + position against a revision. Ignored
    -- still 204 -- when the revision is stale, so an old tab cannot write
    its index into a queue another tab replaced. Its own route because a
    keepalive fetch on pagehide is capped at 64 KB, and a long queue is
    more than that."""
    user_id, body, error = await _player_json_body(
        request, _PLAYER_POSITION_MAX_BYTES)
    if error is not None:
        return error
    if not isinstance(body, dict):
        return Response(status_code=status.HTTP_400_BAD_REQUEST)
    revision, index = body.get("revision"), body.get("index")
    position = _clean_position(body.get("position_s"))
    if type(revision) is not int or type(index) is not int or position is None:
        return Response(status_code=status.HTTP_400_BAD_REQUEST)
    # Off the event loop, as in player_state_save.
    await run_in_threadpool(request.app.state.db.save_player_position,
                            user_id, revision, index, position)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# ---------------------------------------------------------------------------
# Artist detail + album actions
# ---------------------------------------------------------------------------


@router.get("/ui/artists/{artist_id}", include_in_schema=False)
def artist_detail(
    request: Request,
    artist_id: int,
    sort: str = "year",
    direction: str = Query("asc", alias="dir"),
    owned: str = "all",
    rtype: str = "all",
    tracks: str = "none",
    q: str = "",
):
    db = request.app.state.db
    artist = db.get_artist(artist_id)
    if artist is None:
        return RedirectResponse("/ui", status_code=_SEE_OTHER)
    # Downloaders only ever see owned albums — force it regardless of any
    # ?owned= the URL carries, so missing releases never reach them. The
    # "user" group and admins see the whole discography.
    if not _is_member(request):
        owned = "owned"
    # A blocked artist is frozen: it is held for the albums the collection
    # already has, so the unowned discography is hidden (not deleted — a block
    # deleted on /ui/artist-blocks brings it straight back) and every control
    # that would spend a source request or queue a download is withdrawn.
    blocked = bool(artist.get("blocked"))
    if blocked:
        owned = "owned"
    page = _prepare_albums(
        db, artist_id, sort, direction, owned, rtype, q=q, limit=_ALBUM_PAGE,
        owned_only=blocked,
    )
    downloads_enabled = _downloads_enabled(request)
    return templates.TemplateResponse(
        request,
        "artist_detail.html",
        _ctx(
            request,
            nav_active="library",
            genres=db.get_genres_for_artist(artist_id),
            **_albums_ctx(page, q, 0),
            **_tracks_ctx(db, page.albums, tracks),
            downloads_enabled=downloads_enabled,
            # has_downloadable comes from _prepare_albums (computed over the
            # unfiltered list, so ?owned=missing doesn't hide the discography
            # download button) — no second full album query needed.
            has_downloadable=downloads_enabled and page.has_downloadable,
            popular_default=_popular_default(db),
            # Includes `artist`, plus the sync-panel state so the page can
            # render the panel inline instead of probing on every visit.
            **_artist_sync_ctx(artist),
            is_blocked=blocked,
            **(_FROZEN_CAPS if blocked else {}),
        ),
    )


@router.get("/ui/artists/{artist_id}/albums", include_in_schema=False)
def artist_albums(
    request: Request,
    artist_id: int,
    sort: str = "year",
    direction: str = Query("asc", alias="dir"),
    owned: str = "all",
    rtype: str = "all",
    tracks: str = "none",
    q: str = "",
    offset: int = 0,
):
    """HTMX fragment behind the sort-header links, the owned/type/title
    filters, the expand-all-tracks toggle, and the scroll-in sentinel."""
    db = request.app.state.db
    artist = db.get_artist(artist_id)
    if artist is None:
        return Response(status_code=status.HTTP_404_NOT_FOUND)
    # Downloaders are pinned to owned albums (see artist_detail).
    if not _is_member(request):
        owned = "owned"
    return _albums_fragment(
        request, db, artist, sort, direction, owned, rtype, tracks,
        q=q, offset=offset,
    )


@router.get("/ui/artists/{artist_id}/related", include_in_schema=False)
def artist_related(request: Request, artist_id: int):
    """The owned artists similar to this one (Last.fm + ListenBrainz), as the
    lazy-loaded 'Related Artists' section. Reads only persisted edges, so it's
    a cheap DB query — the empty case (no owned neighbour, or the artist's
    edges haven't been fetched yet) renders nothing."""
    db = request.app.state.db
    if db.get_artist(artist_id) is None:
        return Response(status_code=status.HTTP_404_NOT_FOUND)
    related = db.get_owned_related(artist_id, limit=_RELATED_OWNED_LIMIT)
    return templates.TemplateResponse(
        request, "_related_owned.html",
        _ctx(request, related=related, related_artist_id=artist_id,
             downloads_enabled=_downloads_enabled(request)),
    )


@router.get("/ui/recommendations", include_in_schema=False)
def recommendations_page(request: Request):
    """Discovery: artists your library repeatedly points at but you don't own,
    ranked by how many of your artists list them as related. Each row can be
    added straight into the library (reusing the Add pipeline + status panel)."""
    db = request.app.state.db
    recs = db.get_unowned_recommendations(
        limit=_RECOMMENDATIONS_PAGE, offset=0,
    )
    return templates.TemplateResponse(
        request, "recommendations.html",
        _ctx(
            request,
            nav_active="recommendations",
            recs=recs,
            next_offset=_RECOMMENDATIONS_PAGE,
            has_more=len(recs) == _RECOMMENDATIONS_PAGE,
            monitor_modes=_MONITOR_MODES,
            popular_default=_popular_default(db),
            # Shared add-status panel state, rendered inline like the Add page
            # so a revisit mid-add shows the running import.
            **_add_status_ctx(),
            # Rendered inline for the same reason: a revisit mid-backfill shows
            # the running job rather than an idle button that would refuse.
            **_similar_backfill_ctx(),
        ),
    )


def _similar_backfill_ctx() -> dict:
    """Template context for the similar-graph backfill panel.

    Lock before state, like the genre backfill's poll: the job writes its final
    state and only then releases, so reading `running` first guarantees the
    state read below is the finished summary rather than a half-written one."""
    running = _similar_backfill_lock.locked()
    state = _similar_backfill_state
    return {
        "backfill_running": running,
        "backfill_progress": state.get("progress") if running else None,
        "backfill_summary": None if running else state.get("summary"),
        "backfill_error": None if running else state.get("error"),
    }


def _similar_backfill_response(request: Request) -> Response:
    return templates.TemplateResponse(
        request, "_similar_backfill_status.html",
        _ctx(request, **_similar_backfill_ctx()),
    )


@router.post("/ui/recommendations/backfill", include_in_schema=False)
def recommendations_backfill(request: Request, background_tasks: BackgroundTasks):
    """Fill the similar-artist graph the Discover page reads from.

    The empty state names this as the remedy, so it has to be reachable from
    there — an empty state that names a fix without offering it is the defect
    the surrounding work exists to remove. Same shape as the genre backfill:
    admin-only, one job at a time behind a module-level lock, run on a
    background thread, with a polled status panel. Never synchronous — the job
    walks every monitored artist through the rate-limited sources."""
    global _similar_backfill_state
    if not _is_admin(request):
        return Response(status_code=status.HTTP_403_FORBIDDEN)
    if not _csrf_header_ok(request):
        return Response(status_code=status.HTTP_403_FORBIDDEN)

    sources = request.app.state.sources
    db = request.app.state.db

    if _similar_backfill_lock.acquire(blocking=False):
        _similar_backfill_state = {
            "summary": None, "error": None, "progress": None,
        }

        def _run() -> None:
            global _similar_backfill_state
            processed = 0
            stored = 0
            remaining = 0
            after_id = 0
            try:
                while True:
                    result = backfill_similar_graph(
                        sources, db,
                        batch=_SIMILAR_BACKFILL_BATCH, after_id=after_id,
                    )
                    batch_processed = int(result.get("processed", 0))
                    processed += batch_processed
                    stored += int(result.get("stored", 0))
                    remaining = int(result.get("remaining", 0))
                    _similar_backfill_state = {
                        "summary": None, "error": None,
                        "progress": {"processed": processed, "stored": stored,
                                     "remaining": remaining},
                    }
                    # A batch that processed nothing means the cursor has swept
                    # the library (every artist past after_id was fresh) or the
                    # SEEKR_BUILD_SIMILAR_GRAPH gate is off. Either way there is
                    # no next batch, and looping on `remaining` alone would spin
                    # forever.
                    if batch_processed == 0 or remaining <= 0:
                        break
                    last_id = result.get("last_id")
                    if last_id is None:
                        break
                    # Advance the resume cursor past this batch, or a re-fetched
                    # artist still counting as stale would be re-selected.
                    after_id = int(last_id)
                _similar_backfill_state = {
                    "summary": {"processed": processed, "stored": stored,
                                "remaining": remaining},
                    "error": None, "progress": None,
                }
            except Exception:
                log.exception("similar-artist graph backfill failed")
                _similar_backfill_state = {
                    "summary": None, "progress": None,
                    "error": "Backfill failed — check the server logs.",
                }
            finally:
                _similar_backfill_lock.release()

        background_tasks.add_task(_run)
    return _similar_backfill_response(request)


@router.get("/ui/partials/similar-backfill-status", include_in_schema=False)
def partial_similar_backfill_status(request: Request):
    """Poll target for the backfill panel. Renders the live tallies rather than
    a 204 while running — unlike a per-artist sync this job takes many minutes,
    and the counter moving is the only sign it is alive."""
    if not _is_admin(request):
        return Response(status_code=status.HTTP_403_FORBIDDEN)
    return _similar_backfill_response(request)


@router.get("/ui/partials/recommendations", include_in_schema=False)
def recommendations_rows(request: Request, offset: int = 0):
    """Pagination fragment for the discovery page — the next page of rows plus
    a fresh Load-more button (or nothing when the list is exhausted)."""
    db = request.app.state.db
    offset = max(0, offset)
    recs = db.get_unowned_recommendations(
        limit=_RECOMMENDATIONS_PAGE, offset=offset,
    )
    return templates.TemplateResponse(
        request, "_recommendations_rows.html",
        _ctx(
            request,
            recs=recs,
            next_offset=offset + _RECOMMENDATIONS_PAGE,
            has_more=len(recs) == _RECOMMENDATIONS_PAGE,
            popular_default=_popular_default(db),
        ),
    )


@router.post("/ui/artists/{artist_id}/monitor-mode", include_in_schema=False)
def set_monitor_mode(
    request: Request,
    artist_id: int,
    monitor_mode: str = Form(...),
    sort: str = Form("year"),
    direction: str = Form("asc", alias="dir"),
    owned: str = Form("all"),
    rtype: str = Form("all"),
    tracks: str = Form("none"),
):
    if not _csrf_header_ok(request):
        return Response(status_code=status.HTTP_403_FORBIDDEN)
    if monitor_mode not in _MONITOR_MODES:
        return Response(status_code=status.HTTP_400_BAD_REQUEST)
    db = request.app.state.db
    artist = db.get_artist(artist_id)
    if artist is None:
        return Response(status_code=status.HTTP_404_NOT_FOUND)
    if artist["blocked"]:
        # The control is not drawn on a frozen page; a posted one changes
        # nothing. Monitoring is the switch that decides what may be wanted,
        # and a blocked artist may want nothing.
        return _albums_fragment(
            request, db, artist, sort, direction, owned, rtype, tracks,
        )
    if not db.set_monitor_mode(artist_id, monitor_mode):
        return Response(status_code=status.HTTP_404_NOT_FOUND)
    return _albums_fragment(
        request, db, db.get_artist(artist_id), sort, direction, owned, rtype,
        tracks,
    )


@router.post("/ui/artists/{artist_id}/wanted", include_in_schema=False)
def mark_all_wanted(
    request: Request,
    artist_id: int,
    sort: str = Form("year"),
    direction: str = Form("asc", alias="dir"),
    owned: str = Form("all"),
    rtype: str = Form("all"),
    tracks: str = Form("none"),
):
    if not _csrf_header_ok(request):
        return Response(status_code=status.HTTP_403_FORBIDDEN)
    db = request.app.state.db
    artist = db.get_artist(artist_id)
    if artist is None:
        return Response(status_code=status.HTTP_404_NOT_FOUND)
    if artist["blocked"]:
        # db.set_wanted_for_artist would ignore this anyway; refusing up here
        # also skips the track fetch below, which is a source request.
        return _albums_fragment(
            request, db, artist, sort, direction, owned, rtype, tracks,
        )
    # Fetch track listings for any missing albums first (mirrors
    # main.mark_artist_wanted) so the wanted view has them.
    if db.artist_needs_track_sync(artist_id):
        try:
            fetch_tracks_only_for_artist(request.app.state.sources, db, artist_id)
        except Exception:
            log.exception("track fetch failed for %s", artist["name"])
    db.set_wanted_for_artist(artist_id, True)
    return _albums_fragment(
        request, db, artist, sort, direction, owned, rtype, tracks
    )


@router.post("/ui/artists/{artist_id}/wanted-popular", include_in_schema=False)
def mark_popular_wanted(
    request: Request,
    artist_id: int,
    popular_top_n: int = Form(0),
    sort: str = Form("year"),
    direction: str = Form("asc", alias="dir"),
    owned: str = Form("all"),
    rtype: str = Form("all"),
    tracks: str = Form("none"),
):
    """The artist-page face of the importers' want_scope=popular: mark only
    the albums carrying the artist's top-N tracks. The stats land in an
    out-of-band status line because the no-popularity-data outcome marks
    nothing — a bare table swap would look like the button did nothing."""
    if not _csrf_header_ok(request):
        return Response(status_code=status.HTTP_403_FORBIDDEN)
    db = request.app.state.db
    artist = db.get_artist(artist_id)
    if artist is None:
        return Response(status_code=status.HTTP_404_NOT_FOUND)
    if artist["blocked"]:
        # want_popular_for_artist already refuses, but reaching it would still
        # render a "0 tracks found" status line that reads like a source
        # answered. Nothing asked it.
        return _albums_fragment(
            request, db, artist, sort, direction, owned, rtype, tracks,
        )
    stats = want_popular_for_artist(
        request.app.state.sources, db, artist_id,
        top_n=_clamp_popular_top_n(popular_top_n),
    )
    fragment = _albums_fragment(
        request, db, artist, sort, direction, owned, rtype, tracks
    )
    status_html = templates.env.get_template(
        "_popular_want_status.html"
    ).render({"artist": artist, "stats": stats})
    return HTMLResponse(fragment.body.decode("utf-8") + status_html)


@router.post("/ui/artists/{artist_id}/unwanted", include_in_schema=False)
def unmark_all_wanted(
    request: Request,
    artist_id: int,
    sort: str = Form("year"),
    direction: str = Form("asc", alias="dir"),
    owned: str = Form("all"),
    rtype: str = Form("all"),
    tracks: str = Form("none"),
):
    """Clear every wanted mark for the artist — the inverse of
    mark_all_wanted (and the UI face of DELETE /artists/{id}/wanted)."""
    if not _csrf_header_ok(request):
        return Response(status_code=status.HTTP_403_FORBIDDEN)
    db = request.app.state.db
    artist = db.get_artist(artist_id)
    if artist is None:
        return Response(status_code=status.HTTP_404_NOT_FOUND)
    db.set_wanted_for_artist(artist_id, False)
    return _albums_fragment(
        request, db, artist, sort, direction, owned, rtype, tracks
    )


@router.post("/ui/artists/{artist_id}/delete", include_in_schema=False)
def delete_artist(request: Request, artist_id: int, csrf: str = Form("")):
    if not _csrf_value_ok(request, csrf):
        return RedirectResponse(
            f"/ui/artists/{artist_id}", status_code=_SEE_OTHER
        )
    request.app.state.db.remove_artist(artist_id)
    return RedirectResponse("/ui", status_code=_SEE_OTHER)


# Single-artist sync job state, same shape and rationale as the Last.fm
# import state above: the lock marks "running", the dict holds the latest
# run and is replaced wholesale so readers see a consistent snapshot. One
# artist sync at a time — concurrent syncs would just contend for the same
# per-source rate budget.
_artist_sync_lock = threading.Lock()
_artist_sync_state: dict = {
    "artist_id": None, "name": None, "report": None, "error": None,
}


@contextlib.contextmanager
def artist_rewrite_guard(app_state):
    """Hold BOTH artist-sync locks for a merge or split. Yields whether it
    got them; never blocks.

    A merge deletes rows and a split re-homes albums, and a sync writing to
    one of those rows mid-way can re-create what is being given away or land
    albums on a row that no longer exists. `_artist_sync_lock` covers the
    per-artist sync and the empty-artists sweep, but the whole-library sync
    holds `full_sync_lock` instead -- so guarding with the first alone, as the
    Merge/Split page did, let a merge run straight through a full sync.

    Both or neither: taking one and failing the other releases the first,
    so a refused caller never leaves a lock behind. The collection scan's
    twin-merge pass uses this too, handed in as `merge_guard`.
    """
    full = getattr(app_state, "full_sync_lock", None)
    if not _artist_sync_lock.acquire(blocking=False):
        yield False
        return
    try:
        if full is not None and not full.acquire(blocking=False):
            yield False
            return
        try:
            yield True
        finally:
            if full is not None:
                full.release()
    finally:
        _artist_sync_lock.release()


def _artist_sync_ctx(artist: dict) -> dict:
    """Template context for the per-artist sync panel. The last run's
    outcome is only surfaced on the page of the artist it belongs to."""
    state = _artist_sync_state
    running = _artist_sync_lock.locked()
    mine = state.get("artist_id") == artist["id"]
    return {
        "artist": artist,
        "sync_running": running,
        "sync_name": state.get("name"),
        "sync_is_mine": mine,
        "sync_report": state.get("report") if mine and not running else None,
        "sync_error": state.get("error") if mine and not running else None,
    }


# --- Empty-artist maintenance sweep -----------------------------------------
# Reuses _artist_sync_lock (below) so it can never run concurrently with a
# manual per-artist sync — both would contend for the shared proxy budget.
_empty_sweep_state: dict = {
    "summary": None, "error": None, "resync": None, "want_scope": None,
}

# What the sweep may be asked to mark wanted. Mirrors the importers' want_scope
# minus their "none" — this sweep's button exists to want something, so a
# no-op scope would only be a way to press it for nothing.
_EMPTY_WANT_SCOPES = ("popular", "all")


def _want_whole_discography(sources, db, artist_id: int, name: str) -> int:
    """Mark every monitored, unowned release of `artist_id` wanted, and
    return how many that newly put on the Wanted page.

    Mirrors the per-artist "Mark all wanted" action (mark_all_wanted): fetch
    any missing track listings first, then flag the rows. Like that action —
    and unlike the importers' _want_all_unowned — the artist's monitor mode
    is respected, not forced to "all": these artists are already in the
    library and the operator may have narrowed them deliberately.

    The count is taken before the write because set_wanted_for_artist
    returns nothing; the predicate is exactly the UPDATE's own WHERE clause,
    minus rows already wanted, so it means "newly wanted by this run" — the
    same thing the popular branch's albums_marked means.
    """
    if db.artist_needs_track_sync(artist_id):
        try:
            fetch_tracks_only_for_artist(sources, db, artist_id)
        except Exception:
            log.exception("track fetch failed for %s", name)
    newly = sum(
        1 for a in db.get_albums_for_artist(artist_id)
        if a["monitored"] and not a["owned"] and not a["wanted"]
    )
    db.set_wanted_for_artist(artist_id, True)
    return newly


def _run_empty_sweep(
    sources, db, artist_ids: list[int], *, resync: bool, want_scope: str,
    popular_top_n: int,
    progress: Optional[Callable[..., None]] = None,
    should_stop: Optional[Callable[[], bool]] = None,
) -> dict:
    """Loop the targeted artists sequentially. With `resync` each artist is
    re-synced (pull discography) before the want step; `want_scope` picks
    what that step marks — "popular" for the albums holding their top tracks,
    "all" for the whole unowned discography — and `popular_top_n` sizes that
    top-tracks set (ignored by the "all" scope, which consults no popularity).

    The axes are independent, hence separate keyword arguments rather than one
    mode string. A per-artist failure is tallied and skipped so one bad
    artist never aborts the batch (mirrors sync_all_artists).

    `progress` is the _ImportPanel callback: called once before each artist
    with (completed_so_far, total, that artist's name) and once after the
    loop with (total, total, None). Optional because the empty-artists page
    reaches this through _start_empty_sweep, which renders a panel with no
    counter.

    `should_stop` is polled between artists. The granularity is deliberate:
    the work for one artist is a network fetch that cannot be abandoned
    half-done, so the stop lands on an artist boundary and everything
    already marked wanted stays marked -- the run is a prefix of what it
    would have been, which is the same property that makes a crashed run
    safe. A stopped run reports `cancelled` so the panel can say so rather
    than claiming it finished."""
    summary = {
        "resync": resync, "want_scope": want_scope,
        "popular_top_n": popular_top_n,
        "processed": 0, "albums_synced": 0,
        "albums_wanted": 0, "no_popularity": 0, "errors": 0,
        "error_names": [], "cancelled": False,
    }
    for aid in artist_ids:
        if should_stop is not None and should_stop():
            # Checked before the artist is even looked up, so a stop costs
            # nothing and the tally below stays the count actually done.
            summary["cancelled"] = True
            break
        artist = db.get_artist(aid)
        name = artist["name"] if artist else str(aid)
        if progress is not None:
            # Before the work, not after: the label names the artist now
            # being fetched, so a run that wedges says WHICH artist it
            # wedged on. `done` stays the count actually finished.
            progress(summary["processed"], len(artist_ids), name)
        try:
            if resync:
                report = sync_artist(sources, db, aid)
                summary["albums_synced"] += report.albums_synced
            if want_scope == "all":
                # Counted after any re-sync, so releases the sync just
                # discovered are included.
                summary["albums_wanted"] += _want_whole_discography(
                    sources, db, aid, name,
                )
            else:
                stats = want_popular_for_artist(
                    sources, db, aid, top_n=popular_top_n)
                summary["albums_wanted"] += stats.get("albums_marked", 0)
                if not stats.get("top_tracks_found"):
                    summary["no_popularity"] += 1
        except Exception:
            # Neutral wording: this loop backs BOTH the admin
            # empty-artists sweep and the member Fill discographies
            # sweep, and naming one of them in the other's traceback
            # sends whoever is reading the log to the wrong page.
            log.exception("artist sweep failed for %s", aid)
            summary["errors"] += 1
            if len(summary["error_names"]) < 20:
                summary["error_names"].append(name)
        summary["processed"] += 1
    if progress is not None:
        # Land the counter on total/total. Without this the panel's last
        # render sits one short of done for as long as the caller takes to
        # store the summary, which reads as a stall at the finish line.
        # A STOPPED run lands on what it actually did instead: reporting
        # 40 of 40 for a run halted at 12 would claim it finished.
        done = summary["processed"] if summary["cancelled"] else len(artist_ids)
        progress(done, len(artist_ids), None)
    return summary


@router.get("/ui/empty-artists", include_in_schema=False)
def empty_artists_page(request: Request):
    if not _require_admin(request):
        return Response(status_code=status.HTTP_403_FORBIDDEN)
    db = request.app.state.db
    buckets = db.empty_artists()
    return templates.TemplateResponse(
        request,
        "empty_artists.html",
        _ctx(
            request,
            nav_active="empty-artists",
            resyncable=buckets["resyncable"],
            dead=buckets["dead"],
            phantom=buckets["phantom"],
            shells=buckets["shells"],
            popular_default=_popular_default(db),
            **_empty_sweep_ctx(running=_artist_sync_lock.locked()),
        ),
    )


# Field cap for the forms that post one checkbox per row (the Wanted queue,
# the empty-artists buckets). Starlette's default of 1,000 raises a 400 during
# dependency resolution, before the handler runs, so a list past ~1,000 rows
# could not be acted on at all. The count is bounded by the user's own
# library, so a high cap is safe.
_FORM_MAX_FIELDS = 1_000_000


def _form_ids(tokens) -> list[int]:
    """Posted id tokens as ints, dropping anything that isn't one."""
    out = []
    for raw in tokens:
        try:
            value = int(raw)
        except (TypeError, ValueError):
            continue
        # A positive id SQLite can bind; a bigger one raised
        # OverflowError out of the write.
        if 0 < value < 2 ** 63:
            out.append(value)
    return out


async def _admin_form(request: Request):
    """Parse an admin form that posts one field per row, or None when the
    caller is not an admin or the CSRF token fails. Parsed by hand, not
    through Form() parameters, for the field cap: the empty-artists buckets
    post an `ids` checkbox per artist, a split an `album_ids` per album, a
    merge a `victim_ids` per row, and all of them run past 1,000."""
    if not _require_admin(request):
        return None
    form = await request.form(max_fields=_FORM_MAX_FIELDS)
    if not _csrf_value_ok(request, str(form.get("csrf") or "")):
        return None
    return form


@router.post("/ui/empty-artists/delete", include_in_schema=False)
async def empty_artists_delete(request: Request):
    form = await _admin_form(request)
    if form is None:
        return Response(status_code=status.HTTP_403_FORBIDDEN)
    # Off the event loop: the cascade over thousands of artists' albums
    # is one long write.
    await run_in_threadpool(
        request.app.state.db.remove_artists, _form_ids(form.getlist("ids")))
    return RedirectResponse("/ui/empty-artists", status_code=_SEE_OTHER)


# ---------------------------------------------------------------------------
# Blocked artists (m032)
# ---------------------------------------------------------------------------

_MB_UUID_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$",
    re.IGNORECASE,
)

# Deleting one of these re-admits the entry the pre-pool gate exists to
# refuse: MusicBrainz's various-artists identity holds 289,533 release groups,
# and one of them held an entire import for 1.2-2.1 hours. The operator is
# allowed to do it — that is the point of the list being theirs — but not
# without being told what it costs, so the page marks these rows.
_COSTLY_TO_UNBLOCK = frozenset(
    ("various artists", "various")
) | frozenset(("89ad4ac3-39f7-470e-963a-56509c546377",))


def _artist_blocks_page(
    request: Request, error: str = "", status_code: int = 200,
):
    blocks = request.app.state.db.artist_blocks()
    for b in blocks:
        b["warn_on_delete"] = (
            b["match_key"] in _COSTLY_TO_UNBLOCK
            or b["mb_id"] in _COSTLY_TO_UNBLOCK
        )
    return templates.TemplateResponse(
        request,
        "artist_blocks.html",
        _ctx(request, nav_active="artist-blocks", blocks=blocks, error=error),
        status_code=status_code,
    )


@router.get("/ui/artist-blocks", include_in_schema=False)
def artist_blocks_page(request: Request):
    if not _require_admin(request):
        return Response(status_code=status.HTTP_403_FORBIDDEN)
    return _artist_blocks_page(request)


@router.post("/ui/artist-blocks/add", include_in_schema=False)
def artist_blocks_add(
    request: Request,
    csrf: str = Form(""),
    name: str = Form(""),
    mb_id: str = Form(""),
    note: str = Form(""),
):
    if not _require_admin(request):
        return Response(status_code=status.HTTP_403_FORBIDDEN)
    if not _csrf_value_ok(request, csrf):
        return Response(status_code=status.HTTP_403_FORBIDDEN)
    name = name.strip()
    mb_id = mb_id.strip()
    _BAD = status.HTTP_400_BAD_REQUEST
    if not name and not mb_id:
        return _artist_blocks_page(
            request, error="Enter a name, a MusicBrainz id, or both.",
            status_code=_BAD,
        )
    if mb_id and not _MB_UUID_RE.match(mb_id):
        return _artist_blocks_page(
            request,
            error="That is not a MusicBrainz id (expected a UUID like "
                  "89ad4ac3-39f7-470e-963a-56509c546377).",
            status_code=_BAD,
        )
    request.app.state.db.add_artist_block(
        name=name, mb_id=mb_id, note=note.strip()
    )
    return RedirectResponse("/ui/artist-blocks", status_code=_SEE_OTHER)


@router.post("/ui/artist-blocks/{block_id}/delete", include_in_schema=False)
def artist_blocks_delete(
    request: Request, block_id: int, csrf: str = Form(""),
):
    if not _require_admin(request):
        return Response(status_code=status.HTTP_403_FORBIDDEN)
    if not _csrf_value_ok(request, csrf):
        return Response(status_code=status.HTTP_403_FORBIDDEN)
    request.app.state.db.remove_artist_block(block_id)
    return RedirectResponse("/ui/artist-blocks", status_code=_SEE_OTHER)


def _empty_sweep_ctx(*, running: bool) -> dict:
    state = _empty_sweep_state
    return {
        "running": running,
        "summary": None if running else state.get("summary"),
        "error": None if running else state.get("error"),
        # Which sweep is in flight. Unlike summary/error these are NOT blanked
        # while running — that is precisely when the panel needs them, to pick
        # the running copy for this combination of axes.
        "sweep_resync": state.get("resync"),
        "sweep_want_scope": state.get("want_scope"),
        "sweep_top_n": state.get("popular_top_n"),
    }


def _start_empty_sweep(
    request: Request, background_tasks: BackgroundTasks,
    ids: list[int], *, resync: bool, want_scope: str, popular_top_n: int,
) -> Response:
    """Start a sequential sweep over `ids`, or show the running panel if a
    sync/sweep already holds _artist_sync_lock. Reusing that lock keeps the
    sweep mutually exclusive with a manual per-artist sync.

    `popular_top_n` is always a concrete number by the time it gets here —
    callers resolve the setting default themselves — so the status panel can
    name it whether or not the operator typed one."""
    global _artist_sync_state, _empty_sweep_state
    sources = request.app.state.sources
    db = request.app.state.db
    if _artist_sync_lock.acquire(blocking=False):
        _empty_sweep_state = {
            "summary": None, "error": None,
            "resync": resync, "want_scope": want_scope,
            "popular_top_n": popular_top_n,
        }
        # Make the per-artist sync panel report the sweep rather than a stale
        # single-artist name while the shared lock is held.
        _artist_sync_state = {
            "artist_id": None, "name": "Empty-artist sweep",
            "report": None, "error": None,
        }

        def _run() -> None:
            global _empty_sweep_state
            try:
                summary = _run_empty_sweep(
                    sources, db, ids, resync=resync, want_scope=want_scope,
                    popular_top_n=popular_top_n,
                )
                _empty_sweep_state = {
                    "summary": summary, "error": None,
                    "resync": resync, "want_scope": want_scope,
                    "popular_top_n": popular_top_n,
                }
            except Exception:
                log.exception("empty-artist sweep crashed")
                _empty_sweep_state = {
                    "summary": None,
                    "error": "Sweep failed — check the server logs.",
                    "resync": resync, "want_scope": want_scope,
                    "popular_top_n": popular_top_n,
                }
            finally:
                _artist_sync_lock.release()

        background_tasks.add_task(_run)
    return templates.TemplateResponse(
        request, "_empty_sweep_status.html",
        _ctx(request, **_empty_sweep_ctx(running=True)),
    )


@router.post("/ui/empty-artists/sync-sweep", include_in_schema=False)
async def empty_artists_sync_sweep(
    request: Request, background_tasks: BackgroundTasks,
):
    form = await _admin_form(request)
    if form is None:
        return Response(status_code=status.HTTP_403_FORBIDDEN)
    ids = _form_ids(form.getlist("ids"))
    # The Re-syncable bucket's whole point is the discography pull, and it
    # gathers popular releases after it — no controls, so every axis is fixed
    # and top-N stays on the resolved setting default.
    def _start() -> Response:
        return _start_empty_sweep(
            request, background_tasks, ids, resync=True, want_scope="popular",
            popular_top_n=_popular_default(request.app.state.db),
        )
    return await run_in_threadpool(_start)


@router.post("/ui/empty-artists/want", include_in_schema=False)
async def empty_artists_want(
    request: Request, background_tasks: BackgroundTasks,
):
    """Add the selected shells' releases to the Wanted list. `want_scope`
    picks how much — their popular releases (default) or the whole unowned
    discography — `popular_top_n` sizes that popular set, and the optional
    `resync` checkbox promotes the run to a full re-sync first (the same path
    as the Re-syncable bucket's sweep), off by default because a discography
    pull through the rate-limited proxy costs minutes per artist."""
    form = await _admin_form(request)
    if form is None:
        return Response(status_code=status.HTTP_403_FORBIDDEN)
    ids = _form_ids(form.getlist("ids"))
    resync = str(form.get("resync") or "")
    want_scope = str(form.get("want_scope") or "popular")
    try:
        popular_top_n = int(form.get("popular_top_n") or 0)
    except (TypeError, ValueError):
        popular_top_n = 0
    # Same checkbox parse as the importers' resync_existing — an unticked box
    # submits nothing at all, so the absent field must read as "no".
    want_resync = resync.strip().lower() in ("on", "true", "1", "yes")
    # A stale form or a hand-rolled POST falls back to the cheaper scope
    # rather than flooding the Wanted page off an unrecognised value.
    scope = want_scope if want_scope in _EMPTY_WANT_SCOPES else "popular"
    # The importers' top-N convention: out of 1–100 (which includes the
    # unposted-field 0, and the field IS unposted when the scope select
    # disables it) means "use the setting default". Resolved here rather than
    # down in want_popular_for_artist so the status panel can name the number.
    def _start() -> Response:
        top_n = _clamp_popular_top_n(popular_top_n) or _popular_default(
            request.app.state.db)
        return _start_empty_sweep(
            request, background_tasks, ids, resync=want_resync,
            want_scope=scope, popular_top_n=top_n,
        )
    # Off the event loop: the setting read and the sweep start both touch
    # the DB.
    return await run_in_threadpool(_start)


@router.get("/ui/empty-artists/sweep-status", include_in_schema=False)
def empty_artists_sweep_status(request: Request, poll: int = 0):
    if not _require_admin(request):
        return Response(status_code=status.HTTP_403_FORBIDDEN)
    running = _artist_sync_lock.locked()
    if poll and running:
        return Response(status_code=204)
    return templates.TemplateResponse(
        request, "_empty_sweep_status.html",
        _ctx(request, **_empty_sweep_ctx(running=running)),
    )


# Same pattern as main.py:1406 — an MBID before it is spliced into a
# MusicBrainz path. Duplicated rather than imported because main.py imports
# this module, not the other way round.
_MB_UUID_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$",
    re.IGNORECASE,
)


def _mb_disambiguation(sources, mb_id: str) -> str:
    """MusicBrainz's own disambiguation comment for an artist id.

    This is the evidence that actually settles a merge: two rows named
    "Culture Shock" read as "ex Subhumans, UK punk band" and "Drum & Bass
    Producer, James Pountney". Best-effort — MusicBrainz is rate-limited and
    proxied, so a slow or failed lookup renders the preview without it rather
    than blocking the operator.

    The id is validated before it becomes a path segment, the same guard
    main.py:1415-1417 puts on this exact call. `artists.mb_id` is only
    *usually* an MBID — POST /artists takes it from the caller — so an
    unvalidated value here would let a stored string steer the request at
    another MusicBrainz endpoint.
    """
    if not _MB_UUID_RE.match(mb_id or ""):
        return ""
    try:
        body = sources.musicbrainz.get(f"/artist/{mb_id}") or {}
    except Exception:
        log.exception("MB disambiguation lookup failed for %s", mb_id)
        return ""
    return body.get("disambiguation") or ""


# Session key for the merge/split page's one-shot outcome banner.
_ROWFIX_FLASH = "merge_split_artists_flash"

# How the operator's free-typed id list is broken up: any run of commas,
# whitespace or semicolons. A page that asks for ids by hand has to accept
# them the way they get copied — "12, 45" and "12 45" and a pasted column.
_ID_SEPARATORS = re.compile(r"[\s,;]+")


def _merge_split_redirect(
    request: Request,
    *, notice: Optional[str] = None, error: Optional[str] = None,
    artist_id: Optional[int] = None,
) -> RedirectResponse:
    """Redirect to the merge/split page carrying a one-shot outcome message.

    The message rides in the *session*, not the query string. This page
    authorises irreversible changes, and a banner read back out of the query
    string has no provenance: any link an admin follows can put arbitrary text
    on it, including a fake "Merged 3 row(s) into …" success for a merge that
    never ran — which is exactly the reassurance that stops an operator from
    checking. The session cookie is signed (SessionMiddleware, main.py:835),
    so only this handler can write the banner. One-shot: the GET pops it.

    Plain text only, never HTML built here — Jinja's autoescaping on the
    template side is what keeps a ValueError's text (which can echo
    operator-supplied ids) safe to render. `artist_id` is carried as a bare
    int for the same reason: the template builds the link to the artist, so no
    markup ever passes through the flash.
    """
    request.session[_ROWFIX_FLASH] = {
        "notice": notice, "error": error, "artist_id": artist_id,
    }
    return RedirectResponse("/ui/merge-split-artists", status_code=_SEE_OTHER)


def _parse_artist_ids(raw: str) -> list[int]:
    """The operator's typed id list, in the order given, deduplicated.

    Raises ValueError naming the offending token, because the whole point of
    typing ids by hand is that a typo is likely and must come back as a
    sentence rather than a 422 the operator cannot read.
    """
    out: list[int] = []
    for token in _ID_SEPARATORS.split((raw or "").strip()):
        if not token:
            continue
        try:
            value = int(token)
        except ValueError:
            raise ValueError(f"{token!r} is not an artist id") from None
        if value not in out:
            out.append(value)
    return out


@router.get("/ui/merge-split-artists", include_in_schema=False)
def merge_split_artists_page(request: Request):
    """Merge two artist rows, or split one, BY ID the operator supplies.

    What this page deliberately does not do is find the rows. Until B5 of the
    provenance work two pages ranked candidates for it — /ui/duplicate-artists
    bucketed same-named groups by how much of a catalogue they shared, and
    /ui/mixed-discography listed rows whose sources returned disjoint
    catalogues. Both answered "are these two rows the same artist?" by
    comparing two Seekr rows to each other, which §0.5 rule 6 of the
    provenance spec forbids: it is the question that had already failed four
    times, and on 2026-08-02 the two pages were found contradicting each other
    on the same artists. The evidence that settles identity is a source
    catalogue or a file tag, and it lives outside this page.

    So the entry is an id, and the operator brings the decision with them. The
    dry-run preview is what survives of the old pages and is the point: it
    shows exactly what the write will do, built by the same call that performs
    it.
    """
    if not _require_admin(request):
        return Response(status_code=status.HTTP_403_FORBIDDEN)
    flash = request.session.pop(_ROWFIX_FLASH, None) or {}
    return templates.TemplateResponse(
        request, "merge_split_artists.html",
        _ctx(request, nav_active="merge-split-artists",
             notice=flash.get("notice"), error=flash.get("error"),
             changed_artist_id=flash.get("artist_id")),
    )


@router.post("/ui/merge-split-artists/merge-preview", include_in_schema=False)
def merge_split_merge_preview(
    request: Request,
    csrf: str = Form(""),
    artist_ids: str = Form(""),
    survivor_id: str = Form(""),
):
    if not _require_admin(request):
        return Response(status_code=status.HTTP_403_FORBIDDEN)
    if not _csrf_value_ok(request, csrf):
        return Response(status_code=status.HTTP_403_FORBIDDEN)
    db = request.app.state.db

    def refuse(message: str):
        return templates.TemplateResponse(
            request, "_merge_preview.html",
            _ctx(request, plan=None, error=message),
        )

    try:
        ids = _parse_artist_ids(artist_ids)
    except ValueError as exc:
        return refuse(str(exc))
    if len(ids) < 2:
        return refuse("Give at least two artist ids to merge.")

    rows = []
    for artist_id in ids:
        row = db.get_artist(artist_id)
        if row is None:
            return refuse(f"There is no artist {artist_id}.")
        # album_count is what default_survivor ranks on, and it is not a
        # column — the retired page computed it in its own grouped query. Read
        # it per row instead: this is an operator-triggered POST over the
        # handful of ids they typed, not a page view over the whole table.
        row["album_count"] = len(db.get_albums_for_artist(artist_id))
        rows.append(row)

    if survivor_id.strip():
        try:
            keep = int(survivor_id.strip())
        except ValueError:
            return refuse(f"{survivor_id.strip()!r} is not an artist id")
        if keep not in ids:
            return refuse(
                f"Artist {keep} is not one of the rows being merged.")
    else:
        # Not a suggestion about WHICH rows are one artist — the operator has
        # already ruled on that by naming them. This only picks which of their
        # rows survives, defaulting to the one holding the catalogue so the
        # default does not depend on the order they were typed in.
        keep = artistmerge.default_survivor(rows)
    victim_ids = [i for i in ids if i != keep]

    try:
        # dry_run=True can still raise ValueError: the survivor's new
        # (source, source_artist_id) anchor pair might already belong to a
        # third artist, and build_plan checks that before the dry-run return.
        # It cannot raise RuntimeError — that guards the transaction's own
        # albums re-check, which a dry run never reaches.
        plan = db.merge_artists(keep, victim_ids, dry_run=True)
    except ValueError as exc:
        return refuse(str(exc))
    sources = request.app.state.sources
    disambiguation = {
        row["id"]: _mb_disambiguation(sources, row["mb_id"])
        for row in (plan["survivor"], *plan["victims"]) if row.get("mb_id")
    }
    return templates.TemplateResponse(
        request, "_merge_preview.html",
        _ctx(request, plan=plan, error=None, disambiguation=disambiguation),
    )


@router.post("/ui/merge-split-artists/merge", include_in_schema=False)
async def merge_split_merge(request: Request):
    form = await _admin_form(request)
    if form is None:
        return Response(status_code=status.HTTP_403_FORBIDDEN)
    try:
        survivor_id = int(form.get("survivor_id") or "")
    except ValueError:
        # The required-int contract the Form(...) parameter enforced.
        return Response(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT)
    victim_ids = _form_ids(form.getlist("victim_ids"))
    mb_id = str(form.get("mb_id") or "")
    deezer_id = str(form.get("deezer_id") or "")
    discogs_id = str(form.get("discogs_id") or "")
    # Off the event loop: the rewrite guard's locks and the merge's write.
    return await run_in_threadpool(
        _merge_split_merge, request, survivor_id, victim_ids,
        mb_id, deezer_id, discogs_id)


def _merge_split_merge(request: Request, survivor_id: int,
                       victim_ids: list[int], mb_id: str, deezer_id: str,
                       discogs_id: str):
    keep_ids: dict = {}
    if mb_id:
        keep_ids["mb_id"] = mb_id
    # deezer_id/discogs_id only ever reach the form as one of the preview's
    # own radio values (real INTEGER columns), so a non-numeric value can't
    # come from the rendered page — but it's still caller-supplied input on a
    # POST route, and this route's one job is to never 500 on a stray one
    # (the same reasoning as _csrf_value_ok's "a stray value must fail, not
    # 500", web.py:389-394). Refuse readably instead of letting int() raise.
    if deezer_id:
        try:
            keep_ids["deezer_id"] = int(deezer_id)
        except ValueError:
            return _merge_split_redirect(
                request,
                error=f"Merge refused: deezer_id {deezer_id!r} is not a number.",
            )
    if discogs_id:
        try:
            keep_ids["discogs_id"] = int(discogs_id)
        except ValueError:
            return _merge_split_redirect(
                request,
                error=f"Merge refused: discogs_id {discogs_id!r} is not a number.",
            )
    db = request.app.state.db
    # A sync running for either row mid-merge could re-create albums under a
    # row being deleted -- the per-artist sync AND the whole-library one.
    with artist_rewrite_guard(request.app.state) as held:
        if not held:
            return _merge_split_redirect(
                request,
                error="An artist sync is running — try the merge again once "
                      "it finishes.",
            )
        return _merge_artists_held(request, db, survivor_id, victim_ids,
                                   keep_ids)


def _merge_artists_held(request: Request, db, survivor_id: int,
                        victim_ids: list[int], keep_ids: dict):
    """The merge itself, with artist_rewrite_guard already held."""
    try:
        plan = db.merge_artists(survivor_id, victim_ids, keep_ids=keep_ids)
    except ValueError as exc:
        return _merge_split_redirect(request, error=f"Merge refused: {exc}")
    except sqlite3.IntegrityError as exc:
        # The locks exclude every sync, not every writer: an importer can
        # still add a colliding album between the plan and the write. The
        # transaction rolled back whole, so this is the RuntimeError case
        # below in another shape, not a 500.
        return _merge_split_redirect(
            request,
            error=f"Merge refused: the library changed while it ran ({exc}); "
                  "nothing was changed — re-run it.")
    except RuntimeError as exc:
        # merge_artists refuses rather than cascade-delete albums that showed
        # up under a victim row after this plan was built (a sync landed
        # concurrently) — an ordinary race, not a bug report. Prefixed the
        # same as the ValueError branch above for one consistent sentence;
        # db.py's own message already ends "nothing was changed — re-run it",
        # so nothing more needs appending.
        return _merge_split_redirect(request, error=f"Merge refused: {exc}")
    return _merge_split_redirect(
        request,
        notice=(
            f"Merged {len(plan['victims'])} row(s) into "
            f"{plan['survivor']['name']}: {len(plan['moves'])} album(s) moved, "
            f"{len(plan['collisions'])} collapsed."
        ),
        # The merged row deliberately keeps no meta_synced_at (see
        # merge_artists' identity write), so its image and bio are refetched
        # on the next sync. Linking straight to the artist puts that one
        # click away instead of leaving the operator to find the row again.
        artist_id=survivor_id,
    )


@router.post("/ui/merge-split-artists/split-preview", include_in_schema=False)
def merge_split_split_preview(
    request: Request,
    csrf: str = Form(""),
    artist_id: str = Form(""),
    move_source: str = Form(...),
):
    if not _require_admin(request):
        return Response(status_code=status.HTTP_403_FORBIDDEN)
    if not _csrf_value_ok(request, csrf):
        return Response(status_code=status.HTTP_403_FORBIDDEN)
    if move_source not in artistsplit.XREF_OF_SOURCE:
        return Response(status_code=status.HTTP_400_BAD_REQUEST)

    def refuse(message: str):
        return templates.TemplateResponse(
            request, "_split_preview.html", _ctx(request, error=message),
        )

    # A typed id, not one carried over from a list of findings — so a typo is
    # the expected input, and it has to come back as a sentence in the preview
    # panel rather than the 422 an `int` parameter would raise or the empty
    # swap a 404 Response would produce.
    try:
        artist_id = int((artist_id or "").strip())
    except ValueError:
        return refuse(f"{artist_id.strip()!r} is not an artist id")
    db = request.app.state.db
    artist = db.get_artist(artist_id)
    if artist is None:
        return refuse(f"There is no artist {artist_id}.")
    proposal = artistsplit.propose_split(
        db.get_albums_for_artist(artist_id), {move_source})
    # What choosing an existing row would cost. A moving title that row already
    # holds is not moved but COLLAPSED into its twin (db.split_artist step 2,
    # so the UPDATE cannot violate UNIQUE(artist_id, normalized_title)) —
    # nothing is lost, but an album row disappears, and this page's promise is
    # that a split deletes nothing. Named per candidate target before the
    # operator picks one, because the choice is what decides it.
    #
    # db.split_artist(dry_run=True) is the exact answer, and cannot be used
    # here: this preview renders before the target OR the album selection
    # exists. The split route reports what actually collapsed afterwards.
    moving_titles = {a["normalized_title"] for a in proposal["move"]}
    same_named = [
        row for row in db.artists_by_normalized_name(artist["normalized_name"])
        if row["id"] != artist_id
    ]
    held_by_target = {}
    for row in same_named:
        shared = sorted(
            a["title"] for a in db.get_albums_for_artist(row["id"])
            if a["normalized_title"] in moving_titles)
        if shared:
            held_by_target[row["id"]] = shared
    owned_moving = [a["title"] for a in proposal["move"] if a.get("owned")]
    # Same-name MusicBrainz candidates, so the operator can anchor the new row
    # on the right entity. Best-effort: a slow or unavailable MusicBrainz must
    # render the preview without candidates rather than block it.
    candidates = []
    try:
        candidates = request.app.state.sources.musicbrainz \
            .search_artist_candidates(artist["name"])
    except Exception:
        log.exception("MB candidate lookup failed for %s", artist["name"])
    return templates.TemplateResponse(
        request, "_split_preview.html",
        _ctx(request, error=None, artist=artist, proposal=proposal,
             move_source=move_source,
             move_xref=artistsplit.XREF_OF_SOURCE[move_source],
             same_named=same_named, held_by_target=held_by_target,
             owned_moving=owned_moving, candidates=candidates),
    )


@router.post("/ui/merge-split-artists/split", include_in_schema=False)
async def merge_split_split(request: Request):
    form = await _admin_form(request)
    if form is None:
        return Response(status_code=status.HTTP_403_FORBIDDEN)
    try:
        artist_id = int(form.get("artist_id") or "")
    except ValueError:
        # The required-int contract the Form(...) parameter enforced.
        return Response(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT)
    move_xrefs = [str(v) for v in form.getlist("move_xrefs")]
    album_ids = _form_ids(form.getlist("album_ids"))
    target_kind = str(form.get("target_kind") or "new")
    target_artist_id = str(form.get("target_artist_id") or "")
    target_mb_id = str(form.get("target_mb_id") or "")
    target_name = str(form.get("target_name") or "")
    # Off the event loop: the rewrite guard's locks and the split's write.
    return await run_in_threadpool(
        _merge_split_split, request, artist_id, move_xrefs, album_ids,
        target_kind, target_artist_id, target_mb_id, target_name)


def _merge_split_split(request: Request, artist_id: int,
                       move_xrefs: list[str], album_ids: list[int],
                       target_kind: str, target_artist_id: str,
                       target_mb_id: str, target_name: str):
    if target_kind == "existing":
        try:
            target = {"artist_id": int(target_artist_id)}
        except ValueError:
            return _merge_split_redirect(
                request,
                error=f"Split refused: {target_artist_id!r} is not an artist id.")
    else:
        if not target_mb_id or not target_name:
            return _merge_split_redirect(
                request,
                error="Split refused: choose the MusicBrainz artist the moved "
                      "releases belong to.")
        target = {"source": "musicbrainz", "source_artist_id": target_mb_id,
                  "name": target_name}
    db = request.app.state.db
    # The same guard the merge holds: a sync running for this row mid-split
    # could re-create the albums it is giving away.
    with artist_rewrite_guard(request.app.state) as held:
        if not held:
            return _merge_split_redirect(
                request,
                error="An artist sync is running — try the split again once "
                      "it finishes.")
        try:
            plan = db.split_artist(
                artist_id, move_xrefs=move_xrefs, move_album_ids=album_ids,
                target=target)
        except ValueError as exc:
            return _merge_split_redirect(
                request, error=f"Split refused: {exc}")
        except sqlite3.IntegrityError as exc:
            return _merge_split_redirect(
                request,
                error=f"Split refused: the library changed while it ran "
                      f"({exc}); nothing was changed — re-run it.")
    # len(plan["moves"]) is what was ASKED for. Anything the target already
    # held was collapsed into its own copy instead of arriving as a row, so
    # reporting the request as the outcome would overstate it by exactly the
    # albums that no longer exist — the one loss this page can inflict.
    name = plan["target"]["name"]
    collapsed = plan["collapsed"]
    notice = f"Moved {len(plan['moves']) - len(collapsed)} release(s) to {name}."
    if collapsed:
        notice += (f" {len(collapsed)} merged into release(s) {name} already "
                   f"had, keeping the copy that was already there.")
    return _merge_split_redirect(
        request, notice=notice + " Both artists were kept.",
        artist_id=plan["target"]["id"],
    )


@router.post("/ui/artists/{artist_id}/sync", include_in_schema=False)
def artist_sync_start(
    request: Request, artist_id: int, background_tasks: BackgroundTasks,
):
    """Start a background discography sync for one artist and return the
    polling status panel. A single artist can still take minutes through
    the rate-limited proxy, so it runs as a background task like the
    Last.fm import; if a sync is already running the panel just reports it."""
    global _artist_sync_state
    if not _csrf_header_ok(request):
        return Response(status_code=status.HTTP_403_FORBIDDEN)
    db = request.app.state.db
    sources = request.app.state.sources
    artist = db.get_artist(artist_id)
    if artist is None:
        return Response(status_code=status.HTTP_404_NOT_FOUND)
    if artist["blocked"]:
        # sync_artist would return an empty report; refusing here keeps the
        # panel from claiming a sync ran, and keeps the single artist-sync
        # lock free for work that will actually do something.
        return templates.TemplateResponse(
            request, "_artist_sync_status.html", _artist_sync_ctx(artist),
        )

    if _artist_sync_lock.acquire(blocking=False):
        _artist_sync_state = {
            "artist_id": artist_id, "name": artist["name"],
            "report": None, "error": None,
        }

        def _run() -> None:
            global _artist_sync_state
            try:
                report = sync_artist(sources, db, artist_id)
                _artist_sync_state = {
                    "artist_id": artist_id, "name": artist["name"],
                    "report": report, "error": None,
                }
            except Exception:
                log.exception("artist sync failed for %s", artist_id)
                _artist_sync_state = {
                    "artist_id": artist_id, "name": artist["name"],
                    "report": None,
                    "error": "Sync failed — check the server logs.",
                }
            finally:
                _artist_sync_lock.release()

        background_tasks.add_task(_run)
    return templates.TemplateResponse(
        request, "_artist_sync_status.html", _artist_sync_ctx(artist),
    )


@router.get("/ui/artists/{artist_id}/sync-status", include_in_schema=False)
def artist_sync_status(
    request: Request,
    artist_id: int,
    poll: int = 0,
    sort: str = "year",
    direction: str = Query("asc", alias="dir"),
    owned: str = "all",
    rtype: str = "all",
    tracks: str = "none",
):
    running = _artist_sync_lock.locked()
    if poll and running:
        # Mid-run 2s poll — 204 makes htmx skip the swap so the aria-live
        # wrapper only announces the start and the finish.
        return Response(status_code=204)
    db = request.app.state.db
    artist = db.get_artist(artist_id)
    if artist is None:
        return Response(status_code=status.HTTP_404_NOT_FOUND)
    ctx = _artist_sync_ctx(artist)
    # A poll that got this far just watched this artist's run finish:
    # refresh the albums table out-of-band (with the page's current
    # sort/filter, carried by hx-include) so the new discography shows up
    # without a manual reload.
    if poll and _artist_sync_state.get("artist_id") == artist_id:
        # Paged like every other render of this table, so a sync that just
        # pulled a 2,000-release discography refreshes one page rather than
        # pushing all of it down an out-of-band swap.
        page = _prepare_albums(
            db, artist_id, sort, direction, owned, rtype, limit=_ALBUM_PAGE,
        )
        # downloads_enabled + caps were previously omitted here, so the
        # refreshed table rendered without the download/admin row actions
        # until a manual reload.
        ctx.update(
            refresh_albums=True,
            **_albums_ctx(page, "", 0),
            downloads_enabled=_downloads_enabled(request),
            **_tracks_ctx(db, page.albums, tracks),
            **_caps(request),
        )
    return templates.TemplateResponse(
        request, "_artist_sync_status.html", ctx,
    )


def _matches_owned_filter(album: dict, owned: str) -> bool:
    """Whether an album still belongs in the table under the active
    owned-filter. Toggling own can move an album out of the 'owned' or
    'missing' view; the wanted toggle never affects ownership so it stays."""
    if owned == "owned":
        return bool(album["owned"])
    if owned == "missing":
        return not album["owned"]
    return True


def _album_row_or_remove(request: Request, album: dict, owned: str) -> Response:
    """Re-render the album's row group, or — if it no longer matches the
    active filter — an empty 200 so the HTMX outerHTML swap drops it.
    (A 204 would tell HTMX to skip the swap, leaving a stale row.)"""
    if not _matches_owned_filter(album, owned):
        return Response(content=b"", media_type="text/html")
    return templates.TemplateResponse(
        request, "_album_row.html",
        {
            "album": album,
            "downloads_enabled": _downloads_enabled(request),
            # _caps was missing here, so every permission read false and the
            # re-rendered row came back stripped of its own / want / un-own
            # controls — and its Wanted badge came back as an inert span rather
            # than the admin's un-want toggle — until a manual page reload.
            # Same omission that was already found and fixed at the
            # sync-status refresh site.
            **_caps(request),
        },
    )


@router.post("/ui/albums/{album_id}/own", include_in_schema=False)
def toggle_owned(request: Request, album_id: int, owned: str = Form("all")):
    if not _csrf_header_ok(request):
        return Response(status_code=status.HTTP_403_FORBIDDEN)
    db = request.app.state.db
    album = db.get_album(album_id)
    if album is None:
        return Response(status_code=status.HTTP_404_NOT_FOUND)
    db.set_owned(album_id, not album["owned"])
    return _album_row_or_remove(request, db.get_album(album_id), owned)


@router.post("/ui/albums/{album_id}/wanted", include_in_schema=False)
def toggle_album_wanted(request: Request, album_id: int, owned: str = Form("all")):
    if not _csrf_header_ok(request):
        return Response(status_code=status.HTTP_403_FORBIDDEN)
    db = request.app.state.db
    album = db.get_album(album_id)
    if album is None:
        return Response(status_code=status.HTTP_404_NOT_FOUND)
    db.set_album_wanted(album_id, not album["wanted"])
    return _album_row_or_remove(request, db.get_album(album_id), owned)


@router.get("/ui/albums/{album_id}/tracks", include_in_schema=False)
def album_tracks(request: Request, album_id: int):
    db = request.app.state.db
    album = db.get_album(album_id)
    # To a downloader, non-owned albums don't exist (the artist page forces
    # the owned filter) — don't let ID enumeration reveal their listings.
    if album is None or (not _is_member(request) and not album["owned"]):
        return Response(status_code=status.HTTP_404_NOT_FOUND)
    # An owned album with browser-decodable files gets the audition variant:
    # its on-disk files as click-to-play rows plus the <audio> element (the
    # player JS in base.html drives playback). The file walk is stashed as
    # an 'album-listen' plan so per-track streams don't re-walk the dir.
    store = storage.get_storage(db)
    if album["owned"] and store is not None and store.available():
        members = store.list_album(album)
        files = _audition_files(members, db.get_album_track_tags(album_id))
        if any(f["playable"] for f in files):
            token = _stash_plan(request.app, "album-listen", album_id, members)
            return templates.TemplateResponse(
                request,
                "_album_tracks.html",
                {
                    "album_id": album_id,
                    "files": files,
                    "stream_base": f"/ui/albums/{album_id}/stream?plan={token}",
                },
            )
    return templates.TemplateResponse(
        request,
        "_album_tracks.html",
        {
            "album_id": album_id,
            "media": db.get_album_tracks(album_id),
            # Offer an on-demand fetch only when no listing was ever pulled;
            # a synced-but-empty album means the sources had nothing. Hidden
            # from downloaders — the fetch route is admin-only.
            "can_fetch": not album.get("tracks_synced_at") and _is_admin(request),
        },
    )


@router.post("/ui/albums/{album_id}/tracks/fetch", include_in_schema=False)
def fetch_album_tracks_ui(request: Request, album_id: int):
    """Pull a missing track listing from the sources on demand — the UI
    counterpart of POST /albums/{id}/tracks. Synchronous: it's a couple of
    source calls for one album, well within an HTMX request's tolerance."""
    if not _csrf_header_ok(request):
        return Response(status_code=status.HTTP_403_FORBIDDEN)
    db = request.app.state.db
    sources = request.app.state.sources
    album = db.get_album(album_id)
    if album is None:
        return Response(status_code=status.HTTP_404_NOT_FOUND)

    fetch_failed = False
    if db.is_artist_blocked(album["artist_id"]):
        # No source may be asked about a blocked artist. Its albums are
        # filesystem rows with no id to fetch a listing against, so this is
        # not a failure to report — there is simply nothing to fetch.
        pass
    elif not album.get("tracks_synced_at"):
        try:
            tracks = fetch_tracks_for_single_album(sources, db, album_id)
        except Exception:
            log.exception("track fetch failed for album %s", album_id)
            tracks = None
            fetch_failed = True
        if tracks:
            db.save_tracks(
                album_id,
                [t.as_row() for t in tracks],
            )
    return templates.TemplateResponse(
        request,
        "_album_tracks.html",
        {
            "album_id": album_id,
            "media": db.get_album_tracks(album_id),
            "fetch_attempted": True,
            "fetch_failed": fetch_failed,
            # Leave the button available after a failure so it can be
            # retried; an attempt that found nothing hides it.
            "can_fetch": fetch_failed,
        },
    )


# ---------------------------------------------------------------------------
# Queue — the wanted list joined to the downloader's live per-album state
# ---------------------------------------------------------------------------


def _wanted_context(db, artist_id: Optional[int] = None) -> dict:
    """Group the wanted-missing albums by artist and tally the totals the
    Wanted view shows (per-artist counts come from each group's length).
    ``artist_id`` narrows it to one group."""
    rows = db.get_all_wanted_missing(with_tracks=False, artist_id=artist_id)
    # rows arrive ordered by artist add-date (FIFO) with each artist's rows
    # contiguous, so groupby cleanly buckets them — but the KEY is artistId,
    # so two distinct artists that share a display name (possible despite the
    # Discogs "(2)" suffix) stay separate groups.
    groups = [
        (items[0]["artistName"], items)
        for _, grouped in groupby(rows, key=lambda a: a["artistId"])
        if (items := list(grouped))
    ]
    return {"groups": groups, "total": len(rows)}


# Live states Soularr reports, mapped to the label and badge class the queue
# renders. Anything unrecognised — a null state Soularr couldn't classify, or a
# state a newer Soularr adds — falls through to "Waiting", so a future state can
# never blank a row.
_QUEUE_STATE_LABELS = {
    "downloading": ("Downloading", "badge running"),
    "not_started": ("Queued", "badge"),
    "stalled": ("Stalled", "badge err"),
}
_QUEUE_STATE_DEFAULT = ("Waiting", "badge")


def _queue_percent(entry: dict) -> Optional[int]:
    """Transfer progress as a whole percent, or None when it isn't known.

    bytes_total is 0 until slskd reports sizes, and a peer can over-deliver, so
    clamp rather than trusting the ratio."""
    total = entry.get("bytes_total") or 0
    done = entry.get("bytes_done") or 0
    if total <= 0:
        return None
    return max(0, min(100, int(done * 100 // total)))


def _queue_state_index(live: dict) -> dict[int, dict]:
    """The downloader's live rows keyed by seekr album id, ready to render.

    The join is on album id, not name: Soularr is handed the wanted list by
    seekr and keeps the ids (it posts them back to /albums/{id}/wanted), so the
    live half needs no fuzzy matching. A row whose album_id never resolved has
    nothing to join to and is dropped."""
    index: dict[int, dict] = {}
    for entry in live.get("albums") or []:
        album_id = entry.get("album_id")
        if not isinstance(album_id, int) or isinstance(album_id, bool):
            continue
        label, css = _QUEUE_STATE_LABELS.get(
            entry.get("state"), _QUEUE_STATE_DEFAULT
        )
        index[album_id] = {
            # **entry already carries fleet.queue's `worker` tag; named again
            # so the template's dependency on it is visible here rather than
            # only in whatever downloader.queue happened to return.
            **entry, "label": label, "css": css,
            "worker": entry.get("worker"),
            "percent": _queue_percent(entry),
        }
    return index


# The last fleet.queue answer, for a Queue group being opened. fleet.queue
# crosses the tailnet to every stack; the page render and the 15 s badge poll
# make that call anyway, and a group open waiting on it again cost a round
# trip per open -- a whole connect timeout per open with a stack down. Fleet
# state is global, not per user. The TTL is the poll's interval plus slack,
# so an open page always has a fresh one.
_QUEUE_LIVE_TTL = 20.0
_queue_live_lock = threading.Lock()
_queue_live: "Optional[tuple[float, dict]]" = None


def _fleet_queue(db, *, reuse: bool = False) -> dict:
    """fleet.queue, remembered for the next group open. With `reuse`, an
    answer younger than _QUEUE_LIVE_TTL is returned instead of asking."""
    global _queue_live
    if reuse:
        with _queue_live_lock:
            hit = _queue_live
        if hit is not None and time.monotonic() - hit[0] <= _QUEUE_LIVE_TTL:
            return hit[1]
    # The whole fleet's queues, unioned and tagged by worker. With no registry
    # rows this resolves the single SOULARR_URL stack and behaves as before.
    # Not under the lock: a slow stack must not serialize every caller.
    live = fleet.queue(db, settings_catalog)
    with _queue_live_lock:
        _queue_live = (time.monotonic(), live)
    return live


def _queue_context(request: Request, db, *,
                   artist_id: Optional[int] = None) -> dict:
    """Everything both the Queue page and its polling fragment render: seekr's
    own wanted groups, the downloader's transport state (for the banner), and
    the per-album live states to hang off each row. One group's rows
    (`artist_id`) reuse the page's recent live state; see _fleet_queue."""
    live = _fleet_queue(db, reuse=artist_id is not None)
    states = _queue_state_index(live)
    wanted = _wanted_context(db, artist_id)
    return {
        **wanted,
        "live": live,
        "states": states,
        # Whether to render the live column at all. A stale snapshot has had its
        # albums dropped by downloader.queue(), so without this the column would
        # be a wall of "Waiting" rows implying the downloader had said so — a
        # confident wrong answer where the honest one is "we don't know".
        "show_live": bool(live.get("supported")) and not live.get("stale"),
        # Only worth a column once there IS a fleet. A single-stack deployment
        # would otherwise grow a row of "default" labels saying nothing.
        "show_worker": (live.get("worker_count") or 0) > 1,
        # Scoped to rows this page actually renders, which is not the same as
        # the size of the downloader's grab list: Soularr can still be holding
        # an album that has since been downloaded, un-wanted or removed, and
        # counting those put "2 with the downloader now" above a single visible
        # row. Intersecting costs nothing — both sides are already in memory.
        "in_flight": sum(
            1 for _name, albums in wanted["groups"]
            for al in albums if al["id"] in states
        ),
    }


def _wanted_fragment(request: Request, db, *,
                     expand_all: bool = False) -> Response:
    """Render just the queue list + counts — the HTMX swap target that both the
    slow full refresh and the remove-selected action replace.

    Group HEADERS only, unless ``expand_all``: each group's rows load when it
    is opened (/ui/partials/queue-group/{artist_id}). Rendering every row into
    collapsed groups cost 3.4 MB of HTML and 37,091 DOM nodes for 3,000
    wanted albums, all of it hidden."""
    return templates.TemplateResponse(
        request, "_queue_list.html",
        _ctx(request, expand_all=expand_all,
             **_queue_context(request, db)),
    )


@router.get("/ui/wanted.txt", include_in_schema=False)
def wanted_export(request: Request):
    """The wanted list as plain text — one "Artist — Title (Year)" line per
    release, for handing to whatever does the actual shopping. Strips the
    Discogs "(2)" disambiguation suffix the way the JSON API does, since
    these names are searched on external services."""
    rows = request.app.state.db.get_all_wanted_missing(with_tracks=False)
    lines = []
    for a in rows:
        year = f" ({a['releaseDate'][:4]})" if a.get("releaseDate") else ""
        lines.append(
            f"{strip_disambiguation(a['artistName'])} — {a['title']}{year}"
        )
    return Response(
        "\n".join(lines) + ("\n" if lines else ""),
        media_type="text/plain; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="wanted.txt"'},
    )


@router.get("/ui/wanted", include_in_schema=False)
def wanted(request: Request):
    """Retired in favour of /ui/queue, which is the same list plus what the
    downloader is doing with it. Bookmarks and Soularr's own docs point here, so
    redirect rather than 404 an operator mid-task."""
    return RedirectResponse("/ui/queue", status_code=_SEE_OTHER)


@router.get("/ui/queue", include_in_schema=False)
def queue_page(request: Request):
    """The download queue: what is wanted, and what the downloader is doing
    about it. Members only — it exposes the whole wanted list."""
    if not _is_member(request):
        return Response(status_code=status.HTTP_403_FORBIDDEN)
    return templates.TemplateResponse(
        request,
        "queue.html",
        _ctx(request, nav_active="queue",
             **_queue_context(request, request.app.state.db)),
    )


@router.get("/ui/partials/queue", include_in_schema=False)
def partial_queue(request: Request, expand: str = ""):
    """The whole queue list. This is the *expensive* refresh — it re-runs the
    unpaged wanted query — so the page calls it rarely (and never while the
    operator has a selection, an open group or a drag in flight). The 15s tick
    goes to /ui/partials/queue-states instead. ``expand=all`` renders every
    group open with its rows: the "Show all" button."""
    if not _is_member(request):
        return Response(status_code=status.HTTP_403_FORBIDDEN)
    return _wanted_fragment(request, request.app.state.db,
                            expand_all=expand == "all")


@router.get("/ui/partials/queue-group/{artist_id}", include_in_schema=False)
def partial_queue_group(request: Request, artist_id: int):
    """One artist's wanted rows, with live state: loaded when the group is
    opened on the Queue page, which renders headers only."""
    if not _is_member(request):
        return Response(status_code=status.HTTP_403_FORBIDDEN)
    ctx = _queue_context(request, request.app.state.db, artist_id=artist_id)
    albums = ctx["groups"][0][1] if ctx["groups"] else []
    return templates.TemplateResponse(
        request, "_queue_rows.html", _ctx(request, albums=albums, **ctx))


@router.get("/ui/partials/queue-states", include_in_schema=False)
def partial_queue_states(request: Request):
    """Just the live per-album states, as JSON, for the 15s tick.

    Deliberately does no database work at all. The wanted query behind the full
    list is an unindexed scan over every album and is not bounded by anything
    the page shows; running it four times a minute per open tab was the cost
    this endpoint removes. What comes back here is bounded by the downloader's
    admit window — tens of rows — however long the wanted list is.

    The page patches badges in place from this, which also means live state now
    advances while a selection or an open group is suppressing the full refresh,
    where before those states simply froze.
    """
    if not _is_member(request):
        return Response(status_code=status.HTTP_403_FORBIDDEN)
    live = _fleet_queue(request.app.state.db)     # refreshes a group's copy
    states = _queue_state_index(live)
    return JSONResponse(
        {
            # Keys are strings: JSON object keys always are, and the page looks
            # them up by each row's data-album-id, which is a string too.
            # Deliberately no in-flight count here — that figure is scoped to
            # the rows the page rendered, and only the page knows those. The
            # client counts how many of its own rows matched. Answering it from
            # here would mean re-running the wanted query, which is the whole
            # cost this endpoint exists to avoid.
            "states": {str(k): v for k, v in states.items()},
            # False means the page rendered no badge column (unreachable or
            # older downloader), so there is nothing to patch and the poll must
            # not invent "Waiting" rows.
            "supported": bool(live.get("supported")),
        },
        # The poll must never be served from cache: nothing here sets validators
        # and browsers will heuristically cache a bare 200, which would freeze
        # the badges at whatever the first tick returned.
        headers={"Cache-Control": "no-store"},
    )


@router.post("/ui/wanted/remove", include_in_schema=False)
async def remove_wanted(request: Request):
    """Un-want the selected albums (drops them from the Wanted view without
    touching ownership), then re-render the list with refreshed counts."""
    if not _csrf_header_ok(request):
        return Response(status_code=status.HTTP_403_FORBIDDEN)
    # Parse the form ourselves with a generous field cap. The Wanted list posts
    # one `album_ids` checkbox per release, so clearing a large selection
    # (1000+) otherwise trips Starlette's default 1000-field form limit, which
    # raises a 400 during dependency resolution before this handler ever runs —
    # forcing the user to fall back to per-artist Unwant-all. The field count is
    # bounded by the user's own wanted list, so a high cap is safe.
    form = await request.form(max_fields=_FORM_MAX_FIELDS)
    db = request.app.state.db
    ids = _form_ids

    album_ids = ids(form.getlist("album_ids"))
    # A group's own checkbox carries the album ids that group SHOWED,
    # space-separated: the Queue page loads a group's rows only when it is
    # opened, so a selected, never-opened group has no album checkboxes to
    # post. It used to post the artist, and un-wanting "every wanted album
    # of the artist" also took albums an import had added since the page
    # rendered -- never on screen, never chosen.
    for value in form.getlist("group_album_ids"):
        album_ids += ids(str(value).split())

    def _unwant_and_render() -> Response:
        # One transaction for the lot: one per album cost a WAL fsync each,
        # ~3 s for a 1,000-album selection.
        db.set_albums_wanted_bulk(album_ids, False)
        return _wanted_fragment(request, db)

    # Off the event loop, as in player_state_save; the re-render's wanted
    # query is ~130 ms on a 3,000-album queue, too long to hold the loop.
    return await run_in_threadpool(_unwant_and_render)


@router.post("/ui/wanted/reorder", include_in_schema=False)
async def reorder_wanted(request: Request):
    """Persist a manual Wanted-queue order. The page posts the full top-to-bottom
    list of artist ids (`artist_ids`) after a drag; we re-rank the whole visible
    set. Drag-and-drop already moved the DOM, and membership/counts are unchanged,
    so there's nothing to re-render — return 204."""
    if not _csrf_header_ok(request):
        return Response(status_code=status.HTTP_403_FORBIDDEN)
    # Same generous field cap as remove_wanted: one artist_ids field per wanted
    # artist, bounded by the user's own list.
    form = await request.form(max_fields=_FORM_MAX_FIELDS)
    ids = []
    for raw in form.getlist("artist_ids"):
        try:
            ids.append(int(raw))
        except (TypeError, ValueError):
            continue
    # Off the event loop, as in player_state_save.
    await run_in_threadpool(request.app.state.db.reorder_wanted_artists, ids)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# ---------------------------------------------------------------------------
# Full sync
# ---------------------------------------------------------------------------


def _sync_status_response(
    request: Request, error: Optional[str] = None,
) -> Response:
    """Render the full-sync status panel: the running badge while a sync is
    active, the last run's summary/error (parked in app.state.full_sync_state
    by whichever entry point ran it — this UI or POST /sync) once idle.

    `error` is for a rejection of THIS request — a skip window that does not
    parse — and is deliberately not routed through full_sync_state: parking
    it there would overwrite the last run's summary and read as "the sync
    failed" when no sync was ever started.
    """
    running = request.app.state.full_sync_lock.locked()
    # getattr-with-default so a main.py from before full_sync_state existed
    # can't 500 this route (same defensive stance as the lastfm state).
    state = getattr(request.app.state, "full_sync_state", None) or {}
    if error:
        # A refusal is about the request, so it outranks the parked outcome
        # and shows even mid-run (the form is submittable then too).
        return templates.TemplateResponse(
            request, "_sync_status.html",
            {"running": False, "summary": None, "error": error,
             "params": None},
        )
    return templates.TemplateResponse(
        request, "_sync_status.html",
        {
            "running": running,
            # While running, the state still holds the *previous* run; gate
            # it so the panel never shows a stale outcome mid-sync.
            "summary": None if running else state.get("summary"),
            "error": None if running else state.get("error"),
            "params": None if running else state.get("params"),
        },
    )


#: Upper bound on the UI's skip window, in days. ~27 years, and that is the
#: point: a window longer than the oldest `synced_at` in the library selects
#: ONLY never-synced artists, which is the population a source outage leaves
#: behind. The old <select> topped out at 30 days and could not express it.
_MAX_SKIP_DAYS = 9999

_SKIP_WINDOW_HELP = (
    f"Skip window must be a whole number of days from 0 to {_MAX_SKIP_DAYS} "
    "(0 syncs every artist), or a duration with a unit like '12h'."
)


def _parse_skip_window(raw: str):
    """The sync form's skip window -> (timedelta | None, label, error).

    Two spellings are accepted, because this field is reachable by hand and
    the JSON API's `skip_synced_within` uses unit strings:

      * a bare integer, meaning DAYS — what the form's number box sends, and
        what `parse_duration` rejects on purpose. 0 means no window at all.
      * a duration with an explicit unit ("24h", "2w") — unchanged.

    An unusable value yields an ERROR rather than a window. It used to fall
    through to None, i.e. no window, i.e. every artist in the library — the
    most expensive run the server can be asked for. That was unreachable
    behind a `<select>` and is one typo away from a text box.

    A BLANK field never arrives here blank: FastAPI substitutes the `Form`
    default for an empty-string value (measured — `Form("7d")` yields "7d"
    for both blank and absent, `Form(None)` yields None for both), so a
    cleared box reads as the default window. That is why 0 carries "sync
    everyone" and blank cannot, and why the old "Don't skip — sync everyone"
    option silently applied a 7-day window instead.
    """
    raw = (raw or "").strip()
    if not raw:
        return None, None, None
    try:
        days = int(raw)
    except ValueError:
        try:
            return parse_duration(raw), raw, None
        except ValueError:
            return None, None, _SKIP_WINDOW_HELP
    if days == 0:
        return None, None, None
    if not 1 <= days <= _MAX_SKIP_DAYS:
        return None, None, _SKIP_WINDOW_HELP
    # Normalised to the API's spelling so the status panel and POST /sync's
    # echo never show two spellings of one window.
    return timedelta(days=days), f"{days}d", None


@router.get("/ui/sync", include_in_schema=False)
def sync_page(request: Request):
    return templates.TemplateResponse(
        request, "sync.html", _ctx(request, nav_active="sync")
    )


@router.get("/ui/partials/sync-status", include_in_schema=False)
def partial_sync_status(request: Request, poll: int = 0):
    if poll and request.app.state.full_sync_lock.locked():
        # Mid-run 2s poll with nothing new to say — 204 makes htmx skip the
        # swap (no aria-live re-announcement); the panel changes at the end.
        return Response(status_code=204)
    return _sync_status_response(request)


# Stable, public records used as connectivity canaries — one cheap lookup
# per source. Their content doesn't matter, only that the source answers.
_HEALTH_PROBES = (
    ("Discogs", lambda s: s.discogs.get("/artists/1")),
    ("MusicBrainz",
     lambda s: s.musicbrainz.get("/artist/b10bbbfc-cf9e-42e0-be17-e2c3e1d2600d")),
    ("Deezer", lambda s: s.deezer.get("/artist/27")),
    # top_artists_for_tag returns [] on transport failure or a bad key, so
    # an empty list for a tag this popular is itself the failure signal.
    ("Last.fm", lambda s: s.lastfm.top_artists_for_tag("rock", limit=1)),
)


@router.get("/ui/partials/source-health", include_in_schema=False)
def partial_source_health(request: Request):
    """Live connectivity check, one call per source, behind the Sync page's
    "Check sources" button. Deliberately button-triggered rather than run on
    page load: every probe spends a rate-limited call. Probes run in
    parallel so the panel answers in one round-trip's worth of latency."""
    sources = request.app.state.sources

    def _probe(check) -> dict:
        name, fn = check
        t0 = time.monotonic()
        ok, note = False, ""
        try:
            ok = bool(fn(sources))
            if not ok:
                note = "empty response — bad token/key or upstream trouble"
        except Exception as exc:
            # redact_url strips any proxy credential the exception may carry
            # (requests' ProxyError embeds the full scheme://user:pass@host).
            note = settings_catalog.redact_url(
                f"{type(exc).__name__}: {exc}"
            )[:160]
            log.warning("source health probe failed for %s: %s", name, note)
        return {
            "name": name, "ok": ok, "note": note,
            "ms": int((time.monotonic() - t0) * 1000),
        }

    with ThreadPoolExecutor(max_workers=len(_HEALTH_PROBES)) as pool:
        checks = list(pool.map(_probe, _HEALTH_PROBES))
    return templates.TemplateResponse(
        request, "_source_health.html", {"checks": checks},
    )


@router.post("/ui/sync/start", include_in_schema=False)
def sync_start(
    request: Request,
    background_tasks: BackgroundTasks,
    skip: str = Form("7d"),
    prefix: str = Form(""),
    tracks: str = Form("missing"),
    # A checkbox: sent as "on" when ticked, absent when not. Form(None), not a
    # string default -- a FastAPI Form default replaces an empty string.
    fill_durations: Optional[str] = Form(None),
    durations_only: Optional[str] = Form(None),
):
    """Start a full sync with the form's options. Mirrors main.full_sync's
    normalization: bad values fall back to the safe defaults rather than
    erroring, since they can only arrive via a hand-crafted request."""
    if not _csrf_header_ok(request):
        return Response(status_code=status.HTTP_403_FORBIDDEN)
    lock = request.app.state.full_sync_lock
    app_state = request.app.state
    db = request.app.state.db
    sources = request.app.state.sources

    if tracks not in ("missing", "owned", "all"):
        tracks = "missing"
    clean_prefix = prefix.rstrip("*%").strip() or None
    only = (durations_only or "").lower() in ("on", "true", "1", "yes")
    # Durations only ignores the skip window (see sync_all_artists): the
    # form defaults to 7d, which would skip every artist synced this week --
    # the very ones whose stored tracklists the run is for.
    skip_within, skip_label, skip_error = (
        (None, None, None) if only else _parse_skip_window(skip))
    if skip_error:
        # Nothing started: a 15k-artist walk is not the right answer to a
        # typo. The message replaces the panel for this response only.
        return _sync_status_response(request, error=skip_error)
    fill = only or (fill_durations or "").lower() in ("on", "true", "1", "yes")
    run_params = {
        "skip": skip_label if skip_within else None,
        "prefix": clean_prefix,
        "tracks": tracks,
        "fill_durations": fill,
        "durations_only": only,
    }

    # Mirror main.full_sync: acquire non-blocking; if a sync is already
    # running, fall through and just report the running state.
    if lock.acquire(blocking=False):
        def _run() -> None:
            t0 = time.monotonic()
            try:
                reports = sync_all_artists(
                    sources, db,
                    max_workers=default_parallel_artists(db),
                    name_prefix=clean_prefix,
                    skip_synced_within=skip_within,
                    track_scope=tracks,
                    fill_durations=fill,
                    durations_only=only,
                )
                app_state.full_sync_state = {
                    "summary": summarize_sync_reports(
                        reports, time.monotonic() - t0,
                    ),
                    "error": None,
                    "params": run_params,
                }
            except Exception:
                log.exception("full sync failed")
                app_state.full_sync_state = {
                    "summary": None,
                    "error": "Full sync failed — check the server logs.",
                    "params": run_params,
                }
            finally:
                lock.release()
        background_tasks.add_task(_run)
    return _sync_status_response(request)


# ---------------------------------------------------------------------------
# Downloader (Soularr) — status + control panel (admin-only)
#
# A human-facing front for the Phase 4 control proxy: this page polls
# Soularr's status through downloader.py and offers run/pause/resume. The
# middleware already bars non-admins from every /ui/downloader* path (they're
# absent from the role allowlists); each handler re-checks _is_admin as
# defense in depth, mirroring the users/settings pages. The mutating routes
# are their own /ui/* endpoints (not the bare JSON /downloader/* API) so they
# get the same CSRF protection as every other state-changing form here.
#
# Liveness is read from the heartbeat age, NOT the `state` field: a crashed
# daemon leaves its last state frozen in the file, so a stale heartbeat is
# rendered as "Down" overriding whatever `state` says.
# ---------------------------------------------------------------------------

_DOWNLOADER_ACTIONS = ("run", "pause", "resume", "import", "stop")
# State strings (lowercased) that read as a healthy, settled daemon — shown
# green. Transitional states (starting/draining) get the gold "working" badge;
# paused and anything unknown fall through to the neutral badge.
_DOWNLOADER_HEALTHY_STATES = frozenset({"running", "idle"})


def _downloader_age_text(seconds: Optional[float]) -> str:
    """Compact 'time since last heartbeat' label: '7s', '4m', '2h', '1d'.
    Empty for a missing age (no heartbeat — e.g. a never-run daemon)."""
    if seconds is None:
        return ""
    s = int(seconds)
    if s < 90:
        return f"{s}s"
    if s < 90 * 60:
        return f"{s // 60}m"
    if s < 36 * 3600:
        return f"{s // 3600}h"
    return f"{s // 86400}d"


def _downloader_view(result: dict, *, has_key: bool) -> dict:
    """Shape a downloader.status() result into the flags the template renders.
    Picks the human status label and badge colour from configured/reachable/
    exists/stale/state, treating a stale heartbeat as Down regardless of the
    (possibly frozen) `state`."""
    configured = bool(result.get("configured"))
    reachable = bool(result.get("reachable"))
    exists = bool(result.get("exists"))
    stale = bool(result.get("stale"))
    # Liveness is the heartbeat, never `state`. A reachable daemon with no
    # heartbeat at all (a malformed/early payload) is liveness-unknown — we
    # must not trust a frozen `state` to call it healthy, same as for a stale
    # one. annotate_status leaves heartbeat_age None in that case.
    has_heartbeat = result.get("heartbeat_age") is not None
    state = (result.get("state") or "").lower()
    # Soularr reports state="paused" for BOTH an operator pause and its own
    # disk-headroom pause, so the reason is what tells them apart. A build that
    # predates the gate sends no reason at all, and the only pause those have is
    # the operator's -- so a reasonless pause reads as one, exactly as before.
    reason = (result.get("pause_reason") or "").lower()
    operator_paused = state == "paused" and reason in ("", "operator", "operator+disk")
    # ...but only speak for the WHOLE panel when the panel speaks for one stack.
    # fleet.status builds the pool payload by copying one representative worker's
    # result, so pause_reason and disk_free_gb are that stack's alone. Measured on
    # the two-stack test environment: stack 1 disk-paused, stack 2 downloading
    # normally, and the pool carried pause_reason="disk" -- which would have put
    # "admission paused, 17.3GB free" across a panel for a fleet that was half
    # working. Once there is more than one stack and the panel is not scoped to
    # one, the per-stack rows carry it instead.
    _one_stack = (result.get("worker_count") or 0) <= 1
    disk_paused = (reason in ("disk", "operator+disk")
                   and (_one_stack or bool(result.get("selected_worker"))))
    # [Offload] mode = rclone keeps the disk pause until its move has finished,
    # with free space already past the resume threshold. Absent on older builds.
    offload_hold = disk_paused and bool(result.get("offload_hold"))

    if not configured:
        label, badge = "Not configured", ""
    elif not reachable:
        label, badge = "Unreachable", "err"
    elif not exists:
        label, badge = "No daemon", ""
    elif stale:
        label, badge = "Down", "err"
    elif not has_heartbeat:
        label, badge = "Unknown", ""
    elif state in ("starting", "draining"):
        label, badge = state.capitalize(), "running"
    elif state in _DOWNLOADER_HEALTHY_STATES:
        label, badge = state.capitalize(), "owned"
    elif state == "paused" and disk_paused:
        # Named, because the two pauses need different actions from the operator:
        # this one clears itself when space is freed and no button will hurry it.
        why = "offloading" if offload_hold else "low disk"
        label, badge = (f"Paused - {why}" if not operator_paused
                        else f"Paused - operator + {why}"), ""
    elif state:
        label, badge = state.capitalize(), ""
    else:
        label, badge = "Unknown", ""

    # A POOL has no single state, so once there is more than one stack and the
    # operator has not scoped the panel to one, the headline reports CAPACITY
    # instead. "Running" taken from whichever stack answered first would read
    # as healthy while half the fleet was paused or gone.
    up, count = result.get("workers_up"), result.get("worker_count") or 0
    if count > 1 and not result.get("selected_worker") and up is not None:
        label = f"{up} of {count} stacks up"
        badge = "err" if not up else ("owned" if up == count else "")

    return {
        "configured": configured,
        "reachable": reachable,
        "exists": exists,
        "stale": stale,
        "state": state,
        "label": label,
        "badge_class": badge,
        # Offer Resume only for a live (heartbeat-confirmed), non-stale daemon
        # the OPERATOR paused; Pause otherwise. A purely disk-paused daemon still
        # offers Pause: Resume clears only the operator's pause, so offering it
        # here would be a button that visibly does nothing while the disk stays
        # full -- and would hide the Pause an operator may still want.
        "paused": (reachable and exists and not stale and has_heartbeat
                   and operator_paused),
        # Admission suspended by Soularr's own disk-headroom gate, and the free
        # space it last measured. Both absent on Soularr builds predating the
        # gate, which render as they did before.
        "disk_paused": disk_paused,
        "disk_free_gb": result.get("disk_free_gb"),
        "offload_hold": offload_hold,
        # Overflow offload (spec §4). `offload` is the scoped/single stack's
        # own block; `overflow_backlog` is the fleet total over distinct boxes.
        # Both absent on Soularr builds that predate the feature.
        "offload": result.get("offload"),
        "overflow_backlog": result.get("overflow_backlog"),
        "can_command": has_key,
        "heartbeat_age_text": _downloader_age_text(result.get("heartbeat_age")),
        "error": result.get("error"),
        "admitted": result.get("admitted"),
        "transferring": result.get("transferring"),
        "pending": result.get("pending"),
        # Albums downloaded and now waiting on (or in) Soularr's beets import. They
        # are deliberately NOT counted in `admitted` — that meters slskd occupancy
        # and an importing album holds no slskd slot — so without this the tail would
        # be invisible here. Absent on Soularr builds that predate the field.
        "importing": result.get("importing"),
        "version": result.get("version"),
        "cycle": result.get("cycle"),
        "slskd_healthy": result.get("slskd_healthy"),
        "last_cycle_outcome": result.get("last_cycle_outcome"),
        # Force-import progress, passed through as the block Soularr publishes
        # (state + counters). This dict is an ALLOWLIST — anything not copied
        # here reaches the template as Undefined, which is falsy, so a missing
        # entry does not error, it silently renders the idle branch. Absent on
        # Soularr builds predating the feature, which is the idle branch too.
        "force_import": result.get("force_import"),
        # Fleet phase 2. Additive: a single-stack deployment resolves one
        # worker from SOULARR_URL and gets an empty worker_rows, so the panel
        # renders exactly as it did before. Like every entry above, these are
        # part of an ALLOWLIST -- a key not copied here reaches the template as
        # Undefined, which is falsy, so the fleet table would silently vanish
        # rather than error.
        "workers": result.get("workers") or {},
        "worker_rows": result.get("worker_rows") or [],
        "workers_up": result.get("workers_up"),
        "workers_down": result.get("workers_down"),
        "stale_workers": result.get("stale_workers") or [],
        # Which stack the panel is scoped to, and what it can be scoped to.
        # None means the whole pool.
        "selected_worker": result.get("selected_worker"),
        "selectable_workers": result.get("selectable_workers") or [],
    }


def _overflow_backlog(sources: list) -> Optional[dict]:
    """Albums and GB waiting on storage boxes, over DISTINCT boxes.

    Spec O10: a wanted-list batch is done only when the stacks are idle AND this
    is 0. Keyed on offload.key (fingerprint digest + normalised path), so a box
    two stacks share is counted once; both report the same figures for it.
    None when no source reports figures -- a fleet without offload says nothing.
    """
    boxes = {}
    for src in sources or []:
        off = (src or {}).get("offload") or {}
        key = off.get("key")
        if not key or off.get("held_albums") is None:
            continue
        boxes[key] = off
    if not boxes:
        return None
    return {
        "albums": sum(int(o.get("held_albums") or 0) for o in boxes.values()),
        "gb": round(sum(float(o.get("held_gb") or 0) for o in boxes.values()), 1),
        "boxes": len(boxes),
    }


def _fleet_worker_rows(db, result: dict) -> list[dict]:
    """Every registered worker, merged with whatever live status we got.

    Registry rows that are disabled, or that have no base_url yet (created by
    touch_worker when a stack claimed before an operator registered it), have
    no live status and never reach fleet.status's `workers`. They belong on the
    page regardless: an unexpected stack and a deliberately disabled one are
    both things an operator needs to see, and a row that silently vanishes is
    worse than one that reads "no URL set".

    Empty for a deployment with no registry rows at all -- the panel then reads
    exactly as it did before phase 2 rather than sprouting a one-row table
    about a stack the operator never named.
    """
    registered = db.list_workers()
    if not registered:
        return []
    live = result.get("workers") or {}
    claims = db.claim_counts_by_worker()

    def _disk_paused(status):
        # Per stack, because with a fleet "which one" is the whole question: one
        # stack pausing on a full disk while the others download is exactly the
        # case the pool headline cannot express.
        return (status.get("pause_reason") or "").lower() in ("disk", "operator+disk")

    rows = []
    for row in registered:
        name = row["name"]
        status = live.get(name) or {}
        rows.append({
            "name": name,
            "enabled": bool(row["enabled"]),
            "configured": bool((row["base_url"] or "").strip()),
            "reachable": bool(status.get("reachable")),
            "paused": (status.get("state") or "").lower() == "paused",
            "disk_paused": _disk_paused(status),
            "disk_free_gb": status.get("disk_free_gb"),
            "offload_hold": _disk_paused(status) and bool(status.get("offload_hold")),
            "offload": status.get("offload"),
            "heartbeat_age": status.get("heartbeat_age"),
            "claims": claims.get(name, 0),
            "last_seen": row["last_seen"],
            # A DEPARTED stack STAYS ON THE PAGE, unlike in resolve_workers
            # (which excludes it) and stale_workers (which never alerts on
            # it). The three consumers disagree on purpose: a row that
            # silently vanishes is worse than one that says what happened,
            # which is the same rule that keeps empty-base_url rows visible.
            "departed_at": row["departed_at"],
            "error": status.get("error"),
        })
    # A worker resolved from SOULARR_URL has no registry row at all.
    known = {r["name"] for r in rows}
    for name, status in sorted(live.items()):
        if name not in known:
            rows.append({
                "name": name, "enabled": True, "configured": True,
                "reachable": bool(status.get("reachable")),
                "paused": (status.get("state") or "").lower() == "paused",
                "disk_paused": _disk_paused(status),
                "disk_free_gb": status.get("disk_free_gb"),
                "offload_hold": _disk_paused(status) and bool(status.get("offload_hold")),
                "offload": status.get("offload"),
                "heartbeat_age": status.get("heartbeat_age"),
                "claims": claims.get(name, 0),
                # Never departed: it has no registry row to depart, so there is
                # nowhere for a departure to have been recorded. Present as an
                # explicit None rather than an absent key, so the template can
                # read one shape for every row.
                "last_seen": None, "departed_at": None,
                "error": status.get("error"),
            })
    return rows


def _downloader_config(request: Request) -> tuple[Optional[str], Optional[str]]:
    db = request.app.state.db
    return (
        settings_catalog.resolve_effective(db, "SOULARR_URL"),
        settings_catalog.resolve_effective(db, "SOULARR_API_KEY"),
    )


# The panel keys that describe the FLEET rather than any one stack. Re-asserted
# after a per-worker overlay: a status payload is Soularr's own body spread
# verbatim (see downloader.annotate_status), so a stray same-named key in it
# would otherwise replace seekr's. downloader.py states the same rule for its
# transport envelope -- seekr's answer wins over the upstream body's.
_FLEET_ONLY_KEYS = ("workers", "worker_count", "workers_up", "workers_down",
                    "stale_workers", "selectable_workers", "worker_rows",
                    "overflow_backlog")


def _scope_to_worker(result: dict, worker: str, rows: list) -> dict:
    """The pool result narrowed to one stack, for a panel the operator scoped.

    That stack's own payload supplies everything describing a daemon -- state,
    the gauges, force_import, its error -- so the summary and the control
    buttons read as that stack. The fleet-level keys are put back afterwards,
    because the per-worker table, the switcher and the stale-worker warning
    must keep showing everybody: the point of scoping is to ACT on one stack
    while still SEEING the rest.
    """
    scoped = {**result, **(result.get("workers") or {})[worker]}
    for key in _FLEET_ONLY_KEYS:
        scoped[key] = result.get(key)
    scoped["worker_rows"] = rows
    scoped["stale_workers"] = result.get("stale_workers") or []
    scoped["selected_worker"] = worker
    return scoped


def _downloader_status_response(request: Request, *,
                                flash: Optional[dict] = None,
                                worker: Optional[str] = None):
    """Fetch the fleet's status and render the polling panel partial. Shared by
    the page's load probe, its own poll, and the command routes (which add a
    flash for the action's outcome).

    `worker` scopes the panel to ONE stack: the summary, the badge and the
    control buttons then describe that stack rather than the pool. The
    per-worker table is unaffected — it always lists everybody, because the
    point of scoping is to act on one stack while still seeing the rest."""
    db = request.app.state.db
    _, api_key = _downloader_config(request)
    # The POOL view. fleet.status keeps the flat single-stack keys the view's
    # allowlist reads, so a deployment with no registry rows renders unchanged.
    result = fleet.status(db, settings_catalog)
    rows = _fleet_worker_rows(db, result)
    result["worker_rows"] = rows
    # Over the rows when there is a fleet, else over the one stack's own payload
    # (a single-stack deployment has no registry rows).
    result["overflow_backlog"] = _overflow_backlog(rows or [result])
    # Every stack the fan-out QUERIED, reachable or not. An unreachable one
    # belongs in the switcher above all: scoping to it is how an operator reads
    # its error and tries a Run against it. Rows the fan-out cannot query at all
    # (disabled, or no base_url yet) are absent, since selecting them could only
    # ever render the pool.
    result["selectable_workers"] = sorted(result.get("workers") or {})
    if worker and worker in (result.get("workers") or {}):
        result = _scope_to_worker(result, worker, rows)
    view = _downloader_view(result, has_key=bool(api_key))
    return templates.TemplateResponse(
        request, "_downloader_status.html",
        _ctx(request, dl=view, flash=flash),
    )


@router.get("/ui/downloader", include_in_schema=False)
def downloader_page(request: Request, worker: Optional[str] = None):
    """The page shell. `?worker=` preselects a stack so the switcher's links
    are real, shareable URLs that survive a reload and work with no JS at all
    — the panel's first fetch carries the selection rather than the browser
    having to re-apply it."""
    if not _is_admin(request):
        return Response(status_code=status.HTTP_403_FORBIDDEN)
    return templates.TemplateResponse(
        request, "downloader.html",
        _ctx(request, nav_active="downloader", selected_worker=worker or ""),
    )


@router.get("/ui/partials/downloader-status", include_in_schema=False)
def partial_downloader_status(request: Request, worker: Optional[str] = None):
    if not _is_admin(request):
        return Response(status_code=status.HTTP_403_FORBIDDEN)
    return _downloader_status_response(request, worker=worker)


@router.post("/ui/downloader/{action}", include_in_schema=False)
def downloader_control(request: Request, action: str,
                      worker: Optional[str] = None):
    """Forward run/pause/resume/import/stop to Soularr and re-render the panel with
    the outcome. CSRF-checked like every other mutating UI form."""
    if not _is_admin(request):
        return Response(status_code=status.HTTP_403_FORBIDDEN)
    if action not in _DOWNLOADER_ACTIONS:
        return Response(status_code=status.HTTP_404_NOT_FOUND)
    if not _csrf_header_ok(request):
        return Response(status_code=status.HTTP_403_FORBIDDEN)
    db = request.app.state.db
    # The whole POOL by default, not the legacy SOULARR_URL host: once stacks
    # are registered that host is not in the fan-out at all, so commanding it
    # would leave the panel reporting one fleet while its buttons drove
    # another. With no registry rows the fleet IS that stack, so a single-stack
    # deployment's buttons behave exactly as before. `?worker=` scopes it to
    # the stack the operator picked in the switcher.
    code, body = fleet.command(db, settings_catalog, action, worker=worker)
    if code == 200:
        message = {"run": "Run requested.", "pause": "Pausing — admission of "
                   "new albums suspended; in-flight downloads finish.",
                   "resume": "Resumed admitting albums.",
                   "stop": "Stopping — in-progress downloads are cancelled "
                           "and their claims released; imports already "
                           "running finish. Resume to start again.",
                   "import": "Force import queued — admission stops, in-flight "
                             "downloads finish, then everything downloaded but "
                             "not imported is handed to beets."}[action]
        flash = {"ok": True, "message": message}
    else:
        flash = {"ok": False, "message": body.get("error") or "Command failed."}
    # Re-render scoped the same way, or the panel would jump back to the pool
    # view the moment an operator acted on one stack.
    return _downloader_status_response(request, flash=flash, worker=worker)


# Wall-clock windows the downloader-stats page buckets by. Kept in sync with
# soularr.stats.WINDOW_DELTAS; an invalid/absent ?window= falls back to the
# default. "all" is labelled "Total" in the UI.
_STATS_WINDOWS = ("24h", "7d", "30d", "all")
_STATS_WINDOW_DEFAULT = "7d"


@router.get("/ui/partials/downloader-stats", include_in_schema=False)
def partial_downloader_stats(request: Request):
    """Fetch Soularr's /api/stats and render the stats sections partial.
    Loaded on page open and polled every 60s by the stats container. The
    selected wall-clock window arrives as ?window= (set by the tab bar and
    echoed by the auto-poll URL), so no client-side state is needed."""
    if not _is_admin(request):
        return Response(status_code=status.HTTP_403_FORBIDDEN)
    window = request.query_params.get("window", _STATS_WINDOW_DEFAULT)
    if window not in _STATS_WINDOWS:
        window = _STATS_WINDOW_DEFAULT
    # The whole fleet: totals summed, recent-activity lists merged and tagged.
    # "Which stack is actually producing" is the first question a fleet invites
    # and a single stack's panel cannot answer it (spec 7.2).
    result = fleet.stats(request.app.state.db, settings_catalog, window=window)
    return templates.TemplateResponse(
        request,
        "_downloader_stats.html",
        _ctx(request, stats=result, window=window, human_bytes=_human_bytes),
    )


# Import activity (Recently imported + Recent failures) — split off the
# admin-only Downloader page so the "user" group can see it too. Gated on
# membership (admin + user), not _is_admin: the stats are read-only library
# outcomes, and the SOULARR_API_KEY used to fetch them stays server-side.
@router.get("/ui/imports", include_in_schema=False)
def imports_page(request: Request):
    if not _is_member(request):
        return Response(status_code=status.HTTP_403_FORBIDDEN)
    return templates.TemplateResponse(
        request, "imports.html", _ctx(request, nav_active="imports"),
    )


# Import activity paging. The page renders three lists, each one page at a
# time; _ACTIVITY_DEPTH is how many rows are fetched to page through, and
# matches soularr.stats.RECENT_LIMIT_MAX — asking for more would be clamped
# there anyway. 25 x 10 pages: deep enough to be worth paging, shallow enough
# that the 60s poll stays a small response from every stack in the fleet.
_ACTIVITY_PAGE_SIZE = 25
_ACTIVITY_DEPTH = 250
# Query param per section, in the order they are rendered. The links have to
# carry all three: every link rebuilds the WHOLE container, so one that named
# only its own section would reset the other two.
_ACTIVITY_SECTIONS = ("imports", "review", "failures")
#: What each section is called out loud, for the screen-reader announcement a
#: swapped-away pager cannot make for itself.
_ACTIVITY_LABELS = {"imports": "Recently imported", "review": "Needs review",
                    "failures": "Recent failures"}
# Sortable columns per table shape: key -> (header label, kind). A "number"
# compares as one; a "nonzero" number is one the table shows as a dash when it
# is 0 (year, size), so a 0 sorts with the blanks rather than before them.
# The review section renders one of two shapes -- the live folder listing or
# the older stats history -- so its columns depend on which one the route
# pages. Each table's date column, descending, is its default order: newest
# first, the order the rows arrive in, so the default does not re-sort.
_ACTIVITY_HISTORY_COLUMNS = {
    "artist": ("Artist", "text"), "title": ("Title", "text"),
    "year": ("Year", "nonzero"), "filetype": ("Format", "text"),
    "bytes": ("Size", "nonzero"), "recorded_at": ("When", "text"),
    "worker": ("Stack", "text"),
}
_ACTIVITY_PARKED_COLUMNS = {
    "folder": ("Folder", "text"), "files": ("Files", "number"),
    "audio_files": ("Audio", "number"), "bytes": ("Size", "nonzero"),
    "parked_at": ("Parked", "text"), "worker": ("Stack", "text"),
}
_ACTIVITY_FAILURE_COLUMNS = {
    "artist": ("Artist", "text"), "title": ("Title", "text"),
    "outcome": ("Outcome", "text"), "recorded_at": ("When", "text"),
    "worker": ("Stack", "text"),
}


def _activity_rows(value) -> list:
    """A section of the stats payload as a list of row dicts, or nothing.

    downloader._parse_json only guarantees the payload's TOP level is a dict;
    every section inside it is whatever answered the request, and a misrouted
    SOULARR_URL can reach some other server entirely. The template used to shrug
    that off as Jinja Undefined, so paging these in Python must not be what
    turns a junk body into a 500 on a read-only panel.
    """
    if not isinstance(value, list):
        return []
    return [row for row in value if isinstance(row, dict)]


def _activity_page(rows, page: int) -> dict:
    """One section's page: the rows on screen, plus what the pager needs.

    `page` is clamped into range rather than trusted. It arrives from a URL an
    operator may have kept in a tab while rows dropped off the bottom, so a Next
    link can genuinely point past the end by the time it is clicked — and an
    empty table would read as "nothing imported", which is a different and
    alarming answer.
    """
    rows = _activity_rows(rows)
    total = len(rows)
    pages = max(1, -(-total // _ACTIVITY_PAGE_SIZE))
    page = min(max(page, 1), pages)
    start = (page - 1) * _ACTIVITY_PAGE_SIZE
    window = rows[start:start + _ACTIVITY_PAGE_SIZE]
    return {"rows": window, "page": page, "pages": pages, "total": total,
            "first": start + 1 if window else 0, "last": start + len(window)}


def _activity_page_param(request: Request, section: str) -> int:
    """?<section>_page= as a positive int; anything else is page 1. Like every
    other query param on a read-only panel, junk must not fail the render."""
    try:
        return max(1, int(request.query_params.get(f"{section}_page", 1)))
    except (TypeError, ValueError):
        return 1


def _activity_sort(request: Request, section: str, columns: dict,
                   default: str) -> dict:
    """?<section>_sort= and ?<section>_dir= as one table's order.

    Both have to name something real, or the table keeps its default order
    (`default`, descending): a column this table does not have, or a direction
    that is neither asc nor desc, is junk from a hand-edited URL, and junk must
    not fail the render.
    """
    key = request.query_params.get(f"{section}_sort")
    direction = request.query_params.get(f"{section}_dir")
    if key not in columns or direction not in ("asc", "desc"):
        key, direction = default, "desc"
    return {"key": key, "dir": direction, "columns": columns,
            "default": (key, direction) == (default, "desc"),
            "default_key": default}


def _activity_sort_value(value, kind: str):
    """A cell's sort key, or None for a blank one. Numbers compare as numbers
    (as text, 100 sorts between 10 and 9); text compares ignoring case. A
    "nonzero" 0 is blank: the template renders it as a dash, and a dash must
    sort with the other blanks."""
    if value is None or isinstance(value, bool):
        return None
    if kind in ("number", "nonzero"):
        try:
            number = float(value)
        except (TypeError, ValueError):
            return None
        if not math.isfinite(number) or (kind == "nonzero" and number == 0):
            return None
        return number
    text = str(value).strip().casefold()
    return text or None


def _activity_sorted(rows: list, order: dict) -> list:
    """`rows` in `order`, blanks last whichever way it runs.

    The default order is the order the rows arrived in -- newest first, as the
    fleet merged them -- so it is returned untouched rather than re-derived
    from a date string. A blank is not "smaller" than everything: an operator
    sorting by year wants the years, in either direction, before the rows that
    have none.
    """
    if order["default"]:
        return rows
    kind = order["columns"][order["key"]][1]
    present, blank = [], []
    for row in rows:
        value = _activity_sort_value(row.get(order["key"]), kind)
        (blank if value is None else present).append((value, row))
    present.sort(key=lambda pair: pair[0], reverse=order["dir"] == "desc")
    return [row for _, row in present] + [row for _, row in blank]


def _activity_url(pages: dict, sorts: dict) -> Callable[..., str]:
    """Build an import-activity URL carrying every section's CLAMPED page, and
    every section's order where it is not the default.

    Clamped, because this is also the auto-poll's URL: echoing back the page an
    operator asked for rather than the one they were shown would have the poll
    re-snap them a minute later. The orders ride along for the same reason the
    pages do: a link or poll that dropped one would put that table back in
    arrival order. A default order writes nothing, so a panel nobody has sorted
    keeps exactly the URLs it had before sorting existed.

    `sort` names a new order for `section`; a new order is a new list, so the
    caller passes page 1 with it. `latest` is every section on page 1 with its
    order kept -- the way back to the live poll.
    """
    def url(section: str = "", page: int = 0, sort: str = "",
            direction: str = "", latest: bool = False) -> str:
        nums = {name: pages[name]["page"] for name in _ACTIVITY_SECTIONS}
        orders = {name: (sorts[name]["key"], sorts[name]["dir"])
                  for name in _ACTIVITY_SECTIONS}
        if section:
            nums[section] = page
            if sort:
                orders[section] = (sort, direction)
        query = {} if latest else {
            f"{name}_page": num for name, num in nums.items()}
        for name, (key, way) in orders.items():
            if (key, way) != (sorts[name]["default_key"], "desc"):
                query[f"{name}_sort"] = key
                query[f"{name}_dir"] = way
        if section:
            # Only a deliberate move announces itself. The container's own poll
            # URL is built by url() with no section and carries no `announce`,
            # so the 60s refresh does not read the page position aloud once a
            # minute for ever.
            query["announce"] = f"{section}-sort" if sort else section
        base = "/ui/partials/import-activity"
        return base + ("?" + urllib.parse.urlencode(query) if query else "")
    return url


@router.get("/ui/partials/import-activity", include_in_schema=False)
def partial_import_activity(request: Request):
    """Render the Recently imported + Needs review + Recent failures sections.
    Loaded on page open and polled every 60s by the activity container.

    Each section's page number arrives as ?<section>_page= and is echoed into
    the container's own poll URL, so no client-side state is needed — the same
    approach the Downloader page takes with ?window=. It has to be that way
    round: the container replaces itself every 60s, so a page number the markup
    did not carry would be wiped a minute after it was set.
    """
    if not _is_member(request):
        return Response(status_code=status.HTTP_403_FORBIDDEN)
    result = fleet.stats(request.app.state.db, settings_catalog,
                         limit=_ACTIVITY_DEPTH)
    # The live review_dir listing is authoritative when present, exactly as the
    # template treats it; page whichever of the two it will actually render.
    live = result.get("review_dir")
    live = live if isinstance(live, dict) else {}
    # Same rule as the queue panel: name the stack only when there is more
    # than one to name. A column of identical values is noise.
    show_worker = (result.get("worker_count") or 0) > 1

    def columns(shape: dict) -> dict:
        # No Stack column on screen, no sorting by it: a table ordered by a
        # column the operator cannot see, with no header marked, reads as
        # shuffled -- and a fleet shrinking to one stack would leave the poll
        # URL holding that order for good.
        return shape if show_worker else {
            k: v for k, v in shape.items() if k != "worker"}

    sorts = {
        "imports": _activity_sort(request, "imports",
                                  columns(_ACTIVITY_HISTORY_COLUMNS),
                                  "recorded_at"),
        "review": (_activity_sort(request, "review",
                                  columns(_ACTIVITY_PARKED_COLUMNS),
                                  "parked_at")
                   if live.get("configured") else
                   _activity_sort(request, "review",
                                  columns(_ACTIVITY_HISTORY_COLUMNS),
                                  "recorded_at")),
        "failures": _activity_sort(request, "failures",
                                   columns(_ACTIVITY_FAILURE_COLUMNS),
                                   "recorded_at"),
    }
    if live.get("configured"):
        review_rows = _activity_rows(live.get("albums"))
        # review_dir.total is the whole parked queue; the listing is only as
        # deep as we asked for. Settled here rather than in the template so the
        # comparison is against an int whatever the payload said, and never
        # below what is actually on screen.
        queue_total = live.get("total")
        if isinstance(queue_total, bool) or not isinstance(queue_total, int):
            queue_total = 0
        queue_total = max(queue_total, len(review_rows))
    else:
        review_rows = _activity_rows(result.get("review"))
        queue_total = len(review_rows)
    # Sorted before paging, over every fetched row: a sort of the page alone
    # would reorder 25 rows and call it the table.
    rows = {"imports": _activity_rows(result.get("imports")),
            "review": review_rows,
            "failures": _activity_rows(result.get("failures"))}
    pages = {
        name: _activity_page(_activity_sorted(rows[name], sorts[name]),
                             _activity_page_param(request, name))
        for name in _ACTIVITY_SECTIONS
    }
    pages["review"]["queue_total"] = queue_total
    # Reading back is incompatible with a list that grows underneath you: two
    # imports landing while an operator is on page 3 shift every row down by
    # two, so they re-read a couple and two slip past unseen. Page 1 wants live
    # data; anything past it is history, and history should hold still. The
    # container is swapped as one, so this is all-or-nothing across the three.
    paused = any(page["page"] > 1 for page in pages.values())
    # A swap replaces the pager that was clicked, so it cannot announce itself.
    # The route says what changed instead, and the template puts it in a live
    # region that outlives the container.
    # A header click asks for "<section>-sort", a pager click for "<section>".
    announce, _, what = (request.query_params.get("announce") or "").partition("-")
    announcement = None
    if announce in _ACTIVITY_LABELS and what == "sort":
        order = sorts[announce]
        announcement = (f"{_ACTIVITY_LABELS[announce]}, sorted by "
                        f"{order['columns'][order['key']][0]}, "
                        f"{'ascending' if order['dir'] == 'asc' else 'descending'}")
    elif announce in _ACTIVITY_LABELS and not what:
        page = pages[announce]
        announcement = (f"{_ACTIVITY_LABELS[announce]}, "
                        f"page {page['page']} of {page['pages']}")
    return templates.TemplateResponse(
        request,
        "_import_activity.html",
        _ctx(request, stats=result, human_bytes=_human_bytes, pages=pages,
             sorts=sorts, activity_url=_activity_url(pages, sorts),
             paused=paused,
             announcement=announcement, show_worker=show_worker),
    )


@router.get("/ui/downloader/stream", include_in_schema=False)
def downloader_stream(request: Request, worker: Optional[str] = None):
    """Proxy one stack's GET /stream SSE log tail to the browser. The generator
    blocks a thread for the life of the connection — acceptable for an
    admin-only debug panel with at most one or two concurrent viewers.

    Deliberately ONE worker's stream, never a merge: interleaving N stacks'
    logs by arrival time produces an ordering that is wrong in exactly the
    situations you would read it for (spec §7.2). With no ?worker= this takes
    the first, which for a single-stack deployment is the same stack it streams
    today."""
    if not _is_admin(request):
        return Response(status_code=status.HTTP_403_FORBIDDEN)
    db = request.app.state.db
    workers = fleet.resolve_workers(db, settings_catalog)
    if worker is not None:
        workers = [w for w in workers if w.name == worker]
    if not workers:
        # Saying so beats an empty stream, which reads as "this stack is
        # quiet" — the opposite of what a misnamed worker means.
        return PlainTextResponse(
            f"no such download worker: {worker}" if worker
            else "no download workers configured",
            status_code=status.HTTP_404_NOT_FOUND)
    target = workers[0]
    return StreamingResponse(
        downloader.log_stream(
            target.base_url, target.api_key,
            stack=target.name if target.registered else None),
        media_type="text/event-stream",
        headers={"X-Accel-Buffering": "no", "Cache-Control": "no-cache"},
    )


# ---------------------------------------------------------------------------
# Settings — DB-backed editable configuration (secrets stay env-only)
#
# The catalog, precedence (DB override -> env -> default) and validation
# live in settings.py; this section renders it and handles the save/reset/
# restart actions. Editable values are stored as `config.<ENV_NAME>` rows
# in the settings table — an input on the page represents exactly the DB
# override: blank means "inherit env/default", and saving a blank deletes
# the row. Sensitive keys render masked and have no input at all.
# ---------------------------------------------------------------------------

# Kept as a module alias: the redaction itself moved to settings.py.
_redact_url = settings_catalog.redact_url


def _env_file_values() -> dict:
    """Best-effort parse of a `.env` next to the app, for runs where it
    hasn't been loaded into the process environment (local dev without
    docker compose). Inside the container this file doesn't exist —
    env_file injects its values into the environment instead. Display-only:
    a file the process never loaded doesn't configure it, so these values
    never feed the registry build or the pending-restart comparison."""
    values: dict = {}
    try:
        text = (Path(__file__).parent / ".env").read_text(encoding="utf-8")
    except OSError:
        return values
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, raw = line.partition("=")
        values[key.strip()] = raw.strip().strip("'\"")
    return values


def _slugify(title: str) -> str:
    return "".join(c if c.isalnum() else "-" for c in title.lower())


def _build_sections(
    request: Request,
    *,
    errors: Optional[dict] = None,
    raw_values: Optional[dict] = None,
    saved_title: Optional[str] = None,
) -> list[dict]:
    """Resolve the whole catalog into the row dicts the settings templates
    render. `errors`/`raw_values` re-render a failed save with inline
    messages and the user's input preserved; `saved_title` flags one
    section as just-saved."""
    db = request.app.state.db
    boot_config = getattr(request.app.state, "boot_config", None) or {}
    file_vars = _env_file_values()
    errors = errors or {}
    raw_values = raw_values or {}

    sections = []
    for spec in settings_catalog.SECTIONS:
        rows = []
        for s in spec["vars"]:
            value, source = settings_catalog.resolve(db, s.name, file_vars)
            row = {
                "name": s.name,
                "desc": s.desc,
                "default": s.default_label,
                "set": value is not None,
                "source": source,
                "display": "",
                "secret_len": 0,
                "editable": s.editable,
                "restart_required": s.restart_required,
                "pending_restart": False,
                "value_type": s.value_type,
                "choices": s.choices,
                "min": s.min_value,
                "max": s.max_value,
                "error": errors.get(s.name),
                "input_value": "",
            }
            if value is not None:
                if s.kind == settings_catalog.KIND_SECRET:
                    row["secret_len"] = len(value)
                elif s.kind == settings_catalog.KIND_URL:
                    row["display"] = _redact_url(value)
                else:
                    row["display"] = value
            if s.editable:
                # The input mirrors the DB override only: prefill it with
                # the override (or the rejected submission), leave it blank
                # when the value comes from env/default — blank = inherit.
                if s.name in raw_values:
                    row["input_value"] = raw_values[s.name]
                elif source == "custom":
                    row["input_value"] = value
                if s.restart_required and s.name in boot_config:
                    row["pending_restart"] = settings_catalog.values_differ(
                        s.name,
                        settings_catalog.resolve_effective(db, s.name),
                        boot_config[s.name],
                    )
            rows.append(row)
        sections.append({
            "title": spec["title"],
            "slug": _slugify(spec["title"]),
            "required": spec.get("required", False),
            "rows": rows,
            "set_count": sum(1 for r in rows if r["set"]),
            "editable": any(r["editable"] for r in rows),
            "saved": spec["title"] == saved_title,
        })
    return sections


def _find_section(title: str) -> Optional[dict]:
    for spec in settings_catalog.SECTIONS:
        if spec["title"] == title:
            return spec
    return None


def _section_response(
    request: Request,
    title: str,
    *,
    errors: Optional[dict] = None,
    raw_values: Optional[dict] = None,
    saved: bool = False,
    section_error: Optional[str] = None,
) -> Response:
    """Render one section's swappable partial — the response of both the
    save and reset actions."""
    sections = _build_sections(
        request, errors=errors, raw_values=raw_values,
        saved_title=title if saved else None,
    )
    section = next(s for s in sections if s["title"] == title)
    return templates.TemplateResponse(
        request, "_settings_section.html",
        {"section": section, "section_error": section_error},
    )


@router.get("/ui/settings", include_in_schema=False)
def settings_page(request: Request):
    """The configuration, editable where safe. Non-sensitive values can be
    overridden here (stored in the DB, winning over the environment);
    secrets are masked server-side and stay env-only, so a raw secret
    never reaches the browser."""
    if not _require_admin(request):
        return Response(status_code=status.HTTP_403_FORBIDDEN)
    return templates.TemplateResponse(
        request, "settings.html",
        _ctx(
            request,
            nav_active="settings",
            sections=_build_sections(request),
        ),
    )


def _push_rate_floors(request: Request) -> None:
    """Re-apply the configured per-source rate floors to the live registry.

    Called after EVERY successful settings write, not only writes to the
    rate-limit section. Gating on the section title would couple this to a
    display string and stop working silently the day a section is renamed or
    a floor moves into a different one; the push is idempotent and costs a
    handful of setting reads.

    Never raises: applying a floor is not what a settings save is FOR, and a
    failure here must not lose a write that already succeeded.
    """
    sources = getattr(request.app.state, "sources", None)
    if sources is None:
        return
    try:
        sources.apply_rate_floors(resolve_rate_floors(request.app.state.db))
    except Exception:
        log.exception(
            "settings saved, but applying rate floors to the live registry "
            "failed; they will take effect on the next restart",
        )


@router.post("/ui/settings/save", include_in_schema=False)
async def settings_save(request: Request):
    """Save one section's editable fields. Every field is validated before
    anything is written, so a failed save writes nothing; a blank field
    deletes the override (revert to env/default). Returns the re-rendered
    section partial, with inline per-field errors on failure."""
    if not _require_admin(request):
        return Response(status_code=status.HTTP_403_FORBIDDEN)
    form = await request.form()
    title = form.get("section", "")
    spec = _find_section(title)
    if spec is None:
        return Response(status_code=status.HTTP_400_BAD_REQUEST)
    if not _csrf_header_ok(request):
        return _section_response(
            request, title,
            section_error="Session expired — reload and try again.",
        )

    db = request.app.state.db
    editable = [s for s in spec["vars"] if s.editable]

    errors: dict[str, str] = {}
    normalized: dict[str, Optional[str]] = {}
    raw_values: dict[str, str] = {}
    for s in editable:
        raw = str(form.get(s.name, "") or "").strip()
        raw_values[s.name] = raw
        if not raw:
            normalized[s.name] = None  # blank = drop the override
            continue
        try:
            normalized[s.name] = settings_catalog.validate(s.name, raw)
        except ValueError as exc:
            errors[s.name] = str(exc)

    if errors:
        return _section_response(
            request, title, errors=errors, raw_values=raw_values,
        )

    def _persist() -> None:
        for s in editable:
            key = settings_catalog.db_key(s.name)
            value = normalized[s.name]
            stored = db.get_setting(key)
            if value is None:
                if stored is not None:
                    db.delete_setting(key)
            elif value != stored:
                db.set_setting(key, value)

    # Off the event loop, as in player_state_save.
    await run_in_threadpool(_persist)
    _push_rate_floors(request)
    return _section_response(request, title, saved=True)


@router.post("/ui/settings/reset", include_in_schema=False)
def settings_reset(request: Request, name: str = Form(...)):
    """Drop one key's DB override, reverting it to env/default, and
    re-render the section it lives in."""
    if not _require_admin(request):
        return Response(status_code=status.HTTP_403_FORBIDDEN)
    if not _csrf_header_ok(request):
        return Response(status_code=status.HTTP_403_FORBIDDEN)
    try:
        setting = settings_catalog.get(name)
    except KeyError:
        return Response(status_code=status.HTTP_400_BAD_REQUEST)
    if not setting.editable:
        return Response(status_code=status.HTTP_400_BAD_REQUEST)
    request.app.state.db.delete_setting(settings_catalog.db_key(name))
    _push_rate_floors(request)
    title = next(
        spec["title"] for spec in settings_catalog.SECTIONS
        if any(s.name == name for s in spec["vars"])
    )
    return _section_response(request, title)


@router.post("/ui/settings/restart", include_in_schema=False)
def settings_restart(request: Request, background_tasks: BackgroundTasks):
    """Gracefully stop the server so restart-required edits take effect.
    SIGTERM to our own pid: uvicorn shuts down cleanly, tini forwards the
    signal in the container, and Docker's `restart: unless-stopped` policy
    brings it back with the new config. Outside Docker this just stops the
    process — the button's hx-confirm says so. The returned panel polls
    /health and reloads once the server is back."""
    if not _require_admin(request):
        return Response(status_code=status.HTTP_403_FORBIDDEN)
    if not _csrf_header_ok(request):
        return Response(status_code=status.HTTP_403_FORBIDDEN)

    def _terminate() -> None:
        # Brief grace so the response (and the restarting panel) lands
        # before the listener goes away.
        time.sleep(0.5)
        log.info("restart requested from the settings page; sending SIGTERM")
        os.kill(os.getpid(), signal.SIGTERM)

    background_tasks.add_task(_terminate)
    return templates.TemplateResponse(request, "_settings_restart.html", {})


@router.post("/ui/settings/test-email", include_in_schema=False)
def settings_test_email(request: Request):
    """Send one test message to the signed-in admin's own address and say
    how it went, inline. Synchronous on purpose (FastAPI runs a plain def on
    the threadpool): the point is to see the relay's answer, and mailer's
    timeout bounds the wait. Admin-only by the default-deny allowlist; the
    handler re-checks."""
    if not _require_admin(request):
        return Response(status_code=status.HTTP_403_FORBIDDEN)
    if not _csrf_header_ok(request):
        return Response(status_code=status.HTTP_403_FORBIDDEN)

    def _result(message: str, ok: bool = False) -> Response:
        return templates.TemplateResponse(
            request, "_settings_test_email.html",
            {"message": message, "ok": ok})

    cfg = mailer.load_config(request.app.state.db)
    if cfg is None:
        return _result("Mail is not configured. Set SEEKR_SMTP_HOST, "
                       "SEEKR_SMTP_FROM and SEEKR_BASE_URL in .env.")
    user = _session_user(request)
    email = (user or {}).get("email")
    if not email:
        return _result("Add an email on My account first.")
    try:
        mailer.send(cfg, email, "Seekr test email",
                    "This is a test from Seekr: your mail settings work.\n")
    except Exception as exc:                             # noqa: BLE001
        detail = str(exc)
        # smtplib never puts the password in its errors; redact anyway.
        if cfg.password:
            detail = detail.replace(cfg.password, "REDACTED")
        log.warning("test email to %s failed: %s: %s",
                    email, type(exc).__name__, detail)
        return _result(f"Failed: {type(exc).__name__}: {detail}")
    log.info("test email sent to %s", email)
    return _result(f"Sent to {email}.", ok=True)


# ---------------------------------------------------------------------------
# Users (admin-only account management)
#
# The middleware already bars downloaders from every /ui/users* path; each
# handler re-checks _is_admin as defense in depth. Plain form posts with a
# hidden CSRF field (Post/Redirect/Get) keep this page JS-light and robust;
# validation failures re-render the page with an inline message instead of
# redirecting.
# ---------------------------------------------------------------------------

_MIN_PASSWORD_LEN = webauth.MIN_PASSWORD_LEN


def _users_page(
    request: Request,
    *,
    error: Optional[str] = None,
    status_code: int = status.HTTP_200_OK,
) -> Response:
    db = request.app.state.db
    temp_days = mailer.temp_password_days(db)
    users = db.list_users()
    for u in users:
        u["temp_expired"] = webauth.temp_password_expired(u, temp_days)
    return templates.TemplateResponse(
        request,
        "users.html",
        _ctx(
            request,
            nav_active="users",
            users=users,
            roles=sorted(ROLES),
            current_user_id=request.session.get("user_id"),
            error=error,
        ),
        status_code=status_code,
    )


def _require_admin(request: Request) -> bool:
    """Defense in depth — the middleware should already have blocked a
    non-admin, but re-check before any user-table mutation."""
    return _is_admin(request)


@router.get("/ui/users", include_in_schema=False)
def users_page(request: Request):
    if not _require_admin(request):
        return Response(status_code=status.HTTP_403_FORBIDDEN)
    return _users_page(request)


# Download-log admin page. The summary rolls up the last N days and flags any
# account seen from more than this many distinct IPs — the account-sharing
# tell. The row list is capped so the page stays bounded on a busy instance.
_DOWNLOAD_LOG_WINDOW_DAYS = 30
_DOWNLOAD_LOG_SHARE_IPS = 2
_DOWNLOAD_LOG_ROWS = 500


# Rows shown per identity-log table. The tables are unbounded in
# principle -- import_drops grows with every unplaceable name -- so the
# page caps each list and reports the true total from identity_overview()
# beside it.
_IDENTITY_ROWS = 500


# ---------------------------------------------------------------------------
# The identity page. READ-ONLY, AND THAT IS THE DESIGN, NOT AN MVP.
#
# The gate refuses adds, quarantines catalogue and records contradictions, and
# until this page the only way to see any of it was sqlite3. That is the gap
# this closes: a setting that is on by default and can stop an artist being
# added had no surface at all.
#
# What it must never become is a work queue. m027 and m028 both say so in their
# own migrations -- no status, no dismissed_at, no assignee -- because the
# moment a finding grows an actionable column it has become the review list
# R18 forbids, by accretion rather than by decision. So this route renders
# counts and rows and offers no verb: nothing here dismisses, retries, adds
# anyway, or proposes a merge.
#
# The one link out is `held_by_artist_id` -> that artist's page, which is
# navigation to a row that exists, not a suggested action on it. Deliberately
# NOT a pre-filled link into /ui/merge-split-artists: C153 ruled the automatic
# merge unbuilt, and pre-filling the remedy is acting on the finding. The merge
# page takes ids the operator types, and that is the whole of what keeps it
# honest.
# ---------------------------------------------------------------------------


@router.get("/ui/identity", include_in_schema=False)
def identity_page(request: Request):
    """What the identity gate refused, disputed, quarantined and dropped.

    Every list is capped; `overview` carries the true totals, so a library
    past the cap is told the table is truncated rather than shown a short
    list that reads as a complete one.
    """
    if not _require_admin(request):
        return Response(status_code=status.HTTP_403_FORBIDDEN)
    db = request.app.state.db
    return templates.TemplateResponse(
        request,
        "identity.html",
        _ctx(
            request,
            nav_active="identity",
            overview=db.identity_overview(),
            drops=db.import_drop_summary(limit=_IDENTITY_ROWS),
            disputes=db.anchor_dispute_summary(limit=_IDENTITY_ROWS),
            collisions=db.proved_collision_summary(limit=_IDENTITY_ROWS),
            quarantined=db.quarantined_provenance_summary(
                limit=_IDENTITY_ROWS),
            row_cap=_IDENTITY_ROWS,
            gate_on=bool(settings_catalog.resolve_typed(
                db, "SEEKR_PROVE_IDENTITY")),
        ),
    )


@router.get("/ui/download-log", include_in_schema=False)
def download_log_page(request: Request):
    if not _require_admin(request):
        return Response(status_code=status.HTTP_403_FORBIDDEN)
    db = request.app.state.db
    since = (
        datetime.now(timezone.utc) - timedelta(days=_DOWNLOAD_LOG_WINDOW_DAYS)
    ).isoformat()
    return templates.TemplateResponse(
        request,
        "download_log.html",
        _ctx(
            request,
            nav_active="download-log",
            rows=db.list_download_log(limit=_DOWNLOAD_LOG_ROWS, since=since),
            summary=db.download_log_ip_summary(since=since),
            window_days=_DOWNLOAD_LOG_WINDOW_DAYS,
            share_threshold=_DOWNLOAD_LOG_SHARE_IPS,
            row_cap=_DOWNLOAD_LOG_ROWS,
            human_bytes=_human_bytes,
        ),
    )


@router.post("/ui/users/create", include_in_schema=False)
def users_create(
    request: Request,
    csrf: str = Form(""),
    username: str = Form(""),
    name: str = Form(""),
    password: str = Form(""),
    role: str = Form(""),
    email: str = Form(""),
):
    if not _require_admin(request):
        return Response(status_code=status.HTTP_403_FORBIDDEN)
    if not _csrf_value_ok(request, csrf):
        return Response(status_code=status.HTTP_403_FORBIDDEN)
    db = request.app.state.db
    username = username.strip()
    name = name.strip()
    email_n = webauth.normalize_email(email)
    _BAD = status.HTTP_400_BAD_REQUEST
    if email_n is not None and not webauth.valid_email(email_n):
        return _users_page(request, error="Enter a valid email address.",
                           status_code=_BAD)
    if not username:
        return _users_page(request, error="Username is required.", status_code=_BAD)
    if not webauth.valid_username(username):
        return _users_page(request, error=webauth.USERNAME_RULE, status_code=_BAD)
    if not webauth.valid_name(name):
        return _users_page(request, error=webauth.NAME_RULE, status_code=_BAD)
    if role not in ROLES:
        return _users_page(request, error="Pick a valid role.", status_code=_BAD)
    if len(password) < _MIN_PASSWORD_LEN:
        return _users_page(
            request,
            error=f"Password must be at least {_MIN_PASSWORD_LEN} characters.",
            status_code=_BAD,
        )
    # No look-before-insert: the UNIQUE COLLATE NOCASE constraint is the
    # arbiter, so two concurrent creates can't slip past a pre-check.
    try:
        # The admin chose this password, so it is temporary: the new account
        # must pick its own at first sign-in.
        db.create_user(username, webauth.hash_password(password), role, name,
                       email=email_n, temporary=True)
    except sqlite3.IntegrityError:
        # Either UNIQUE can trip: the username or the (case-insensitive) email.
        if email_n is not None and db.get_user_by_username(username) is None:
            return _users_page(
                request, error="That email is already used by another account.",
                status_code=_BAD)
        return _users_page(
            request, error=f"User “{username}” already exists.", status_code=_BAD
        )
    return RedirectResponse("/ui/users", status_code=_SEE_OTHER)


@router.post("/ui/users/{user_id}/email", include_in_schema=False)
def users_set_email(
    request: Request,
    user_id: int,
    csrf: str = Form(""),
    email: str = Form(""),
):
    if not _require_admin(request):
        return Response(status_code=status.HTTP_403_FORBIDDEN)
    if not _csrf_value_ok(request, csrf):
        return Response(status_code=status.HTTP_403_FORBIDDEN)
    db = request.app.state.db
    target = db.get_user(user_id)
    if target is None:
        return _users_page(
            request, error="No such user.", status_code=status.HTTP_404_NOT_FOUND
        )
    new_email = webauth.normalize_email(email)
    if new_email is not None and not webauth.valid_email(new_email):
        return _users_page(
            request, error="Enter a valid email address.",
            status_code=status.HTTP_400_BAD_REQUEST,
        )
    try:
        db.update_user_email(user_id, new_email)
    except sqlite3.IntegrityError:
        return _users_page(
            request, error="That email is already used by another account.",
            status_code=status.HTTP_400_BAD_REQUEST,
        )
    _notify_email_change(db, target, new_email)
    return RedirectResponse("/ui/users", status_code=_SEE_OTHER)


@router.post("/ui/users/{user_id}/username", include_in_schema=False)
def users_set_username(
    request: Request,
    user_id: int,
    csrf: str = Form(""),
    username: str = Form(""),
):
    if not _require_admin(request):
        return Response(status_code=status.HTTP_403_FORBIDDEN)
    if not _csrf_value_ok(request, csrf):
        return Response(status_code=status.HTTP_403_FORBIDDEN)
    db = request.app.state.db
    if db.get_user(user_id) is None:
        return _users_page(
            request, error="No such user.", status_code=status.HTTP_404_NOT_FOUND
        )
    username = username.strip()
    if not webauth.valid_username(username):
        return _users_page(
            request, error=webauth.USERNAME_RULE,
            status_code=status.HTTP_400_BAD_REQUEST,
        )
    # The username never lives in the session (auth keys off user_id + the
    # password fingerprint), so a rename — even of your own account — leaves
    # every live session valid. The UNIQUE COLLATE NOCASE constraint is the
    # arbiter of collisions, so no look-before-update race.
    try:
        db.update_user_username(user_id, username)
    except sqlite3.IntegrityError:
        return _users_page(
            request,
            error=f"User “{username}” already exists.",
            status_code=status.HTTP_400_BAD_REQUEST,
        )
    return RedirectResponse("/ui/users", status_code=_SEE_OTHER)


@router.post("/ui/users/{user_id}/password", include_in_schema=False)
def users_set_password(
    request: Request,
    user_id: int,
    csrf: str = Form(""),
    password: str = Form(""),
):
    if not _require_admin(request):
        return Response(status_code=status.HTTP_403_FORBIDDEN)
    if not _csrf_value_ok(request, csrf):
        return Response(status_code=status.HTTP_403_FORBIDDEN)
    db = request.app.state.db
    target = db.get_user(user_id)
    if target is None:
        return _users_page(
            request, error="No such user.", status_code=status.HTTP_404_NOT_FOUND
        )
    if len(password) < _MIN_PASSWORD_LEN:
        return _users_page(
            request,
            error=f"Password must be at least {_MIN_PASSWORD_LEN} characters.",
            status_code=status.HTTP_400_BAD_REQUEST,
        )
    new_hash = webauth.hash_password(password)
    if user_id == request.session.get("user_id"):
        # Your own row: you chose it, so it isn't temporary. Keeps this
        # session signed in and sends the changed notice.
        db.update_user_password(user_id, new_hash, temporary=False)
        _after_password_change(request, target, new_hash)
    else:
        # Someone else's: a temporary password they must replace at their
        # next sign-in. Their live sessions die on the fingerprint check.
        db.update_user_password(user_id, new_hash, temporary=True)
    return RedirectResponse("/ui/users", status_code=_SEE_OTHER)


@router.post("/ui/users/{user_id}/role", include_in_schema=False)
def users_set_role(
    request: Request,
    user_id: int,
    csrf: str = Form(""),
    role: str = Form(""),
):
    if not _require_admin(request):
        return Response(status_code=status.HTTP_403_FORBIDDEN)
    if not _csrf_value_ok(request, csrf):
        return Response(status_code=status.HTTP_403_FORBIDDEN)
    db = request.app.state.db
    user = db.get_user(user_id)
    if user is None:
        return _users_page(
            request, error="No such user.", status_code=status.HTTP_404_NOT_FOUND
        )
    if role not in ROLES:
        return _users_page(
            request, error="Pick a valid role.",
            status_code=status.HTTP_400_BAD_REQUEST,
        )
    # Never demote the last admin who can still sign in — it would lock everyone
    # out of admin. db enforces it inside the write, atomically.
    try:
        db.update_user_role(user_id, role)
    except LastAdminError:
        return _users_page(
            request,
            error="Can't change the role of the only admin.",
            status_code=status.HTTP_400_BAD_REQUEST,
        )
    return RedirectResponse("/ui/users", status_code=_SEE_OTHER)


@router.post("/ui/users/{user_id}/name", include_in_schema=False)
def users_set_name(
    request: Request,
    user_id: int,
    csrf: str = Form(""),
    name: str = Form(""),
):
    if not _require_admin(request):
        return Response(status_code=status.HTTP_403_FORBIDDEN)
    if not _csrf_value_ok(request, csrf):
        return Response(status_code=status.HTTP_403_FORBIDDEN)
    db = request.app.state.db
    if db.get_user(user_id) is None:
        return _users_page(
            request, error="No such user.", status_code=status.HTTP_404_NOT_FOUND
        )
    name = name.strip()
    if not webauth.valid_name(name):
        return _users_page(
            request, error=webauth.NAME_RULE,
            status_code=status.HTTP_400_BAD_REQUEST,
        )
    db.update_user_name(user_id, name)
    if user_id == request.session.get("user_id"):
        # Keep your own live session in sync with the rename rather than
        # waiting for the next sign-in.
        request.session["name"] = name
    return RedirectResponse("/ui/users", status_code=_SEE_OTHER)


@router.post("/ui/users/{user_id}/delete", include_in_schema=False)
def users_delete(request: Request, user_id: int, csrf: str = Form("")):
    if not _require_admin(request):
        return Response(status_code=status.HTTP_403_FORBIDDEN)
    if not _csrf_value_ok(request, csrf):
        return Response(status_code=status.HTTP_403_FORBIDDEN)
    db = request.app.state.db
    user = db.get_user(user_id)
    if user is None:
        return RedirectResponse("/ui/users", status_code=_SEE_OTHER)
    if user_id == request.session.get("user_id"):
        return _users_page(
            request,
            error="You can't delete the account you're signed in as.",
            status_code=status.HTTP_400_BAD_REQUEST,
        )
    try:
        db.delete_user(user_id)
    except LastAdminError:
        return _users_page(
            request,
            error="Can't delete the only admin.",
            status_code=status.HTTP_400_BAD_REQUEST,
        )
    return RedirectResponse("/ui/users", status_code=_SEE_OTHER)


@router.post("/ui/users/{user_id}/disabled", include_in_schema=False)
def users_set_disabled(
    request: Request,
    user_id: int,
    csrf: str = Form(""),
    disabled: str = Form(""),
):
    if not _require_admin(request):
        return Response(status_code=status.HTTP_403_FORBIDDEN)
    if not _csrf_value_ok(request, csrf):
        return Response(status_code=status.HTTP_403_FORBIDDEN)
    db = request.app.state.db
    user = db.get_user(user_id)
    if user is None:
        return _users_page(
            request, error="No such user.", status_code=status.HTTP_404_NOT_FOUND
        )
    want_disabled = disabled == "1"
    # Never suspend the last admin who can still sign in — it would leave no one
    # able to administer the instance. db enforces it inside the write.
    try:
        db.set_user_disabled(user_id, want_disabled)
    except LastAdminError:
        return _users_page(
            request,
            error="Can't disable the only admin.",
            status_code=status.HTTP_400_BAD_REQUEST,
        )
    return RedirectResponse("/ui/users", status_code=_SEE_OTHER)


# ---------------------------------------------------------------------------
# Collection scan
#
# The runner lives in collectionscan.py; main.py's POST /scan is the other
# surface onto it. They are PARALLEL consumers, not layers, which is the
# structural fact behind the `offset` gap where a knob existed on one surface
# and not the other for as long as it did -- so
# tests/test_import_surface_contract.py holds the two level.
# ---------------------------------------------------------------------------

def _new_scan_panel(run) -> _ImportPanel:
    """Build the scan panel over `run`.

    A factory for the same reason _new_fill_panel is one: the tests rebuild
    this panel per test over a PRIVATE ScanRun, so that one test's run is
    not the next one's "already running" on a runner main.py shares. Every
    argument but `run` has to match the shipped panel, and a hand-rebuilt
    copy is where that quietly stops being true.
    """
    return _ImportPanel(
        "_scan_status.html", run=run,
        # Word for word what main.py's POST /scan already stores for the
        # same failure of the same runner. Two doors onto one scan reported
        # it two ways -- this one as "Import failed", for a job that imports
        # nothing, which sent whoever pressed "Scan collection" looking for
        # an import that never ran.
        fail_message="Scan failed — check the server logs.")


#: Shares its lock and state with main.py's POST /scan, through
#: collectionscan.SCAN_RUN. See _ImportPanel's `run` argument.
_scan_panel = _new_scan_panel(collectionscan.SCAN_RUN)


@router.get("/ui/scan", include_in_schema=False)
def scan_page(request: Request):
    """The scan page. Admin-only: one run rewrites ownership library-wide."""
    if not _require_admin(request):
        return Response(status_code=status.HTTP_403_FORBIDDEN)
    db = request.app.state.db
    backend = storage.get_storage(db)
    return templates.TemplateResponse(
        request,
        "scan.html",
        _ctx(
            request,
            nav_active="scan",
            monitor_modes=_MONITOR_MODES,
            max_workers=collectionscan.MAX_SCAN_WORKERS,
            collection_mode=settings_catalog.resolve_typed(
                db, "SEEKR_COLLECTION_MODE"),
            # A remote agent that is down means a scan would abort before
            # changing anything. Saying so on the form beats saying it in a
            # failed run's error box.
            collection_available=bool(backend and backend.available()),
        ),
    )


@router.post("/ui/scan", include_in_schema=False)
def scan_start(
    request: Request,
    background_tasks: BackgroundTasks,
    dry_run: str = Form(""),
    incremental: str = Form(""),
    add_artists: str = Form(""),
    tag_first: str = Form(""),
    album_id_tier: str = Form(""),
    diagnose: str = Form(""),
    monitor_mode: str = Form("all"),
    workers: int = Form(1),
    csrf: str = Form(""),
):
    """Start a scan in the background and return the polling panel."""
    if not _require_admin(request):
        return Response(status_code=status.HTTP_403_FORBIDDEN)
    if not _csrf_value_ok(request, csrf):
        return _scan_panel.error_response(
            request, "Session expired — reload and try again.",
        )

    def _checked(value: str) -> bool:
        # An unchecked checkbox is not posted at all; a checked one sends "on".
        return value.strip().lower() in ("on", "true", "1", "yes")

    if monitor_mode not in _MONITOR_MODES:
        monitor_mode = "all"
    workers = max(1, min(workers, collectionscan.MAX_SCAN_WORKERS))

    db = request.app.state.db
    sources = request.app.state.sources
    backend = storage.get_storage(db)
    # Captured now: the job outlives the request it was started from.
    app_state = request.app.state

    return _scan_panel.start(
        background_tasks, request, {},
        job=lambda progress: collectionscan.run_scan(
            sources, db, backend,
            dry_run=_checked(dry_run),
            incremental=_checked(incremental),
            add_artists=_checked(add_artists),
            monitor_mode=monitor_mode,
            workers=workers,
            diagnose=_checked(diagnose),
            tag_first=_checked(tag_first),
            album_id_tier=_checked(album_id_tier),
            progress=progress,
            should_stop=_scan_panel.should_stop,
            merge_guard=lambda: artist_rewrite_guard(app_state),
        ),
        fail_log="collection scan failed",
        # ScanAborted means nothing was scanned and nothing was written, so the
        # operator's next move is the collection host, not the library. A
        # generic "check the server logs" sends them the wrong way.
        friendly_error=lambda exc: (
            "The collection could not be read, so nothing was scanned and "
            "nothing was changed. Check the collection agent or the music "
            "mount."
            if isinstance(exc, collectionscan.ScanAborted) else None
        ),
    )


@router.post("/ui/scan/cancel", include_in_schema=False)
def scan_cancel(request: Request, csrf: str = Form("")):
    """Ask the running scan to stop at the next artist folder.

    Answers with the panel either way: a cancel that arrives just as the run
    finishes is not an error, and re-rendering the panel is what tells the
    operator which of the two happened.
    """
    if not _require_admin(request):
        return Response(status_code=status.HTTP_403_FORBIDDEN)
    if not _csrf_value_ok(request, csrf):
        return _scan_panel.error_response(
            request, "Session expired — reload and try again.",
        )
    _scan_panel.request_cancel()
    return _scan_panel.poll_response(request, 0)


@router.get("/ui/partials/scan-status", include_in_schema=False)
def partial_scan_status(request: Request, poll: int = 0, seen: int = -1):
    # The same guard /ui/scan and /ui/scan/cancel carry. No scan path is in
    # any role allowlist, so the middleware already denies every non-admin
    # session -- but this was the one scan route relying on that alone, and
    # the panel it renders names collection paths and per-folder failures.
    if not _require_admin(request):
        return Response(status_code=status.HTTP_403_FORBIDDEN)
    return _scan_panel.poll_response(request, poll, seen)
