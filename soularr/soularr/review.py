#!/usr/bin/env python
"""
On-demand manual import of the beets needs-review queue.

Run INSIDE the Soularr container, while it is idle:

    docker exec -it soularr python -m soularr.review

When the beets backend is on ([Import] use_beets), Soularr's automated
`beet import -q -l <log>` pass parks albums beets did not import in needs_review_dir
and records one tagged line per album in `<beets_config_dir>/needs_review.log`. This
tool walks that log and drives an INTERACTIVE `beet import` on each still-parked album,
against the container's beets library (/data/musiclibrary.db) — so the operator finishes
tagging using beets' own prompt and the result lands in the same library Soularr's scan
matches on (which a host-side `beet import` against a different DB would not).

Only `skip`-tagged albums (a weak/no MusicBrainz match) are reviewed. `duplicate-*`
entries are parked because beets found the album ALREADY in the library, so re-importing
would just make the operator confirm a skip — those are counted and listed but never
handed to beets. They stay in needs_review_dir for the operator to delete like any other
leftover.

Path translation: the beets `--log` records the album's *staging* path (in the slskd
download dir), which no longer exists by review time — Soularr moved the folder, flat,
into needs_review_dir under the same basename. So each logged path is translated to
`needs_review_dir/<basename>`; a folder no longer there was already imported (beets
moved it out) or removed, and is skipped.

That alone resumes past every album that IMPORTED, for free and with no state. It does
not resume past the ones you SKIPPED: those stay parked, so every later session offers
them again before reaching anything new. `--resume` closes that half, against
review_progress_path() -- recorded on every run, read only when the flag is passed.

Lookups go wherever [Import] musicbrainz_host points — the private mirror's forwarder
when it is set, musicbrainz.org when it is not — the same routing the daemon's automated
pass uses, carried by this tool's own `beet -c` overlay (see _run_beet_import).

Cleanup is the operator's: delete `needs_review.log` and sweep any leftover (skipped)
folders at the end of a session. This tool never deletes anything and never prunes the
log — matching the existing host-side `import_skipped.sh` workflow.

Contention: run this only when Soularr is idle. Each `beet` process shares the one
SQLite library, and this runs as a SEPARATE process from the daemon, so the in-process
import lock does not cover it — a concurrent automated import can fail with
"database is locked". The tool prints an advisory (and the daemon's live status, if
available) but does not block; the operator is responsible for timing.
"""
import os
import re
import sys
import json
import logging
import tempfile
import itertools

import soularr

logger = logging.getLogger("soularr")

# Highest-priority config overlay that forces the manual `beet import` to be
# INTERACTIVE. The seeded beets config (soularr/beets/config.yaml) runs the automated
# pass with `import.quiet: yes` + `quiet_fallback: skip`, which — because config-level
# quiet is the default for the -q option — would make even this invocation auto-skip
# weak matches WITHOUT ever prompting, silently defeating the whole point of manual
# review. A CLI `-q` can only turn quiet ON, never off, so we can't cancel it with a
# flag; instead we layer this via `beet -c <overlay>` (which takes precedence over
# BEETSDIR/config.yaml) to turn quiet back off and restore the interactive prompt.
_INTERACTIVE_OVERLAY = "import:\n  quiet: no\n  quiet_fallback: ask\n"


def parse_review_log(text):
    """
    Parse beets `--log` text into an ordered, basename-deduped list of (tag, path).

    Each non-empty line is "<tag> <path...>": the tag is the first whitespace-delimited
    token and the remainder (which may itself contain spaces) is the path. Lines whose
    remainder does not start with "/" are ignored — this drops both pathless lines and
    any session header beets writes (e.g. an "import started <asctime>" banner), which
    would otherwise inflate the "already handled" count with phantom entries. (The check
    is a literal leading "/" rather than os.path.isabs so it is independent of the host
    OS parsing these container paths — the log always holds absolute POSIX staging paths.)
    The FIRST occurrence of a given basename wins, so an album logged on several automated
    passes (e.g. an import retry) appears once, in first-seen order.

    NOTE: parked paths are the album's absolute staging path (in the slskd download dir).
    If a future beets prefixes each line with a timestamp, this partition-on-first-space
    parse is where to adapt.
    """
    entries = []
    seen = set()
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        tag, _, path = line.partition(" ")
        path = path.strip()
        if not path.startswith("/"):
            continue
        base = os.path.basename(os.path.normpath(path))
        if base in seen:
            continue
        seen.add(base)
        entries.append((tag, path))
    return entries


