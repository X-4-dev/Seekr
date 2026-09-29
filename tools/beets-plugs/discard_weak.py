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
    log            one line per disposal or spare             (default <config dir>/discarded.log)
    sources        rail 2: only paths strictly below these     (default [])
    dry_run        decide and log, dispose nothing            (default no)
    path_check     compare candidates with the FOLDER PATH    (default no)
    path_check_dry_run  log the path check's changes only      (default YES)
    path_min_similarity album-title score needed to agree     (default 0.8)
    relabel_import_log  rewrite beets' `skip` line in the `-l` log
                   to `discarded-<class>` for each disposal   (default no)

The path check compares every candidate's artist (a case-insensitive
substring, else a fuzzy match, after folding punctuation and accents) and album
title (fuzzy) with
the part of the album's folder path below its source root -- never with the
files' tags. It changes the policy's answer in three ways and only these:
`path_mismatch` discards an album the policy would park when NO candidate is
the album the folder names; `incomplete_match` discards one when the only
candidates that are that album are missing tracks (only under `track_count:
discard`); and `spare` keeps for review a `distance` discard when a complete
one IS. Where it cannot tell, it changes nothing. Its own dry run logs
those changes as `would-<class>` and leaves every
other class acting as it does with the check off; the master `dry_run` still
covers everything.

`no_candidates` defaults to `park` deliberately. A MusicBrainz outage or a
shedding mirror produces that verdict for EVERY album in a cycle, so discarding
it would cascade an upstream outage into data loss. Setting it to `discard` is
choosing to accept that.
"""
import difflib
import os
import re
import shutil
import time
import unicodedata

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


# --- The path check -------------------------------------------------------
#
# Compares each candidate's artist and album with the album's FOLDER PATH,
# never with the tags beets read from its files. On Soularr the folder is
# built from the wanted record itself (`<Artist - Title (Year) [Type]>`), so it
# says what was asked for, while the tags say whatever the uploader wrote. On
# the music server it is whatever the uploader named the folders.
#
# Every answer is three-valued: agrees, disagrees, or unknown. Unknown is "no
# opinion" and changes nothing, so a name this code cannot read is never the
# basis for a deletion.

PATH_MISMATCH = "path_mismatch"
INCOMPLETE_MATCH = "incomplete_match"
SPARE = "spare"

AGREES = "agrees"
# Some candidate is the album the folder names, but every such candidate is
# missing tracks: beets found the right release and the download does not hold
# all of it.
AGREES_INCOMPLETE = "agrees_incomplete"
DISAGREES = "disagrees"
UNKNOWN = "unknown"

try:
    # A hard dependency of beets itself, so present wherever the plugin loads.
    # The fallback only strips accents; it cannot transliterate ø or ß.
    from unidecode import unidecode as _transliterate
except ImportError:  # pragma: no cover - beets always ships it
    _transliterate = None


def fold(text):
    """`text` reduced to the characters that identify a name: ASCII-folded,
    case-folded, "&" read as "and", and everything but letters and digits
    removed -- spaces included.

    Removing rather than replacing punctuation is what lets "AC/DC", "AC-DC" and
    Soularr's sanitized "ACDC" all fold alike. Dropping spaces too makes the
    artist test's first step a plain substring test, as asked (artist_in_path
    falls back to a fuzzy one). That does let a short name
    match inside a longer word ("Air" in "Chair"), and that error is accepted
    deliberately: a false AGREEMENT only ever keeps an album for review, while
    a word-boundary test would add false disagreements, and those delete.
    """
    if not isinstance(text, str):
        return ""
    if _transliterate is not None:
        text = _transliterate(text)
    else:
        text = "".join(c for c in unicodedata.normalize("NFKD", text)
                       if not unicodedata.combining(c))
    text = text.casefold().replace("&", "and")
    for short, full in _ABBREVIATIONS:
        text = short.sub(full, text)
    return re.sub(r"[\W_]+", "", text)


# Spelled out before folding, because "Pt. 1" and "Part 1" fold to strings
# too short for a fuzzy score to forgive the difference.
_ABBREVIATIONS = (
    (re.compile(r"\bvol\b\.?"), "volume"),
    (re.compile(r"\bpt\b\.?"), "part"),
)


def path_text(path, sources):
    """The part of `path` below the source root that holds it, or None.

    Only that part is the album's. The root's own name is the operator's:
    `/mnt/data/uploaded_music` would otherwise let any artist called "Music"
    agree with every album in the inbox. Parent folders below the root DO
    count, because the artist is often one (`Artist/Album/`).
    """
    real = _resolved(path)
    if real is None:
        return None
    for source in sources or ():
        root = _resolved(source)
        if root and real != root and _is_within(real, root):
            rel = os.path.relpath(real, root)
            if _may_be_truncated(rel):
                return None
            return rel
    return None


# A folder name this long may have been cut short: Soularr's
# sanitize_folder_name caps names at 255 BYTES and keeps the head, so a long
# credit plus a long title loses the title's tail, and a filesystem refuses
# anything longer anyway. A cut title scores low against the full MusicBrainz
# title and would read as a DISAGREEMENT, which deletes the right album. The
# margin below 255 covers the tidy-up after the cut (a trailing blank or dot)
# and a multi-byte character split at the boundary.
_TRUNCATION_SUSPECT_BYTES = 240


def _may_be_truncated(rel):
    """True when any component of `rel` is long enough to have been cut."""
    for part in rel.split(os.sep):
        try:
            size = len(os.fsencode(part))
        except (UnicodeError, ValueError):
            return True
        if size >= _TRUNCATION_SUSPECT_BYTES:
            return True
    return False


_VARIOUS = fold("Various Artists")
_LEADING_THE = re.compile(r"^\s*the\s+", re.IGNORECASE)
_TRAILING_THE = re.compile(r",\s*the\s*$", re.IGNORECASE)


def _artist_names(info):
    """Every folded spelling of the candidate's artist beets gave us."""
    raw = []
    for key in ("artist", "artist_credit", "artist_sort"):
        raw.append(getattr(info, key, None))
    for key in ("artists", "artists_credit", "artists_sort"):
        value = getattr(info, key, None)
        if isinstance(value, (list, tuple)):
            raw.extend(value)
    names = set()
    for name in raw:
        if not isinstance(name, str):
            continue
        for variant in (name, _LEADING_THE.sub("", name), _TRAILING_THE.sub("", name)):
            folded = fold(variant)
            if folded:
                names.add(folded)
    return names


