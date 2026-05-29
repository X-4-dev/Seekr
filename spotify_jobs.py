"""spotify_jobs.py - in-process Spotify import job registry + launcher.

Shared by the JSON API (main.py) and the web UI (web.py) so a job started
from either surface is visible and pollable from both. Jobs live in an
in-process OrderedDict keyed by a uuid, capped at _MAX_JOBS so a long-
running container doesn't accumulate state without bound; older finished
jobs drop off the back. This is single-process state — it assumes the
one-worker uvicorn the Dockerfile pins.
"""

from __future__ import annotations

import logging
import threading
import uuid
from collections import OrderedDict
from datetime import datetime, timezone
from typing import Optional

from import_spotify import run_spotify_import
from sources.spotify import SpotifyError

log = logging.getLogger(__name__)

_MAX_JOBS = 50
_jobs: "OrderedDict[str, dict]" = OrderedDict()
_lock = threading.Lock()

# db settings key under which the Spotify OAuth refresh token is stored
# once a user connects their account via the web UI.
REFRESH_TOKEN_KEY = "spotify_refresh_token"

# Job statuses that are still in flight (UI keeps polling while in this set).
ACTIVE_STATUSES = frozenset({"queued", "running"})


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def new_job(playlist_id: str, dry_run: bool, workers: int) -> str:
    """Register a new job record and return its id. Evicts the oldest job
    if we exceed _MAX_JOBS."""
    job_id = uuid.uuid4().hex[:12]
    with _lock:
        _jobs[job_id] = {
            "job_id": job_id,
            "status": "queued",
            "playlist_id": playlist_id,
            "dry_run": dry_run,
            "workers": workers,
            "progress": {"done": 0, "total": 0},
            "result": None,
            "error": None,
            "started_at": _now_iso(),
            "finished_at": None,
        }
        while len(_jobs) > _MAX_JOBS:
            _jobs.popitem(last=False)
    return job_id


def update_job(job_id: str, **fields) -> None:
    with _lock:
        job = _jobs.get(job_id)
        if job is None:
            return
        job.update(fields)


def snapshot(job_id: str) -> Optional[dict]:
    """Return a shallow copy of the job record for serialisation."""
    with _lock:
        job = _jobs.get(job_id)
        if job is None:
            return None
        # progress is mutated in-place by the runner; copy it so the
        # response reflects a consistent snapshot.
        snap = dict(job)
        snap["progress"] = dict(job["progress"])
        return snap


def list_jobs() -> list[dict]:
    """Most-recent-first list of known jobs. Capped at _MAX_JOBS."""
    with _lock:
        return list(reversed([
            {
                "job_id": j["job_id"],
                "status": j["status"],
                "playlist_id": j["playlist_id"],
                "started_at": j["started_at"],
                "finished_at": j["finished_at"],
                "progress": dict(j["progress"]),
            }
            for j in _jobs.values()
        ]))


def run_job(
    job_id: str,
    *,
    db,
    sources,
    client_id: str,
    client_secret: str,
    playlist_id: str,
    dry_run: bool,
    workers: int,
    refresh_token: Optional[str] = None,
) -> None:
    """Background worker body: run the import and record result/error.
    Suitable as a FastAPI BackgroundTasks target.

    When `refresh_token` is set the import runs as the connected Spotify
    user (private playlists, no Premium gate); any rotated refresh token
    is persisted back to the settings store."""
    def _on_progress(done: int, total: int) -> None:
        update_job(job_id, progress={"done": done, "total": total})

    on_token_refresh = None
    if refresh_token:
        def on_token_refresh(new_rt: str) -> None:
            db.set_setting(REFRESH_TOKEN_KEY, new_rt)

    update_job(job_id, status="running")
    try:
        result = run_spotify_import(
            db=db,
            sources=sources,
            spotify_client_id=client_id,
            spotify_client_secret=client_secret,
            playlist_id=playlist_id,
            dry_run=dry_run,
            workers=workers,
            progress=_on_progress,
            spotify_refresh_token=refresh_token,
            on_token_refresh=on_token_refresh,
        )
        update_job(
            job_id,
            status="ok",
            result=result.to_dict(),
            finished_at=_now_iso(),
        )
    except SpotifyError as exc:
        log.error("spotify import %s failed: %s", job_id, exc)
        update_job(job_id, status="error", error=str(exc), finished_at=_now_iso())
    except Exception as exc:
        log.exception("spotify import %s crashed", job_id)
        update_job(
            job_id,
            status="error",
            error=f"internal error: {exc}",
            finished_at=_now_iso(),
        )
