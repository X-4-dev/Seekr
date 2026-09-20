"""
Optional beets import backend.

When soularr.use_beets is on, process_completed_album drives `beet import -q` on a
completed album's staging folder instead of the built-in music_tag tagger. beets
autotags the album against MusicBrainz, writes the full MusicBrainz ID set (the
Album / Release Group / Artist Ids that Seekr's scan matches on), and — with
`move: yes` and `directory: <processed_dir>` in its config — moves and renames a
confident match into the processed dir itself. An album MusicBrainz can't
confidently match is left in place (quiet_fallback: skip); the caller parks it in
needs_review_dir for a later manual `beet import`.

This module is a thin, testable wrapper around the beets CLI: it invokes beets,
then classifies the outcome by whether audio files remain in the staging folder
(beets empties them on a successful, moved import). It never moves files itself.
"""
import os
import shutil
import logging
import threading
from datetime import datetime

import requests

import soularr

# Tier A: how many of a release group's member releases to hand beets. A popular
# group carries 50+ editions. Each is a free local lookup, but every one still
# costs a distance computation and beets holds them all in memory while ranking.
TIER_A_MAX_RELEASES = 25

# The release-group resolution is a local mirror call, so it should be fast or
# not happen at all: tier A is additive and must never delay an import that would
# otherwise have run.
TIER_A_TIMEOUT = 10


logger = logging.getLogger("soularr")


def resolve_release_ids(release_group_id):
    """Member release MBIDs for a release group, or [] if unavailable.

    Seekr stores a release GROUP id; `beet --search-id` needs RELEASE ids --
    `album_for_id` calls `get_release`, so a group id 404s and yields None,
    silently, as "no candidates". That is indistinguishable from a weak match and
    parks the album, which is why this resolution step is not optional.

    Returns [] for every failure -- no host configured, empty group, transport
    error, bad status. Tier A is additive: it must never be able to block an
    import that would otherwise have worked, so every failure degrades to the
    normal search path rather than raising.
    """
    if not release_group_id:
        return []
    host = (soularr.musicbrainz_host or "").strip()
    if not host:
        # No mirror to resolve against. Doing this over the public API would
        # spend exactly the request tier A exists to save.
        return []
    url = f"http://{host}/ws/2/release-group/{release_group_id}"
    try:
        resp = requests.get(
            url,
            params={"inc": "releases", "fmt": "json"},
            timeout=TIER_A_TIMEOUT,
        )
        resp.raise_for_status()
        releases = resp.json().get("releases") or []
    except Exception:
        logger.debug(
            "tier A: could not resolve release group %s; falling back to the "
            "search path", release_group_id, exc_info=True,
        )
        return []
    ids = [r["id"] for r in releases if isinstance(r, dict) and r.get("id")]
    if len(ids) > TIER_A_MAX_RELEASES:
        logger.debug(
            "tier A: release group %s has %d releases; using the first %d",
            release_group_id, len(ids), TIER_A_MAX_RELEASES,
        )
    return ids[:TIER_A_MAX_RELEASES]


# Serialises `beet import` invocations across import threads. The monitor launches
# one import thread per completed album, but every beets run shares one SQLite
# library (config.yaml `library:`) and one import log; concurrent `beet` processes
# race on the database ("database is locked" -> non-zero exit -> the album is left
# journaled "importing" until the next restart). MusicBrainz throttles to ~1 req/s
# process-wide anyway, so serialising costs no real throughput.
_beets_lock = threading.Lock()

# --- Group-commit batching -------------------------------------------------
#
# Because invocations are serialised, a burst of completed albums queues on
# _beets_lock and drains one `beet` process at a time — and each process pays a
# fixed startup cost (interpreter + plugin imports for musicbrainz/discogs/deezer/
# scrub/duplicates) before it looks at a single file. `beet import` accepts many
# paths in one call, so threads waiting on the lock are coalesced: whichever thread
# next acquires the lock takes every album queued behind it (up to BEETS_BATCH_MAX)
# and imports them in ONE process, paying that startup once for the group.
#
# Batching engages only under load, which is exactly when it is wanted: an album
# arriving at an empty queue is a batch of one and is not delayed waiting for
# company. Each album's outcome is still classified individually afterwards (by
# whether audio remains in ITS staging folder), so grouping changes throughput, not
# semantics — with one exception, handled in _run_beets_batch: `beet` exits non-zero
# if ANY album in the run errored, so a failed batch is retried album-by-album
# rather than failing albums that were fine.
_batch_lock = threading.Lock()
_batch_queue = []

# Most albums a single `beet import` may be handed. Bounds both the blast radius of
# a batch that has to be retried individually and the worst-case timeout below.
BEETS_BATCH_MAX = 8


def _take_batch(queue):
    """The leading slice of `queue` that may share one `beet import` process.

    beets applies `--search-id` as SESSION config to EVERY task in the run
    (beets/importer/stages.py:153: "Currently all the IDs are passed onto the
    tasks directly"). So an ID-directed album cannot ride along with others --
    its release ids would be offered as candidates for their albums too, and
    beets would rank them and could match one confidently against the wrong
    record.

    Hence: an entry carrying search_ids is imported ALONE, and otherwise batching
    is unchanged. The cost is one beets startup (~0.9s measured) for that album
    instead of a share of one; the alternative is silently wrong matches.
    """
    if not queue:
        return []
    if queue[0].search_ids:
        return queue[:1]
    batch = []
    for entry in queue[:BEETS_BATCH_MAX]:
        if entry.search_ids:
            break
        batch.append(entry)
    return batch


class _PendingImport:
    """One album waiting for (or being carried by) a batched `beet import` run.

    `done` is set by whichever thread ran the batch containing this album; `error`
    carries the RuntimeError that thread hit, to be re-raised on the owning thread
    so the caller's contract is unchanged. `tag` is the line beets wrote about this
    album in the `-l` log during that run ("skip", "duplicate-keep", ...) or None if
    it wrote none — the only thing that distinguishes a duplicate from a weak match.
    `discarded` is the counterpart against the `discard_weak` plugin's own log: the
    class it disposed this album under, or None — the only thing that distinguishes
    a discarded album from an imported one, since both leave staging empty.
    """

    __slots__ = ("folder", "done", "error", "tag", "search_ids", "discarded")

    def __init__(self, folder, search_ids=None):
        self.folder = folder
        self.done = threading.Event()
        self.error = None
        self.tag = None
        # The class the `discard_weak` plugin disposed this album under
        # ("track_count"/"distance"), or None. Set from the plugin's log by
        # _assign_discards. A discarded album leaves NO audio in staging, which
        # is the same signal a successful import leaves -- this is what tells
        # them apart.
        self.discarded = None
        # Tier A: release MBIDs to hand `beet --search-id`. An entry carrying
        # these MUST be imported alone -- see _take_batch.
        self.search_ids = list(search_ids or [])

# Image-baked beets config (copied in by the Dockerfile). The wrapper seeds it into
# beets_config_dir on demand so `beet` always runs against a configured dir even
# when beets_config_dir was pointed away from the container's BEETSDIR env (which
# run.sh seeds on first boot). Without this a mismatch would leave `beet` on its own
# default config — no `directory`/`move` — silently sending every album to review.
_IMAGE_BEETS_CONFIG = "/app/beets/config.yaml"

# Audio extensions used to detect whether beets imported (i.e. moved) the album's
# tracks out of the staging folder. Lower-case, no leading dot.
_AUDIO_EXTENSIONS = frozenset({
    "flac", "mp3", "m4a", "aac", "alac", "ogg", "oga", "opus", "wav",
    "wma", "ape", "wv", "aiff", "aif", "mpc", "dsf",
})


def _is_audio(name):
    """True if `name` (a bare filename or a remote path) has an audio extension.
    Lives here, beside the extension set, because callers across the import pipeline
    need the same answer: the staging guard deciding what surplus can be swept, and
    the coverage check deciding which tracked files count towards a release."""
    return name.rsplit(".", 1)[-1].lower() in _AUDIO_EXTENSIONS if "." in name else False

