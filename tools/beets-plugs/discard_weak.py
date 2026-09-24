"""
beets plugin: discard albums beets could not usefully match, instead of leaving
them for a human to review.

Soularr's automated `beet import -q` parks every album it cannot confidently
match. Some of those are worth a human's time; the ones whose only candidates
are unrelated artists and releases are not, and the operator's only possible
action on them is deletion. This plugin performs that deletion, so the review
queue holds only albums where reviewing can change the outcome.

It decides on `import_task_choice` and acts on `cli_exit`. Deciding on
`import_task_choice` is load-bearing for correctness: beets resolves duplicates
AFTER that event, so an album that will be skipped as a duplicate still carries
choice_flag APPLY at that moment. Considering only tasks already flagged SKIP
therefore excludes duplicates structurally, rather than by a check that could
rot. Acting on `cli_exit` keeps disposal out of the import pipeline — beets has
finished with every file by then — and gives a safe failure mode: if the `beet`
process is killed, `cli_exit` never runs and every album parks as it would have.

This module runs inside the `beet` process, NOT inside Soularr. It must import
nothing from the soularr package.

Enable it by adding both of these to the beets config:

    pluginpath: [/app/beets/pluginpath]
    plugins: scrub deezer musicbrainz discogs duplicates soularr_verdict discard_weak

Config keys (all under a top-level `discard_weak:` block):
    enabled        master switch                              (default no)
    max_distance   `distance` class: discard when worse       (default 0.85)
    no_candidates  park | discard                             (default park)
    track_count    park | discard                             (default discard)
    dest           move here; empty means delete outright     (default '')
    log            one line per disposal                      (default <config dir>/discarded.log)
    sources        rail 2: only paths strictly below these     (default [])
    dry_run        decide and log, dispose nothing            (default no)

`no_candidates` defaults to `park` deliberately. A MusicBrainz outage or a
shedding mirror produces that verdict for EVERY album in a cycle, so discarding
it would cascade an upstream outage into data loss. Setting it to `discard` is
choosing to accept that.
"""
import os
import shutil
import time

import beets
from beets.plugins import BeetsPlugin

# Classes an unimported album falls into. Deliberately the same partition
# `soularr.review.classify_verdict` uses, so the telemetry an operator reads and
# the decision this plugin makes describe albums the same way.
NO_CANDIDATES = "no_candidates"
TRACK_COUNT = "track_count"
DISTANCE = "distance"


def _is_album_task(task):
    """True only for album import tasks.

    `import_task_choice` also fires for singleton tasks and can be reached by
    sentinel tasks; neither describes an album. beets sets `is_album` False on a
    SingletonImportTask, and a SentinelImportTask leaves it True but carries no
    items. Attribute probing alone is not enough — every task has `items`.
    """
    return bool(getattr(task, "is_album", False)) and bool(getattr(task, "items", None))


def _enum_name(value):
    """Lower-cased enum member name, or None.

    Name-based rather than comparing against an imported enum member: beets has
    moved the `action` enum between modules across releases, and an ImportError
    here would disable the plugin silently. The names are stable.
    """
    name = getattr(value, "name", None)
    return name.lower() if isinstance(name, str) else None


def is_skipped(task):
    """True when beets has decided to leave this album unimported.

    Anything else — including the APPLY that a to-be-skipped duplicate still
    carries at this point in the pipeline — is not ours to touch.
    """
    return _enum_name(getattr(task, "choice_flag", None)) == "skip"


def best_candidate(task):
    """The match beets ranked first, or None.

    beets sorts `task.candidates` by distance when it proposes them, so index 0
    is the best one. `soularr.review.classify_verdict` reads it the same way.
    """
    candidates = list(getattr(task, "candidates", None) or [])
    return candidates[0] if candidates else None


def candidate_distance(match):
    """A match's distance as a float, or None when it cannot be read.

    None is not zero. Zero would read as a perfect match; None means "unknown",
    and an unknown distance must never be the basis for a deletion.
    """
    try:
        return float(getattr(match, "distance", None))
    except (TypeError, ValueError):
        return None


def classify(task):
    """Which class this unimported album belongs to."""
    best = best_candidate(task)
    if best is None:
        return NO_CANDIDATES
    if getattr(best, "extra_tracks", None) or getattr(best, "extra_items", None):
        return TRACK_COUNT
    return DISTANCE


def should_discard(task, policy):
    """True when `policy` says this album is not worth a human's review.

    `policy` carries `no_candidates` and `track_count` as "park"/"discard", and
    `max_distance` as a float. The two class switches never consult a number;
    only the `distance` class does.
    """
    klass = classify(task)
    if klass in (NO_CANDIDATES, TRACK_COUNT):
        return policy.get(klass) == "discard"
    distance = candidate_distance(best_candidate(task))
    if distance is None:
        return False
    return distance > policy["max_distance"]


