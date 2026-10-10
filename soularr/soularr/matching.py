"""
Matching, filtering and file-type verification: deciding whether a peer's files
satisfy a wanted album and which files are eligible to download.
"""
import os
import re
import difflib
import logging
import unicodedata

import soularr

logger = logging.getLogger("soularr")


# A match at or above this is "the same title, give or take typography". Used to
# rank candidates (see search.py) and to stop scanning a peer's folders early.
STRONG_MATCH_RATIO = 0.95

# Edition noise: words that label WHICH PRESSING a file came from, not a different
# recording. "(2011 Remaster)", "- Remastered 2009", "(feat. X)", "(Mono)" all name
# the same performance, and a remastered rip labels every track that way -- so
# leaving them in failed the whole folder on the right files (measured 2026-09-23:
# "Paranoid Android" vs "02 Paranoid Android (Remastered).flac" scored 0.638).
_EDITION_NOISE = re.compile(
    r"\b(?:re-?master(?:ed)?|\d{4}\s+(?:stereo\s+|mono\s+)?mix|mono|stereo"
    r"|feat\b\.?|ft\.|featuring|bonus\s+track|explicit|album\s+version"
    # Format and bitrate labels peers append: "(FLAC 991 kbps)", "[24-96]",
    # "(24bit)", "[320]". They name the encode, never the recording.
    r"|flac|mp3|aac|alac|kbps|khz|\d{2}\s*-?\s*bits?|\d{2}[-/]\d{2,3}(?:\.\d)?\b|320|v0)",
    re.IGNORECASE)
# ...and words that DO name a different recording. A group carrying one of these
# is kept whole even if it also carries noise ("(Live, 2009 Remaster)" is still
# the live take).
_DIFFERENT_RECORDING = re.compile(
    r"\b(?:live|demo|remix|acoustic|edit|instrumental|session|take|rehearsal"
    r"|karaoke|unplugged|reprise|single\s+version|radio)\b",
    re.IGNORECASE)
# The subset that VETOES a pairing: a file labelled with one of these, when the
# wanted title does not carry the same word, is another recording however close
# the rest of the name is. Similarity alone cannot catch it on a long title --
# "Wonderwall" vs "Wonderwall - Live" is 0.80, because a short suffix barely moves
# a ratio. Narrower than _DIFFERENT_RECORDING: "take"/"session"/"edit"/"radio"
# alone are common enough inside real titles' brackets to keep only as a guard
# against stripping.
_VETO_MARKERS = re.compile(
    r"\b(?:live|demo|remix|acoustic|instrumental|karaoke|unplugged|rehearsal"
    r"|single\s+version|radio\s+edit|single\s+edit|extended)\b",
    re.IGNORECASE)
_BRACKET_GROUP = re.compile(r"\s*[(\[]([^()\[\]]*)[)\]]")
_DASH_SUFFIX = re.compile(r"\s+[-–—]\s+([^-–—]*)$")
_BARE_FEAT = re.compile(r"\s+(?:feat\b\.?|ft\.|featuring)\s+.*$", re.IGNORECASE)
# Leading track number on a FILE name: "06 - ", "06-", "06. ", "1-06 ", "A1 ",
# "CD1-06 ". Never applied to a wanted title, whose own digits ("99 Problems")
# are part of it -- and a file variant without the strip is always scored too.
_TRACK_NUMBER = re.compile(
    r"^\s*(?:(?:cd|disc|disk)\s*\d+\s*[-_. ]\s*)?[a-d]?\d{1,3}(?:[-.]\d{1,3})?"
    r"(?:\s*[-_.)]\s*|\s+)",
    re.IGNORECASE)
# A whole underscore-delimited field that is only a track number: "01", "1-06",
# "01-01", "A1", "CD1-06".
_TRACK_NUMBER_FIELD = re.compile(
    r"(?:(?:cd|disc|disk)\s*\d+\s*[-.])?[a-d]?\d{1,3}(?:[-.]\d{1,3})?", re.IGNORECASE)
_SEGMENT_SEPARATOR = re.compile(r"\s+[-–—]\s+")
_APOSTROPHES = re.compile(r"['‘’`´]")
_NON_WORD = re.compile(r"[\W_]+")
_EXTENSION = re.compile(r"\.[A-Za-z0-9]{2,5}$")