def resolve_candidates(entries, needs_review_dir):
    """
    Map logged (tag, staging_path) entries to their current needs_review location.

    Returns a list of dicts {tag, basename, path, exists}, where `path` is
    needs_review_dir/<basename> and `exists` is whether that folder is present. A
    missing folder was already imported (beets moved it out) or manually removed.
    """
    resolved = []
    for tag, path in entries:
        base = os.path.basename(os.path.normpath(path))
        candidate = os.path.join(needs_review_dir, base)
        resolved.append({
            "tag": tag,
            "basename": base,
            "path": candidate,
            "exists": os.path.isdir(candidate),
        })
        # When two albums sanitize to one folder name, the second is parked as
        # "<name> (2)" rather than replacing the first (see _relocate_album_folder).
        # Both were logged under the same basename, so surface the siblings too --
        # otherwise they sit in the queue forever, never offered for import.
        for n in itertools.count(2):
            sibling = f"{candidate} ({n})"
            if not os.path.isdir(sibling):
                break
            resolved.append({
                "tag": tag,
                "basename": f"{base} ({n})",
                "path": sibling,
                "exists": True,
            })
    return resolved


# --------------------------------------------------------------------------- #
# Verdict telemetry (--summary)
#
# The `soularr_verdict` beets plugin (soularr/beets/pluginpath/soularr_verdict.py)
# records one JSON line per album beets decides on, INCLUDING the ones it imported
# — those are the denominator for the auto-import rate. These helpers read that
# back and partition the parked albums into the classes that want different fixes.
# --------------------------------------------------------------------------- #

# Classes a parked album falls into. Ordered by what they implicate, which is how
# the summary prints them:
#   no_candidates — beets found nothing at all: the search query was built from
#                   the files' own tags, and Soularr writes none on the beets path
#   track_count   — beets found the release and rejected it on track count: our
#                   tracklist source and beets' disagree about the pressing
#   distance      — beets found the release, counts agreed, per-track distance was
#                   still too high: again the tags
#   duplicate     — already in the beets library; not a metadata problem at all
VERDICT_CLASSES = ("no_candidates", "track_count", "distance", "duplicate")


def load_verdicts(path):
    """Most recent verdict record per album folder, from `path` and its rotated
    `.1` generation.

    The rotated file is read FIRST so a live record always wins: an import
    re-driven after a restart records the album again, and the later verdict is
    the one that describes where it actually ended up. Malformed lines are
    skipped rather than fatal — a container killed mid-append leaves a truncated
    final line, and a diagnostic that refuses to parse is worse than a partial one.

    `errors="replace"` on the decode: a mid-append truncation can also cut a line
    in the middle of a multi-byte UTF-8 character (a non-ASCII artist/album name).
    Without it, decoding the whole file raises `UnicodeDecodeError` and every
    record in the file is lost, not just the truncated line. Replacing the
    unreadable bytes with U+FFFD instead confines the damage to that one line —
    it becomes invalid JSON and is skipped below like any other malformed line —
    while every complete line before and after it still loads.
    """
    verdicts = {}
    for candidate in (path + ".1", path):
        try:
            with open(candidate, encoding="utf-8", errors="replace") as fh:
                lines = fh.read().splitlines()
        except OSError:
            continue
        for line in lines:
            line = line.strip()
            if not line:
                continue
            try:
                record = json.loads(line)
            except ValueError:
                continue
            folder = record.get("folder") if isinstance(record, dict) else None
            if folder:
                verdicts[folder] = record
    return verdicts


def count_discards(path):
    """{"discarded": n, "would_discard": n, "by_class": {...}} from the
    discard plugin's log, over `path` and its rotated `.1` generation.

    Unlike load_verdicts this counts every line rather than keeping the last
    per folder: each line is one disposal event, and two lines for the same
    folder name are two albums that happened to sanitize alike, not one album
    recorded twice.

    A `would-` tag is a dry run — the plugin decided but disposed of nothing —
    so it is counted separately and never as a disposal.

    `spare` / `would-spare` are the path check keeping an album for review
    that the `distance` class would have discarded. Those are not discards of
    any kind, so they have counts of their own.
    """
    report = {"discarded": 0, "would_discard": 0, "by_class": {},
              "would_by_class": {}, "spared": 0, "would_spare": 0}
    for candidate in (path + ".1", path):
        try:
            with open(candidate, encoding="utf-8", errors="replace") as fh:
                lines = fh.read().splitlines()
        except OSError:
            continue
        for line in lines:
            tag, _, rest = line.strip().partition(" ")
            if not rest.strip():
                continue
            would = tag.startswith("would-")
            klass = tag[len("would-"):] if would else tag
            if klass == "spare":
                report["would_spare" if would else "spared"] += 1
                continue
            # The same set beets_import._assign_discards reads the log with, not
            # a second hand-written copy: a class missing from one and present in
            # the other means the dry-run readback counts `would-<class>` lines
            # that the real run then never reports at all.
            if klass not in soularr.beets_import._DISCARD_TAGS:
                continue
            count, by_class = (("would_discard", "would_by_class") if would
                               else ("discarded", "by_class"))
            report[count] += 1
            report[by_class][klass] = report[by_class].get(klass, 0) + 1
    return report