# A folder carrying this file is never disposed of, whatever the verdict.
#
# Soularr writes it for an album whose tracks an interrupted earlier run already
# partly imported: the remainder reaches beets SHORT and parks on missing
# tracks, and under `track_count: discard` that would delete the surviving half
# of a half-imported album. The plugin cannot see that history; Soularr can. A
# sentinel file keeps the veto here without this module knowing what Soularr is.
SENTINEL = ".no-discard"


def _resolved(path):
    """`path` expanded, absolute and symlink-resolved, or None.

    None means "unknown", and every caller treats unknown as ineligible.

    expanduser FIRST, and it is load-bearing, not tidiness. beets stores config
    paths as written: `beets.config["directory"].as_str()` on a stock config
    returns the literal "~/Music". os.path.realpath does NOT expand "~" — it
    returns "<cwd>/~/Music", a path that exists nowhere and is inside nothing.
    Without this, rail 1 would compare every candidate against a nonsense path,
    match none of them, and silently pass paths that are in the library.
    VERIFIED 2026-09-20 against beets 2.14.1.
    """
    if not path:
        return None
    try:
        return os.path.realpath(os.path.expanduser(path))
    except OSError:
        return None


def _is_within(child, parent):
    """True when `child` is `parent` or sits underneath it.

    os.path.commonpath, not a string prefix: "/x/staging-old" starts with
    "/x/staging" as text but is not inside it. commonpath raises ValueError for
    paths on different drives or mixing absolute and relative, which is a "no".
    """
    if not child or not parent:
        return False
    try:
        return os.path.commonpath([child, parent]) == parent
    except (ValueError, OSError):
        return False


def path_is_eligible(path, library_dir, sources):
    """True when `path` may be disposed of. Both rails, both failing closed.

    Rail 1: never inside beets' `directory`. A re-import, an mbsync fixup or a
    library rebuild hands beets paths that are already in the library, and
    those can still park on track count — without this rail the `track_count:
    discard` policy would delete the library itself.

    Rail 2: only strictly BELOW one of `sources`. An empty list makes nothing
    eligible, so the plugin is inert until deliberately pointed at something.
    The root itself is refused because beets makes a task of any folder with
    audio directly in it, including the one it was handed: `beet import
    <inbox>` with loose tracks at the top of the inbox yields a task whose
    path IS the inbox, and disposing of it takes every album left in there.
    """
    real = _resolved(path)
    if real is None:
        return False
    if library_dir:
        library = _resolved(library_dir)
        if library is None or _is_within(real, library):
            return False
    for source in sources or ():
        resolved_source = _resolved(source)
        if (resolved_source and real != resolved_source
                and _is_within(real, resolved_source)):
            return True
    return False


# Files that cannot be audio, so a subfolder holding only these is not another
# album. The list is of what IS safe, not of what is audio: beets opens files
# through mutagen, which sniffs content rather than trusting the extension, so
# any file not recognised here has to be assumed importable.
NON_AUDIO_EXTENSIONS = frozenset((
    ".jpg", ".jpeg", ".png", ".gif", ".bmp", ".webp", ".tif", ".tiff",
    ".pdf", ".txt", ".nfo", ".log", ".cue", ".m3u", ".m3u8", ".pls",
    ".sfv", ".md5", ".ffp", ".st5", ".accurip", ".url", ".ini", ".db",
))
NON_AUDIO_NAMES = frozenset((".ds_store", ".discarded-at", ".no-discard"))


def _is_non_audio(name):
    lowered = name.lower()
    return (lowered in NON_AUDIO_NAMES
            or os.path.splitext(lowered)[1] in NON_AUDIO_EXTENSIONS)


def holds_other_albums(folder):
    """True when a subfolder of `folder`, at any depth, may hold another album.

    beets makes a separate task of every folder with audio directly in it, so
    a task's folder can contain other tasks' folders: an Artist/ folder with a
    loose track beside Artist/Album/, or the import root itself. Disposing of
    the task's folder would take those along -- albums beets parked for their
    own reasons, with no log line of their own. Measured 2026-09-24 against
    beets 2.14.1 on the music server's inbox layout.

    Checked at disposal time, not at decision time: by then beets has moved
    out everything it imported, so a subfolder it emptied (the empty folder
    `move: yes` leaves behind) no longer counts, and one it parked still does.

    Files directly in `folder` are the task itself and are not examined. An
    unreadable tree answers True: what we cannot inspect, we do not dispose of.
    """
    try:
        if not os.path.isdir(folder):
            return True
        for top, _dirs, files in os.walk(folder, onerror=_raise):
            if top == folder:
                continue
            if any(not _is_non_audio(name) for name in files):
                return True
        return False
    except OSError:
        return True


