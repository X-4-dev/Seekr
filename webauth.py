"""webauth.py - pure auth-decision helpers for the HTTP middleware.

Kept dependency-free (stdlib only) so the request-gating matrix can be
unit tested without constructing the FastAPI app, matching the project's
stdlib-unittest, no-network test convention. main._auth_middleware is a
thin shell that maps the outcome here onto a Starlette response.
"""

from __future__ import annotations

import secrets
from typing import Literal

# Paths reachable without any authentication. /health stays open for
# orchestrator probes; /login must be reachable to establish a session;
# /favicon.ico is requested by browsers before login.
PUBLIC_PATHS = frozenset({"/health", "/login", "/favicon.ico"})
PUBLIC_PREFIXES = ("/static/",)

Outcome = Literal["allow", "login", "deny"]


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