def _strip_edition_noise(text):
    """Drop bracketed groups, a trailing " - ..." and a bare "feat. X" that are
    edition noise. Never strips to nothing: a title that is ONLY noise keeps it,
    or "(Remastered)" and "(Mono)" would both become "" and match each other."""
    def _group(m):
        body = m.group(1)
        if _EDITION_NOISE.search(body) and not _DIFFERENT_RECORDING.search(body):
            return ""
        return m.group(0)

    stripped = _BRACKET_GROUP.sub(_group, text)
    suffix = _DASH_SUFFIX.search(stripped)
    if (suffix and _EDITION_NOISE.search(suffix.group(1))
            and not _DIFFERENT_RECORDING.search(suffix.group(1))):
        stripped = stripped[:suffix.start()]
    stripped = _BARE_FEAT.sub("", stripped)
    return stripped if stripped.strip() else text


def _normalise(text):
    """Comparison form: accents and case folded, apostrophes dropped, "&" read as
    "and", every other run of punctuation a single space.

    Accents are removed by dropping combining marks after NFKD -- NOT by an ASCII
    encode, which would turn any non-Latin title into "" and make two different
    Japanese titles a perfect match."""
    decomposed = unicodedata.normalize("NFKD", text)
    folded = "".join(c for c in decomposed if not unicodedata.combining(c)).casefold()
    folded = _APOSTROPHES.sub("", folded).replace("&", " and ")
    key = _NON_WORD.sub(" ", folded).strip()
    # A title of pure punctuation ("...", "?") normalises to nothing; keep it as
    # typed rather than let "" match every other such title.
    return key or text.casefold().strip()


def _wanted_keys(title, album_title):
    """Comparison forms of a wanted track title: the title itself, and the title
    with the album prepended (for peers who name files "Album Title.flac")."""
    key = _normalise(_strip_edition_noise(title))
    return (key, _normalise(album_title) + " " + key)


def _file_keys(filename):
    """Comparison forms of a candidate filename. Every one is scored and the best
    kept, so a form that strips too much (a title's own leading digits) is harmless:
    the unstripped form is always in the set.

    Forms: the whole name, then each trailing run of " - "-separated segments with
    any leading track number removed -- which recovers "Money" from both
    "06 - Money.flac" and "Pink Floyd - Dark Side - 06 - Money.flac" without
    reducing "Blood Money" to "Money"."""
    raw = _EXTENSION.sub("", filename.rsplit("\\", 1)[-1])
    base = raw.replace("_", " ")
    keys = set()
    segments = _SEGMENT_SEPARATOR.split(base)
    for start in range(len(segments)):
        tail = " - ".join(segments[start:])
        # Noise is stripped AFTER the track number, so a name that is only noise
        # ("01 - (Remastered)") is seen as such and kept, not reduced to "01".
        for form in (tail, _TRACK_NUMBER.sub("", tail, count=1)):
            keys.add(_normalise(_strip_edition_noise(form)))
    # Underscore-separated fields ("Radiohead_OK Computer_01_Airbag"): peel the
    # leading fields only up to a TRACK-NUMBER field. Peeling at every "_" would
    # reduce "04_Blood_Money" to "Money" -- v1's false positive -- while turning
    # "_" into spaces alone (above) leaves the artist/album prefix on (measured
    # 2026-09-23: 2 of 52 good OK Computer folders refused that way).
    fields = raw.split("_")
    for i, field in enumerate(fields[:-1]):
        if _TRACK_NUMBER_FIELD.fullmatch(field.strip()):
            keys.add(_normalise(_strip_edition_noise(" ".join(fields[i + 1:]))))
    return tuple(k for k in keys if k)


def _recording_markers(filename):
    """Veto words a FILE carries in its labelling -- bracketed groups and a
    trailing " - ..." -- normalised, e.g. {"live"}. Words in the body of the name
    don't count: "Live Forever.flac" is a title, not a label."""
    base = _EXTENSION.sub("", filename.rsplit("\\", 1)[-1]).replace("_", " ")
    labels = [m.group(1) for m in _BRACKET_GROUP.finditer(base)]
    suffix = _DASH_SUFFIX.search(base)
    if suffix:
        labels.append(suffix.group(1))
    return {_normalise(m.group(0)) for label in labels
            for m in _VETO_MARKERS.finditer(label)}


def _is_other_recording(file_markers, wanted_key):
    """True when the file is labelled as a recording the wanted title isn't."""
    padded = f" {wanted_key} "
    return any(f" {marker} " not in padded for marker in file_markers)


def _positive_seconds(value):
    """A duration in seconds, or None when unknown. 0, negatives, None and
    anything non-numeric are all "unknown": slskd reports 0 for a file it could
    not read, and tracks.duration_s is NULL when the source gave none."""
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        return None
    return seconds if seconds > 0 else None