# Default ceiling (seconds) for a single `beet import`. MusicBrainz throttles to
# ~1 req/s and beets fetches several candidate releases per album, so a large album
# legitimately takes a while; this only guards against a genuinely hung import
# blocking the import thread forever (a timeout is raised and recovery retries it).
# A batched run scales this by the number of albums it carries, keeping the budget
# "900s per album" however the albums are grouped — but capped (below), because the
# scaling multiplies slack that was never needed.
BEET_IMPORT_TIMEOUT = 900

# Ceiling on a batched run's timeout, whatever its size. Scaling BEET_IMPORT_TIMEOUT
# linearly would give a full batch two hours, and a hung `beet` holds the import lock
# for that entire time — no album imports, and every album in the batch fails
# together. This bounds that wedge to an hour while staying generous: a full batch
# still gets ~450s/album against real imports observed at 3-189s. A batch that does
# time out is journaled "importing" and re-driven on the next start, so the cost of
# the cap being slightly too tight is a retry, not a lost album.
BEET_BATCH_TIMEOUT_MAX = 3600


def needs_review_log_path():
    """
    Path to the beets `--log` file recording albums parked for manual review.

    Lives in the beets config dir (default /data/beets) so it sits on the persistent
    /data mount beside the beets library and config. beets' import log records ONLY
    skipped / duplicate / error albums (never a successful import), so this file is
    exactly the needs-review queue: one line per parked album. Soularr never prunes
    it — the operator owns it and the `soularr.review` tool reads it (see that module).
    """
    return os.path.join(soularr.beets_config_dir or "/data/beets", "needs_review.log")


def verdicts_log_path():
    """Path to the verdict-telemetry JSONL written by the `soularr_verdict` beets
    plugin. Sits in the beets config dir beside needs_review.log and the beets
    library, so it lands on the same persistent /data mount."""
    return os.path.join(soularr.beets_config_dir or "/data/beets", "verdicts.jsonl")


def discarded_log_path():
    """Path to the log the `discard_weak` beets plugin appends to, one line per
    album it disposed of.

    Beside needs_review.log and verdicts.jsonl in the beets config dir, on the
    same persistent /data mount. Soularr reads it back offset-scoped (see
    _assign_discards) to tell a discarded album apart from an imported one --
    both leave no audio in staging.
    """
    return os.path.join(soularr.beets_config_dir or "/data/beets", "discarded.log")


# A staging folder carrying this file is never disposed of by the `discard_weak`
# plugin, whatever beets thought of it. MUST match discard_weak.SENTINEL; the
# two are separate constants because the plugin may not import this package.
NO_DISCARD_SENTINEL = ".no-discard"


def write_no_discard_sentinel(folder):
    """Mark `folder` as exempt from discarding. True on success.

    Written for an album whose tracks an interrupted earlier run already partly
    imported. The remainder reaches beets SHORT, parks on missing tracks, and
    would therefore be deleted outright under `discard_track_count` -- which
    would destroy the only remaining copy of the half of the album that is not
    in the library. The plugin cannot know that history; Soularr can.

    A folder that does not exist is not a failure: recovery re-drives an album
    whose tracks a previous run already consumed, and there is then nothing
    staged to protect. Saying so at error level would be both alarming and
    untrue -- the warning below is about a folder we CAN see and cannot write.
    """
    if not os.path.isdir(folder):
        logger.debug(
            "beets: no staging folder at %s; no discard exemption needed.", folder)
        return False
    try:
        with open(os.path.join(folder, NO_DISCARD_SENTINEL), "w",
                  encoding="utf-8") as fh:
            fh.write(
                "An earlier interrupted run already imported part of this album.\n"
                "Do not discard the remainder.\n")
        return True
    except OSError:
        logger.error(
            "beets: could not write %s into %s. This album is PARTIAL and "
            "would be discarded rather than parked if it fails on track count. "
            "Check permissions on the staging dir.",
            NO_DISCARD_SENTINEL, folder, exc_info=True,
        )
        return False


def remove_no_discard_sentinel(folder):
    """Remove the exemption marker, if present. Never raises.

    Called after the import so the marker does not outlive the run that needed
    it: left behind, it is a stray file in a staging folder that publishing and
    the empty-wrapper sweep would then have to reason about.
    """
    try:
        os.remove(os.path.join(folder, NO_DISCARD_SENTINEL))
    except OSError:
        pass


# One `beet config` subprocess per process lifetime, not per import.
_verdict_preflight_done = False


def verdict_preflight(config_dir):
    """Warn once if the verdict-telemetry plugin is not actually loaded.

    run.sh and _ensure_beets_config both refuse to overwrite an existing
    /data/beets/config.yaml, so a deploy that predates the plugin keeps a config
    with no `soularr_verdict` in it — and the failure is silent: beets imports
    normally and simply records nothing.

    The check is functional rather than a scan of the `plugins:` list: `beet
    config -d` dumps the merged config INCLUDING each loaded plugin's registered
    defaults, so a top-level `soularr_verdict:` key appears if and only if the
    plugin was imported and instantiated. A plugin that is named but fails to
    import therefore reads as missing, which is the honest answer.

    Advisory only. Any failure to run `beet` is logged at debug and treated as
    "can't tell" — the preflight never blocks an import and never raises.
    """
    global _verdict_preflight_done
    if _verdict_preflight_done:
        return
    _verdict_preflight_done = True
    try:
        result = soularr.subprocess.run(
            ["beet", "config", "-d"],
            env={**os.environ, "BEETSDIR": config_dir},
            capture_output=True, text=True, timeout=60,
        )
    except Exception:
        logger.debug(
            "beets: could not run `beet config -d` for the verdict preflight",
            exc_info=True,
        )
        return
    for line in (result.stdout or "").splitlines():
        if line.startswith("soularr_verdict:"):
            return
    logger.warning(
        "beets: import verdict telemetry is NOT active — %s/config.yaml does not "
        "load the soularr_verdict plugin, so nothing is being recorded and "
        "`python -m soularr.review --summary` will have no data. Add these two "
        "lines to it:\n"
        "    pluginpath: [/app/beets/pluginpath]\n"
        "    plugins: scrub deezer musicbrainz discogs duplicates soularr_verdict lyrics",
        config_dir,
    )


_discard_preflight_done = False


def discard_preflight(config_dir):
    """Warn once if discarding is configured but the plugin is not loaded.

    Same failure shape verdict_preflight exists for, with a worse consequence
    reversed: /data/beets/config.yaml is seeded once and never reconciled, so an
    install that predates discard_weak has no `discard_weak` on its plugins
    line. The overlay then carries a policy nothing reads, and every album parks
    as before -- silently. That is the benign direction, but an operator who
    believes discarding is on and finds their review queue still full deserves
    to be told why.

    Advisory only: it never disables anything and never raises.
    """
    global _discard_preflight_done
    if _discard_preflight_done or not soularr.discard_weak_matches:
        return
    _discard_preflight_done = True
    try:
        result = soularr.subprocess.run(
            ["beet", "config", "-d"],
            env={**os.environ, "BEETSDIR": config_dir},
            capture_output=True, text=True, timeout=60,
        )
    except Exception:
        logger.debug(
            "beets: could not run `beet config -d` for the discard preflight",
            exc_info=True)
        return
    for line in (result.stdout or "").splitlines():
        if line.startswith("discard_weak:"):
            return
    logger.warning(
        "beets: [Import] discard_weak_matches is ON, but %s/config.yaml does "
        "not load the `discard_weak` plugin — so nothing is being discarded "
        "and every album still parks for review. Add it to the plugins line:\n"
        "    plugins: scrub deezer musicbrainz discogs duplicates "
        "soularr_verdict lyrics discard_weak",
        config_dir,
    )


# Settings the IMAGE is the authority on. The live config is deliberately
# operator-editable, so a difference is not a fault by itself — these are the
# ones where a difference breaks something without saying so:
#   directory       must match [Slskd] processed_dir, or albums are filed where
#                   nothing downstream looks.
#   import.move     copy-vs-move changes what is left in the staging folder.
#   import.write    tag writing is what puts the MusicBrainz IDs Seekr's scan
#                   matches on into the files. Off, imports still "succeed".
#   import.quiet    off, beets waits on a prompt nobody is there to answer.
#   quiet_fallback  decides what happens to a weak match: skip (park it) vs
#                   asis (file it under whatever the tags happened to say).
#
# `directory` is deliberately NOT here. It is deploy-specific -- it has to equal
# processed_dir, which differs per install -- so comparing it with the image warns
# on every correctly configured deploy (observed: the image ships /processed while
# the test environment correctly uses /media/completed). It is checked against
# processed_dir instead, which is the invariant that actually matters.
_DRIFT_KEYS = (
    ("import", "move"),
    ("import", "write"),
    ("import", "quiet"),
    ("import", "quiet_fallback"),
)