def read_log_tags(log_path):
    """{folder basename -> beets tag} from the needs-review log, LAST occurrence wins.

    Deliberately not parse_review_log, which is first-wins because run_review needs
    a stable queue order. Here the opposite is right, for the same reason
    load_verdicts keeps the last record: an album re-driven after a restart is
    described by its most recent outcome, not its first. Reading first-wins against
    a last-wins verdict map makes the two disagree about the same album.

    A MISSING log = no tags, which is a valid answer (nothing has ever been
    parked). An UNREADABLE log is not that answer and must not return it: empty
    tags make every parked album look untagged, and _duplicate_folders then tells
    the operator "no duplicates parked" about a queue that may be full of them.
    """
    tags = {}
    try:
        with open(log_path, encoding="utf-8", errors="replace") as fh:
            text = fh.read()
    except FileNotFoundError:
        return tags
    except OSError as ex:
        raise RuntimeError(
            f"Could not read the needs-review log at {log_path}: {ex}"
        ) from ex
    for raw in text.splitlines():
        tag, _, path = raw.strip().partition(" ")
        path = path.strip()
        if path.startswith("/"):
            tags[os.path.basename(os.path.normpath(path))] = tag
    return tags


def classify_verdict(record, tag):
    """Which failure class a parked album belongs to. `tag` is its needs_review.log
    tag (or None) — beets resolves duplicates AFTER the import_task_choice event
    the verdict is recorded on, so that decision is only visible in the log."""
    if tag and tag.startswith("duplicate"):
        return "duplicate"
    candidates = record.get("candidates") or []
    if not record.get("n_candidates") or not candidates:
        return "no_candidates"
    best = candidates[0]
    if best.get("missing_tracks") or best.get("unmatched_tracks"):
        return "track_count"
    return "distance"


def was_imported(record, tag):
    """True if beets actually filed this album into the library.

    Two signals, and the log tag is the authoritative one. The verdict records
    `import_task_choice`, which fires BEFORE duplicate resolution — so an album
    beets then skipped as a duplicate still carries action="apply", and beets only
    writes the "duplicate-keep" tag when the choice WAS apply (importer/session.py
    logs on choice_flag before it consults task.skip). Trusting the action alone
    therefore counts every duplicate as an auto-import, inflating the rate and
    emptying the class that exists to catch them.

    beets logs ONLY albums it left unimported, so any tag at all means parked.
    """
    return record.get("action") == "apply" and not tag


def summarize_verdicts(verdicts, tags):
    """Aggregate loaded verdicts into the summary payload.

    `tags` maps folder basename -> needs_review.log tag. Returns the auto-import
    rate, per-class counts over the albums beets did NOT import, a tally of the
    data source each parked album's best candidate came from, and a per-album
    detail list ordered by class then folder.

    The source tally EXCLUDES duplicates. It exists to answer "which source keeps
    producing candidates we reject", which is a question about metadata quality — a
    duplicate was matched perfectly and refused for an unrelated reason, and in
    practice duplicates outnumber real parks enough to drown the signal.
    """
    total = len(verdicts)
    applied = sum(1 for f, r in verdicts.items() if was_imported(r, tags.get(f)))
    classes = {name: 0 for name in VERDICT_CLASSES}
    sources = {}
    albums = []
    for folder, record in verdicts.items():
        tag = tags.get(folder)
        if was_imported(record, tag):
            continue
        klass = classify_verdict(record, tag)
        classes[klass] += 1
        best = (record.get("candidates") or [{}])[0]
        source = best.get("data_source")
        if source and klass != "duplicate":
            sources[source] = sources.get(source, 0) + 1
        albums.append({
            "folder": folder,
            "klass": klass,
            "distance": best.get("distance"),
            "data_source": source,
            "penalties": best.get("penalties") or [],
            "read_album": record.get("read_album") or "",
            "n_candidates": record.get("n_candidates", 0),
        })
    albums.sort(key=lambda a: (VERDICT_CLASSES.index(a["klass"]), a["folder"]))
    return {
        "total": total,
        "applied": applied,
        "rate": (applied / total) if total else 0.0,
        "classes": {k: v for k, v in classes.items() if v},
        "sources": dict(sorted(sources.items(), key=lambda kv: (-kv[1], kv[0]))),
        "albums": albums,
    }