def _durations_disagree(wanted_track, slskd_file):
    """True only when BOTH durations are known and differ by more than
    track_duration_tolerance. An unknown on either side is never evidence --
    many peers' clients send no length -- so it cannot cost a match."""
    tolerance = soularr.track_duration_tolerance or 0
    if tolerance <= 0:
        return False
    wanted = _positive_seconds(wanted_track.get("durationSeconds"))
    found = _positive_seconds(slskd_file.get("length"))
    if wanted is None or found is None:
        return False
    return abs(wanted - found) > tolerance


def _durations_agree(wanted_track, slskd_file):
    """True only when BOTH durations are known and within
    track_duration_tolerance -- positive evidence, unlike _durations_disagree,
    for which an unknown is merely no objection. The gate switched off (0) gives
    no evidence either way."""
    tolerance = soularr.track_duration_tolerance or 0
    if tolerance <= 0:
        return False
    wanted = _positive_seconds(wanted_track.get("durationSeconds"))
    found = _positive_seconds(slskd_file.get("length"))
    if wanted is None or found is None:
        return False
    return abs(wanted - found) <= tolerance


def _match_ratio(wanted_keys, file_matchers):
    """Best ratio of any wanted form against any file form.

    file_matchers: (key, SequenceMatcher with key as seq2) pairs, built once per
    file so its seq2 preprocessing is shared by every wanted track. Returns the
    BEST ratio, not the first to clear the threshold: candidate ranking and the
    stats page both read it. Cheap upper bounds skip a form that cannot beat the
    best so far -- nor reach minimum_match_ratio, since every sub-minimum score
    fails the same way and needs no exact value -- and a perfect score ends the
    search. A result below the minimum is therefore only "below", not exact.
    """
    best = 0.0
    for wanted in wanted_keys:
        for _key, matcher in file_matchers:
            matcher.set_seq1(wanted)
            floor = max(best, soularr.minimum_match_ratio)
            if matcher.real_quick_ratio() < floor or matcher.quick_ratio() < floor:
                continue
            best = max(best, matcher.ratio())
            if best >= 1.0:
                return best
    return best


def _file_matchers(filename):
    matchers = []
    for key in _file_keys(filename):
        matcher = difflib.SequenceMatcher(autojunk=False)
        matcher.set_seq2(key)
        matchers.append((key, matcher))
    return matchers


