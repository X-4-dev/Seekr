"""
Matching, filtering and file-type verification: deciding whether a peer's files
satisfy a wanted album and which files are eligible to download.
"""
import re
import difflib
import logging

import soularr

logger = logging.getLogger("soularr")


def _match_ratio(wanted_filename, prepended_filename, slskd_filename, full_matcher):
    """
    Match ratio for one wanted name against one candidate file, tried as a
    chain of variants: exact name first, then with the junk prefix split off
    (" " and "_" separators), then the same three with the album title
    prepended. The chain stops at the first variant that reaches
    minimum_match_ratio.

    Cheap quick-ratio upper bounds gate the expensive full ratio computation:
    if even the upper bound can't reach the minimum, the bound (necessarily
    below the minimum) stands in for the exact value, which never changes the
    match outcome since sub-minimum ratios all fail the same way.

    All three filename arguments are already lowercased by album_match, so the
    comparison here is case-insensitive; the full_matcher's seq2 must be the
    same lowercased filename as slskd_filename for the cached and recomputed
    variants to score the same candidate.
    """
    variants = (
        (wanted_filename, None),
        (wanted_filename, " "),
        (wanted_filename, "_"),
        (prepended_filename, None),
        (prepended_filename, " "),
        (prepended_filename, "_"),
    )
    ratio = 0.0
    for wanted, separator in variants:
        if separator is None:
            matcher = full_matcher
            matcher.set_seq1(wanted)
        else:
            # Split off the junk at the start of the candidate filename: keep
            # only as many trailing separator-chunks as the wanted name has words.
            word_count = len(wanted.split())
            truncated = " ".join(slskd_filename.split(separator)[-word_count:])
            matcher = difflib.SequenceMatcher(None, wanted, truncated)
        ratio = matcher.real_quick_ratio()
        if ratio < soularr.minimum_match_ratio:
            continue
        ratio = matcher.quick_ratio()
        if ratio < soularr.minimum_match_ratio:
            continue
        ratio = matcher.ratio()
        if ratio >= soularr.minimum_match_ratio:
            return ratio
    return ratio


def album_match(wanted_tracks, slskd_tracks, username, filetype, album_title, match_out=None):
    """
    Returns True if every wanted track matches a candidate file at or above
    minimum_match_ratio. When match_out is a dict, the album's average per-track
    match ratio is written to match_out["ratio"] on a successful match (used to
    record match quality for the statistics page); it is left untouched on a miss.
    """
    if not wanted_tracks:
        return False
    total_match = 0.0
    extension = filetype.split(" ")[0].lower()
    # Match case-insensitively: a peer's casing of a title/filename ("THE LETTER"
    # vs "The Letter") carries no signal about whether the file is the wanted
    # track, but difflib.SequenceMatcher compares character-for-character, so a
    # case difference needlessly drags the ratio down and can drop a valid match.
    # Lowercasing both sides — the candidate filename (bound as seq2 below and
    # also split for truncation inside _match_ratio) and the wanted/prepended
    # names — removes that penalty without loosening what actually matches.
    #
    # One matcher per candidate file with the filename bound as seq2.
    # SequenceMatcher caches its seq2 preprocessing, so matching several
    # wanted names against the same file only pays that cost once.
    file_matchers = []
    for slskd_track in slskd_tracks:
        filename = slskd_track["filename"].lower()
        matcher = difflib.SequenceMatcher()
        matcher.set_seq2(filename)
        file_matchers.append((filename, matcher))
    for wanted_track in wanted_tracks:
        wanted_filename = (wanted_track["title"] + "." + extension).lower()
        prepended_filename = album_title.lower() + " " + wanted_filename
        best_match = 0.0
        for slskd_filename, matcher in file_matchers:
            ratio = soularr._match_ratio(wanted_filename, prepended_filename, slskd_filename, matcher)
            if ratio > best_match:
                best_match = ratio
        if best_match < soularr.minimum_match_ratio:
            # Every wanted track must match, so one miss fails the album —
            # no point scoring the remaining tracks. Uses the same `< minimum`
            # boundary as _match_ratio's accept test (`ratio >= minimum`) so a
            # best candidate landing exactly on the threshold isn't accepted
            # there only to be rejected here.
            return False
        total_match += best_match
    average_ratio = total_match / len(wanted_tracks)
    logger.info(f"Found match from user: {username} for {len(wanted_tracks)} tracks! Track attributes: {filetype}")
    logger.info(f"Average sequence match ratio: {average_ratio}")
    logger.info("SUCCESSFUL MATCH")
    if match_out is not None:
        match_out["ratio"] = average_ratio
    return True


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


def sanitize_folder_name(folder_name):
    valid_characters = re.sub(r'[<>:."/\\|?*]', "", folder_name)
    return valid_characters.strip()


RESOURCE_FORK_PATTERNS = ("@SynoResource", "@eaDir", "._")


def is_resource_fork(filename):
    """Returns True for Synology and macOS resource fork files that should never be downloaded."""
    bare = filename.split("\\")[-1]
    return any(bare.startswith(p) or bare.endswith(p) for p in RESOURCE_FORK_PATTERNS)


# File fields the matching/enqueue pipeline actually reads from cached peer
# directory listings: filename (matching, enqueue paths), size (enqueue), and
# the audio attributes consulted by filetype checks. Everything else slskd
# returns is dropped before caching to keep folder_cache small.
CACHED_FILE_FIELDS = ("filename", "size", "bitRate", "sampleRate", "bitDepth")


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
    listings from folder_cache can be passed in directly.
    """
    logger.debug("download_filtering")
    # Always strip resource fork files regardless of download_filtering setting
    files = []
    for file in directory["files"]:
        if soularr.is_resource_fork(file["filename"]):
            logger.debug(f"Stripping resource fork file: {file['filename']}")
        else:
            files.append(file)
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
    return {**directory, "files": files}


def is_blacklisted(title: str) -> bool:
    title_lower = title.lower()
    for word in soularr.title_blacklist:
        if word in title_lower:
            logger.info(f"Skipping {title} due to blacklisted word: {word}")
            return True
    return False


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
                logger.info(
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
        if soularr.is_blacklisted(album["title"]):
            logger.info(f"Skipping blacklisted album: {album['artistName']} - {album['title']} (ID: {album['id']})")
            continue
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
