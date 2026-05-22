"""
mark_owned.py - Match the local filesystem against artists already in
seekr and mark matched albums as owned. Lighter-weight than the
`seekr import-collection` importer: assumes artists and their
discographies already exist in the database, so no source lookups or
artist creation happen here.

Usage:
    python mark_owned.py /path/to/music --api http://localhost:8000 [--dry-run]
"""

from __future__ import annotations

import argparse
import logging
import unicodedata
from collections import defaultdict
from pathlib import Path

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from matching import YEAR_DIR_RE, find_matching_album

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)
log = logging.getLogger("mark_owned")

MUSIC_EXTENSIONS = {
    ".mp3", ".flac", ".m4a", ".ogg", ".opus",
    ".wav", ".aiff", ".wv", ".ape",
}


def _artist_lookup_key(name: str) -> str:
    """NFC + casefold so macOS-NFD filenames match Discogs-NFC names."""
    return unicodedata.normalize("NFC", name).casefold().strip()


def contains_audio_files(path: Path) -> bool:
    try:
        for candidate in path.rglob("*"):
            if candidate.is_file() and candidate.suffix.lower() in MUSIC_EXTENSIONS:
                return True
    except (PermissionError, OSError):
        pass
    return False


def build_session(api_key: str = "") -> requests.Session:
    session = requests.Session()
    retry = Retry(
        total=5,
        backoff_factor=0.5,
        status_forcelist=(429, 500, 502, 503, 504),
        allowed_methods=frozenset(["GET", "POST"]),
    )
    adapter = HTTPAdapter(max_retries=retry)
    session.mount("http://", adapter)
    session.mount("https://", adapter)
    session.headers["Accept"] = "application/json"
    if api_key:
        session.headers["X-API-Key"] = api_key
    return session


def main() -> int:
    p = argparse.ArgumentParser(description="Mark owned albums in seekr")
    p.add_argument("music_root")
    p.add_argument("--api", default="http://localhost:8000")
    p.add_argument("--api-key", default="")
    p.add_argument("--dry-run", action="store_true")
    args = p.parse_args()

    root = Path(args.music_root).expanduser().resolve()
    if not root.exists() or not root.is_dir():
        log.error("invalid music root: %s", root)
        return 1

    session = build_session(args.api_key)
    base = args.api.rstrip("/")

    resp = session.get(f"{base}/artists", timeout=60)
    resp.raise_for_status()
    artist_lookup = {_artist_lookup_key(a["name"]): a for a in resp.json()}
    log.info("loaded %d artists from API", len(artist_lookup))

    stats: dict[str, int] = defaultdict(int)

    artist_dirs = sorted(
        d for d in root.iterdir()
        if d.is_dir() and not d.name.startswith(".")
    )

    for artist_dir in artist_dirs:
        artist_name = artist_dir.name.strip()
        artist = artist_lookup.get(_artist_lookup_key(artist_name))
        if not artist:
            stats["artists_not_in_db"] += 1
            continue

        artist_id = artist["id"]
        resp = session.get(f"{base}/artists/{artist_id}/albums", timeout=30)
        if resp.status_code != 200:
            log.warning("failed albums for %s: %s", artist_name, resp.status_code)
            stats["artists_failed"] += 1
            continue
        api_albums = resp.json()

        try:
            album_dirs = sorted(
                d for d in artist_dir.iterdir()
                if d.is_dir() and not d.name.startswith(".")
            )
        except (PermissionError, OSError):
            continue

        for album_dir in album_dirs:
            if not contains_audio_files(album_dir):
                continue

            raw = album_dir.name.strip()
            match = YEAR_DIR_RE.match(raw)
            if match:
                title = match.group(1).strip()
                year = int(match.group(2))
            else:
                title = raw
                year = None

            matched = find_matching_album(title, year, api_albums)
            if not matched:
                log.warning("no match: %s — %s", artist_name, title)
                stats["albums_not_matched"] += 1
                continue

            if matched.get("owned"):
                stats["albums_already_owned"] += 1
                continue

            album_id = matched["id"]
            if args.dry_run:
                log.info("[DRY] would mark owned: %s — %s",
                         artist_name, matched["title"])
                stats["albums_marked_owned"] += 1
                continue

            resp = session.post(f"{base}/albums/{album_id}/own", timeout=30)
            if resp.status_code != 200:
                log.error("failed: %s — %s (%s)", artist_name,
                          matched["title"], resp.status_code)
                stats["albums_failed"] += 1
                continue
            log.info("marked owned: %s — %s", artist_name, matched["title"])
            stats["albums_marked_owned"] += 1

    print("\n" + "=" * 60)
    print("OWNERSHIP SUMMARY")
    print("=" * 60)
    for k, v in sorted(stats.items()):
        print(f"{k.replace('_', ' ').title():35} {v}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