def album_match(wanted_tracks, slskd_tracks, username, filetype, album_title, match_out=None):
    """
    Returns True only if every wanted track can be paired with its OWN DISTINCT
    candidate file at or above minimum_match_ratio — i.e. the folder actually
    contains a separate file for each track of the release, not merely enough
    files to hit the count. When match_out is a dict, the album's average
    per-track match ratio (over the chosen pairing) is written to
    match_out["ratio"] on a successful match (used to record match quality for the
    statistics page); it is left untouched on a miss.

    Why the pairing must be one-to-one: scoring each wanted track against its
    single best file independently lets ONE file satisfy several tracks. A folder
    holding the right number of files but missing a track — padded by a duplicate
    or an unrelated file — then passes as "complete", because every wanted title
    finds some file above the threshold (often the same file twice). It reaches
    beets a track short and parks in needs-review for "missing tracks", which no
    downstream guard can catch: the tracked set equals the release's track count by
    construction. Requiring a distinct file per track rejects that folder here, at
    the only point another peer can still be tried.

    Implemented as maximum bipartite matching (wanted tracks ↔ files, an edge when
    the file matches the track at/above the threshold): the album matches iff every
    wanted track can be assigned a distinct file. Maximum matching, not greedy
    first-choice, so a legitimate album whose titles cross-match several files is
    never rejected for a collision a re-assignment could resolve.
    """
    if not wanted_tracks:
        return False
    # Only files of the filetype being matched can cover a wanted track. Names are
    # compared WITHOUT the extension (below), so a sidecar beside the audio --
    # "01 One More Time.lrc", ".cue", ".txt" -- scores exactly what its audio file
    # does, has no length for the duration gate to object to, and the count gate
    # (album_track_num) never counted it. MEASURED 2026-09-23: with every .flac
    # correctly rejected on duration, each track of a Discovery folder was
    # assigned its .lrc instead and the album matched at 1.0.
    extension = filetype.split(" ")[0].lower()
    slskd_tracks = [t for t in slskd_tracks
                    if t["filename"].rsplit(".", 1)[-1].lower() == extension]
    if not slskd_tracks:
        return False
    # Titles and filenames are compared in _normalise's form (case, accents,
    # typography and edition noise removed), and WITHOUT the extension: ".flac" is
    # five characters every file shares, which inflated short titles -- "Home" vs
    # "Hope" scored 0.889.
    #
    # One set of matchers per candidate file, seq2 bound once, shared by every
    # wanted track.
    file_matchers = [soularr._file_matchers(t["filename"]) for t in slskd_tracks]
    file_markers = [soularr._recording_markers(t["filename"]) for t in slskd_tracks]
    # Per wanted track: its best ratio over ALL files (the match-quality figure
    # reported to the stats page, unchanged from before) and the set of files it
    # matches at/above the threshold (its edges in the bipartite graph). A track
    # whose best is below the threshold can never be covered, so the album is
    # short — bail immediately, exactly as the old per-track early-out did.
    total_match = 0.0
    # Tracks whose accepted file(s) were compared on duration -- logged, so a live
    # run shows whether the gate is doing anything.
    duration_checked = 0
    edges = []
    # A one-track release has no corroboration. An album must match EVERY title
    # against a folder of exactly the right file count, so a chance fit is
    # improbable; a single has one title, and any one-file folder passes the count
    # gate. The threshold alone let "For All" take "(#20) House for All" (v1 scored
    # it 1.0; v2 still admits "My Love Story" for "Love Story" at 0.87). A single's
    # pairing therefore needs a STRONG title match, or a threshold match whose
    # durations are both known and agree.
    needs_corroboration = len(wanted_tracks) == 1
    for wanted_track in wanted_tracks:
        wanted_keys = soularr._wanted_keys(wanted_track["title"], album_title)
        best_match = 0.0
        track_edges = []
        for file_idx, matchers in enumerate(file_matchers):
            if soularr._is_other_recording(file_markers[file_idx], wanted_keys[0]):
                continue
            if soularr._durations_disagree(wanted_track, slskd_tracks[file_idx]):
                continue
            ratio = soularr._match_ratio(wanted_keys, matchers)
            if (needs_corroboration and ratio < soularr.STRONG_MATCH_RATIO
                    and not soularr._durations_agree(wanted_track, slskd_tracks[file_idx])):
                continue
            if ratio > best_match:
                best_match = ratio
            # `>= minimum` mirrors _match_ratio's own accept test, so a candidate
            # landing exactly on the threshold isn't admitted there only to be
            # dropped from the graph here.
            if ratio >= soularr.minimum_match_ratio:
                track_edges.append(file_idx)
        if best_match < soularr.minimum_match_ratio:
            return False
        if any(soularr._durations_agree(wanted_track, slskd_tracks[i]) for i in track_edges):
            duration_checked += 1
        total_match += best_match
        edges.append(track_edges)
    # Distinct-coverage gate: every wanted track must be assignable to its OWN file
    # via maximum bipartite matching (augmenting paths). file_owner[file_idx] is the
    # wanted-track index currently holding that file, or -1. Maximum matching, not
    # greedy, so a legitimate album whose titles cross-match several files is never
    # rejected for a collision a re-assignment could resolve. Inputs are small (a
    # release's tracks against one folder's files), so O(V*E) is ample.
    #
    # Decoupled from the ratio above on purpose: the gate decides only whether a
    # one-to-one cover EXISTS; the reported ratio stays the average of each track's
    # best file, so the stat is unchanged and independent of which equally-valid
    # assignment the matching happens to settle on.
    file_owner = [-1] * len(file_matchers)

    def _assign(track_idx, visited):
        for file_idx in edges[track_idx]:
            if file_idx in visited:
                continue
            visited.add(file_idx)
            if file_owner[file_idx] == -1 or _assign(file_owner[file_idx], visited):
                file_owner[file_idx] = track_idx
                return True
        return False

    for track_idx in range(len(wanted_tracks)):
        if not _assign(track_idx, set()):
            # This track cannot be given a file of its own without stealing one
            # every alternative assignment also needs: the folder has no distinct
            # file for it, so the release is genuinely short here.
            return False
    average_ratio = total_match / len(wanted_tracks)
    logger.info(f"Found match from user: {username} for {len(wanted_tracks)} tracks! Track attributes: {filetype}")
    logger.info(f"Average sequence match ratio: {average_ratio} "
                f"(durations checked {duration_checked}/{len(wanted_tracks)})")
    logger.info("SUCCESSFUL MATCH")
    if match_out is not None:
        match_out["ratio"] = average_ratio
    return True


# How exactly a single's duration must agree with a file before that file may be
# taken from inside an ALBUM folder. The user's rule is "exactly"; one second is
# the rounding gap between sources, not drift -- Seekr's MusicBrainz lengths are
# rounded to the nearest second (sources/musicbrainz.py) while peers commonly
# truncate, so one recording can read 248 on one side and 247 on the other.
SINGLE_FROM_ALBUM_TOLERANCE_S = 1