def _print_discards(discard_log_path):
    """Report what the `discard_weak` plugin disposed of, if anything.

    Printed even when nothing parked, and deliberately not folded into the
    per-class counts above: a discarded album leaves NO folder behind, so
    without this line there is no way to tell a review queue that is genuinely
    small from one being emptied too aggressively. It is also the readback the
    dry-run rollout step depends on.
    """
    if not discard_log_path:
        return
    discards = count_discards(discard_log_path)
    if not any(discards[key] for key in (
            "discarded", "would_discard", "spared", "would_spare")):
        return
    if discards["discarded"]:
        by_class = ", ".join(
            f"{name} {n}" for name, n in sorted(discards["by_class"].items()))
        print(f"\n  Discarded (disposed of, NOT in the review queue): "
              f"{discards['discarded']} — {by_class}")
        print(f"    These are counted in the parked figures above (beets logged "
              f"the skip), but their folders are gone. From {discard_log_path}.")
    if discards["would_discard"]:
        by_class = ", ".join(
            f"{name} {n}" for name, n in sorted(discards["would_by_class"].items()))
        print(f"\n  Would discard (a dry run is ON — discard_dry_run, or "
              f"discard_path_check_dry_run for path_mismatch / incomplete_match — nothing was "
              f"disposed of): {discards['would_discard']} — {by_class}")
        print("    Read these against the queue below before turning the dry "
              "run off — this is the step that validates discard_max_distance "
              "and discard_path_min_similarity.")
    if discards["spared"]:
        print(f"\n  Spared by the path check (the folder name matched a "
              f"candidate, so these parked instead of being discarded on "
              f"distance): {discards['spared']}")
    if discards["would_spare"]:
        # Two dry runs write `would-spare`, with opposite outcomes: under
        # discard_path_check_dry_run the distance class still discarded the
        # album; under discard_dry_run nothing was disposed of at all.
        print(f"\n  Would spare (a dry run is ON; the folder name matched a "
              f"candidate): {discards['would_spare']}")
        print("    Under discard_path_check_dry_run these were still discarded "
              "on distance; under discard_dry_run they were left in place.")


def run_summary(verdicts_path, log_path, discard_log_path=None):
    """Print the verdict summary. Returns a process exit code (always 0: an empty
    or absent verdicts file is a valid answer, not an error).

    Read-only and non-interactive — it never invokes `beet` and never touches the
    review folder, so unlike run_review it is safe to run while Soularr is busy.
    """
    verdicts = load_verdicts(verdicts_path)
    if not verdicts:
        print(f"No verdicts recorded yet at {verdicts_path}.")
        print(
            "  If beets has been importing, the soularr_verdict plugin is probably "
            "not enabled — check the WARNING in the Soularr log."
        )
        return 0

    try:
        tags = read_log_tags(log_path)
    except RuntimeError as ex:
        # Without the tags, duplicates are indistinguishable from weak matches and
        # `was_imported` misreads every parked album as auto-imported — an
        # inflated success rate with an empty parked list. Say so instead.
        print(f"[Import] {ex}")
        print("  The tags decide duplicate vs. weak match, so the summary would "
              "be wrong. Fix the log and re-run.")
        return 1

    summary = summarize_verdicts(verdicts, tags)
    print(f"beets import verdicts — {summary['total']} album(s) recorded, "
          f"from {verdicts_path}")
    print(f"  Auto-imported: {summary['applied']} of {summary['total']} "
          f"({summary['rate'] * 100:.1f}%)")

    parked = summary["total"] - summary["applied"]
    if not parked:
        print("  Nothing parked.")
        _print_discards(discard_log_path)
        return 0

    print(f"\n  Parked ({parked}), by cause:")
    for name in VERDICT_CLASSES:
        count = summary["classes"].get(name)
        if not count:
            continue
        print(f"    {name:<15} {count:>4}  ({count / parked * 100:.0f}%)")

    # Duplicates are already in the library: nothing to review, nothing to fix.
    # Stating the remainder separately keeps the parked count from reading as a
    # to-do list that is mostly noise.
    dupes = summary["classes"].get("duplicate", 0)
    if dupes:
        print(f"\n  {parked - dupes} album(s) needing metadata review "
              f"({dupes} of the {parked} parked are already in the library)")

    _print_discards(discard_log_path)

    if summary["sources"]:
        tally = ", ".join(f"{src} {n}" for src, n in summary["sources"].items())
        print(f"\n  Best-candidate data source: {tally}")

    print("\n  Per album:")
    for album in summary["albums"]:
        dist = "-" if album["distance"] is None else f"{album['distance']:.2f}"
        top = ", ".join(f"{k} {v:.2f}" for k, v in album["penalties"][:2]) or "-"
        print(f"    [{album['klass']:<13}] {album['folder']}")
        print(f"        distance {dist}  source {album['data_source'] or '-'}  "
              f"candidates {album['n_candidates']}  penalties: {top}")
        if not album["read_album"]:
            print("        beets read NO album tag from the files "
                  "(the search query had nothing to go on)")
    return 0


