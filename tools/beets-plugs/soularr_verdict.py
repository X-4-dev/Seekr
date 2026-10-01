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
import json
import os
from datetime import datetime

import beets
from beets.plugins import BeetsPlugin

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

    `import_task_choice` also fires for singleton tasks and can be reached by
    sentinel tasks; neither describes an album. beets (2.12 and 2.14 alike) sets
    `is_album` False on a SingletonImportTask, and a SentinelImportTask leaves it
    True but carries no items. Attribute probing is not enough: every task has
    `items`, and until 2.14 every task also had a class-level `cur_album`.
    """
    return bool(getattr(task, "is_album", False)) and bool(getattr(task, "items", None))


def _read_tags(task):
    """(artist, album) as beets read them from the files' own tags.

    beets >= 2.14 keeps them on `task.source` (a Source: `.artist`, `.name`);
    earlier versions set `task.cur_artist` / `task.cur_album`, which 2.14 removed.
    """
    try:
        source = getattr(task, "source", None)
    except Exception:
        source = None  # a cached_property that cannot build must not lose the record
    if source is not None:
        return getattr(source, "artist", None) or "", getattr(source, "name", None) or ""
    return getattr(task, "cur_artist", None) or "", getattr(task, "cur_album", None) or ""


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
    read_artist, read_album = _read_tags(task)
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
        "read_artist": read_artist,
        "read_album": read_album,
        # The audio files beets grouped into this album: what missing_tracks and
        # unmatched_tracks below are counted against.
        "n_items": len(getattr(task, "items", None) or []),
        "n_candidates": len(candidates),
        "candidates": [_candidate_record(m) for m in candidates[:max_candidates]],
    }


def default_path():
    """<beets config dir>/verdicts.jsonl — beside needs_review.log and the beets
    library, so telemetry lands on the same persistent /data mount."""
    return os.path.join(beets.config.config_dir(), "verdicts.jsonl")


def append_record(path, record, max_bytes):
    """Append one JSON line, rotating to <path>.1 first if the file has grown past
    max_bytes (0 disables). One generation is kept: this is telemetry and must not
    grow without bound on a long-lived daemon, unlike needs_review.log, which is an
    operator-owned work queue and is deliberately never pruned."""
    if max_bytes and os.path.exists(path):
        try:
            if os.path.getsize(path) >= max_bytes:
                os.replace(path, path + ".1")
        except OSError:
            pass
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, ensure_ascii=False) + "\n")


class SoularrVerdictPlugin(BeetsPlugin):
    def __init__(self):
        super().__init__()
        self.config.add({
            "path": "",
            "candidates": 3,
            "max_bytes": 5000000,
        })
        self.register_listener("import_task_choice", self.record_choice)

    def record_choice(self, session=None, task=None):
        """Record one album task's verdict. Never raises: beets calls this from
        inside the import pipeline, and a diagnostic must never be the reason an
        album fails to import."""
        try:
            if task is None or not _is_album_task(task):
                return
            record = build_record(task, self.config["candidates"].get(int))
            append_record(
                self.config["path"].as_str() or default_path(),
                record,
                self.config["max_bytes"].get(int),
            )
        except Exception:
            self._log.debug("verdict record failed", exc_info=True)