def _raise(error):
    raise error


def has_sentinel(folder, sources=()):
    """True when `folder`, or any ancestor of it inside `sources`, carries the
    do-not-discard sentinel.

    Ancestors and not just `folder` itself because the two are not always the
    same directory. Soularr writes the sentinel into the album folder it hands
    `beet import`; beets then makes its own tasks out of what it finds BELOW
    that path, so a staged album holding a single audio-bearing subfolder
    produces a task whose path is the subfolder. Checking only that subfolder
    would miss the exemption and delete the surviving half of a half-imported
    album -- the one thing the sentinel exists to prevent.

    The walk stops at the source root, so the roots themselves are never read as
    a blanket veto by accident; with no `sources` it degrades to `folder` alone.

    An OSError answers True: a folder we cannot inspect is never one we delete.
    """
    roots = [r for r in (_resolved(s) for s in sources or ()) if r]
    try:
        current = _resolved(folder)
        if current is None:
            return True
        while True:
            if os.path.exists(os.path.join(current, SENTINEL)):
                return True
            parent = os.path.dirname(current)
            if parent == current or not any(
                    _is_within(parent, root) and parent != root for root in roots):
                return False
            current = parent
    except OSError:
        return True


def _unique(target):
    """`target`, or the first " (N)" variant that does not exist.

    Two albums from different runs can sanitize to the same folder name, and a
    discard dir that silently merged them would destroy the evidence the
    retention window exists to preserve.
    """
    if not os.path.exists(target):
        return target
    for n in range(2, 1000):
        candidate = "%s (%d)" % (target, n)
        if not os.path.exists(candidate):
            return candidate
    return "%s (%d)" % (target, os.getpid())


DISPOSED_MARKER = ".discarded-at"


def mark_disposed(folder):
    """Stamp `folder` with the moment it was disposed of.

    The retention window on discard_dir is meant to be time-since-disposal, but
    the reaper ages an entry by the newest mtime anywhere beneath it and
    `shutil.move` preserves the mtimes the album already carried. Without this,
    an album the reaper salvaged long after it was downloaded arrives in the
    discard dir already older than the window and can be deleted on the very
    next pass, with none of the safety net it was promised.

    A NEW file rather than a touch of the existing ones. Those timestamps are
    part of the evidence the window exists to preserve, and the reaper takes the
    MAX mtime in the tree -- so one fresh file re-dates the entry without
    rewriting anything that was already there.

    Best effort: the move has already succeeded by the time this runs, so a
    failure here must not read as a failed disposal. The entry then ages by its
    contents, exactly as it did before.
    """
    try:
        with open(os.path.join(folder, DISPOSED_MARKER), "w",
                  encoding="utf-8") as fh:
            fh.write(time.strftime("%Y-%m-%dT%H:%M:%S%z") + "\n")
        return True
    except OSError:
        return False


def dispose(path, dest):
    """Move `path` into `dest`, or delete it when `dest` is empty.

    Returns where it landed ("" for a deletion), or None when the disposal
    failed — in which case the album is left exactly where it was, which is the
    parked state.
    """
    try:
        if not dest:
            shutil.rmtree(path)
            return ""
        os.makedirs(dest, exist_ok=True)
        target = _unique(os.path.join(dest, os.path.basename(os.path.normpath(path))))
        shutil.move(path, target)
        if os.path.isdir(target):
            mark_disposed(target)
        return target
    except (OSError, shutil.Error):
        return None


def log_is_writable(log_path):
    """True when `log_path` can be appended to.

    Checked BEFORE anything is disposed of, because the log is not a nicety: it
    is the only signal that distinguishes a discarded album from an imported one
    (both leave staging empty). A disposal whose log line cannot be written is
    therefore a deletion that Soularr accounts as a successful import, so an
    unwritable log means dispose of nothing at all.

    Deliberately does not create the file: an empty discarded.log is itself a
    misleading artefact, and a probe that leaves one behind would write it on
    every dry run too.
    """
    parent = os.path.dirname(log_path) or "."
    try:
        os.makedirs(parent, exist_ok=True)
        if os.path.exists(log_path):
            return os.access(log_path, os.W_OK)
        return os.access(parent, os.W_OK | os.X_OK)
    except OSError:
        return False


