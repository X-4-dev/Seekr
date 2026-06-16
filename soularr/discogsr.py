"""
Discogsr wanted-records API: fetching the wanted list and removing albums from it.
"""
import logging

import requests

import soularr

logger = logging.getLogger("soularr")


def delete_from_wanted(album_id):
    """
    Removes an album from discogsr's wanted list. Never raises — a discogsr
    blip should not crash the run. Returns True on success, False otherwise.
    """
    url = soularr.discogsr_host_url.rstrip("/") + f"/albums/{album_id}/wanted"
    try:
        response = requests.delete(url, timeout=10)
        response.raise_for_status()
        logger.info(f"Removed album {album_id} from discogsr wanted list")
        return True
    except requests.exceptions.RequestException as ex:
        logger.warning(f"Failed to remove album {album_id} from discogsr wanted list: {ex}")
        return False


def get_records() -> list:
    """
    Fetches the full wanted list from discogsr. The endpoint returns the
    entire list in a single JSON response with no pagination; if max_albums_per_run
    is configured we truncate the result locally.
    """
    url = soularr.discogsr_host_url.rstrip("/") + "/wanted"
    try:
        response = requests.get(url, timeout=30)
        response.raise_for_status()
        records = response.json()
    except requests.exceptions.RequestException as ex:
        logger.error(f"Failed to fetch wanted records from discogsr at {url}: {ex}")
        return []
    except ValueError as ex:
        logger.error(f"Discogsr returned invalid JSON from {url}: {ex}")
        return []
    if not isinstance(records, list):
        logger.error(f"Discogsr returned unexpected payload type {type(records).__name__}; expected list")
        return []
    logger.info(f"Fetched {len(records)} wanted record(s) from discogsr")
    if soularr.max_albums_per_run > 0 and len(records) > soularr.max_albums_per_run:
        logger.info(f"Truncating to first {soularr.max_albums_per_run} record(s) per max_albums_per_run setting")
        records = records[:soularr.max_albums_per_run]
    return records