def pick_single_from_folder(wanted_track, slskd_files, filetype, album_title):
    """The one file in an ALBUM folder that is this single, or None.

    Most singles exist on Soulseek only inside their album (measured
    2026-09-23: all 88 folders for "Don't Tread On Me" were copies of
    "Metallica"), and the count gate refuses every one of them. Taking a
    single track out of an album is only safe on stronger evidence than a
    whole-album match needs, because nothing else in the folder corroborates
    it. So a file qualifies only when ALL of these hold:

    - it is of the filetype being matched (no sidecars);
    - it is not labelled as another recording (the live/demo/remix veto);
    - its title is a STRONG match (>= STRONG_MATCH_RATIO);
    - both durations are KNOWN and agree within SINGLE_FROM_ALBUM_TOLERANCE_S.
      An unknown is no evidence here, unlike everywhere else.

    Returns (file, ratio) for the best-titled qualifying file, or None.
    """
    wanted = _positive_seconds(wanted_track.get("durationSeconds"))
    if wanted is None:
        return None
    extension = filetype.split(" ")[0].lower()
    wanted_keys = soularr._wanted_keys(wanted_track["title"], album_title)
    best = None
    for f in slskd_files:
        if f["filename"].rsplit(".", 1)[-1].lower() != extension:
            continue
        found = _positive_seconds(f.get("length"))
        if found is None or abs(found - wanted) > SINGLE_FROM_ALBUM_TOLERANCE_S:
            continue
        if soularr._is_other_recording(soularr._recording_markers(f["filename"]), wanted_keys[0]):
            continue
        ratio = soularr._match_ratio(wanted_keys, soularr._file_matchers(f["filename"]))
        if ratio < STRONG_MATCH_RATIO:
            continue
        if best is None or ratio > best[1]:
            best = (f, ratio)
    return best


def album_track_num(directory):
    files = directory["files"]
    # Lowercase both sides: peer filenames frequently use uppercase extensions
    # (.FLAC, .MP3) while allowed_filetypes comes from config as-typed. A
    # case-sensitive compare here would undercount those files and fail the
    # count gate in check_for_match, silently dropping otherwise-valid folders.
    # Mirrors the case-insensitive comparison already done in download_filter.
    allowed_filetypes_no_attributes = [item.split(" ")[0].lower() for item in soularr.allowed_filetypes]
    count = 0
    index = -1
    filetype = ""
    for file in files:
        # Resource forks carry the audio extension of the file they shadow
        # ("._01 Song.flac"), so counting them OVERSTATES the folder by exactly the
        # number present. download_filter always strips them, so an N-track release
        # would clear check_for_match's `count == len(tracks)` gate against a folder
        # holding only N-1 real tracks and then enqueue N-1 -- an album short from
        # the moment it was grabbed, and parked for "missing tracks" at the tagger.
        # Count what will actually be downloaded.
        if soularr.is_resource_fork(file["filename"]):
            continue
        current_filetype = file["filename"].split(".")[-1].lower()
        if current_filetype in allowed_filetypes_no_attributes:
            new_index = allowed_filetypes_no_attributes.index(current_filetype)
            if index == -1:
                index = new_index
                filetype = allowed_filetypes_no_attributes[index]
            elif new_index != index:
                filetype = ""
                break
            count += 1
    return_data = {"count": count, "filetype": filetype}
    return return_data


# ext4, XFS and APFS all cap a single path COMPONENT at 255 BYTES, and the cap
# is on the UTF-8 encoding rather than the character count -- a name well under
# 255 characters is still refused when it is mostly multi-byte. Nothing upstream
# bounds an artist or a title, so the name importer.process_completed_album
# builds ("Artist - Title (Year) [Type]") is only as short as the metadata
# happens to be.
MAX_FOLDER_NAME_BYTES = 255


def _truncate_to_bytes(text, limit):
    """Longest prefix of `text` fitting `limit` UTF-8 bytes, on a codepoint boundary.

    Slicing the encoded bytes can land mid-sequence, which would write a name no
    filesystem can decode back; decoding with "ignore" drops that trailing
    partial sequence instead of splitting it. Only the tail can ever be partial
    here, because the input is a `str` and so encodes cleanly by construction.
    """
    encoded = text.encode("utf-8")
    if len(encoded) <= limit:
        return text
    return encoded[:limit].decode("utf-8", "ignore")


# Characters no filesystem in play will accept in a component. `.` is NOT among
# them: it is legal everywhere mid-name, and stripping it everywhere turned
# "Vol. 2" into "Vol 2" and "Mr. Blue" into "Mr Blue", weakening the folder-name
# hint beets matches on for no gain. Only the ENDS of a name are special -- a
# leading dot hides the directory on Unix, a trailing one is rejected by Windows
# and silently dropped by SMB -- and _tidy handles exactly those.
_ILLEGAL_CHARACTERS = re.compile(r'[<>:"/\\|?*]')