_MISSING = object()

# One comparison per process lifetime, like the verdict preflight.
_config_drift_preflight_done = False


def _plugin_names(value):
    """beets accepts `plugins:` as a space-separated string or a YAML list."""
    if isinstance(value, str):
        return set(value.split())
    if isinstance(value, (list, tuple)):
        return {str(v) for v in value}
    return set()


def _dig(cfg, path):
    """cfg[path[0]][path[1]]... or _MISSING."""
    node = cfg
    for part in path:
        if not isinstance(node, dict) or part not in node:
            return _MISSING
        node = node[part]
    return node


def compare_beets_config(image_cfg, live_cfg, processed_dir=None):
    """Drift messages between the image's beets config and the live one.

    Reports only what breaks silently: a plugin the image ships that the live
    config never gained, and a load-bearing setting whose value changed or went
    missing. Anything the operator ADDED is theirs and stays quiet — a warning
    that fires on every legitimate edit is a warning nobody reads.
    """
    drift = []
    image_cfg = image_cfg if isinstance(image_cfg, dict) else {}
    live_cfg = live_cfg if isinstance(live_cfg, dict) else {}
    if processed_dir is None:
        processed_dir = soularr.processed_dir

    # beets stores an item's path RELATIVE to `directory`, so a `directory` that
    # disagrees with processed_dir makes every published path resolve somewhere
    # that does not exist -- and Soularr would be publishing albums beets then
    # cannot find. Compared against the deploy, never against the image.
    live_directory = live_cfg.get("directory")
    if processed_dir and isinstance(live_directory, str) and live_directory:
        if os.path.normpath(live_directory) != os.path.normpath(processed_dir):
            drift.append(
                "directory is %r here but processed_dir is %r; beets resolves every "
                "stored path against the former, so they must agree"
                % (live_directory, processed_dir)
            )

    # Only its ABSENCE is reported, never a different value: relocating the
    # library is a legitimate operator edit, while losing the key entirely sends
    # beets to its silent `<BEETSDIR>/library.db` default -- a second, empty
    # library that Seekr's scan never reads. The overlay pins the library so this
    # can no longer misfile an import, but the config has still lost something and
    # saying so once beats the operator meeting it as a beets error naming a path
    # they never configured.
    if image_cfg.get("library") and not live_cfg.get("library"):
        drift.append(
            "library is not set here; beets would fall back to <BEETSDIR>/library.db "
            "(the run-time overlay pins %r instead)" % image_cfg["library"]
        )

    missing_plugins = _plugin_names(image_cfg.get("plugins")) - _plugin_names(live_cfg.get("plugins"))
    if missing_plugins:
        drift.append(
            "plugins the image loads but this config does not: "
            + " ".join(sorted(missing_plugins))
        )

    for path in _DRIFT_KEYS:
        want = _dig(image_cfg, path)
        if want is _MISSING:
            continue  # the image does not set it, so there is nothing to drift from
        got = _dig(live_cfg, path)
        name = ".".join(path)
        if got is _MISSING:
            drift.append(f"{name} is not set here; the image sets it to {want!r}")
        elif got != want:
            drift.append(f"{name} is {got!r} here; the image ships {want!r}")
    return drift


def config_drift_preflight(config_dir):
    """Warn once if the live beets config has drifted from the image's.

    /data/beets/config.yaml is seeded on first boot and NEVER updated by an image
    rebuild, so a long-lived deploy keeps running whatever it was seeded with.
    That has cost two investigations already: a stale `plugins:` list produced 0
    candidates for every album (read as a 100% park rate, i.e. a matcher bug),
    and a config predating soularr_verdict recorded no telemetry while looking
    healthy.

    Advisory only, like verdict_preflight: an absent or unparseable config on
    either side is "can't tell", logged at debug, and never raises.
    """
    global _config_drift_preflight_done
    if _config_drift_preflight_done:
        return
    _config_drift_preflight_done = True
    live_path = os.path.join(config_dir, "config.yaml")
    try:
        import yaml  # a beets dependency; only present when the backend is installed

        with open(_IMAGE_BEETS_CONFIG, encoding="utf-8") as fh:
            image_cfg = yaml.safe_load(fh)
        with open(live_path, encoding="utf-8") as fh:
            live_cfg = yaml.safe_load(fh)
    except Exception:
        logger.debug(
            "beets: could not compare %s with the image config at %s",
            live_path, _IMAGE_BEETS_CONFIG, exc_info=True,
        )
        return

    drift = compare_beets_config(image_cfg, live_cfg)
    if not drift:
        return
    logger.warning(
        "beets: %s has drifted from the config this image ships. It is seeded "
        "once and never updated by a rebuild, so these differences persist "
        "silently:\n    %s\n"
        "Edit that file (or delete it to be re-seeded) if the difference was "
        "not deliberate; the image copy is at %s.",
        live_path, "\n    ".join(drift), _IMAGE_BEETS_CONFIG,
    )


def _audio_files_present(folder):
    """True if any audio file (by extension) remains anywhere under `folder`."""
    for _root, _dirs, names in os.walk(folder):
        for name in names:
            ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
            if ext in _AUDIO_EXTENSIONS:
                return True
    return False


def _ensure_beets_config(config_dir):
    """
    Seed the image-baked beets config into config_dir if it has none, so `beet`
    never runs against an unconfigured dir. Idempotent (never overwrites an existing
    config, so operator edits are preserved) and best-effort: a missing image seed
    (e.g. a non-Docker dev run) or a copy error is logged and left for beets to
    resolve via its own config lookup.
    """
    target = os.path.join(config_dir, "config.yaml")
    if os.path.exists(target):
        return
    if not os.path.exists(_IMAGE_BEETS_CONFIG):
        logger.debug(
            "beets: no config at %s and no image seed at %s; letting beets resolve "
            "its own config.", target, _IMAGE_BEETS_CONFIG,
        )
        return
    try:
        os.makedirs(config_dir, exist_ok=True)
        shutil.copyfile(_IMAGE_BEETS_CONFIG, target)
        logger.info("beets: seeded config into %s", target)
    except OSError:
        logger.exception("beets: could not seed config into %s", config_dir)


def review_queue_snapshot(review_dir, limit=None):
    """
    List the album folders currently sitting in `review_dir` (needs_review_dir):
    the LIVE manual-import queue. Unlike the stats-history "review" list, an album
    an operator has since imported (and thus removed from the folder) drops off.

    Returns {"configured": bool, "albums": [...], "total": int}, albums
    newest-parked first, each carrying the folder name, file/audio counts, total
    bytes, and the parked-at folder mtime (stats TS format, so UIs can render it
    like recorded_at). A falsy review_dir reports configured=False; a configured
    but missing/unreadable dir is an empty queue. Best-effort and read-only —
    this feeds an API endpoint, so OS errors yield an empty/partial listing,
    never an exception.

    `limit` caps the LIST only; `total` always reports the real queue depth. Both
    matter: the Import activity page pages through the list, while the Downloader
    panel renders a "Needs review" count from the same payload, and a count
    derived from a truncated list would silently stick at the limit.

    Ordering is settled from folder mtimes BEFORE anything is walked, so a
    truncated folder costs one getmtime rather than a recursive walk. That is the
    point of the cap: each of these folders holds a whole album, and this runs on
    every 60s poll of every stack.
    """
    if not review_dir:
        return {"configured": False, "albums": [], "total": 0}
    result = {"configured": True, "albums": [], "total": 0}
    try:
        entries = os.listdir(review_dir)
    except OSError:
        return result
    parked = []
    for name in entries:
        folder = os.path.join(review_dir, name)
        if not os.path.isdir(folder):
            continue
        try:
            mtime = os.path.getmtime(folder)
        except OSError:
            # Undatable, so it sorts last — as it did when the sort key was a
            # parked_at of None.
            mtime = None
        parked.append((name, folder, mtime))
    result["total"] = len(parked)
    parked.sort(key=lambda p: (p[2] is not None, p[2] or 0), reverse=True)
    if limit is not None:
        parked = parked[:limit]
    albums = []
    for name, folder, mtime in parked:
        files = audio = 0
        total_bytes = 0
        parked_at = None
        if mtime is not None:
            try:
                parked_at = datetime.fromtimestamp(mtime).strftime(
                    "%Y-%m-%dT%H:%M:%S")
            except (OverflowError, ValueError, OSError):
                pass
        for root, _dirs, names in os.walk(folder):
            for fname in names:
                files += 1
                ext = fname.rsplit(".", 1)[-1].lower() if "." in fname else ""
                if ext in _AUDIO_EXTENSIONS:
                    audio += 1
                try:
                    total_bytes += os.path.getsize(os.path.join(root, fname))
                except OSError:
                    pass
        albums.append({
            "folder": name,
            "files": files,
            "audio_files": audio,
            "bytes": total_bytes,
            "parked_at": parked_at,
        })
    result["albums"] = albums
    return result


