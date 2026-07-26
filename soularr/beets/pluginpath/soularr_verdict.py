"""
beets plugin: record what beets decided about every album it imports.

Soularr's automated `beet import -q` classifies an album by one bit — audio left
in the staging folder or not — and beets' own import log tags every declined
album "skip". That tag covers "no candidate found at all", "the right release
rejected for one track", and "the right release, distance too high" alike, which
want opposite fixes. This plugin records the decision beets actually made, so the
needs-review queue can be partitioned instead of guessed at.

It listens on `import_task_choice`, which beets fires after the decision is made
and before it is acted on, and appends one JSON object per album task to
<beets config dir>/verdicts.jsonl. EVERY task is recorded, including the applied
ones: those are the denominator for the auto-import rate.

This module runs inside the `beet` process, NOT inside Soularr. It must import
nothing from the soularr package. Soularr reads the file back afterwards
(`python -m soularr.review --summary`).

Enable it by adding both of these to the beets config:

    pluginpath: [/app/beets/pluginpath]
    plugins: scrub deezer musicbrainz discogs duplicates soularr_verdict

Config keys (all optional, under a top-level `soularr_verdict:` block):
    path        where to write   (default <beets config dir>/verdicts.jsonl)
    candidates  how many candidates to record per album (default 3)
    max_bytes   rotate to <path>.1 past this size, 0 disables (default 5000000)
"""
import os
from datetime import datetime

# Soularr stages albums into <download_dir>/.staging/<album_id>/<folder> (see
# importer.STAGING_SUBDIR). Hard-coded rather than imported: this module cannot
# import soularr. If that constant ever changes, this must change with it.
_STAGING_SUBDIR = ".staging"


def _fsdecode(path):
    """beets carries paths as bytes; normalise to str without assuming an encoding."""
    if isinstance(path, bytes):
        return os.fsdecode(path)
    return path or ""


def _split_staging_path(path):
    """(album_id, folder) for a staging path.

    Albums stage into <download_dir>/.staging/<album_id>/<folder>, so the album
    folder's parent directory is the Seekr album id and a verdict joins straight
    to Seekr's DB. A legacy path (download_dir/<folder>, from before the staging
    scope dir existed) yields album_id None and still records.
    """
    norm = _fsdecode(path).rstrip("/")
    folder = os.path.basename(norm)
    parent_dir = os.path.dirname(norm)
    album_id = os.path.basename(parent_dir)
    if os.path.basename(os.path.dirname(parent_dir)) != _STAGING_SUBDIR:
        album_id = None
    return album_id, folder


def _is_album_task(task):
    """True only for album import tasks.

    `import_task_choice` also fires for singleton tasks (which carry `item`, not
    `items`) and can be reached by sentinel tasks (which carry neither). Neither
    describes an album, and neither has the fields this record is made of.
    """
    return hasattr(task, "items") and hasattr(task, "cur_album")


def _enum_name(value):
    """Lower-cased enum member name, or None. Action members are upper-case
    (APPLY/SKIP/ASIS), Recommendation members are already lower-case."""
    name = getattr(value, "name", None)
    return name.lower() if isinstance(name, str) else None


def _candidate_record(match):
    info = getattr(match, "info", None)
    distance = getattr(match, "distance", None)
    penalties = []
    try:
        # Distance.items() is (key, weighted distance), largest first, zeroes
        # already excluded.
        penalties = [[k, round(float(v), 4)] for k, v in distance.items()]
    except Exception:
        pass
    try:
        value = round(float(distance), 4)
    except Exception:
        value = None
    return {
        "data_source": getattr(info, "data_source", None),
        "album_id": getattr(info, "album_id", None),
        "artist": getattr(info, "artist", None),
        "album": getattr(info, "album", None),
        "distance": value,
        "penalties": penalties,
        "missing_tracks": len(getattr(match, "extra_tracks", None) or []),
        "unmatched_tracks": len(getattr(match, "extra_items", None) or []),
    }


def build_record(task, max_candidates=3, now=None):
    """The JSON-serialisable verdict for one album import task.

    Every field is read defensively: a future beets that renames or drops one
    must degrade this record, never fail the import that produced it.
    """
    paths = list(getattr(task, "paths", None) or [])
    path = _fsdecode(paths[0]) if paths else ""
    album_id, folder = _split_staging_path(path)
    candidates = list(getattr(task, "candidates", None) or [])
    return {
        "ts": (now or datetime.now()).strftime("%Y-%m-%dT%H:%M:%S"),
        "path": path,
        "album_id": album_id,
        "folder": folder,
        "action": _enum_name(getattr(task, "choice_flag", None)),
        "rec": _enum_name(getattr(task, "rec", None)),
        # What beets READ from the files' own tags — Soularr writes none on the
        # beets path, so empties here mean the search query was built from
        # whatever the Soulseek peer wrote.
        "read_artist": getattr(task, "cur_artist", None) or "",
        "read_album": getattr(task, "cur_album", None) or "",
        # The audio files beets grouped into this album: what missing_tracks and
        # unmatched_tracks below are counted against.
        "n_items": len(getattr(task, "items", None) or []),
        "n_candidates": len(candidates),
        "candidates": [_candidate_record(m) for m in candidates[:max_candidates]],
    }
