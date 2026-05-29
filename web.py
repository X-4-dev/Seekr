"""web.py - server-rendered web UI (HTMX + Jinja2).

Mounted by main.py under /ui (+ /login, /logout) alongside the JSON API
and served by the same uvicorn process. Auth is a single shared password
(SEEKR_UI_PASSWORD) that establishes a signed-cookie session; the actual
request gating lives in webauth.auth_outcome and the SessionMiddleware
configured in main.py. The DB handle is read from app.state so this
module never imports main (which would be an import cycle).
"""

from __future__ import annotations

import os
import secrets
from pathlib import Path

from fastapi import APIRouter, Form, Request, status
from fastapi.responses import RedirectResponse
from fastapi.templating import Jinja2Templates

SEEKR_UI_PASSWORD = os.environ.get("SEEKR_UI_PASSWORD", "")

templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))

router = APIRouter()

_SEE_OTHER = status.HTTP_303_SEE_OTHER


def _ui_enabled() -> bool:
    """The UI is usable only once a login password is configured."""
    return bool(SEEKR_UI_PASSWORD)


def _csrf_ok(request: Request, token: str) -> bool:
    expected = request.session.get("csrf", "")
    return bool(expected) and secrets.compare_digest(token, expected)


@router.get("/", include_in_schema=False)
def root() -> RedirectResponse:
    return RedirectResponse("/ui", status_code=_SEE_OTHER)


@router.get("/login", include_in_schema=False)
def login_form(request: Request):
    if request.session.get("authed"):
        return RedirectResponse("/ui", status_code=_SEE_OTHER)
    return templates.TemplateResponse(
        request,
        "login.html",
        {"ui_enabled": _ui_enabled(), "error": None},
    )


@router.post("/login", include_in_schema=False)
def login_submit(request: Request, password: str = Form("")):
    if not _ui_enabled():
        return templates.TemplateResponse(
            request,
            "login.html",
            {"ui_enabled": False, "error": None},
            status_code=status.HTTP_403_FORBIDDEN,
        )
    if not secrets.compare_digest(password, SEEKR_UI_PASSWORD):
        return templates.TemplateResponse(
            request,
            "login.html",
            {"ui_enabled": True, "error": "Incorrect password."},
            status_code=status.HTTP_401_UNAUTHORIZED,
        )
    request.session["authed"] = True
    # Mint a CSRF token for the state-changing UI forms added in later phases.
    request.session["csrf"] = secrets.token_urlsafe(32)
    return RedirectResponse("/ui", status_code=_SEE_OTHER)


@router.post("/logout", include_in_schema=False)
def logout(request: Request, csrf: str = Form("")):
    if not _csrf_ok(request, csrf):
        # Stale or forged token — ignore rather than logging out.
        return RedirectResponse("/ui", status_code=_SEE_OTHER)
    request.session.clear()
    return RedirectResponse("/login", status_code=_SEE_OTHER)


@router.get("/ui", include_in_schema=False)
def dashboard(request: Request):
    db = request.app.state.db
    artist_count = len(db.get_artists())
    return templates.TemplateResponse(
        request,
        "dashboard.html",
        {
            "artist_count": artist_count,
            "csrf": request.session.get("csrf", ""),
        },
    )