def _log_size(log_path):
    """Byte offset of the end of the needs-review log, or None when it can't be read.

    0 means "the log does not exist yet" — a real answer, and the usual one on a
    first run. An OS error is NOT that answer, and must not share its value:
    reporting 0 for a log that exists but could not be sized makes _assign_tags
    read the whole append-only file from byte 0 and apply a line from an EARLIER
    run as this run's verdict (see its docstring — reading only the bytes this run
    appended is the entire point). That verdict decides whether an album is
    diverted to duplicates_dir, where an operator never reviews it again, or
    parked in needs_review_dir.

    None means "offset unknown", which _assign_tags degrades to assigning no tags
    at all — the outcome the module already documents as safe.
    """
    try:
        return os.path.getsize(log_path)
    except FileNotFoundError:
        return 0
    except OSError:
        logger.warning(
            "beets: could not size %s; this run's import tags will be skipped "
            "rather than risk reading an earlier run's verdict.",
            log_path, exc_info=True,
        )
        return None


def _assign_tags(entries, log_path, offset):
    """Record on each entry the tag beets wrote for it after byte `offset`.

    The log is append-only and deliberately never pruned, so the same album can
    appear in it from earlier runs with a different outcome. Reading only the bytes
    THIS run appended is what keeps a stale line from being read as today's verdict.

    Matching is by exact path first and folder basename second: beets logs the path
    it was handed, so the exact match is the normal case, and the basename fallback
    absorbs any normalising it may do without needing to predict it. A line that is
    not about an album (beets' "import started ..." banner) yields a key no staging
    folder matches, so it costs nothing to leave in.

    Best-effort — a log that cannot be read leaves every tag None, which classifies
    as it did before any of this existed. `offset` is None when _log_size could not
    determine where this run's lines start; reading from 0 in that case would
    resurrect an earlier run's tag, so no tag is assigned at all.
    """
    if offset is None:
        return
    try:
        with open(log_path, "rb") as fh:
            fh.seek(offset)
            chunk = fh.read()
    except OSError:
        logger.debug("beets: could not read %s for import tags", log_path, exc_info=True)
        return
    by_path, by_base = {}, {}
    for raw in chunk.decode("utf-8", "replace").splitlines():
        tag, _, path = raw.strip().partition(" ")
        path = path.strip()
        if not path:
            continue
        by_path[path] = tag
        by_base[os.path.basename(os.path.normpath(path))] = tag
    for entry in entries:
        entry.tag = by_path.get(entry.folder) or by_base.get(
            os.path.basename(os.path.normpath(entry.folder)))


# Tags the discard plugin writes for an album it actually disposed of. A
# `would-` tag is a dry run: the album is still in staging and still parks, so
# it must NOT be read as a discard.
#
# MUST hold every class discard_weak.classify() can return, because the plugin
# logs the class as the tag. `no_candidates` is in here even though it only
# fires under the non-default `discard_no_candidates`: leaving it out does not
# make that policy safe, it makes it SILENT -- the album is deleted, staging is
# empty, no tag matches, and beets_import_album's audio check then accounts the
# deletion as a successful import.
_DISCARD_TAGS = frozenset({"no_candidates", "track_count", "distance"})


def _assign_discards(entries, log_path, offset):
    """Record on each entry the class the discard plugin disposed it under.

    Deliberately the same shape as _assign_tags, against a different log, and
    for the same reason: the file is append-only and never pruned, so the same
    album appears in it from earlier runs. Reading only the bytes THIS run
    appended is what stops a stale line being read as today's disposal -- and
    here that would mean recording an album as deleted while it is still in
    staging, then dropping it from the wanted list.

    Best-effort in the same direction as _assign_tags: anything that cannot be
    read leaves every entry's `discarded` None, which classifies the album the
    way it did before this existed.
    """
    if offset is None:
        return
    try:
        with open(log_path, "rb") as fh:
            fh.seek(offset)
            chunk = fh.read()
    except OSError:
        logger.debug("beets: could not read %s for discards", log_path, exc_info=True)
        return
    by_path, by_base, logged = {}, {}, []
    for raw in chunk.decode("utf-8", "replace").splitlines():
        tag, _, path = raw.strip().partition(" ")
        path = path.strip()
        if not path or tag not in _DISCARD_TAGS:
            continue
        by_path[path] = tag
        by_base[os.path.basename(os.path.normpath(path))] = tag
        logged.append((path, tag))
    for entry in entries:
        entry.discarded = (
            by_path.get(entry.folder)
            or by_base.get(os.path.basename(os.path.normpath(entry.folder)))
            # Third: a logged path UNDER this entry's folder. beets makes its own
            # import tasks out of what it finds below the path it was handed, so a
            # staged album holding a single audio-bearing subfolder produces a task
            # whose path is that subfolder -- and the plugin logs, and disposes of,
            # exactly that. Neither the exact nor the basename match sees it, and
            # without this the album's audio is gone while `discarded` stays None,
            # which the audio check below then reads as a successful import.
            or _discard_under(entry.folder, logged))


def _discard_under(folder, logged):
    """The tag of the first logged disposal that sits inside `folder`, or None."""
    prefix = os.path.normpath(folder) + os.sep
    for path, tag in logged:
        if os.path.normpath(path).startswith(prefix):
            return tag
    return None


def _invoke_beets(entries, config_dir, budget=None):
    """
    Run one `beet import -q` over `entries`' folders and return the CompletedProcess.

    Also records each entry's `-l` log tag for the run (see _assign_tags), which is
    how a duplicate — an album beets skipped because the library already has it — is
    told apart from a weak match. Both leave the audio sitting in staging.

    `budget` further caps the timeout (seconds). The per-album retries that follow a
    failed batch share one deadline, so their combined lock hold stays inside
    BEET_BATCH_TIMEOUT_MAX instead of each claiming a fresh BEET_IMPORT_TIMEOUT.

    Raises RuntimeError for the two failures that are about the invocation itself
    rather than about any one album (`beet` missing, or the whole run hanging), so
    the caller can apply them to every album in the batch without retrying.
    """
    folders = [e.folder for e in entries]
    # `-l` records WHY each album is left unimported (skip / duplicate / error) into
    # the needs-review log, which the on-demand `soularr.review` tool later walks to
    # drive a manual `beet import`. The CLI flag overrides config.yaml's `log:` so the
    # location is guaranteed even against an already-seeded, unedited config.
    log_path = needs_review_log_path()
    cmd = ["beet"]
    # Same reasoning as `-l` above, for the same reason: /data/beets/config.yaml is
    # seeded once and never updated by a rebuild, so a `directory:` that has to be
    # right for correctness would be absent on every existing deploy. `-c` layers an
    # overlay over the seeded config, so Soularr owns the staging path outright and
    # an operator's edits to the rest of their config are untouched.
    overlay = _write_beets_overlay(config_dir, soularr.beets_staging_dir)
    if overlay:
        cmd += ["-c", overlay]
    cmd += ["import", "-q", "-l", log_path]
    # Tier A. _take_batch guarantees an ID-directed album is alone in its batch,
    # because beets applies these to EVERY task in the run -- so `entries` is a
    # single album whenever search_ids is non-empty.
    search_ids = entries[0].search_ids if len(entries) == 1 else []
    for mbid in search_ids:
        cmd += ["--search-id", mbid]
    if search_ids:
        logger.info(
            "beets: tier A -- offering %d release id(s) for %s; no MusicBrainz "
            "search will be issued for it", len(search_ids), folders[0],
        )
    cmd += folders
    env = {**os.environ, "BEETSDIR": config_dir}
    timeout = min(BEET_IMPORT_TIMEOUT * len(folders), BEET_BATCH_TIMEOUT_MAX)
    if budget is not None:
        timeout = min(timeout, budget)
    # BOTH offsets are read before the run, not after: they mark where this
    # run's lines start in two append-only logs neither of which is ever pruned.
    discard_log = discarded_log_path()
    offset = _log_size(log_path)
    discard_offset = _log_size(discard_log)
    try:
        result = soularr.subprocess.run(
            cmd, env=env, capture_output=True, text=True, timeout=timeout,
        )
    except FileNotFoundError as exc:
        # `beet` binary missing (beets not installed in the image). A hard error:
        # every album would fail identically, so surface it loudly via the caller.
        raise RuntimeError("beets is not installed (`beet` not found on PATH)") from exc
    except soularr.subprocess.TimeoutExpired as exc:
        raise RuntimeError(
            f"beets import timed out after {timeout}s: {', '.join(folders)}"
        ) from exc
    _assign_tags(entries, log_path, offset)
    _assign_discards(entries, discard_log, discard_offset)
    return result


