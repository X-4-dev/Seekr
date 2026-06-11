"""webauth.py - pure auth-decision helpers for the HTTP middleware.

Kept dependency-free (stdlib only) so the request-gating matrix can be
unit tested without constructing the FastAPI app, matching the project's
stdlib-unittest, no-network test convention. main._auth_middleware is a
thin shell that maps the outcome here onto a Starlette response.
"""

from __future__ import annotations

import hashlib
import hmac
import re
import secrets
from typing import Literal

# Paths reachable without any authentication. /health stays open for
# orchestrator probes; /login must be reachable to establish a session;
# /favicon.ico is requested by browsers before login.
PUBLIC_PATHS = frozenset({"/health", "/login", "/favicon.ico"})
PUBLIC_PREFIXES = ("/static/",)

Outcome = Literal["allow", "login", "deny"]

# Permission groups. ADMIN keeps the pre-roles full access; DOWNLOADER is the
# restricted Library + downloads view. Stored verbatim in users.role.
ROLE_ADMIN = "admin"
ROLE_DOWNLOADER = "downloader"
ROLE_USER = "users"
ROLES = frozenset({ROLE_ADMIN, ROLE_DOWNLOADER, ROLE_USER})

# Minimum length enforced when an account password is set, in both the web UI
# (web.py) and the JSON API / CLI (main.py). Kept here so the two layers can't
# drift apart.
MIN_PASSWORD_LEN = 8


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


def hash_password(password: str, *, iterations: int = _PBKDF2_ITERATIONS) -> str:
    """Return a self-describing PBKDF2 hash string for `password`."""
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
    _compile("GET", r"/ui/artists/{id}"),             # Artist page
    _compile("GET", r"/ui/artists/{id}/albums"),      # Album table fragment
    _compile("GET", r"/ui/albums/{id}/tracks"),       # Track listing
    _compile("GET", r"/ui/albums/{id}/download"),     # Per-album ZIP
    _compile("GET", r"/ui/artists/{id}/download"),    # Discography ZIP
    _compile("GET", r"/ui/art/artist/{id}/[a-z]+"),   # Artist artwork
    _compile("GET", r"/ui/art/album/{id}"),           # Album artwork
    _compile("POST", r"/logout"),                     # Sign out
]

# The "users" group is a superset of the downloader: it additionally sees all
# albums (owned + missing), can mark albums/artists wanted, and may use the
# Add, Last.fm, and Wanted pages. It still can NOT own, un-want from the artist
# page, change monitoring, sync, or reach Settings/Users — those paths are
# simply absent from the allowlist (default-deny).
_USER_EXTRA_ALLOW = [
    _compile("POST", r"/ui/artists/{id}/wanted"),     # Want all missing
    _compile("POST", r"/ui/albums/{id}/wanted"),      # Mark an album wanted
    _compile("GET", r"/ui/add"),                      # Add page
    _compile("GET", r"/ui/partials/discogs-search"),  # Add: Discogs search
    _compile("POST", r"/ui/add"),                     # Add: submit
    _compile("GET", r"/ui/partials/add-status"),      # Add: status poll
    _compile("GET", r"/ui/lastfm"),                   # Last.fm page
    _compile("POST", r"/ui/lastfm"),                  # Last.fm: submit
    _compile("GET", r"/ui/partials/lastfm-status"),   # Last.fm: status poll
    _compile("GET", r"/ui/wanted"),                   # Wanted page
    _compile("GET", r"/ui/wanted.txt"),               # Wanted export
    _compile("POST", r"/ui/wanted/remove"),           # Remove from wanted list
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


def downloader_can_access(method: str, path: str) -> bool:
    """Back-compat shim for the downloader allowlist; prefer can_access."""
    return can_access(ROLE_DOWNLOADER, method, path)


def is_public(path: str) -> bool:
    return path in PUBLIC_PATHS or any(
        path.startswith(p) for p in PUBLIC_PREFIXES
    )


def is_ui_path(path: str) -> bool:
    """True for browser-facing pages that should redirect to /login when
    unauthenticated (rather than returning a JSON 403)."""
    return (
        path == "/"
        or path == "/ui"
        or path == "/logout"
        or path.startswith("/ui/")
    )


def key_ok(api_key: str, provided: str) -> bool:
    """True only when an API key is configured AND the caller matches it.
    A blank api_key (auth disabled) is never 'ok' — that case is handled
    as the open-API fallback in auth_outcome, not here."""
    if not api_key:
        return False
    return secrets.compare_digest(provided, api_key)


def auth_outcome(
    path: str,
    *,
    authed: bool,
    api_key: str,
    provided_key: str,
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
         open JSON API when SEEKR_API_KEY is unset).
    """
    if is_public(path):
        return "allow"
    if authed:
        return "allow"
    if key_ok(api_key, provided_key):
        return "allow"
    if is_ui_path(path):
        return "login"
    return "deny" if api_key else "allow"
