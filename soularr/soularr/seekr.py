"""
Seekr wanted-records API: fetching the wanted list and removing albums from it.
"""
import logging

import requests

import soularr

logger = logging.getLogger("soularr")


def _seekr_headers() -> dict:
    """
    Auth headers for outbound Seekr calls: {"X-API-Key": <key>} when
    soularr.seekr_api_key is set, else an empty dict (no header) so an
    unconfigured deploy keeps the original no-auth behaviour.
    """
    if soularr.seekr_api_key:
        return {"X-API-Key": soularr.seekr_api_key}
    return {}


def delete_from_wanted(album_id):
    """
    Removes an album from Seekr's wanted list. Never raises — a Seekr
    blip should not crash the run. A missed DELETE leaves the album wanted (so
    it can be re-searched, or — after a successful import — even re-downloaded),
    so transient failures (connection/timeout/5xx) are retried a couple of times
    with a short backoff before giving up. A 4xx is a definitive answer (bad
    key, unknown album) and is not retried. Returns True on success, False
    otherwise.
    """
    url = soularr.seekr_host_url.rstrip("/") + f"/albums/{album_id}/wanted"
    attempts = 3
    for attempt in range(1, attempts + 1):
        try:
            response = requests.delete(url, headers=_seekr_headers(), timeout=10)
            response.raise_for_status()
            logger.info(f"Removed album {album_id} from Seekr wanted list")
            return True
        except requests.exceptions.RequestException as ex:
            status = getattr(getattr(ex, "response", None), "status_code", None)
            if status is not None and status < 500:
                logger.warning(f"Failed to remove album {album_id} from Seekr wanted list: {ex}")
                return False
            if attempt < attempts:
                soularr.time.sleep(2 * attempt)
                continue
            logger.warning(
                f"Failed to remove album {album_id} from Seekr wanted list "
                f"after {attempts} attempt(s): {ex}"
            )
            return False


def get_records(raise_on_error=False) -> list:
    """
    Fetches the full wanted list from Seekr. The endpoint returns the
    entire list in a single JSON response with no pagination; if max_albums_per_run
    is configured we truncate the result locally.

    raise_on_error: by default a fetch failure returns [] so a Seekr blip never
    crashes a run — but that makes an outage indistinguishable from a genuinely
    empty wanted list. The continuous-mode backlog refresher needs the distinction
    (an "empty" list evicts its entire pending backlog), so it passes True to have
    failures propagate instead.
    """
    url = soularr.seekr_host_url.rstrip("/") + "/wanted"
    try:
        response = requests.get(url, headers=_seekr_headers(), timeout=30)
        response.raise_for_status()
        records = response.json()
    except requests.exceptions.RequestException as ex:
        logger.error(f"Failed to fetch wanted records from Seekr at {url}: {ex}")
        if raise_on_error:
            raise
        return []
    except ValueError as ex:
        logger.error(f"Seekr returned invalid JSON from {url}: {ex}")
        if raise_on_error:
            raise
        return []
    if not isinstance(records, list):
        logger.error(f"Seekr returned unexpected payload type {type(records).__name__}; expected list")
        if raise_on_error:
            raise ValueError(f"Seekr returned unexpected payload type {type(records).__name__}")
        return []
    logger.info(f"Fetched {len(records)} wanted record(s) from Seekr")
    if soularr.max_albums_per_run > 0 and len(records) > soularr.max_albums_per_run:
        logger.info(f"Truncating to first {soularr.max_albums_per_run} record(s) per max_albums_per_run setting")
        records = records[:soularr.max_albums_per_run]
    return records