def _log_beets_output(result):
    if result.stdout:
        logger.debug("beets stdout: %s", result.stdout.strip())
    if result.stderr:
        logger.debug("beets stderr: %s", result.stderr.strip())


# beets' own default templates. Used only when the live config defines no `paths`
# of its own: an overlay must prefix EVERY template beets might pick, because a key
# it does not mention keeps the unprefixed default from the layer below, and an
# album published without its wrapper lands at a depth the sweep cannot read.
_DEFAULT_BEETS_PATHS = {
    "default": "$albumartist/$album%aunique{}/$track $title",
    "singleton": "$artist/Non-Album/$title",
    "comp": "Various Artists/$album%aunique{}/$track $title",
}

# Each album is staged under a directory named for its beets album id, so no two
# albums in one run can share a destination however their names sanitize. A
# singleton has no album_id (it belongs to no album), so it takes the item id --
# both are unique per publishable unit, which is all the wrapper needs to be.
_STAGING_WRAPPER = "$album_id"
_SINGLETON_WRAPPER = "$id"


def _staging_paths(config_dir):
    """The live config's `paths`, each prefixed with a per-album wrapper directory.

    Derived from the operator's own templates rather than hardcoded: the path
    BELOW the wrapper is what the album is finally called, so hardcoding it here
    would silently rename every published folder for anyone who has customised
    `paths`.
    """
    paths = dict(_DEFAULT_BEETS_PATHS)
    try:
        import yaml

        with open(os.path.join(config_dir, "config.yaml"), encoding="utf-8") as fh:
            live = yaml.safe_load(fh) or {}
        if isinstance(live.get("paths"), dict):
            paths.update({k: v for k, v in live["paths"].items() if isinstance(v, str)})
    except Exception:
        logger.debug("beets: could not read `paths` from the live config; using defaults",
                     exc_info=True)
    return {
        key: "%s/%s" % (_SINGLETON_WRAPPER if key == "singleton" else _STAGING_WRAPPER,
                        template)
        for key, template in paths.items()
    }


def _yaml_quote(value):
    return '"%s"' % str(value).replace("\\", "/").replace('"', '\\"')


def library_overlay_yaml(config_dir=None):
    """The `library:` line pinning the beets library DB. Never empty.

    beets falls back to `<BEETSDIR>/library.db` -- silently, with no warning --
    whenever the user config is missing or has no `library:` key: confuse adds
    that source with optional=True and skips it via os.path.isfile, which is also
    False when the stat itself fails. An import that takes that fallback lands in
    a second, empty library that Seekr's scan never reads, while looking like it
    worked.

    Pinning it in the overlay closes that. The value is READ FROM the live config
    (beets_library_path), so an operator who deliberately relocated their library
    keeps it -- this exists to stop the silent default, not to impose the image's
    value. Shared by both `beet -c` overlay writers for the same reason
    musicbrainz_overlay_yaml is.
    """
    return "library: %s\n" % _yaml_quote(beets_library_path(config_dir))


def musicbrainz_overlay_yaml(mb_host=None, mb_ratelimit=None):
    """The `musicbrainz:` block routing beets at the mirror, or "" when unset.

    Shared by both `beet -c` overlay writers -- the daemon's (below) and the
    manual review importer's (soularr.review._run_beet_import). They are separate
    files written by separate processes, and the manual path spent its whole life
    talking to musicbrainz.org because the routing lived only in the daemon's
    writer. Keeping the block itself in one place is what stops that recurring:
    the two overlays differ in what they stage and whether they prompt, never in
    where they look albums up.
    """
    if mb_host is None:
        mb_host = soularr.musicbrainz_host
    if mb_ratelimit is None:
        mb_ratelimit = soularr.musicbrainz_ratelimit
    if not mb_host:
        return ""
    # beets IGNORES `ratelimit`/`https` and hard-pins 1 req/s while host is
    # literally "musicbrainz.org" (beetsplug/_utils/musicbrainz.py:597). Setting
    # host to anything else is what makes the other two keys live at all.
    #
    # search_limit is deliberately NOT set here: it changes which candidates beets
    # considers and therefore changes MATCH decisions, which needs verdict
    # telemetry to justify rather than riding along with a routing change.
    return (
        "musicbrainz:\n"
        "    host: %s\n"
        "    https: no\n"
        "    ratelimit: %d\n"
        "    ratelimit_interval: 1\n"
    ) % (_yaml_quote(mb_host), int(mb_ratelimit))


def staging_overlay_yaml(config_dir, staging_root):
    """The `directory:` + `paths:` block staging the import, or "" when staging is off.

    Shared by both `beet -c` overlay writers for the same reason
    library_overlay_yaml and musicbrainz_overlay_yaml are -- and this block is why
    that reason is not theoretical. The two writers hand-copied it, and the copies
    had drifted: each applied HALF of _yaml_quote, and opposite halves. The reviewer
    escaped quotes in the path templates but left separators alone; the daemon did
    both to both. So the same processed_dir could yield a valid overlay on the
    automated path and a broken one by hand -- the identical shape of the defect
    that left hand imports talking to musicbrainz.org, one line further down the
    same function.

    Both values go through _yaml_quote: `directory` and every template are YAML
    scalars beets parses, where a backslash is an escape and an unescaped quote ends
    the string early.
    """
    if not staging_root:
        return ""
    out = ["directory: %s\n" % _yaml_quote(staging_root), "paths:\n"]
    for key, template in sorted(_staging_paths(config_dir).items()):
        out.append("  %s: %s\n" % (key, _yaml_quote(template)))
    return "".join(out)