def _folder_stats(folder):
    """(audio_files, total_files, total_bytes) under `folder`; best-effort (OS errors
    on individual files are ignored). Reuses the canonical audio-extension set."""
    audio = total = 0
    size = 0
    for root, _dirs, names in os.walk(folder):
        for name in names:
            total += 1
            ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
            if ext in soularr.beets_import._AUDIO_EXTENSIONS:
                audio += 1
            try:
                size += os.path.getsize(os.path.join(root, name))
            except OSError:
                pass
    return audio, total, size


def review_staging_dir():
    """Where a manual review import stages albums, or None when staging is off.

    A SIBLING of the daemon's staging root, never inside it. The daemon sweeps
    every top-level entry of its own root and publishes it, so a review directory
    nested there would look like an album wrapper — and could be published by the
    other process while `beet` was still writing into it, which is the exact bug
    the staging root exists to prevent.

    Being a sibling also keeps it under the same parent as processed_dir, which is
    what makes the publishing rename possible.
    """
    if not soularr.beets_staging_dir:
        return None
    return os.path.normpath(soularr.beets_staging_dir).rstrip(os.sep) + "-review"


def _run_beet_import(folder, beets_config_dir):
    """
    Invoke INTERACTIVE `beet import` on `folder` against beets_config_dir's library.

    Interactive by design: stdio is inherited (not captured) so beets' own prompt drives
    the operator's approve / skip / pick-candidate decision. A highest-priority config
    overlay (`-c`, see _INTERACTIVE_OVERLAY) forces `import.quiet: no` back on — without
    it the seeded config's `quiet: yes` / `quiet_fallback: skip` makes beets auto-skip
    weak matches without ever prompting. The overlay is a throwaway temp file removed as
    soon as the run returns. Returns the CompletedProcess. Uses soularr.subprocess so
    tests can patch it.

    The same overlay carries the staging `directory` and per-album `paths` when
    staging is configured, so a HAND import gets the atomic publish and the
    collision-proof wrapper too. Without that, re-importing an album by hand wrote
    it straight into processed_dir — visible to a reader while it was still
    filling up, and able to merge silently with a same-named release. The bug
    stayed reachable by hand long after the automated path was fixed.

    It also carries the MusicBrainz host override ([Import] musicbrainz_host), so
    a hand import is looked up against the private mirror's forwarder rather than
    musicbrainz.org — the same routing the daemon's overlay applies. Without it
    this path was the one remaining caller still hitting the public API, at its
    hard-pinned 1 req/s, for exactly the albums the automated pass could not match.
    """
    env = {**os.environ, "BEETSDIR": beets_config_dir}
    fd, overlay = tempfile.mkstemp(prefix="soularr-review-", suffix=".yaml")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(_INTERACTIVE_OVERLAY)
            f.write(soularr.beets_import.library_overlay_yaml(beets_config_dir))
            f.write(soularr.beets_import.musicbrainz_overlay_yaml())
            f.write(soularr.beets_import.staging_overlay_yaml(
                beets_config_dir, review_staging_dir()))
        return soularr.subprocess.run(
            ["beet", "-c", overlay, "import", folder], env=env
        )
    finally:
        try:
            os.remove(overlay)
        except OSError:
            pass


def _print_activity_advisory(status_file_path):
    """
    Best-effort advisory that Soularr should be idle before reviewing. Prints the
    daemon's status.json (when present and its heartbeat is recent) so the operator can
    see at a glance whether work is in flight. Never blocks and never raises — it is a
    heuristic, not a lock.
    """
    print(
        "\n  Run this only while Soularr is idle: this is a separate `beet` process, so\n"
        "  a concurrent automated import contends on the shared library and can fail\n"
        "  with \"database is locked\"."
    )
    if not status_file_path:
        return
    try:
        with open(status_file_path, encoding="utf-8") as f:
            status = json.load(f)
    except (OSError, ValueError):
        return
    heartbeat = status.get("heartbeat")
    if isinstance(heartbeat, (int, float)) and (soularr.time.time() - heartbeat) < 120:
        shown = {k: v for k, v in status.items() if k != "updated_at"}
        print("  NOTE: Soularr's daemon heartbeat is recent — it appears to be running:")
        print(f"    {shown}")


REVIEW_PROGRESS_BASENAME = "needs_review.progress.json"


def review_progress_path(beets_config_dir):
    """Where a review session records the albums it has already offered.

    Deliberately a sibling of needs_review.log inside beets_config_dir: it describes
    that queue and nothing else, so the "delete the log when the session is done"
    ritual finds this file's reset in the same place.
    """
    return os.path.join(beets_config_dir, REVIEW_PROGRESS_BASENAME)