# Reserved by Windows as whole components, with or without an extension, and
# unusable even on a share mounted from elsewhere. Irrelevant on ext4, which is
# why the collection has never hit one; it costs nothing to not lose an album
# named "Con" or "Aux" the day processed_dir moves onto SMB.
_RESERVED_NAMES = (
    {"CON", "PRN", "AUX", "NUL"}
    | {f"COM{i}" for i in range(1, 10)}
    | {f"LPT{i}" for i in range(1, 10)}
)

# Last resort when a name sanitizes away to nothing (a title of only illegal
# characters, or only dots). The empty string would make os.path.join collapse to
# the album's scope directory, so the album's files would be staged directly into
# it -- and the next album to do the same would mix its tracks into them.
_FALLBACK_FOLDER_NAME = "_"


def _tidy(name):
    """Trim whitespace, and the dots that are illegal at either end."""
    return name.strip().strip(".").strip()


def sanitize_folder_name(folder_name):
    valid_characters = _ILLEGAL_CHARACTERS.sub("", folder_name)
    # Capped HERE rather than at the call site because this is already the
    # "make this string usable as a directory name" seam, and it is the only
    # one: importer.py builds every staging folder through it, so one guarantee
    # covers staging, the parked/processed folders that inherit the basename,
    # and anything added later.
    #
    # An over-long name previously raised ENAMETOOLONG out of os.makedirs, which
    # propagated through process_completed_album to recover_pending_imports --
    # and that catches, logs and leaves the album journaled "importing", so the
    # SAME album failed identically on every start with no way out but hand
    # surgery on grab_list.json (album 9961234, stranded 2026-08-31 -> 09-02).
    #
    # Truncation takes the tail, losing "(Year) [Type]" on the few names long
    # enough to need it. That is deliberate: the leading artist and title are
    # what beets matches on, and this string was never the collision guard --
    # importer.py stages under a per-album PARENT dir (`album_scope`) precisely
    # because distinct albums can already produce identical names.
    #
    # Note the residual, because it is not zero: `album_scope` is
    # `album_id or "_"`, so albums arriving WITHOUT an album_id (older records,
    # manual force-imports) all share the "_" scope. For those, two albums whose
    # names agree for the first 255 bytes would now share a staging folder where
    # before they might not have -- and per importer.py's own note that mixes
    # their tracks while both completeness checks still pass. It takes two
    # untracked albums by one artist agreeing to byte 255, so this widens an
    # existing hole rather than opening one; if it ever bites, the fix is to give
    # the "_" scope a real discriminator, not to lengthen this name.
    #
    # Tidied again after the cut, because the cut can land on a space or a dot and
    # a trailing blank or dot in a directory name breaks SMB and Windows.
    name = _tidy(_truncate_to_bytes(_tidy(valid_characters), MAX_FOLDER_NAME_BYTES))
    # Windows reserves these by STEM, so the escape has to land on the stem too:
    # appending to the whole name turns "aux.txt" into "aux.txt_", whose stem is
    # still AUX and which Windows still refuses. Suffix rather than replace, so
    # the name stays recognisable to an operator reading a needs-review folder.
    # The extra byte cannot re-breach the cap: a reserved stem is at most 4 chars,
    # so a name containing one is nowhere near 255 bytes.
    stem, dot, rest = name.partition(".")
    if stem.upper() in _RESERVED_NAMES:
        name = stem + "_" + dot + rest
    return name or _FALLBACK_FOLDER_NAME


RESOURCE_FORK_PATTERNS = ("@SynoResource", "@eaDir", "._")


def is_resource_fork(filename):
    """Returns True for Synology and macOS resource fork files that should never be downloaded."""
    bare = filename.split("\\")[-1]
    return any(bare.startswith(p) or bare.endswith(p) for p in RESOURCE_FORK_PATTERNS)


# File fields the matching/enqueue pipeline actually reads from cached peer
# directory listings: filename (matching, enqueue paths), size (enqueue), the
# audio attributes consulted by filetype checks, and length (seconds; the
# duration gate in album_match). Everything else slskd returns is dropped before
# caching to keep folder_cache small. Entries cached before `length` was kept
# simply lack it, which the duration gate reads as "unknown".
CACHED_FILE_FIELDS = ("filename", "size", "bitRate", "sampleRate", "bitDepth", "length")


def slim_directory(directory):
    """
    Returns a slimmed copy of a slskd directory listing containing only the
    fields the rest of the pipeline reads. Peer libraries are large and
    folder_cache is held in memory for the whole run and persisted to disk,
    so unused fields are pure overhead.
    """
    return {
        "name": directory.get("name", ""),
        "files": [
            {k: f[k] for k in CACHED_FILE_FIELDS if k in f}
            for f in directory.get("files", [])
        ],
    }