def discard_overlay_yaml():
    """The `discard_weak:` block, or "" when discarding is off.

    Lives in the run-time overlay rather than /data/beets/config.yaml for the
    reason _write_beets_overlay documents: that file is seeded once and never
    reconciled, so a policy written there would be absent on every existing
    deploy -- and a discard policy that silently fails to apply is the benign
    direction, but one that silently applies STALE values is not.

    `sources` is the rail-2 allowlist, and it is the DOWNLOAD dir alone.

    Two different things are called staging here, and conflating them is a
    deletion bug. The album beets is asked to import sits at
    <slskd_download_dir>/.staging/<album_id>/<folder> (importer.py:690) -- that
    is the source, and it is what may be discarded. `beets_staging_dir` is the
    opposite: it is where beets FILES albums it imported successfully, before
    publish_staged_albums renames them into processed_dir. Listing it here would
    make finished albums awaiting publication eligible for deletion.

    The download dir rather than its `.staging` subdirectory because an album
    imported before the staging scope dir existed is staged directly in the
    download dir (see soularr_verdict._split_staging_path's legacy note).
    """
    if not soularr.discard_weak_matches:
        return ""
    dest = "" if soularr.delete_discards else (soularr.discard_dir or "")
    out = [
        "discard_weak:\n",
        "  enabled: yes\n",
        "  max_distance: %s\n" % float(soularr.discard_max_distance),
        "  no_candidates: %s\n" % (
            "discard" if soularr.discard_no_candidates else "park"),
        "  track_count: %s\n" % (
            "discard" if soularr.discard_track_count else "park"),
        "  dest: %s\n" % _yaml_quote(dest),
        "  log: %s\n" % _yaml_quote(discarded_log_path()),
        "  dry_run: %s\n" % ("yes" if soularr.discard_dry_run else "no"),
    ]
    if soularr.slskd_download_dir:
        out.append("  sources:\n")
        out.append("    - %s\n" % _yaml_quote(soularr.slskd_download_dir))
    else:
        # An explicit empty SEQUENCE, not a bare `sources:` key. The latter is
        # YAML null, and confuse's as_str_seq() raises on it -- which the plugin
        # swallows per album, so the whole rail would be an exception rather than
        # the documented "empty list makes nothing eligible".
        out.append("  sources: []\n")
    return "".join(out)