def read_reviewed(path):
    """(names, error): folder names already offered, oldest first, and why not.

    Keyed on folder NAME, never on a position in the queue. The queue is rebuilt from
    the log INTERSECT the filesystem on every run and SHRINKS as albums import (beets
    move: yes empties their audio, so they fall into `gone`), which slides every later
    album down the list. A saved index would then resume past the albums in between
    and hide them for good; a name still identifies the same album however the list
    moves.

    A file that cannot be read or parsed yields no names and an error string, never
    an exception. The alternative -- treating an unreadable file as "everything was
    reviewed" -- would present a truncated queue that reads to the operator as
    finished work. Reporting is the CALLER's, because what the failure costs depends
    on the flag: under --resume the queue simply is not filtered, while on a default
    run the earlier session's record is gone and about to be overwritten.
    """
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        names = data["reviewed"]
        seen, ordered = set(), []
        for n in names:
            if isinstance(n, str) and n not in seen:
                seen.add(n)
                ordered.append(n)
        return ordered, None
    except FileNotFoundError:
        return [], None
    except (OSError, ValueError, TypeError, KeyError) as ex:
        return [], str(ex)


def _progress_tmp_path(path):
    return path + ".tmp"


def sweep_progress_tmp(path):
    """Remove a temp progress file left by a session killed mid-write. Best effort.

    _record_reviewed writes the temp sibling and renames it, so any later run that
    records an album absorbs a stale one for free. The run that records NOTHING --
    an empty or all-duplicate queue -- never does, which is the only way the file
    persists. Safe because the tool is documented single-session: two concurrent
    reviewers already clobber each other's progress.
    """
    try:
        os.remove(_progress_tmp_path(path))
    except OSError:
        pass


def _record_reviewed(path, names):
    """Rewrite the progress file with `names`, in order. Returns an error string or None.

    Rewritten after EVERY album rather than once at the end: this session is routinely
    killed part-way down the queue, and the albums it did get through must survive that.
    Written to a temp sibling and renamed, so a kill mid-write cannot leave a half-file
    for the next --resume to reject.

    Never raises. Bookkeeping failing is not a reason to lose a review session, so the
    caller reports the error once and keeps importing.
    """
    tmp = _progress_tmp_path(path)
    try:
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"reviewed": list(names)}, f, indent=2)
        os.replace(tmp, path)
        return None
    except OSError as ex:
        try:
            os.remove(tmp)
        except OSError:
            pass
        return str(ex)