def download_filter(allowed_filetype, directory):
    """
    Filters the directory listing from SLSKD using the filetype whitelist.
    If not using the whitelist it will only return the audio files of the allowed filetype.
    This is to prevent downloading m3u,cue,txt,jpg,etc. files that are sometimes stored in
    the same folders as the music files.
    Returns a new directory dict; the input is never mutated, so cached
    listings from folder_cache can be passed in directly. Its "all_files" keeps
    the whole listing (resource forks aside), for search.enqueue_artwork.
    """
    logger.debug("download_filtering")
    # Always strip resource fork files regardless of download_filtering setting
    files = []
    for file in directory["files"]:
        if soularr.is_resource_fork(file["filename"]):
            logger.debug(f"Stripping resource fork file: {file['filename']}")
        else:
            files.append(file)
    all_files = list(files)
    if soularr.download_filtering:
        allowed_extensions = {allowed_filetype.split(" ")[0].lower()}
        if soularr.use_extension_whitelist:
            allowed_extensions.update(e.lower() for e in soularr.extensions_whitelist)
        logger.debug(f"Accepted extensions: {sorted(allowed_extensions)}")
        kept = []
        for file in files:
            if file["filename"].rsplit(".", 1)[-1].lower() in allowed_extensions:
                kept.append(file)
            else:
                logger.debug(f"Unwanted file: {file['filename']}")
        files = kept
    return {**directory, "files": files, "all_files": all_files}


_ARTWORK_EXTS = (".jpg", ".jpeg", ".png")
# Words naming the front cover: "cover.jpg", "00-front.png", "Folder.jpg",
# "Artist - Album - Cover.jpg".
_COVER_WORDS = frozenset(("cover", "front", "folder"))
# Words naming a scan that is not the front cover.
_NOT_COVER_WORDS = frozenset((
    "back", "rear", "inlay", "inside", "inner", "tray", "booklet", "label",
    "matrix", "spine", "obi", "disc", "disk", "cd"))
_NOT_COVER_NUMBERED = re.compile(r"^(?:cd|disc|disk|page|scan)\d+$")


def _words(text):
    return [w for w in re.split(r"[^a-z0-9]+", (text or "").lower()) if w]


def pick_cover(files, title="", artist="", max_bytes=20 * 1024 * 1024):
    """
    The front-cover image in a peer's folder listing, or None.

    Taken only when it can be told apart: the image named as the front cover
    (cover/front/folder, the biggest of them), else the folder's ONLY image. A
    folder of several unnamed scans gets none: picking one would be a guess, and
    a back cover or a CD label embedded as the album's art is worse than none.
    Names are read word by word, and the album's own title and artist words are
    no evidence either way ("Back to Black.jpg", "Discovery - Cover.jpg").
    Never a resource fork, never an empty or oversized file.
    """
    own = set(_words(title)) | set(_words(artist))
    picked_named, sole = [], []
    for f in files:
        name = f.get("filename", "")
        size = f.get("size") or 0
        if (os.path.splitext(name)[1].lower() not in _ARTWORK_EXTS
                or soularr.is_resource_fork(name) or not 0 < size <= max_bytes):
            continue
        stem = os.path.splitext(name.replace("\\", "/").rsplit("/", 1)[-1])[0]
        words = [w for w in _words(stem) if w not in own]
        not_cover = any(w in _NOT_COVER_WORDS or _NOT_COVER_NUMBERED.match(w) for w in words)
        sole.append((f, not_cover))
        if not not_cover and any(w in _COVER_WORDS for w in words):
            picked_named.append(f)
    if picked_named:
        return max(picked_named, key=lambda f: f.get("size") or 0)
    if len(sole) == 1 and not sole[0][1]:
        return sole[0][0]
    return None


def is_blacklisted(title: str) -> bool:
    title_lower = title.lower()
    for word in soularr.title_blacklist:
        if word in title_lower:
            # DEBUG: filter_list announces the skip itself, once per album.
            logger.debug(f"Skipping {title} due to blacklisted word: {word}")
            return True
    return False


# (reason, album id) pairs filter_list has already announced at INFO. A claim in
# the continuous stream can offer the same blacklisted or denylisted albums again
# (once per refresh even after F-11's exclusion), and a line per album per claim
# buried the log: 49 lines a claim, 1,116 in one minute (config drive
# 2026-09-28). Repeats go to DEBUG.
#
# "Repeat" means filtered CONTINUOUSLY: an album that passes filter_list has its
# announcements forgotten, so if it is filtered again later (a denylist entry
# re-earned, a title_blacklist edit) the operator reading INFO sees why an album
# that was fine yesterday is skipped today. That also bounds the set to albums
# currently being filtered, rather than every album ever filtered.
_skip_announced = set()
_SKIP_REASONS = ("denylisted", "blacklisted")