def append_log(log_path, tag, path):
    """Append one `<tag> <path>` line.

    Deliberately the shape beets itself writes into its `-l` import log, so
    Soularr's existing offset-scoped reader applies to this file unchanged.
    """
    parent = os.path.dirname(log_path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    with open(log_path, "a", encoding="utf-8") as fh:
        fh.write("%s %s\n" % (tag, path))


def default_log_path():
    """<beets config dir>/discarded.log — beside needs_review.log and the beets
    library, so it lands on the same persistent mount."""
    return os.path.join(beets.config.config_dir(), "discarded.log")


def _fsdecode(path):
    """beets carries paths as bytes; normalise without assuming an encoding."""
    if isinstance(path, bytes):
        return os.fsdecode(path)
    return path or ""


class DiscardWeakPlugin(BeetsPlugin):
    def __init__(self):
        super().__init__()
        self.config.add({
            "enabled": False,
            "max_distance": 0.85,
            "no_candidates": "park",
            "track_count": "discard",
            "dest": "",
            "log": "",
            "sources": [],
            "dry_run": False,
        })
        self._pending = []
        self.register_listener("import_task_choice", self.consider)
        self.register_listener("cli_exit", self.dispose_pending)

    def _policy(self):
        return {
            NO_CANDIDATES: self.config["no_candidates"].as_str(),
            TRACK_COUNT: self.config["track_count"].as_str(),
            "max_distance": self.config["max_distance"].get(float),
        }

    def consider(self, session=None, task=None):
        """Queue one album for disposal, if every gate agrees.

        Never raises: beets calls this from inside the import pipeline, and a
        filter must never be the reason an album fails to import. Every early
        return leaves the album parked.
        """
        try:
            if not self.config["enabled"].get(bool):
                return
            if task is None or not _is_album_task(task) or not is_skipped(task):
                return
            paths = [_fsdecode(p) for p in (getattr(task, "paths", None) or [])]
            if len(paths) != 1:
                # A task covering several paths is not one album folder we can
                # dispose of as a unit. Leave it alone.
                return
            path = paths[0]
            sources = list(self.config["sources"].as_str_seq())
            if has_sentinel(path, sources):
                self._log.debug("discard_weak: %s carries %s; parking", path, SENTINEL)
                return
            if not path_is_eligible(
                    # as_filename(), not as_str(): confuse expands "~" and makes
                    # the value absolute. as_str() hands back the literal
                    # "~/Music" from a stock config, which resolves to nothing
                    # and would leave rail 1 inert. _resolved() expands again as
                    # a belt-and-braces measure for the `sources` entries, which
                    # have no as_filename equivalent.
                    path,
                    beets.config["directory"].as_filename(),
                    sources):
                self._log.debug("discard_weak: %s failed the path rails; parking", path)
                return
            if not should_discard(task, self._policy()):
                return
            self._pending.append((classify(task), path))
        except Exception:
            self._log.debug("discard_weak: decision failed", exc_info=True)

    def _cfg(self):
        """(log path, dest, dry_run). Its own method so the disposal loop can be
        driven in tests without constructing a beets config."""
        return (
            self.config["log"].as_str() or default_log_path(),
            self.config["dest"].as_str(),
            self.config["dry_run"].get(bool),
        )

    def dispose_pending(self, lib=None, **kwargs):
        """Act on everything `consider` queued. Runs once, after beets has
        finished with every file in the run."""
        pending, self._pending = self._pending, []
        log_path, dest, dry_run = self._cfg()
        if pending and not log_is_writable(log_path):
            self._log.warning(
                "discard_weak: %s cannot be written, so nothing was disposed of. "
                "The log is the only record that tells a discarded album from an "
                "imported one, and a disposal without it would be accounted as a "
                "successful import. %d album(s) park as usual.",
                log_path, len(pending))
            return
        for klass, path in pending:
            try:
                # Before the dry-run branch, so a dry run previews exactly what
                # a live run would dispose of.
                if holds_other_albums(path):
                    self._log.warning(
                        "discard_weak: %s has a folder below it that may be "
                        "another album; it stays where it is and will be parked "
                        "as usual.", path)
                    continue
                if dry_run:
                    append_log(log_path, "would-" + klass, path)
                    self._log.info("discard_weak: would discard %s (%s)", path, klass)
                    continue
                landed = dispose(path, dest)
                if landed is None:
                    self._log.warning(
                        "discard_weak: could not dispose of %s; it stays where it "
                        "is and will be parked as usual.", path)
                    continue
                append_log(log_path, klass, path)
                self._log.info(
                    "discard_weak: discarded %s (%s) -> %s", path, klass,
                    landed or "deleted")
            except Exception:
                self._log.debug("discard_weak: disposal failed", exc_info=True)