def run_review(needs_review_dir, beets_config_dir, log_path, status_file_path=None,
               import_fn=None, resume=False):
    """
    Walk the needs-review log and interactively import each still-present album.

    Returns a process exit code: 0 on normal completion (including an empty queue), 1
    when needs_review_dir is not configured. `import_fn(folder, beets_config_dir)`
    defaults to _run_beet_import and is injected in tests.

    Every album offered is recorded in review_progress_path() as it finishes, whether
    or not `resume` is set -- so --resume works on the session after any session, not
    only after one that remembered the flag. `resume` controls only whether that record
    is used to SKIP albums. Deleting the file walks the queue from the top again.
    """
    import_fn = import_fn or _run_beet_import
    if not needs_review_dir:
        print("[Import] needs_review_dir is not configured; nothing to review.")
        return 1
    try:
        with open(log_path, encoding="utf-8", errors="replace") as f:
            text = f.read()
    except FileNotFoundError:
        print(f"No review log at {log_path}; nothing has been parked for review.")
        return 0
    except OSError as ex:
        # The log exists but could not be read. Saying "nothing has been parked"
        # here would send the operator away from a queue that was never inspected.
        print(f"Could not read the review log at {log_path}: {ex}")
        return 1

    resolved = resolve_candidates(parse_review_log(text), needs_review_dir)
    # Partition into three buckets:
    #   gone  — folder missing or no audio left: beets already imported it (move: yes
    #           empties the audio, leaving only cover.jpg / .nfo / .cue clutter) or it
    #           was removed. Gating on audio — not mere existence — keeps such leftovers
    #           out of the queue instead of re-running `beet import` on them every session.
    #   dupes — still parked WITH audio but tagged duplicate-*: beets skipped it because
    #           it is ALREADY in the library. Re-importing only makes the operator confirm
    #           a skip, so these are listed but never handed to beets.
    #   live  — still parked WITH audio and tagged "skip": a weak/no MusicBrainz match,
    #           the only kind actually worth a manual review.
    live, gone, dupes = [], [], []
    for r in resolved:
        if not (r["exists"] and soularr._audio_files_present(r["path"])):
            gone.append(r)
        elif r["tag"].startswith("duplicate"):
            dupes.append(r)
        else:
            live.append(r)
    # Load unconditionally, filter only under --resume: a default run must not wipe
    # an earlier session's record just by not asking to use it.
    progress_path = review_progress_path(beets_config_dir)
    sweep_progress_tmp(progress_path)
    reviewed_names, progress_error = read_reviewed(progress_path)
    reviewed = set(reviewed_names)
    resumed = 0
    if resume and reviewed:
        before = len(live)
        live = [r for r in live if r["basename"] not in reviewed]
        resumed = before - len(live)

    dupe_note = f", {len(dupes)} duplicate(s) already in library" if dupes else ""
    print(f"Needs-review queue: {len(live)} album(s) to review, "
          f"{len(gone)} already handled{dupe_note} — from {log_path}")
    if progress_error:
        # Below the queue line, not above it: this explains why the queue was not
        # filtered, so it reads as a note on that count rather than a startup error.
        consequence = (
            "the whole queue is being reviewed"
            if resume else
            "it will be replaced as this session records"
        )
        print(f"  Could not read review progress at {progress_path} "
              f"({progress_error}); {consequence}.")
    if resumed:
        print(f"Resuming: {resumed} album(s) reviewed in an earlier session were "
              f"skipped — recorded in {progress_path}")
    _print_activity_advisory(status_file_path)
    if not live:
        if resumed:
            # Distinct from an empty queue: there IS work still parked, it has just all
            # been offered before. Saying "nothing to import" here would hide it.
            print(f"\nNothing left to review: all {resumed} album(s) still parked have "
                  f"been offered already.\nDelete {progress_path} to walk the queue "
                  f"from the top again.")
        else:
            print(f"\nNothing to import. When you're done for good, delete the log: {log_path}")
        return 0

    # Seed the beets config into beets_config_dir if absent, so the interactive `beet`
    # always runs configured (mirrors the automated path); best-effort/no-op otherwise.
    soularr._ensure_beets_config(beets_config_dir)

    imported = skipped = 0
    progress_warned = False
    for i, r in enumerate(live, 1):
        audio, total, size = _folder_stats(r["path"])
        print(f"\n--- {i}/{len(live)}  [{r['tag']}]  {r['basename']} ---")
        print(f"    {audio} audio / {total} files, {size / (1024 * 1024):.1f} MB")
        print(f"    {r['path']}")
        result = import_fn(r["path"], beets_config_dir)
        rc = getattr(result, "returncode", 0)
        if rc != 0:
            print(f"    beets exited {rc}; leaving this album in place.")
        # Publish whatever that run staged. Per album rather than once at the end,
        # so an interrupted session leaves nothing stranded in staging, and so the
        # operator sees each album land as they work through the queue.
        staging = review_staging_dir()
        if staging and soularr.processed_dir:
            published = soularr.publish_staged_albums(staging, soularr.processed_dir)
            if published:
                print(f"    published {published} album(s) to {soularr.processed_dir}")
        # beets (move: yes) empties the folder of audio on a confident import and leaves
        # it on a skip, so the folder's post-run state — not the exit code — tells us
        # what happened.
        if os.path.isdir(r["path"]) and soularr._audio_files_present(r["path"]):
            skipped += 1
        else:
            imported += 1
        # Recorded here, after the album is fully handled and before the next one is
        # offered, so a session killed at any point resumes at the album it was on.
        if r["basename"] not in reviewed:
            reviewed.add(r["basename"])
            reviewed_names.append(r["basename"])
            err = _record_reviewed(progress_path, reviewed_names)
            if err and not progress_warned:
                print(f"    (could not record review progress at {progress_path}: "
                      f"{err} — --resume will not see this session)")
                progress_warned = True

    print(f"\nDone: {imported} imported, {skipped} left in {needs_review_dir}.")
    print(f"Remember: delete {log_path} (and {progress_path}) and remove any leftover "
          f"folders when the session is finished — this tool never deletes anything.")
    return 0


def _duplicate_folders(log_path, needs_review_dir):
    """Folder names in `needs_review_dir` that beets tagged duplicate-*.

    Driven from the directory rather than the log: only folders that are actually
    still parked can be moved, and a log entry for an album long since handled must
    not become a phantom. A folder with NO tag is left alone — unknown is not
    duplicate, and this tool only ever moves what beets explicitly called a
    duplicate.

    A "<name> (2)" sibling (two albums whose sanitized names collided, see
    _relocate_album_folder) carries the tag of its base name: both were logged under
    the one basename, so the suffixed one would otherwise be stranded forever.
    """
    tags = read_log_tags(log_path)
    try:
        entries = sorted(os.listdir(needs_review_dir))
    except FileNotFoundError:
        # The directory does not exist, so nothing is parked in it — a real answer.
        return []
    except OSError as ex:
        # It exists but could not be listed. "No duplicates parked" would be a
        # false all-clear about a queue nobody looked at.
        raise RuntimeError(
            f"Could not list the needs-review directory {needs_review_dir}: {ex}"
        ) from ex
    found = []
    for name in entries:
        if not os.path.isdir(os.path.join(needs_review_dir, name)):
            continue
        tag = tags.get(name)
        if tag is None:
            base = re.sub(r" \(\d+\)$", "", name)
            tag = tags.get(base) if base != name else None
        if (tag or "").startswith("duplicate"):
            found.append(name)
    return found