def _log_skip(reason, album, message):
    key = (reason, album.get("id"))
    level = logging.DEBUG if key in _skip_announced else logging.INFO
    _skip_announced.add(key)
    logger.log(level, message)


def filter_list(albums, in_flight_ids=None):
    # Album records are only ever read downstream, so the filtered list can
    # share the original dicts — no defensive copies needed.
    # in_flight_ids: album IDs that are still queued/downloading in slskd from a
    # previous run (the persisted grab list). They are excluded here so the new
    # search cycle never re-searches and re-enqueues an album that is already in
    # flight — the source of duplicate downloads piling into the album folder.
    in_flight_ids = in_flight_ids or set()
    if soularr.enable_search_denylist:
        candidates = []
        denylist = soularr.load_search_denylist(soularr.denylist_file_path, soularr.denylist_decay_hours)
        for album in albums:
            if not soularr.is_search_denylisted(denylist, album["id"], soularr.max_search_failures):
                candidates.append(album)
            else:
                _log_skip("denylisted", album,
                          f"Skipping denylisted album: {album['artistName']} - {album['title']} (ID: {album['id']})")
    else:
        candidates = albums
    list_to_download = []
    for album in candidates:
        if album["id"] in in_flight_ids:
            logger.info(
                f"Skipping album already in flight from a previous run: "
                f"{album['artistName']} - {album['title']} (ID: {album['id']})")
            continue
        if soularr.is_abandoned(album["id"]):
            # The claim on this album could not be renewed, so Seekr may already
            # have handed it to another stack. Searching and enqueueing it now is
            # the double-download the lease exists to prevent.
            #
            # NOT a failure: nothing was learned about whether the album is
            # obtainable, only that this stack lost contact with Seekr. So it
            # does not touch the denylist, the blocklist, max_download_failures,
            # or the wanted flag -- it is simply skipped.
            logger.info(
                f"Skipping abandoned album (claim could not be renewed): "
                f"{album['artistName']} - {album['title']} (ID: {album['id']})")
            continue
        if soularr.is_blacklisted(album["title"]):
            _log_skip("blacklisted", album,
                      f"Skipping blacklisted album: {album['artistName']} - {album['title']} (ID: {album['id']})")
            continue
        for reason in _SKIP_REASONS:
            _skip_announced.discard((reason, album["id"]))
        list_to_download.append(album)
    if len(list_to_download) > 0:
        return list_to_download
    else:
        return None


def verify_filetype(file, allowed_filetype):
    # Lowercase the extension so peers using uppercase extensions (.FLAC, .MP3)
    # are still recognised; allowed_filetype is lowercased at the comparison
    # below. This keeps verify_filetype consistent with download_filter and
    # album_track_num, all of which match extensions case-insensitively.
    current_filetype = file["filename"].split(".")[-1].lower()
    bitdepth = None
    samplerate = None
    bitrate = None
    if "bitRate" in file:
        bitrate = file["bitRate"]
    if "sampleRate" in file:
        samplerate = file["sampleRate"]
    if "bitDepth" in file:
        bitdepth = file["bitDepth"]
    # Check if the types match up for the current files type and the current type from the config
    if current_filetype == allowed_filetype.split(" ")[0].lower():
        # Check if the current type from the config specifies other attributes than the filetype (bitrate etc)
        if " " in allowed_filetype:
            selected_attributes = allowed_filetype.split(" ")[1]
            # If it is a bitdepth/samplerate pair instead of a simple bitrate
            if "/" in selected_attributes:
                selected_bitdepth = selected_attributes.split("/")[0]
                try:
                    # round() rather than int() so float values like 88.2 * 1000
                    # don't truncate a hertz low due to IEEE-754 representation.
                    selected_samplerate = str(round(float(selected_attributes.split("/")[1]) * 1000))
                except (ValueError, IndexError):
                    logger.warning("Invalid samplerate in selected_attributes")
                    return False
                if bitdepth and samplerate:
                    return str(bitdepth) == str(selected_bitdepth) and str(samplerate) == str(selected_samplerate)
                else:
                    return False
            # If it is a bitrate
            else:
                selected_bitrate = selected_attributes
                if bitrate:
                    return str(bitrate) == str(selected_bitrate)
                else:
                    return False
        # If no bitrate or other info then it is a match so return true
        else:
            return True
    else:
        return False