def artist_in_path(info, text, min_similarity=0.8):
    """True when one of the candidate's artist names appears in `text` (already
    folded), False when none does, None when there is no name to look for.

    "Appears" is an exact substring first, then fuzzy: a stretch of `text`
    scoring at least `min_similarity` against the name, with a character or
    so of give in the stretch's length. Seekr's spelling and every MusicBrainz
    spelling can differ by one character -- "P!nk" folds to "pnk", the folder
    says "Pink" -- and an exact test reads that as a definite disagreement,
    which deletes the right album however well its title matches.

    "Various Artists" answers True: it names nobody, and uploaders write it as
    "VA" or leave it out altogether, so only the title can tell a compilation
    from another one.
    """
    names = _artist_names(info)
    if not names:
        return None
    if _VARIOUS in names:
        return True
    if any(name in text for name in names):
        return True
    return any(_partial_ratio(name, text, slack=max(1, len(name) // 5))
               >= min_similarity for name in names)


_BRACKETED = re.compile(r"\s*[\(\[\{][^\)\]\}]*[\)\]\}]")


def _partial_ratio(short, long, slack=0):
    """Best difflib ratio of `short` against any stretch of `long` lined up
    with one of their shared runs.

    The folder name carries more than the title -- the artist, a year, a format
    tag -- so the title is scored against the stretch of the folder it lines up
    with, not the whole string.

    `slack` lets that stretch start up to that many characters early or late
    and be up to that many characters longer. Zero is a same-length window. A
    short name needs the give: "pnk" against "pink" is one insertion, and no
    three-character window of "pink" scores above 0.67.

    The stretch may also be SHORTER than `short`, but only for strings of five
    characters or more. Below that one dropped character is a quarter of the
    name, and a shrinking window lets "blur" agree with "blu(e)" and "sia"
    with "(variou)sa(rtists)".
    """
    # autojunk=False throughout: from 200 characters on, difflib's heuristic
    # treats every letter that recurs as junk, and a long title would score
    # lower than its match deserves -- a false disagreement, which deletes.
    if len(short) >= len(long):
        return difflib.SequenceMatcher(None, short, long, autojunk=False).ratio()
    best = 0.0
    shrink = slack if len(short) >= 5 else 0
    matcher = difflib.SequenceMatcher(None, short, long, autojunk=False)
    for block in matcher.get_matching_blocks():
        aligned = block.b - block.a
        for shift in range(-slack, slack + 1):
            for size in range(len(short) - shrink, len(short) + slack + 1):
                start = max(0, min(aligned + shift, len(long) - size))
                window = long[start:start + size]
                best = max(best, difflib.SequenceMatcher(
                    None, short, window, autojunk=False).ratio())
                if best == 1.0:
                    return best
    return best


def album_similarity(title, text):
    """0.0-1.0: how well the candidate's album title matches `text` (already
    folded), or None when there is no title to compare.

    Bracketed parts of the title are optional: MusicBrainz says "Abbey Road
    (Super Deluxe Edition)" where the folder says "Abbey Road (2019)", and
    either version agreeing is enough.
    """
    if not isinstance(title, str) or not text:
        return None
    variants = {fold(title), fold(_BRACKETED.sub("", title))}
    variants.discard("")
    if not variants:
        return None
    return max(_partial_ratio(variant, text) for variant in variants)


# Where a path divides into parts: a folder boundary, or a dash with blanks
# around it ("Artist - Title"). A dash inside a word ("Jay-Z") divides nothing.
_PART_BREAK = re.compile(r"[\\/]|\s+[-–—]\s+")


def path_parts(rel):
    """`rel` split into its folded parts, empty ones dropped: "Weezer/Weezer -
    Weezer (1994)" gives ["weezer", "weezer", "weezer1994"]."""
    if not isinstance(rel, str):
        return []
    return [part for part in (fold(piece) for piece in _PART_BREAK.split(rel))
            if part]


def _is_artist_part(part, names, min_similarity):
    """True when `part` is the artist's name and nothing else."""
    return any(part == name or difflib.SequenceMatcher(
        None, name, part, autojunk=False).ratio() >= min_similarity
        for name in names)


def _title_texts(info, parts, min_similarity):
    """What the album title may be scored against: the path with one part that
    is the candidate's artist left out, for every such part, or the whole path
    when no part is the artist alone.

    The artist is checked against the artist part and the title against the
    rest. Scored against the whole path, a self-titled candidate agrees with
    every album by its artist: "Webb Pierce - Webb Pierce" matched the folder
    "Webb Pierce - Webb! (1959)" at 1.0 on the artist part alone, and parked
    an album whose only candidate was the wrong release. Found 2026-09-29.

    Whole parts are left out, never a name cut from inside one: "Weezer
    (Blue Album)" and "Beatles for Sale" name the artist only inside the
    title, and cutting it there turned the right album into a disagreement,
    which deletes. Only one part is left out at a time and the caller keeps
    the best score, so "Weezer - Weezer" still agrees with Weezer's "Weezer".
    """
    names = _artist_names(info)
    texts = ["".join(parts[:i] + parts[i + 1:]) for i, part in enumerate(parts)
             if names and _is_artist_part(part, names, min_similarity)]
    return texts or ["".join(parts)]


def candidate_agrees(info, parts, min_similarity):
    """True, False, or None (cannot tell) for one candidate, against the
    folded `parts` of its path.

    Agreement needs both names. Either one definitely failing is a
    disagreement, even when the other could not be read.
    """
    artist = artist_in_path(info, "".join(parts), min_similarity)
    scores = [album_similarity(getattr(info, "album", None), rest)
              for rest in _title_texts(info, parts, min_similarity)]
    scores = [score for score in scores if score is not None]
    similarity = max(scores) if scores else None
    if artist is False:
        return False
    if similarity is not None and similarity < min_similarity:
        return False
    if artist is None or similarity is None:
        return None
    return True


def _missing_tracks(match):
    """True when beets found tracks of this release that the files lack."""
    return bool(getattr(match, "extra_tracks", None))


def path_agreement(task, rel, min_similarity):
    """AGREES when a candidate matches the folder and holds every track,
    AGREES_INCOMPLETE when candidates match but every one of them is missing
    tracks, DISAGREES when every candidate definitely does not match, UNKNOWN
    otherwise.

    Any candidate rather than the best one, because a reviewer can pick a
    lower-ranked candidate: one that matches the folder and is complete is a
    reason to keep the album for review. One unreadable candidate makes the
    whole answer UNKNOWN, except that a complete match still AGREES -- and an
    unreadable one also turns AGREES_INCOMPLETE into AGREES, since it may be
    the complete release: it can keep an album, never discard one.
    """
    candidates = list(getattr(task, "candidates", None) or [])
    parts = path_parts(rel)
    if not parts or not candidates:
        return UNKNOWN
    answers = [candidate_agrees(getattr(match, "info", None), parts, min_similarity)
               for match in candidates]
    agreeing = [match for match, answer in zip(candidates, answers) if answer is True]
    if agreeing:
        if all(_missing_tracks(match) for match in agreeing) \
                and not any(answer is None for answer in answers):
            return AGREES_INCOMPLETE
        return AGREES
    if any(answer is None for answer in answers):
        return UNKNOWN
    return DISAGREES


def path_verdict(task, policy, agreement):
    """How the path check changes should_discard's answer, if at all.

    PATH_MISMATCH: the policy parks this album, but no candidate is the album
    the folder names -- a reviewer would be choosing between wrong releases.

    SPARE: the policy discards this album on distance, but a candidate IS the
    album the folder names, so a reviewer has something to work with. Only the
    `distance` class is spared: `track_count` discards an incomplete download
    of the right album on purpose, so that it is fetched again.

    INCOMPLETE_MATCH: the policy parks this album, and the only candidates
    that are the album the folder names are missing tracks -- the release was
    found and the download does not hold all of it, which is what `track_count`
    discards, only here the complete-looking best candidate is a different
    album. Governed by the `track_count` policy: parking there parks here.

    None: no change. An album the policy already discards keeps its existing
    class rather than being relabelled, and UNKNOWN never changes anything.
    """
    discarding = should_discard(task, policy)
    if agreement == DISAGREES and not discarding:
        return PATH_MISMATCH
    if (agreement == AGREES_INCOMPLETE and not discarding
            and policy.get(TRACK_COUNT) == "discard"):
        return INCOMPLETE_MATCH
    if agreement == AGREES and discarding and classify(task) == DISTANCE:
        return SPARE
    return None


def decide(task, policy, verdict, path_dry):
    """The (tag, dry) entries dispose_pending acts on for one album.

    `verdict` is path_verdict's answer, None when the path check is off.
    `path_dry` is the path check's OWN dry run: its entries are logged with
    `would-` and change nothing, while the existing classes go on disposing
    exactly as they would with the check switched off. So a dry-run SPARE is
    a note beside the disposal that still happens, not a veto.
    """
    entries = []
    if verdict == SPARE:
        entries.append((SPARE, path_dry))
        if not path_dry:
            return entries
    if should_discard(task, policy):
        entries.append((classify(task), False))
    elif verdict in (PATH_MISMATCH, INCOMPLETE_MATCH):
        entries.append((verdict, path_dry))
    return entries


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


def import_log_offset(log_path):
    """Byte size of beets' `-l` import log, or None when it cannot be sized.

    Taken when the import begins, so the relabel touches only the lines THIS run
    wrote. None is "unknown", never 0: reading an append-only log from 0 would
    relabel an earlier run's line about the same path.
    """
    try:
        return os.path.getsize(log_path)
    except FileNotFoundError:
        return 0
    except OSError:
        return None


def relabel_import_log(log_path, offset, disposed):
    """Rewrite beets' `skip <path>` line for each disposed album, after `offset`.

    beets writes that line BEFORE the plugin sees the album (`choose_match`
    logs the choice, then `import_task_choice` fires), so an album this plugin
    later disposes of is still listed in the import log as a skip, and whatever
    works through that log chases a folder that is gone. The line becomes
    `discarded-<class> <path>`, which no longer contains "skip".

    `disposed` is (class, path) pairs. Rewritten in place (r+b, same inode):
    beets' FileHandler still holds the file open in append mode, and on the
    music server autotag.sh creates it with the music user's ownership, which a
    replace-by-rename would not keep. Returns the number of lines relabelled.
    """
    if offset is None or not disposed:
        return 0
    labels = {"skip " + path: "discarded-%s %s" % (klass, path)
              for klass, path in disposed}
    try:
        with open(log_path, "r+b") as fh:
            fh.seek(offset)
            # surrogateescape: a path beets could not decode round-trips as
            # the same bytes instead of failing the whole rewrite.
            lines = fh.read().decode("utf-8", "surrogateescape").split("\n")
            changed = 0
            for i, line in enumerate(lines):
                body = line[:-1] if line.endswith("\r") else line
                if body in labels:
                    lines[i] = labels[body] + line[len(body):]
                    changed += 1
            if changed:
                fh.seek(offset)
                fh.write("\n".join(lines).encode("utf-8", "surrogateescape"))
                fh.truncate()
            return changed
    except OSError:
        return 0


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
            "path_check": False,
            # On by default, unlike `dry_run`: a hand-written config that only
            # adds `path_check: yes` previews the check before it deletes.
            "path_check_dry_run": True,
            "path_min_similarity": 0.8,
            "relabel_import_log": False,
        })
        self._pending = []
        # (path, offset) of beets' `-l` log, set on import_begin only when
        # relabel_import_log is on and the import has a log.
        self._import_log = None
        self.register_listener("import_begin", self.note_import_log)
        self.register_listener("import_task_choice", self.consider)
        self.register_listener("cli_exit", self.dispose_pending)

    def note_import_log(self, session=None):
        """Remember where beets' `-l` log ends before this run writes to it."""
        try:
            if not (self.config["enabled"].get(bool)
                    and self.config["relabel_import_log"].get(bool)):
                return
            view = beets.config["import"]["log"]
            if view.get() is None:
                return
            path = view.as_filename()
            self._import_log = (path, import_log_offset(path))
        except Exception:
            self._log.debug("discard_weak: could not locate the import log",
                            exc_info=True)

    def _relabel(self, disposed):
        """Relabel beets' `skip` lines for what this run disposed of. Best
        effort: the albums are already gone, so a failure here only leaves the
        import log saying `skip` as it did before this option existed."""
        if not disposed or self._import_log is None:
            return
        path, offset = self._import_log
        try:
            n = relabel_import_log(path, offset, disposed)
            self._log.debug("discard_weak: relabelled %d line(s) in %s", n, path)
        except Exception:
            self._log.debug("discard_weak: relabel failed", exc_info=True)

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
            policy = self._policy()
            verdict = None
            path_dry = False
            if self.config["path_check"].get(bool):
                path_dry = self.config["path_check_dry_run"].get(bool)
                rel = path_text(path, sources)
                # Clamped here as well as in Soularr's config loader, because the
                # music server configures the plugin directly: above 1.0 no
                # title could agree, and every parked album would be discarded.
                min_similarity = min(1.0, max(
                    0.0, self.config["path_min_similarity"].get(float)))
                verdict = path_verdict(task, policy, path_agreement(
                    task, rel, min_similarity))
            for tag, dry in decide(task, policy, verdict, path_dry):
                self._pending.append((tag, path, dry))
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
        disposed = []
        for klass, path, entry_dry in pending:
            try:
                dry = dry_run or entry_dry
                if klass == SPARE:
                    # A note, never a disposal: the album parks as usual.
                    append_log(log_path, ("would-" if dry else "") + SPARE, path)
                    continue
                # Before the dry-run branch, so a dry run previews exactly what
                # a live run would dispose of.
                if holds_other_albums(path):
                    self._log.warning(
                        "discard_weak: %s has a folder below it that may be "
                        "another album; it stays where it is and will be parked "
                        "as usual.", path)
                    continue
                if dry:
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
                disposed.append((klass, path))
                self._log.info(
                    "discard_weak: discarded %s (%s) -> %s", path, klass,
                    landed or "deleted")
            except Exception:
                self._log.debug("discard_weak: disposal failed", exc_info=True)
        self._relabel(disposed)