def run_divert_duplicates(log_path, needs_review_dir, duplicates_dir, apply=False):
    """
    Move already-in-library albums out of the review queue into `duplicates_dir`.

    One-shot cleanup for a queue that accumulated duplicates before the import path
    started diverting them. Lists what it would move and changes nothing unless
    `apply` is true — this moves real folders, so seeing the list first is the
    difference between a cleanup and a surprise.

    Returns a process exit code: 0 normally, 1 when a directory it needs is not
    configured.
    """
    if not needs_review_dir:
        print("[Import] needs_review_dir is not configured; nothing to divert.")
        return 1

    try:
        names = _duplicate_folders(log_path, needs_review_dir)
    except RuntimeError as ex:
        # Report the failure rather than an empty list — an operator reading "no
        # duplicates parked" would take it as an all-clear and stop looking.
        print(f"[Import] {ex}")
        return 1
    if not names:
        print(f"No duplicates parked in {needs_review_dir}.")
        return 0

    print(f"{len(names)} album(s) in {needs_review_dir} are already in the beets "
          f"library:")
    for name in names:
        print(f"    {name}")

    if not duplicates_dir:
        print("\n[Import] duplicates_dir is not configured — set it in config.ini "
              "to divert these out of the review queue.")
        return 1
    if not apply:
        print(f"\nDry run. Re-run with --apply to move them to {duplicates_dir}.")
        return 0

    moved = 0
    for name in names:
        source = os.path.join(needs_review_dir, name)
        final = soularr._relocate_album_folder(source, duplicates_dir, "duplicates")
        # None is a FAILED move, not a moved-somewhere-else path — and `None !=
        # source`, so testing only for a changed path would report an album as
        # diverted when it is still sitting in the queue. The operator reads this
        # count to decide the queue is clear.
        if final is not None and final != source:
            moved += 1
    print(f"\nMoved {moved} of {len(names)} to {duplicates_dir}. "
          f"Nothing was deleted — confirm the library copies, then remove them.")
    return 0


def _announce(adopted):
    """Say which directories came from the daemon rather than from this command."""
    if adopted:
        print("Following the daemon's directories, recorded at container start: "
              + ", ".join(f"{name.replace('_', ' ')}={new}"
                          for name, _old, new in adopted))


def main():
    """Entry point for `python -m soularr.review`, then reviews.

    Loads config.ini through the same parse_args/load_settings path the daemon uses,
    so the two agree on needs_review_dir / beets_config_dir GIVEN THE SAME
    --config-dir. That is a coincidence of how the container is launched, not an
    invariant this code enforces: run.sh forwards the container's own arguments to
    the daemon, while `import-missing` forwards only the arguments YOU typed and
    otherwise defaults to /data (os.getcwd() outside Docker). Start the container
    with `--config-dir /config` and the daemon reads /config/config.ini while a bare
    `import-missing` reads /data/config.ini -- silently, since a config.ini found at
    either path loads without complaint, and the reviewer would then park and look
    for albums under whatever the OTHER file says.

    Pass the same --config-dir/--var-dir to `import-missing` whenever the container
    is given them. Making the shim read the daemon's own argv would close this
    properly.
    """
    args = soularr.parse_args()
    _announce(soularr.adopt_daemon_dirs(args))
    soularr.setup_file_paths(args)
    cfg = soularr.load_and_validate_config()
    soularr.load_settings(cfg)
    if getattr(args, "summary", False):
        return run_summary(
            verdicts_path=soularr.verdicts_log_path(),
            log_path=soularr.needs_review_log_path(),
            discard_log_path=soularr.discarded_log_path(),
        )
    if getattr(args, "divert_duplicates", False):
        return run_divert_duplicates(
            log_path=soularr.needs_review_log_path(),
            needs_review_dir=soularr.needs_review_dir,
            duplicates_dir=soularr.duplicates_dir,
            apply=getattr(args, "apply", False),
        )
    return run_review(
        needs_review_dir=soularr.needs_review_dir,
        beets_config_dir=soularr.beets_config_dir or "/data/beets",
        log_path=soularr.needs_review_log_path(),
        status_file_path=soularr.status_file_path,
        resume=getattr(args, "resume", False),
    )


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    sys.exit(main())