def _write_beets_overlay(config_dir, staging_root, mb_host=None, mb_ratelimit=None):
    """Write the run-time `beet -c` overlay. Returns its path.

    Carries four things, any of which alone justifies the file:

      * the library DB, pinned so an unreadable config.yaml cannot silently
        divert the import into beets' `<BEETSDIR>/library.db` default,
      * the staging root and its per-album path templates,
      * the MusicBrainz host, pointing beets at the local mirror's forwarder, and
      * the discard policy, when [Import] discard_weak_matches is on.

    The library is always pinned, so this always writes and never returns None.
    It used to return None when neither of the other two was configured; that is
    what left the library resolving from a config file beets may not have read.

    All of it is deliberately kept out of /data/beets/config.yaml: run.sh seeds
    that file once and never reconciles it, so a rebuild does not update it. A
    setting that has to be right for correctness would therefore be absent on
    every existing deploy -- the mechanism behind both the silent-no-telemetry
    and the 100%-park incidents.
    """
    if mb_host is None:
        mb_host = soularr.musicbrainz_host
    if mb_ratelimit is None:
        mb_ratelimit = soularr.musicbrainz_ratelimit
    path = os.path.join(config_dir, "soularr_staging.yaml")
    try:
        os.makedirs(config_dir, exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(library_overlay_yaml(config_dir))
            fh.write(musicbrainz_overlay_yaml(mb_host, mb_ratelimit))
            fh.write(staging_overlay_yaml(config_dir, staging_root))
            fh.write(discard_overlay_yaml())
    except OSError:
        logger.exception(
            "beets: could not write the run-time overlay at %s; this run would "
            "import straight into the destination, so it is being left to fail "
            "instead.", path,
        )
        raise
    return path


def _write_staging_overlay(config_dir, staging_root):
    """Back-compat alias: the staging half only, for callers that predate the
    MusicBrainz host override."""
    return _write_beets_overlay(config_dir, staging_root, mb_host="", mb_ratelimit=4)


def beets_library_path(config_dir=None):
    """The beets library DB, read from the live config (default /data/musiclibrary.db)."""
    default = "/data/musiclibrary.db"
    config_dir = config_dir or soularr.beets_config_dir or "/data/beets"
    try:
        import yaml

        with open(os.path.join(config_dir, "config.yaml"), encoding="utf-8") as fh:
            live = yaml.safe_load(fh) or {}
        library = live.get("library")
        return library if isinstance(library, str) and library else default
    except Exception:
        logger.debug("beets: could not read `library` from the live config", exc_info=True)
        return default


def _repath_one(stored, old_dir, new_dir, staging_root, dest_root):
    """The stored path an item should have after its album moved, or None.

    beets stores a path RELATIVE to `directory:` when the file sits under it, and
    absolute otherwise -- so during a staged import the stored value is relative to
    the STAGING root, while every later `beet` invocation resolves it against
    `directory:` in config.yaml, i.e. the destination. Left alone, the wrapper
    component ends up baked into the resolved path and every file appears to live
    at <destination>/<album id>/... , which is nowhere.

    Both forms are handled: a relative path is re-based on the destination root, an
    absolute one is rewritten whole. Relative paths keep beets' forward slashes.
    """
    if not isinstance(stored, bytes) or not stored:
        return None
    text = os.fsdecode(stored)
    absolute = os.path.isabs(text)
    resolved = text if absolute else os.path.join(staging_root, text.replace("/", os.sep))
    try:
        rest = os.path.relpath(resolved, old_dir)
    except ValueError:  # different drives on Windows
        return None
    if rest == os.curdir or rest.startswith(os.pardir + os.sep) or rest == os.pardir:
        return None  # not under the album we just moved
    moved = os.path.join(new_dir, rest)
    if absolute:
        return os.fsencode(moved)
    return os.fsencode(os.path.relpath(moved, dest_root).replace(os.sep, "/"))


def _repath_beets_library(library_db, album_id, old_dir, new_dir, staging_root, dest_root):
    """Point beets' library at where an album actually is after we renamed it.

    beets is a database with file paths in it. Publishing by renaming the album's
    directory is invisible to it, so items.path and albums.artpath keep describing
    the staging layout. Imports still work -- the duplicate check keys on
    (albumartist, album), not on paths -- which is exactly what makes this quiet.
    What breaks is every `beet` command that touches files, and `beet update`
    REMOVES items whose files are missing, so ordinary maintenance would prune the
    library one published album at a time.

    Runs with _beets_lock held and no `beet` process alive. Paths are BLOBs, so the
    rewrite is done on bytes.

    Best-effort by design -- the files have already moved, so failing here must not
    fail the publish. It is logged loudly, because the result is a library that
    disagrees with the disk.
    """
    import sqlite3

    updated = 0
    conn = sqlite3.connect(library_db)
    try:
        with conn:
            for item_id, path in conn.execute(
                "SELECT id, path FROM items WHERE album_id = ?", (album_id,)
            ).fetchall():
                fixed = _repath_one(path, old_dir, new_dir, staging_root, dest_root)
                if fixed is None or fixed == path:
                    continue
                conn.execute("UPDATE items SET path = ? WHERE id = ?",
                             (sqlite3.Binary(fixed), item_id))
                updated += 1
            art = conn.execute(
                "SELECT artpath FROM albums WHERE id = ?", (album_id,)
            ).fetchone()
            if art:
                fixed = _repath_one(art[0], old_dir, new_dir, staging_root, dest_root)
                if fixed is not None and fixed != art[0]:
                    conn.execute("UPDATE albums SET artpath = ? WHERE id = ?",
                                 (sqlite3.Binary(fixed), album_id))
    finally:
        conn.close()
    return updated


def _follow_publish_in_library(wrapper, album_dir, published_dir, staging_root, dest_root):
    """Update beets' library for a just-published album. Never raises."""
    try:
        album_id = int(wrapper)
    except (TypeError, ValueError):
        logger.warning(
            "beets: staging wrapper %r is not an album id, so beets' library still "
            "points at %s for this album. `beet update` would drop it.",
            wrapper, album_dir,
        )
        return
    library_db = beets_library_path()
    try:
        if not _repath_beets_library(library_db, album_id, album_dir, published_dir,
                                     staging_root, dest_root):
            logger.warning(
                "beets: no library rows were re-pointed for album %s; its files are at "
                "%s but beets may still believe they are at %s.",
                album_id, published_dir, album_dir,
            )
    except Exception:
        logger.exception(
            "beets: published album %s to %s but could not update %s. beets' library "
            "now points at a path that no longer exists -- do NOT run `beet update` "
            "until this is corrected, it removes items whose files are missing.",
            album_id, published_dir, library_db,
        )


def _rename_works(staging_root, dest_root):
    """Whether a directory can actually be RENAMED from staging to the destination.

    This performs the operation rather than comparing devices, and that is not
    fussiness. MEASURED on Docker: two bind mounts of sibling host directories
    report the SAME st_dev, and os.rename between them still fails with EXDEV --
    rename(2) requires one mount point, not merely one device. A device comparison
    therefore approves a layout in which renaming is impossible, `shutil.move`
    quietly falls back to copy-then-delete, and the partially-written album this
    whole mechanism exists to prevent is back, with nothing to say so.

    The probe directory is hidden and removed immediately; it holds no files, so a
    reader walking the destination for albums never sees it.
    """
    probe = ".soularr-rename-probe-%d" % os.getpid()
    src = os.path.join(staging_root, probe)
    dst = os.path.join(dest_root, probe)
    try:
        os.makedirs(src, exist_ok=True)
    except OSError:
        logger.exception("beets: could not create a rename probe in %s", staging_root)
        return False
    try:
        os.rename(src, dst)
    except OSError:
        shutil.rmtree(src, ignore_errors=True)
        return False
    shutil.rmtree(dst, ignore_errors=True)
    return True


# How deep an album directory can sit below its staging wrapper. beets' path
# templates are `<artist>/<album>/...` by universal convention (the shipped
# `default` and `comp` both are), so two levels is the album and anything below it
# belongs TO the album.
#
# The cap is what stops the descent running past the album into a disc folder,
# for a template like `$albumartist/$album/$disc/$track` whose single-disc albums
# hold exactly one subdirectory and no files. Without it the disc folder becomes
# the unit that gets moved -- which files the tracks correctly but makes a
# colliding release park as `Album/01 (2)`, INSIDE the occupant's album directory.
# Two releases would then share one `Artist/Album`, which is the exact bug the
# per-album wrapper exists to prevent, reintroduced by a template shape.
_MAX_ALBUM_DEPTH = 2


def _album_root(wrapper_dir):
    """The one album directory beneath a staging wrapper, or None.

    Descends while there is nothing but a single subdirectory, so it stops at the
    album rather than at an artist folder above it — and never descends more than
    _MAX_ALBUM_DEPTH levels, so it cannot run past the album into a disc folder
    below it. The album is the directory that first holds files, branches, or sits
    at the depth cap: `Album` for a one-level template, `Artist/Album` for the
    default, and `Artist/Album` again whether the discs beneath it are one folder
    or several.
    """
    current = wrapper_dir
    for _depth in range(_MAX_ALBUM_DEPTH):
        try:
            entries = sorted(os.listdir(current))
        except OSError:
            return None
        files = [e for e in entries if os.path.isfile(os.path.join(current, e))]
        subdirs = [e for e in entries if os.path.isdir(os.path.join(current, e))]
        if files or len(subdirs) != 1:
            break
        current = os.path.join(current, subdirs[0])
    if current == wrapper_dir:
        return None
    return current


def publish_staged_albums(staging_root, dest_root):
    """Move every finished album from the staging root into dest_root. Returns the count.

    beets does NOT publish an album atomically: ImportTask.manipulate_files is a
    per-item move loop, so the album's directory is created by the first track and
    stays partially populated until the last one lands. A reader of that directory
    -- the PN pipeline treats it as a beets inbox, one directory per album -- can
    therefore collect half an album, and did: two batches three minutes apart each
    took one track of the same two-track single.

    Importing into a staging root the reader never sees and renaming the finished
    directory into place removes the window instead of narrowing it: the album
    appears in one syscall, complete or not at all. Called with _beets_lock held,
    immediately after the `beet` process exits, so nothing is still writing.

    Each album sits under its own wrapper directory (see _staging_paths), which is
    what keeps two albums whose names sanitize together apart while they are in
    staging. The wrapper is stripped here; the path below it is beets' own and is
    preserved exactly, so the operator's `paths` still name the published folder.
    A destination that already exists is the cross-run form of that same collision
    and is parked alongside as `Album (2)`.

    Same-filesystem is checked ONCE per sweep rather than trusted, because the
    failure is silent: shutil.move across devices falls back to copy-then-delete,
    which re-creates exactly the partially-populated window. Refusing leaves the
    albums in staging, where the next sweep will find them.
    """
    if not staging_root or not dest_root or not os.path.isdir(staging_root):
        return 0
    try:
        wrappers = sorted(os.listdir(staging_root))
    except OSError:
        logger.exception("beets: could not read the staging root %s", staging_root)
        return 0
    if not wrappers:
        return 0

    try:
        os.makedirs(dest_root, exist_ok=True)
    except OSError:
        logger.exception("beets: could not create the destination %s", dest_root)
        return 0
    if not _rename_works(staging_root, dest_root):
        logger.error(
            "beets: a directory cannot be renamed from %s to %s, so publishing an "
            "album there would be a copy rather than a rename -- which is exactly "
            "the partially-written album this staging step exists to prevent. "
            "Leaving %d album(s) in staging. The two must sit under ONE mount: a "
            "separate bind mount of a sibling host directory is NOT enough, it "
            "reports the same device and still fails with EXDEV.",
            staging_root, dest_root, len(wrappers),
        )
        return 0

    published = 0
    for wrapper in wrappers:
        wrapper_dir = os.path.join(staging_root, wrapper)
        if not os.path.isdir(wrapper_dir):
            continue
        album_dir = _album_root(wrapper_dir)
        if album_dir is None:
            logger.warning(
                "beets: nothing publishable under the staging wrapper %s; leaving it "
                "for the next sweep.", wrapper_dir,
            )
            continue
        relative = os.path.relpath(album_dir, wrapper_dir)
        dest_parent = os.path.join(dest_root, os.path.dirname(relative))
        # os.rename, never shutil.move: a fallback copy would publish a directory
        # that fills up gradually, which is the bug.
        final = soularr._relocate_album_folder(album_dir, dest_parent, "processed",
                                               mover=os.rename)
        if final:
            # The files have moved; beets still thinks they are in staging. Tell
            # it before anything else reads the library.
            _follow_publish_in_library(wrapper, album_dir, final, staging_root, dest_root)
            published += 1
            _discard_empty_wrapper(wrapper_dir)
    if published:
        logger.info("beets: published %d album(s) from staging into %s", published, dest_root)
    return published


def _discard_empty_wrapper(wrapper_dir):
    """Remove a staging wrapper once its album has gone.

    Only when nothing is left in it: the wrapper is scaffolding, but deleting one
    that still holds files would destroy audio. Left behind they accumulate one
    dead directory per album imported, for the life of the deploy.
    """
    for _root, _dirs, names in os.walk(wrapper_dir):
        if names:
            logger.warning(
                "beets: files remain under %s after publishing its album; leaving it "
                "in place rather than deleting them.", wrapper_dir,
            )
            return
    shutil.rmtree(wrapper_dir, ignore_errors=True)


def _run_beets_batch(entries, config_dir):
    """
    Import every album in `entries` and resolve each one (sets .error where it
    failed, then .done). Never raises — a failure is recorded on the entries so it
    surfaces on the owning import thread.

    Called with _beets_lock held, so exactly one `beet` process runs at a time.
    """
    folders = [e.folder for e in entries]
    if len(folders) > 1:
        logger.info("beets: importing a batch of %d albums in one run", len(folders))
    # One line per album regardless of grouping: this is the "album entered beets"
    # marker, and log analysis keys off it.
    for folder in folders:
        logger.info("beets: importing %s", folder)
    try:
        result = _invoke_beets(entries, config_dir)
    except RuntimeError as exc:
        # `beet` missing or the run hung: nothing distinguishes the albums, and
        # retrying them individually would just multiply the same wait. Fail them
        # all; they stay journaled "importing" and recovery re-drives them.
        #
        # Each entry gets its OWN exception object carrying the same message. Every
        # owning thread re-raises its entry's error, and `raise` mutates
        # __traceback__ on the object it is given — so sharing one instance across
        # threads interleaves frames from unrelated imports into a single traceback,
        # in exactly the log an operator reads when beets is down.
        for entry in entries:
            entry.error = RuntimeError(str(exc))
            entry.error.__cause__ = exc.__cause__
            entry.done.set()
        return
    _log_beets_output(result)
    if result.returncode == 0:
        for entry in entries:
            entry.done.set()
        return
    if len(entries) == 1:
        entries[0].error = RuntimeError(
            f"beets import failed (exit {result.returncode}) for {folders[0]}: "
            f"{(result.stderr or result.stdout or '').strip()[:500]}"
        )
        entries[0].done.set()
        return
    # `beet` exits non-zero if ANY album in the run errored, and stops walking at
    # the failure — so the batch's other albums are either already imported or
    # never looked at. Retry each on its own so one bad album can't fail albums
    # that were fine; the per-album run's own already-imported check (no audio
    # left in staging) makes the ones beets already moved a no-op.
    logger.warning(
        "beets: batch of %d exited %d; retrying each album individually so one "
        "failure doesn't fail the rest.", len(entries), result.returncode,
    )
    # The retries run sequentially and still hold _beets_lock, so they share ONE
    # deadline. Giving each a fresh BEET_IMPORT_TIMEOUT would let a batch of 8 hold
    # the lock for 8x900s — twice BEET_BATCH_TIMEOUT_MAX, and precisely the wedge
    # that cap exists to prevent.
    deadline = soularr.time.time() + BEET_BATCH_TIMEOUT_MAX
    for entry in entries:
        _run_beets_single(entry, config_dir, deadline=deadline)


def _run_beets_single(entry, config_dir, deadline=None):
    """Import one album, resolving `entry`. Skips albums a prior (batched) run
    already moved out of staging. Never raises. `deadline` is an absolute epoch time
    shared across a fallback's retries; past it, remaining albums fail unattempted
    rather than extending the lock hold."""
    if not _audio_files_present(entry.folder):
        if entry.discarded:
            # Disposed of during the batch run. Not an import, and the tail of
            # beets_import_album reads entry.discarded — nothing to say here.
            entry.done.set()
            return
        # beets moved this album's files out of staging during the batch run that
        # then exited non-zero. Whether it imported cleanly or errored AFTER moving
        # (e.g. failed the library write on a later disc) is not knowable from here,
        # and an empty folder is the same signal either way — so it is accounted
        # imported, as it would have been on the next start's recovery pass anyway.
        # Logged at WARNING because that inference is the one place the batch's
        # non-zero exit stops being visible to the operator.
        logger.warning(
            "beets: %s has no audio left after a batch run that exited non-zero; "
            "its files were moved, so accounting it imported. Verify it landed "
            "correctly if the batch error above names it.", entry.folder,
        )
        entry.done.set()
        return
    budget = None
    if deadline is not None:
        budget = deadline - soularr.time.time()
        if budget <= 0:
            entry.error = RuntimeError(
                f"beets import not attempted for {entry.folder}: the batch retry "
                f"deadline ({BEET_BATCH_TIMEOUT_MAX}s) was exhausted by earlier albums"
            )
            entry.done.set()
            return
    try:
        result = _invoke_beets([entry], config_dir, budget=budget)
    except RuntimeError as exc:
        entry.error = exc
        entry.done.set()
        return
    _log_beets_output(result)
    if result.returncode != 0:
        entry.error = RuntimeError(
            f"beets import failed (exit {result.returncode}) for {entry.folder}: "
            f"{(result.stderr or result.stdout or '').strip()[:500]}"
        )
    entry.done.set()


def beets_import_album(staging_folder, search_ids=None):
    """
    Run `beet import -q` on `staging_folder` and classify the outcome.

    Returns one of:
      "imported"     - beets confidently matched the album and moved its tracks into
                       the beets library (processed_dir); no audio remains in staging.
      "needs_review" - beets could not confidently match it (quiet_fallback: skip),
                       so the audio is still in staging for the caller to park in
                       needs_review_dir.
      "duplicate"    - beets matched it confidently but the library ALREADY has the
                       album, so it imported nothing (in quiet mode beets answers its
                       own duplicate prompt with "Skip new"). The audio is still in
                       staging, exactly as for needs_review — but this is not a
                       metadata problem and does not belong in the review queue.
      "discarded"    - the `discard_weak` plugin judged the album not worth a
                       human's review and disposed of it during the run. No audio
                       remains in staging, exactly as for "imported" — the
                       plugin's log is the only thing that tells them apart,
                       which is why the run captured it.

    Raises RuntimeError on a hard beets failure (non-zero exit, timeout, or `beet`
    not found) so the caller leaves the album journaled "importing" for recovery
    rather than deleting it from the wanted list on a transient failure.

    Idempotent for import recovery: a missing staging folder, or one with no audio
    left, is treated as already-imported ("imported") — a prior interrupted run
    already moved the tracks — instead of re-invoking beets on nothing.

    The `beet` run itself may be shared with other albums whose import threads are
    waiting at the same time (see the batching notes at the top of this module).
    That is invisible here: this album is still classified on its own staging folder
    and still raises its own errors.
    """
    if not os.path.isdir(staging_folder) or not _audio_files_present(staging_folder):
        logger.info(
            "beets: no audio in %s (already imported by a prior run?); treating as imported.",
            staging_folder,
        )
        return "imported"

    config_dir = soularr.beets_config_dir or "/data/beets"
    soularr._ensure_beets_config(config_dir)
    soularr.verdict_preflight(config_dir)
    soularr.discard_preflight(config_dir)
    soularr.config_drift_preflight(config_dir)

    entry = _PendingImport(staging_folder, search_ids=search_ids)
    with _batch_lock:
        _batch_queue.append(entry)
    # Loop because a queue deeper than BEETS_BATCH_MAX means the batch this thread
    # takes may consist entirely of albums queued AHEAD of its own. Each pass either
    # resolves this entry or removes BEETS_BATCH_MAX entries in front of it, so the
    # queue is FIFO-drained and this terminates.
    while not entry.done.is_set():
        with _beets_lock:
            with _batch_lock:
                if entry.done.is_set():
                    # Carried by a batch another thread ran while we waited for the
                    # lock — it is already off the queue and resolved.
                    batch = []
                else:
                    batch = _take_batch(_batch_queue)
                    del _batch_queue[:len(batch)]
            if batch:
                try:
                    _run_beets_batch(batch, config_dir)
                finally:
                    # Publish here, not inside _run_beets_batch: this is still
                    # under _beets_lock (so no other `beet` is writing) and it runs
                    # on every path, including a failed or aborted batch. beets
                    # moves albums one at a time and stops at the first error, so a
                    # failed run can still have finished albums in staging -- they
                    # are complete and must not be stranded there.
                    publish_staged_albums(soularr.beets_staging_dir, soularr.processed_dir)
                    # _run_beets_batch resolves every entry itself; this is the
                    # backstop for an unexpected crash inside it. Entries are off
                    # the queue by now, so an unresolved one would leave its owning
                    # thread spinning on a batch it can never be handed again.
                    for pending in batch:
                        if not pending.done.is_set():
                            pending.error = RuntimeError(
                                f"beets import did not complete for {pending.folder} "
                                f"(batch run aborted unexpectedly)"
                            )
                            pending.done.set()
    if entry.error is not None:
        raise entry.error

    # BEFORE the _audio_files_present inference below, and that order is the
    # whole point: a discarded album leaves staging empty, exactly as a
    # successful import does, so checking audio first would record it as an
    # import that never happened.
    if entry.discarded:
        logger.warning(
            "beets: %s was DISCARDED (%s) rather than parked for review — its "
            "audio has been %s. Nothing to review.",
            staging_folder, entry.discarded,
            "deleted" if soularr.delete_discards else
            "moved to %s" % soularr.discard_dir,
        )
        return "discarded"
    # beets (move: yes) relocates a matched album's tracks out of staging. Audio
    # still present => it was left unimported, for one of two reasons that want
    # opposite handling. The folder looks identical either way; only the `-l` log
    # tag tells them apart, which is why the run captured it.
    if _audio_files_present(staging_folder):
        if (entry.tag or "").startswith("duplicate"):
            logger.info(
                "beets: %s is already in the beets library; it was NOT imported "
                "again (quiet mode answers the duplicate prompt with \"Skip new\").",
                staging_folder,
            )
            return "duplicate"
        logger.warning(
            "beets: no confident MusicBrainz match for %s; needs manual review.",
            staging_folder,
        )
        return "needs_review"
    logger.info("beets: imported %s", staging_folder)
    return "imported"
