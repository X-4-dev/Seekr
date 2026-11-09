"""webauth.py - pure auth-decision helpers for the HTTP middleware.

Kept dependency-free (stdlib only) so the request-gating matrix can be
unit tested without constructing the FastAPI app, matching the project's
stdlib-unittest, no-network test convention. main._auth_middleware is a
thin shell that maps the outcome here onto a Starlette response.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import os
import re
import secrets
import threading
import time
from collections import deque
from datetime import datetime, timedelta, timezone
from typing import Literal

# Paths reachable without any authentication. /health stays open for
# orchestrator probes; /login must be reachable to establish a session;
# /favicon.ico is requested by browsers before login.
PUBLIC_PATHS = frozenset({
    "/health", "/login", "/favicon.ico", "/forgot-password", "/reset-password",
})
PUBLIC_PREFIXES = ("/static/",)

Outcome = Literal["allow", "login", "deny"]

# Permission groups, stored verbatim in users.role. ADMIN keeps the pre-roles
# full access; USER browses everything and marks things wanted; DOWNLOADER is
# the restricted owned-albums + downloads view.
ROLE_ADMIN = "admin"
ROLE_DOWNLOADER = "downloader"
ROLE_USER = "user"
ROLES = frozenset({ROLE_ADMIN, ROLE_DOWNLOADER, ROLE_USER})

# Roles that may hold a session on the PUBLIC listener (SEEKR_PUBLIC_PORT, the
# port the internet-facing proxy forwards to). Everyone else signs in over the
# private (tailnet) listener only. A session of any other role is refused there
# on every request, not just at login, so a cookie minted on the tailnet can't
# be replayed through the public edge.
PUBLIC_LISTENER_ROLES = frozenset({ROLE_DOWNLOADER})

# Minimum length enforced when an account password is set, in both the web UI
# (web.py) and the JSON API / CLI (main.py). Kept here so the two layers can't
# drift apart.
MIN_PASSWORD_LEN = 8

# Account names end up rendered into admin-facing markup and JS confirm()
# strings, so keep the alphabet bounded: 1-64 characters, starting with a
# letter or digit, then letters/digits and the punctuation an email address
# needs (dot, dash, underscore, percent, plus, ampersand, at). This lets an
# email address double as a login handle. None of these characters are unsafe
# in an HTML-escaped context, so the render paths that already autoescape
# (Jinja `|e`, JSON serialisation) keep them harmless. Enforced by both the
# web UI (web.py) and the JSON API (main.py).
USERNAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._%+&@-]{0,63}")
USERNAME_RULE = (
    "Usernames are 1-64 characters: letters, digits, and any of . _ - % + & @ "
    "(so an email address works), starting with a letter or digit."
)


def valid_username(username: str) -> bool:
    return USERNAME_RE.fullmatch(username) is not None


# Human-friendly display name shown in the header, the users table and the JSON
# API. Free-form (unlike the login handle) but bounded and free of control
# characters, since it ends up rendered into admin-facing markup. Enforced by
# both the web UI (web.py) and the JSON API (main.py).
NAME_MAX_LEN = 64
NAME_RULE = f"Name is required and at most {NAME_MAX_LEN} characters."


def valid_name(name: str) -> bool:
    name = name.strip()
    if not name or len(name) > NAME_MAX_LEN:
        return False
    return all(ch == " " or ch.isprintable() for ch in name)


# ---------------------------------------------------------------------------
# Password hashing (stdlib only — no external dependency)
#
# Hashes are stored as one self-describing string so the work factor lives
# with each hash and can be raised later without a schema change:
#     pbkdf2_sha256$<iterations>$<salt_hex>$<hash_hex>
# ---------------------------------------------------------------------------

_PBKDF2_ALGO = "pbkdf2_sha256"
_PBKDF2_ITERATIONS = 600_000  # OWASP 2023 floor for PBKDF2-HMAC-SHA256
_SALT_BYTES = 16

#: The work factor `hash_password` actually applies. A separate name from the
#: constant above so the test suite can lower it: 600k iterations is ~0.8s per
#: hash, and a route fixture that creates two users and then logs in pays that
#: three times PER TEST -- measured at ~200s, a fifth of the whole suite. Only
#: tests/conftest.py rewrites this; production always runs at
#: `_PBKDF2_ITERATIONS`, and that floor is asserted independently of it.
_hash_iterations = _PBKDF2_ITERATIONS


def hash_password(password: str, *, iterations: int | None = None) -> str:
    """Return a self-describing PBKDF2 hash string for `password`."""
    if iterations is None:
        iterations = _hash_iterations
    salt = secrets.token_bytes(_SALT_BYTES)
    digest = hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), salt, iterations
    )
    return f"{_PBKDF2_ALGO}${iterations}${salt.hex()}${digest.hex()}"


def verify_password(password: str, stored: str) -> bool:
    """Constant-time check of `password` against a stored hash string.
    Returns False (rather than raising) for any malformed/unknown hash."""
    try:
        algo, iter_str, salt_hex, hash_hex = stored.split("$")
        if algo != _PBKDF2_ALGO:
            return False
        iterations = int(iter_str)
        salt = bytes.fromhex(salt_hex)
        expected = bytes.fromhex(hash_hex)
    except (ValueError, AttributeError):
        return False
    digest = hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), salt, iterations
    )
    return hmac.compare_digest(digest, expected)


def _throttle_key(username: str) -> str:
    """The per-username throttle bucket for a login attempt.

    users.username is COLLATE NOCASE, so 'admin', 'Admin' and 'ADMIN' all
    sign in to one account. Keyed as typed, each spelling had its own
    per_user allowance, and case variants lifted one account's guess budget
    from per_user to the global cap. casefold() folds at least as much as
    NOCASE, so every spelling of an account shares one bucket.
    """
    return username.casefold()


class LoginThrottle:
    """Sliding-window throttle for failed logins. In-memory and per-process,
    matching the single-worker deployment model.

    Two windows, both over the last `window` seconds:

      - per username: after `per_user` failures, that username can't be
        tried again until its oldest failure ages out — bounds online
        guessing of any one account.
      - global: after `global_max` failures across ALL usernames, every
        login is rejected until the window drains. This bounds the CPU an
        anonymous attacker can burn by spraying random usernames — each
        unthrottled failure costs a full PBKDF2 verification. The flip
        side (a sustained spray locks the login form for everyone) is
        accepted: existing sessions keep working, and IP-level banning
        belongs to the edge proxy (see the Caddyfile's CrowdSec notes) —
        the app can't trust client IPs behind a reverse proxy.

    Failures are recorded only for attempts that were allowed through, so
    the structures hold at most their thresholds' worth of timestamps per
    window — memory stays bounded however hard /login is hammered.
    """

    def __init__(
        self,
        *,
        per_user: int = 5,
        global_max: int = 50,
        window: float = 300.0,
        clock=time.monotonic,
    ) -> None:
        self._per_user = per_user
        self._global_max = global_max
        self._window = window
        self._clock = clock
        self._lock = threading.Lock()
        self._user_failures: dict[str, deque[float]] = {}
        self._global_failures: deque[float] = deque()

    def _prune(self, now: float) -> None:
        cutoff = now - self._window
        while self._global_failures and self._global_failures[0] <= cutoff:
            self._global_failures.popleft()
        stale = []
        for name, times in self._user_failures.items():
            while times and times[0] <= cutoff:
                times.popleft()
            if not times:
                stale.append(name)
        for name in stale:
            del self._user_failures[name]

    def retry_after(self, username: str) -> int:
        """Whole seconds until `username` may attempt a login; 0 = allowed
        now. Call this before any password verification so throttled
        attempts cost nothing."""
        now = self._clock()
        with self._lock:
            self._prune(now)
            unblock = 0.0
            times = self._user_failures.get(_throttle_key(username))
            if times is not None and len(times) >= self._per_user:
                unblock = times[0] + self._window
            if len(self._global_failures) >= self._global_max:
                unblock = max(unblock, self._global_failures[0] + self._window)
            if unblock <= now:
                return 0
            return int(unblock - now) + 1

    def record_failure(self, username: str) -> None:
        now = self._clock()
        with self._lock:
            self._prune(now)
            self._user_failures.setdefault(
                _throttle_key(username), deque()).append(now)
            self._global_failures.append(now)

    def record_success(self, username: str) -> None:
        """A correct password clears that username's failure history. The
        global window is left alone — one success doesn't unwind evidence
        of a spray in progress."""
        with self._lock:
            self._user_failures.pop(_throttle_key(username), None)


EMAIL_MAX_LEN = 254
# Whitespace and controls, plus the address-list syntax a To header parses:
# "a,b@x.com" is stored as one address but mailed as two recipients (a bare
# local "a" at the relay, and b@x.com), and <> / ; let a display form or a
# group ride in. None of these belong in a plain addr-spec.
_EMAIL_BAD_CHARS = re.compile(r"[\s\x00-\x1f\x7f,;<>]")


def normalize_email(s: str) -> str | None:
    """Strip an email; None when blank. Case is kept (stored as typed,
    compared case-insensitively elsewhere)."""
    s = (s or "").strip()
    return s or None


def valid_email(s: str) -> bool:
    """Deliberately loose shape check on an already-normalised address."""
    if not s or len(s) > EMAIL_MAX_LEN or _EMAIL_BAD_CHARS.search(s):
        return False
    if s.count("@") != 1:
        return False
    local, domain = s.split("@")
    if not local or not domain:
        return False
    return "." in domain and not domain.startswith(".") and not domain.endswith(".")


def temp_password_expired(user: dict, days: int, now: datetime | None = None) -> bool:
    """True iff the user still holds a temporary password older than `days`.
    A NULL (or unparseable) timestamp counts as not expired."""
    if not user.get("must_change_password"):
        return False
    raw = user.get("temp_password_set_at")
    if not raw:
        return False
    try:
        set_at = datetime.fromisoformat(raw)
    except (TypeError, ValueError):
        return False
    if set_at.tzinfo is None:
        set_at = set_at.replace(tzinfo=timezone.utc)
    now = now or datetime.now(timezone.utc)
    return now - set_at > timedelta(days=days)


def hash_reset_token(raw: str) -> str:
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


_TOKEN_IN_QUERY = re.compile(r"([?&]token=)[^&\s\"]+")


def redact_tokens(text: str) -> str:
    """`token=<value>` in a URL query becomes `token=REDACTED`."""
    return _TOKEN_IN_QUERY.sub(r"\1REDACTED", text)


class TokenRedactingFilter(logging.Filter):
    """Scrubs reset tokens from access-log records. uvicorn logs the path
    with its query string as one of the record's args, so a reset-link GET
    (which never spends the token) would otherwise leave a live token in the
    container log for its whole lifetime. Rewrites string args, or the
    message itself when there are none; never drops a record."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.args, tuple) and record.args:
            record.args = tuple(
                redact_tokens(a) if isinstance(a, str) else a
                for a in record.args)
        elif isinstance(record.msg, str) and not record.args:
            record.msg = redact_tokens(record.msg)
        return True


MUST_CHANGE_PATH = "/ui/account/set-password"


def must_change_allows(method: str, path: str) -> bool:
    """What a session flagged must-change-password may still reach."""
    method = method.upper()
    if path == MUST_CHANGE_PATH and method in ("GET", "POST"):
        return True
    if method == "POST" and path == "/logout":
        return True
    return is_public(path) or path.startswith("/static/")


class ResetRequestLimiter:
    """Global sliding-window cap on forgot-password requests (in-memory,
    per-process). Only allowed calls are recorded, so memory stays bounded."""

    def __init__(self, *, global_max: int = 30, window: float = 900.0,
                 clock=time.monotonic) -> None:
        self._global_max = global_max
        self._window = window
        self._clock = clock
        self._lock = threading.Lock()
        self._times: deque[float] = deque()

    def allow(self) -> bool:
        now = self._clock()
        with self._lock:
            cutoff = now - self._window
            while self._times and self._times[0] <= cutoff:
                self._times.popleft()
            if len(self._times) >= self._global_max:
                return False
            self._times.append(now)
            return True


def hash_fingerprint(stored: str) -> str:
    """Short fingerprint of a stored password hash. Saved into the session at
    login and re-checked by the middleware on every request, so resetting a
    password revokes that user's existing sessions on their next request.
    The session cookie is signed but client-readable, so this exposes only a
    truncated SHA-256 of the (already salted and stretched) hash string —
    useless for recovering the password."""
    return hashlib.sha256(stored.encode("utf-8")).hexdigest()[:16]


# ---------------------------------------------------------------------------
# Downloader authorization
#
# Default-deny allowlist: a downloader may reach ONLY the entries below;
# every other path (all the admin pages and every mutating POST) is denied.
# Patterns use {id} as a placeholder for a numeric path segment. Public paths
# (/health, /login, /static, /favicon.ico) are handled separately by
# is_public and need no entry here.
# ---------------------------------------------------------------------------

_ID = r"[0-9]+"


def _compile(method: str, pattern: str) -> tuple[str, re.Pattern[str]]:
    regex = re.compile("^" + pattern.replace("{id}", _ID) + "$")
    return method, regex


# (HTTP method, path pattern) pairs a downloader is allowed to call: the
# Library, artist pages (owned albums only — enforced in web.py), and the
# download/artwork endpoints.
_DOWNLOADER_ALLOW = [
    _compile("GET", r"/ui"),                          # Library
    _compile("GET", r"/ui/partials/artists"),         # Library pagination/search
    _compile("GET", r"/ui/genres"),                   # Browse-by-genre subpage
    # base.html renders the topbar search box for every role that has a nav,
    # but this fragment was in neither non-admin allowlist — so the box was
    # on screen and 403'd for downloader and user. It exposes album and
    # artist names both roles already reach through the Library, and it now
    # also carries playable tracks, which they can already stream.
    _compile("GET", r"/ui/partials/search"),          # Topbar search fragment
    _compile("GET", r"/ui/artists/{id}"),             # Artist page
    _compile("GET", r"/ui/artists/{id}/albums"),      # Album table fragment
    _compile("GET", r"/ui/artists/{id}/related"),     # Related-artists (owned) fragment
    _compile("GET", r"/ui/albums/{id}/tracks"),       # Track listing / audition
    _compile("GET", r"/ui/albums/{id}/stream"),       # Audition audio stream
    # One entry for every player seed (album/artist/genre/similar/random),
    # which is why they share a route. A downloader can already stream and
    # download every owned album, so seeding a queue grants nothing new.
    _compile("GET", r"/ui/player/queue"),             # Player: seed a queue
    # The player's per-user queue (spec 2026-09-24 §4). Keyed on the
    # session's own user_id, so a role reaches only its own row; it holds
    # nothing the role cannot already stream. Every role that plays must be
    # able to SAVE, or the player 403s for exactly the users an admin never
    # tests as.
    _compile("GET", r"/ui/player/state"),             # Player: load queue
    _compile("POST", r"/ui/player/state"),            # Player: save queue
    _compile("POST", r"/ui/player/position"),         # Player: position heartbeat
    _compile("GET", r"/ui/albums/{id}/download"),     # Per-album ZIP
    _compile("GET", r"/ui/albums/{id}/download/preview"),   # Per-album size modal
    _compile("GET", r"/ui/albums/{id}/download/track/preview"),  # Per-track size modal
    _compile("GET", r"/ui/albums/{id}/download/file"),      # Per-album loose file (unzipped)
    _compile("GET", r"/ui/artists/{id}/download"),    # Discography ZIP
    _compile("GET", r"/ui/artists/{id}/download/preview"),  # Discography size modal
    _compile("GET", r"/ui/artists/{id}/download/file"),     # Discography loose file (unzipped)
    _compile("GET", r"/ui/art/artist/{id}/[a-z]+"),   # Artist artwork
    _compile("GET", r"/ui/art/album/{id}"),           # Album artwork
    _compile("POST", r"/logout"),                     # Sign out
    # My account: every signed-in role manages its own email and password.
    _compile("GET", r"/ui/account"),
    _compile("POST", r"/ui/account/email"),
    _compile("POST", r"/ui/account/password"),
    _compile("GET", r"/ui/account/set-password"),     # Forced password change
    _compile("POST", r"/ui/account/set-password"),
]

# The "user" group is a superset of the downloader: it additionally sees all
# albums (owned + missing), can mark albums/artists wanted, and may use the
# Add, Last.fm, Wanted, Imports, and Fill discographies pages. It still can NOT
# own, un-want from the artist page, change monitoring, sync, or reach
# Settings/Users — those paths are simply absent from the allowlist
# (default-deny).
_USER_EXTRA_ALLOW = [
    _compile("POST", r"/ui/artists/{id}/wanted"),     # Want all missing
    # Shown to this group beside "Want all missing" (a subset of it), but
    # missing here, so every click 403'd. Found by tests/test_role_partials.py.
    _compile("POST", r"/ui/artists/{id}/wanted-popular"),  # Want popular
    _compile("POST", r"/ui/albums/{id}/wanted"),      # Mark an album wanted
    _compile("GET", r"/ui/add"),                      # Add page
    _compile("GET", r"/ui/partials/artist-search"),   # Add: artist search
    _compile("POST", r"/ui/add"),                     # Add: submit
    # The importers' "several artists share this name" rows. Their route
    # already admits this group (_is_member); the allowlist did not, so Add
    # and Hide 403'd. Adding one candidate by MusicBrainz id is no more than
    # POST /ui/add above. The status poll must come with it: without it,
    # every Add would be followed by a 403 every 2 s.
    _compile("POST", r"/ui/imports/add-candidate"),   # One-click add
    _compile("POST", r"/ui/imports/dismiss-candidate"),  # ...Hide the row
    _compile("GET", r"/ui/partials/ambiguous-add-status"),  # ...its poll
    _compile("GET", r"/ui/partials/add-status"),      # Add: status poll
    _compile("GET", r"/ui/lastfm"),                   # Last.fm page
    _compile("POST", r"/ui/lastfm"),                  # Last.fm: submit
    _compile("GET", r"/ui/partials/lastfm-status"),   # Last.fm: status poll
    _compile("GET", r"/ui/lastfm-similar"),           # Similar-artists page
    _compile("POST", r"/ui/lastfm-similar"),          # Similar-artists: submit
    _compile("GET", r"/ui/partials/lastfm-similar-status"),  # Similar: status poll
    _compile("POST", r"/ui/listenbrainz-library"),    # Similar: seed-from-library submit
    _compile("GET", r"/ui/partials/listenbrainz-library-status"),  # ...status poll
    _compile("GET", r"/ui/listenbrainz"),             # ListenBrainz discovery page
    _compile("POST", r"/ui/listenbrainz-chart"),      # ListenBrainz top-artists submit
    _compile("GET", r"/ui/partials/listenbrainz-chart-status"),  # ...status poll
    _compile("POST", r"/ui/listenbrainz-releases-chart"),  # ListenBrainz top-albums submit
    _compile("GET", r"/ui/partials/listenbrainz-releases-chart-status"),  # ...status poll
    _compile("POST", r"/ui/listenbrainz-fresh"),      # ListenBrainz fresh-releases submit
    _compile("GET", r"/ui/partials/listenbrainz-fresh-status"),  # ...status poll
    _compile("GET", r"/ui/spotify"),                  # Spotify playlist page
    _compile("POST", r"/ui/spotify"),                 # Spotify: submit
    _compile("GET", r"/ui/partials/spotify-status"),  # Spotify: status poll
    # Library attention strip. Deliberately a user-tier route, not a
    # downloader one: it reports queue and maintenance faults and links to the
    # pages that fix them, which a downloader never sees.
    _compile("GET", r"/ui/partials/status-strip"),
    _compile("GET", r"/ui/queue"),                    # Queue page
    _compile("GET", r"/ui/partials/queue"),           # Queue: full list refresh
    _compile("GET", r"/ui/partials/queue-group/{id}"),  # Queue: one group's rows
    _compile("GET", r"/ui/partials/queue-states"),    # Queue: 15s badge poll
    _compile("GET", r"/ui/wanted"),                   # Retired -> 303 /ui/queue
    _compile("GET", r"/ui/wanted.txt"),               # Wanted export
    _compile("POST", r"/ui/wanted/remove"),           # Remove from wanted list
    _compile("POST", r"/ui/wanted/reorder"),          # Drag-reorder the queue
    _compile("GET", r"/ui/imports"),                  # Import activity page
    _compile("GET", r"/ui/partials/import-activity"), # Import activity: poll
    _compile("GET", r"/ui/recommendations"),          # Related-artists discovery page
    _compile("GET", r"/ui/partials/recommendations"), # Recommendations: pagination
    _compile("GET", r"/ui/thin-artists"),             # Fill discographies page
    _compile("POST", r"/ui/thin-artists"),            # Fill discographies: start a sweep
    _compile("GET", r"/ui/partials/thin-artists-preview"),  # ...live match count
    _compile("GET", r"/ui/partials/thin-artists-status"),   # ...status poll
    _compile("POST", r"/ui/thin-artists/cancel"),     # ...stop a running sweep
]
_USER_ALLOW = _DOWNLOADER_ALLOW + _USER_EXTRA_ALLOW

# Role -> its allowlist. Admin is absent because it is never gated (see
# can_access); an unknown role maps to no list and is denied everything but
# the public paths.
_ROLE_ALLOW = {
    ROLE_DOWNLOADER: _DOWNLOADER_ALLOW,
    ROLE_USER: _USER_ALLOW,
}


def can_access(role: str, method: str, path: str) -> bool:
    """True iff a session with `role` may call `method path`.

    Admins are unrestricted. Public paths (login/health/static) are always
    reachable so a session can be established and probed. Every other role is
    default-deny against its allowlist — an unrecognised role can reach only
    the public paths."""
    if role == ROLE_ADMIN:
        return True
    if is_public(path):
        return True
    allow = _ROLE_ALLOW.get(role)
    if not allow:
        return False
    method = method.upper()
    return any(m == method and rx.match(path) for m, rx in allow)


def is_public(path: str) -> bool:
    return path in PUBLIC_PATHS or any(
        path.startswith(p) for p in PUBLIC_PREFIXES
    )


# API prefixes that are never served on the open (keyless) JSON API. Account
# management can mint UI-admin credentials, so an anonymous caller must not
# reach it merely because SEEKR_API_KEY is unset; the rest of the API keeps
# its historical stay-open-without-a-key behaviour. A logged-in admin session
# still reaches these (the cookie authorises API calls) — only the anonymous
# open-API fallback is excluded.
#
# /downloader is here for the same reason: it forwards a secret (SOULARR_API_KEY)
# and drives a downloader's run/pause/resume — a privileged control surface, not
# the browse/want API. The role allowlist already denies non-admin *sessions*
# (it's absent from every role list, so only admin reaches it); this additionally
# keeps it closed to anonymous callers when SEEKR_API_KEY is unset, so the
# control plane stays admin-or-key only in every auth configuration.
_PROTECTED_API_PREFIXES = ("/users", "/downloader")


def is_protected_api(path: str) -> bool:
    return any(
        path == p or path.startswith(p + "/") for p in _PROTECTED_API_PREFIXES
    )


def public_port_from_env(environ=None) -> int | None:
    """SEEKR_PUBLIC_PORT as a port number, or None when unset/blank.

    Read by both serve.py (which binds it) and main.py (which restricts it),
    so the two can't disagree. Anything that isn't a port in 1-65535 raises:
    a typo must stop the boot, not silently drop the restriction."""
    raw = (os.environ if environ is None else environ).get(
        "SEEKR_PUBLIC_PORT", "").strip()
    if not raw:
        return None
    if not raw.isdigit() or not 1 <= int(raw) <= 65535:
        raise ValueError(
            f"SEEKR_PUBLIC_PORT={raw!r} is not a port number (1-65535)")
    return int(raw)


def is_public_listener(request) -> bool:
    """True when the request arrived on the public listener port.

    Decided by the LOCAL port the connection was accepted on (ASGI
    scope["server"]), never by client address or headers: behind Docker every
    peer shows up as the bridge gateway, and headers are the caller's to forge.
    The port is set by main.py on app.state.public_port (None = no public
    listener, and every request is private as before).

    Fails closed: with a public listener configured, a request whose server
    address the ASGI server didn't report (scope["server"] is optional in the
    spec) is treated as public -- an unknown origin must not get the private
    listener's full surface."""
    port = getattr(request.app.state, "public_port", None)
    if port is None:
        return False
    server = request.scope.get("server")
    if not server or len(server) < 2 or server[1] is None:
        return True
    return server[1] == port


def is_ui_path(path: str) -> bool:
    """True for browser-facing pages that should redirect to /login when
    unauthenticated (rather than returning a JSON 403)."""
    return (
        path == "/"
        or path == "/ui"
        or path == "/logout"
        or path in ("/forgot-password", "/reset-password")
        or path.startswith("/ui/")
    )


def key_ok(api_key: str, provided: str) -> bool:
    """True only when an API key is configured AND the caller matches it.
    A blank api_key (auth disabled) is never 'ok' — that case is handled
    as the open-API fallback in auth_outcome, not here."""
    if not api_key:
        return False
    # Compare as bytes: compare_digest on str raises TypeError for non-ASCII,
    # so a stray header value would 500 the middleware instead of denying.
    return secrets.compare_digest(
        provided.encode("utf-8"), api_key.encode("utf-8")
    )


def auth_outcome(
    path: str,
    *,
    authed: bool,
    api_key: str,
    provided_key: str,
    public_listener: bool = False,
) -> Outcome:
    """Decide how the middleware should handle one request.

      "allow" -> pass through to the route.
      "login" -> browser navigation needing a UI session; redirect to /login.
      "deny"  -> API caller without a valid key; return 403.

    Precedence:
      1. Public paths always allow.
      2. A valid UI session allows anything (lets HTMX use the cookie).
      3. A valid X-API-Key allows anything.
      4. Otherwise UI paths -> "login"; API paths -> "deny" when a key is
         configured, else "allow" (preserves the pre-UI behaviour of an
         open JSON API when SEEKR_API_KEY is unset) — except the protected
         account-management paths (is_protected_api), which are never open
         to anonymous callers.

    On the public listener steps 3 and 4's open fallback don't exist: an API
    key is admin-equivalent and the open API is a trusted-network setting, so
    neither is honoured from the internet. Only a session gets through (the
    middleware separately limits which roles may hold one there).
    """
    if is_public(path):
        return "allow"
    if authed:
        return "allow"
    if public_listener:
        return "login" if is_ui_path(path) else "deny"
    if key_ok(api_key, provided_key):
        return "allow"
    if is_ui_path(path):
        return "login"
    if api_key:
        return "deny"
    return "deny" if is_protected_api(path) else "allow"
