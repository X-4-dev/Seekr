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
    sources        rail 2: only paths under these are eligible (default [])
    dry_run        decide and log, dispose nothing            (default no)

`no_candidates` defaults to `park` deliberately. A MusicBrainz outage or a
shedding mirror produces that verdict for EVERY album in a cycle, so discarding
it would cascade an upstream outage into data loss. Setting it to `discard` is
choosing to accept that.
"""
import os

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

    Rail 2: only inside one of `sources`. An empty list makes nothing eligible,
    so the plugin is inert until deliberately pointed at something.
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
        if resolved_source and _is_within(real, resolved_source):
            return True
    return False


def has_sentinel(folder):
    """True when `folder` carries the do-not-discard sentinel.

    An OSError answers True: a folder we cannot inspect is never one we delete.
    """
    try:
        return os.path.exists(os.path.join(folder, SENTINEL))
    except OSError:
        return True
