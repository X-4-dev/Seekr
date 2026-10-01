"""collectioninv.py - observing the music collection, and nothing else.

Walks one artist directory and reports what is on disk: the album folders, the
tags on a sample file from each, a cheap change signature, and the file
manifest. It makes no HTTP calls, touches no database, and does no matching —
those are `collectionscan.py`'s job, server-side.

That split is the point. This module is COPIED INTO BOTH IMAGES by the
Dockerfiles (the pattern `pathsafe.py` and `matching.py` already use), because
the parse has to happen next to the files: duration comes from the decoded
audio header rather than a tag, and ID3v1/APEv2 live at the file *tail*, so
reading a file head over HTTP would parse some albums wrong in silence — and
would cost one request per file rather than one per artist directory.

Everything here was moved verbatim out of the `seekr` CLI. Do not "tidy" it:
the behaviour is load-bearing and was validated against the real collection.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

#: Audio the collection may hold. The scanner's definition of "this directory
#: is an album" rests on it: a folder with none of these is not an album, no
#: matter what else it contains.
MUSIC_EXTENSIONS = frozenset({
    ".mp3", ".flac", ".m4a", ".ogg", ".opus",
    ".wav", ".aiff", ".wv", ".ape",
})


def contains_audio_files(path: Path) -> bool:
    try:
        for candidate in path.rglob("*"):
            if candidate.is_file() and candidate.suffix.lower() in MUSIC_EXTENSIONS:
                return True
    except (PermissionError, OSError):
        pass
    return False


def first_audio_file(album_dir: Path) -> Optional[Path]:
    try:
        candidates = sorted(
            p for p in album_dir.iterdir()
            if p.is_file() and p.suffix.lower() in MUSIC_EXTENSIONS
        )
        return candidates[0] if candidates else None
    except (PermissionError, OSError):
        return None


def album_signature(album_dir: Path) -> Optional[tuple[int, int, int]]:
    """A cheap content signature for an album directory: the (count, total
    size, newest mtime-ns) of the audio files under it, recursing into disc
    subdirectories the same way contains_audio_files does. Returns None when
    the directory holds no audio — which doubles as the "skip this directory"
    signal, so it replaces a separate contains_audio_files check.

    Catches what the incremental scan cares about: re-tagging bumps a file's
    mtime (and usually its size), and adding/removing/replacing tracks moves
    the count or total size. Only a same-count/same-size/same-mtime swap slips
    through, which is negligible in practice."""
    count = 0
    total_size = 0
    max_mtime = 0
    try:
        for candidate in album_dir.rglob("*"):
            if not (candidate.is_file()
                    and candidate.suffix.lower() in MUSIC_EXTENSIONS):
                continue
            try:
                st = candidate.stat()
            except (PermissionError, OSError):
                continue
            count += 1
            total_size += st.st_size
            if st.st_mtime_ns > max_mtime:
                max_mtime = st.st_mtime_ns
    except (PermissionError, OSError):
        pass
    if count == 0:
        return None
    return (count, total_size, max_mtime)


def read_album_files(album_dir: Path) -> list:
    """Every regular file under album_dir as (relpath, size, mtime), relpath
    POSIX and relative to album_dir, sorted by relpath. This is the twin of the
    server's storage._walk: all files ride along (not just audio), symlinks are
    skipped so a planted link can't smuggle in outside files, and the sort fixes
    the member order the audition/loose-file endpoints index."""
    out: list = []
    for dirpath, dirnames, filenames in os.walk(album_dir, followlinks=False):
        dirnames.sort()
        for name in sorted(filenames):
            p = Path(dirpath) / name
            try:
                if p.is_symlink() or not p.is_file():
                    continue
                st = p.stat()
            except OSError:
                continue
            out.append((
                p.relative_to(album_dir).as_posix(), st.st_size, st.st_mtime,
            ))
    out.sort(key=lambda t: t[0])
    return out


@dataclass(slots=True)
class AlbumWalk:
    """What one traversal of an album folder yields. See :func:`walk_album`."""
    signature: Optional[tuple]
    sample: Optional[Path]
    files: list


def walk_album(album_dir: Path) -> AlbumWalk:
    """:func:`album_signature`, :func:`first_audio_file` and
    :func:`read_album_files` from ONE traversal of the folder.

    The three each walked the same folder: an rglob, an iterdir and an
    os.walk, with an `is_file` and a `stat` per file in two of them -- up to
    six filesystem calls per file and three listings per album, on every
    album of every scan. Here a file costs one `lstat`; `DirEntry` answers
    the type questions from the directory listing itself on Linux, where the
    agent runs.

    **The result is identical to the three, quirks included**, and
    WalkAlbumTest pins it against them -- they are kept as the oracle. The
    signature is the key of the production incremental cache: a formula that
    drifted by one file would make the next incremental scan re-read the
    whole collection. So, exactly as before:

    * the signature counts audio files, FOLLOWING a symlinked file (the
      original's `is_file()` and `stat()` both follow) but never descending
      into a symlinked directory;
    * the sample is the sorted-first audio file at the TOP level only,
      symlinks followed;
    * the manifest lists every regular file and NO symlink, `st_mtime` as a
      float, sorted by POSIX relpath.

    `os.lstat` rather than `DirEntry.stat()`: on Linux they are the same
    single call, but on Windows the DirEntry's numbers come from the
    directory entry, which NTFS updates lazily for a file still being
    written -- the local backend must see what the old `Path.stat()` saw.
    """
    count = 0
    total_size = 0
    max_mtime = 0
    top_audio: list = []
    files: list = []

    # An explicit stack, as os.walk and pathlib's glob both use: recursion
    # would turn a pathologically deep folder into a RecursionError, which
    # is not an OSError and would fail the whole artist folder every scan.
    # Order is irrelevant -- the manifest is sorted at the end, and the
    # sample comes from the top level only.
    stack: list = [(album_dir, "", True)]
    while stack:
        dirpath, rel, top = stack.pop()
        try:
            with os.scandir(dirpath) as it:
                entries = list(it)
        except OSError:
            continue
        for entry in entries:
            try:
                if entry.is_dir(follow_symlinks=False):
                    stack.append((dirpath / entry.name,
                                  f"{rel}{entry.name}/", False))
                    continue
                audio = Path(entry.name).suffix.lower() in MUSIC_EXTENSIONS
                if entry.is_symlink():
                    # Counted and eligible as the sample, as the originals'
                    # following is_file()/stat() had it -- but never in the
                    # manifest, so a planted link cannot smuggle a file out.
                    if not (audio and entry.is_file()):
                        continue
                    st = os.stat(entry.path)
                else:
                    if not entry.is_file(follow_symlinks=False):
                        continue
                    st = os.lstat(entry.path)
                    files.append((rel + entry.name, st.st_size, st.st_mtime))
            except OSError:
                continue
            if audio:
                count += 1
                total_size += st.st_size
                if st.st_mtime_ns > max_mtime:
                    max_mtime = st.st_mtime_ns
                if top:
                    top_audio.append(dirpath / entry.name)

    files.sort(key=lambda t: t[0])
    return AlbumWalk(
        signature=(count, total_size, max_mtime) if count else None,
        sample=min(top_audio) if top_audio else None,
        files=files,
    )


# ---------------------------------------------------------------------------
# Tag reading. Every function below this line was lifted verbatim from the
# `seekr` CLI by AST extraction, not retyped -- retyping 20 functions is the
# exact mechanism that produced the matcher drift this module exists to end.
#
# A test asserted that fidelity function by function while both copies existed.
# It was deleted with the CLI, and could not survive it: there is nothing left
# to compare against. These functions are now the ONLY copy, which is the whole
# point -- but it does mean their behaviour is pinned by the tests in
# tests/test_collectioninv.py alone, not by agreement with a second source.
# ---------------------------------------------------------------------------

# ID3 TXXX descriptions and the release-key descriptor sets these
# readers match against. Lifted with the functions that use them.
_ALBUM_ARTIST_ID_DESC = "musicbrainz album artist id"
_TRACK_ARTIST_ID_DESC = "musicbrainz artist id"
# Album-level ID frames. `MusicBrainz Release Group Id` matches seekr's
# `mb_release_group_id` column directly (free shortcut, no API call). The
# beets-unified `MusicBrainz Album Id` field can hold an MB release UUID,
# a Discogs release ID, or a Deezer album ID depending on which source
# beets used at import — the importer resolves these via the server's
# /sources/.../releases and /sources/deezer/albums endpoints.
_ALBUM_RELEASE_GROUP_ID_DESC = "musicbrainz release group id"
_ALBUM_ID_DESC = "musicbrainz album id"
# Frame names read out of beets' own MediaFile rather than assumed:
#   isrc       -> TSRC
#   barcode    -> TXXX:BARCODE
#   catalognum -> TXXX:CATALOGNUMBER | CATALOGID | DISCOGS_CATALOG
#   label      -> TPUB and TXXX:label
# The extra catalogue spellings matter: a reader matching only CATALOGNUMBER
# silently misses the Discogs-sourced releases.
_BARCODE_DESCS = ("barcode", "upc", "ean")
_CATNO_DESCS = ("catalognumber", "catalogid", "discogs_catalog",
                "catalog number", "catalognum")
_LABEL_DESCS = ("label", "publisher")
#: Values that mean "no label". Kept as a label they would make every such
#: release agree on catno+label, which is the opposite of an identifier.
#: Mirrors referenceset._SENTINEL_LABELS.
_SENTINEL_LABELS = {
    "", "[no label]", "no label", "not on label", "none", "n/a", "unknown",
    "[none]", "-",
}

_UUID_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$",
    re.IGNORECASE,
)

_VORBIS_ALBUM_ARTIST_ID = "musicbrainz_albumartistid"

_VORBIS_TRACK_ARTIST_ID = "musicbrainz_artistid"

_VORBIS_RELEASE_GROUP_ID = "musicbrainz_releasegroupid"

_VORBIS_ALBUM_ID = "musicbrainz_albumid"

#: How many tracks of one album `read_track_signal` will open. It bounds the
#: most expensive read in this module -- 462ms per album measured on the
#: production collection, against 57ms for everything else combined.
#:
#: **24 is not derived from a measurement.** It is a round number a little
#: above a typical album, chosen so a normal release is read whole and a
#: 200-track box set cannot dominate a scan. What it should be depends on how
#: many tracks identity-proof stage 3 actually needs to corroborate a release,
#: and nobody has measured that. Raising it costs linearly; lowering it risks
#: thinning the only evidence stage 3 has. Measure before moving it.
TRACK_SIGNAL_FILE_CAP = 24



@dataclass(slots=True)
class FileTags:
    """Everything `_album_meta_from_dir` reads off one sample file."""
    artist_ids: list[str] = field(default_factory=list)
    mb_release_group_ids: list[str] = field(default_factory=list)
    tag_album_ids: list[str] = field(default_factory=list)
    genres: list[str] = field(default_factory=list)
    is_compilation: bool = False
    release_keys: dict = field(default_factory=dict)

def _split_multi_value(raw: str) -> list[str]:
    """beets multi-value tags are semicolon-separated; some taggers use
    '/'. Try ';' first; fall back to '/' only for non-UUID strings."""
    if not raw:
        return []
    if ";" in raw:
        parts = [p.strip() for p in raw.split(";")]
    elif "/" in raw and not _UUID_RE.match(raw.strip()):
        parts = [p.strip() for p in raw.split("/")]
    else:
        parts = [raw.strip()]
    return [p for p in parts if p]

def _flatten_vorbis_tags(path: Path, MutagenFile) -> dict:
    """One file's Vorbis comments as `{lowercase name: value}`.

    Shared by every Vorbis reader below. Multi-values are joined with ';' —
    the separator `_split_multi_value` expects — and EMPTY values are dropped,
    which is not a nicety: beets writes the full field set on every file, so a
    FLAC it tagged carries `isrc=['']`, `barcode=['']`, `catalognumber=['']`
    and `label=['']` whether or not it knows any of them. A reader that kept
    those would hand empty strings to the resolver as though they were keys.
    (Verified against a beets-tagged FLAC from the download pipeline, not
    assumed.)

    Never raises: mutagen is a hard dependency of import-collection but only
    best-effort for scan, so a tag read must degrade to "absent".
    """
    if MutagenFile is None:
        return {}
    try:
        handle = MutagenFile(str(path))
        tags = getattr(handle, "tags", None)
        if not tags:
            return {}
        flat: dict[str, str] = {}
        for key in tags.keys():
            name = str(key).strip().lower()
            value = tags.get(key)
            if isinstance(value, list):
                value = ";".join(str(v) for v in value)
            value = str(value or "").strip()
            if value and name not in flat:
                flat[name] = value
        return flat
    except Exception:
        return {}

def _artist_ids_from_flat(flat: dict) -> list[str]:
    return (_split_multi_value(flat.get(_VORBIS_ALBUM_ARTIST_ID, ""))
            or _split_multi_value(flat.get(_VORBIS_TRACK_ARTIST_ID, "")))

def _album_ids_from_flat(flat: dict) -> tuple:
    return (_split_multi_value(flat.get(_VORBIS_RELEASE_GROUP_ID, "")),
            _split_multi_value(flat.get(_VORBIS_ALBUM_ID, "")))

def _is_compilation_from_flat(flat: dict) -> bool:
    return flat.get("compilation") == "1"

def _genres_from_flat(flat: dict) -> list[str]:
    raw = flat.get("genre", "")
    out: list[str] = []
    seen: set[str] = set()
    for part in _split_multi_value(raw):
        for piece in part.split(","):
            piece = piece.strip()
            key = piece.casefold()
            if piece and key not in seen:
                seen.add(key)
                out.append(piece)
    return out

def _release_keys_from_flat(flat: dict) -> dict:
    if not flat:
        return {}

    out: dict = {}
    if flat.get("isrc"):
        out["isrc"] = flat["isrc"]
    for name in _BARCODE_DESCS:
        if flat.get(name):
            out["barcode"] = flat[name]
            break
    for name in _CATNO_DESCS:
        if flat.get(name):
            out["catalognum"] = flat[name]
            break
    for name in _LABEL_DESCS:
        if flat.get(name):
            out["label"] = flat[name]
            break
    return out

def _sanitize_release_keys(keys: dict) -> dict:
    """Drop values that are present but not usable as identifiers.

    Mirrors referenceset.normalize server-side, and runs in this order for a
    reason: the sentinel scrub must happen BEFORE the catno+label pairing
    check, or a catalogue number whose only label is "[no label]" survives
    alone -- and a bare catno is thousands of releases across labels.
    """
    out = dict(keys)

    # beets joins multi-valued tags with ';' -- a track legitimately carries
    # several ISRCs. A joined string is not an identifier: /ws/2/isrc/ and
    # /track/isrc: both resolve ONE, and would 404 on the pair. Take the
    # first, which is beets' own primary.
    for key in ("isrc", "barcode", "catalognum"):
        value = out.get(key)
        if value:
            parts = _split_multi_value(str(value))
            if parts:
                out[key] = parts[0]

    label = out.get("label")
    if label and label.strip().lower() in _SENTINEL_LABELS:
        out.pop("label")
    if "catalognum" in out and "label" not in out:
        out.pop("catalognum")
    return {k: v for k, v in out.items() if v}

def _release_keys_from_id3(tags) -> dict:
    out: dict = {}

    try:
        isrc = next((str(t).strip()
                     for frame in tags.getall("TSRC") for t in frame.text
                     if str(t).strip()), None)
        if isrc:
            out["isrc"] = isrc
    except Exception:
        pass

    txxx: dict[str, str] = {}
    try:
        for frame in tags.getall("TXXX"):
            desc = (frame.desc or "").strip().lower()
            value = ";".join(str(t) for t in frame.text).strip()
            if desc and value and desc not in txxx:
                txxx[desc] = value
    except Exception:
        pass

    for desc in _BARCODE_DESCS:
        if txxx.get(desc):
            out["barcode"] = txxx[desc]
            break
    for desc in _CATNO_DESCS:
        if txxx.get(desc):
            out["catalognum"] = txxx[desc]
            break

    label = None
    for desc in _LABEL_DESCS:
        if txxx.get(desc):
            label = txxx[desc]
            break
    if label is None:
        try:
            label = next((str(t).strip()
                          for frame in tags.getall("TPUB") for t in frame.text
                          if str(t).strip()), None)
        except Exception:
            label = None
    if label:
        out["label"] = label

    return out

def _release_keys_with_fallback(tags, flat) -> dict:
    """Release keys from ID3, falling back to Vorbis comments.

    Shared by `_read_release_keys_from_file` and `read_file_tags` so the
    fallback rule lives in one place. `flat` is a callable rather than a dict
    so the batched reader can avoid opening the file a second time unless
    this actually needs it.

    The second look matters and is easy to mistake for redundancy: an MP3
    whose ID3 block exists but carries none of these keys can still have them
    as Vorbis comments, and dropping that would thin the reference sets
    rather than merely slow them down.
    """
    out = _release_keys_from_id3(tags) if tags is not None else {}
    if not out:
        vorbis = _release_keys_from_flat(flat())
        if vorbis:
            out = vorbis
    return _sanitize_release_keys(out)

def _open_id3(path: Path, ID3, ID3NoHeaderError):
    """One file's ID3 tags, or None when it has none we can read.

    None covers all three "not an ID3 file" cases the readers used to spell
    out individually: mutagen absent, no ID3 header, unreadable. Callers fall
    back to Vorbis on None.
    """
    if ID3 is None:
        return None
    try:
        return ID3(str(path))
    except (ID3NoHeaderError, Exception):
        return None

def _artist_ids_from_id3(tags) -> list[str]:
    album_artist: list[str] = []
    track_artist: list[str] = []
    for frame in tags.getall("TXXX"):
        desc = (frame.desc or "").strip().lower()
        if desc == _ALBUM_ARTIST_ID_DESC:
            try:
                album_artist = _split_multi_value(";".join(str(t) for t in frame.text))
            except Exception:
                pass
        elif desc == _TRACK_ARTIST_ID_DESC and not track_artist:
            try:
                track_artist = _split_multi_value(";".join(str(t) for t in frame.text))
            except Exception:
                pass
    return album_artist or track_artist

def _album_ids_from_id3(tags) -> tuple[list[str], list[str]]:
    rg_ids: list[str] = []
    album_ids: list[str] = []
    for frame in tags.getall("TXXX"):
        desc = (frame.desc or "").strip().lower()
        if desc == _ALBUM_RELEASE_GROUP_ID_DESC and not rg_ids:
            try:
                rg_ids = _split_multi_value(";".join(str(t) for t in frame.text))
            except Exception:
                pass
        elif desc == _ALBUM_ID_DESC and not album_ids:
            try:
                album_ids = _split_multi_value(";".join(str(t) for t in frame.text))
            except Exception:
                pass
    return rg_ids, album_ids

def _is_compilation_from_id3(tags) -> bool:
    for frame in tags.getall("TCMP"):
        try:
            if any(str(t).strip() == "1" for t in frame.text):
                return True
        except Exception:
            continue
    return False

def _genres_from_id3(tags) -> list[str]:
    raw: list[str] = []
    for frame in tags.getall("TCON"):
        values = getattr(frame, "genres", None) or [str(t) for t in frame.text]
        for value in values:
            raw.extend(_split_multi_value(str(value)))

    seen: set[str] = set()
    out: list[str] = []
    for g in raw:
        g = g.strip()
        key = g.casefold()
        if g and key not in seen:
            seen.add(key)
            out.append(g)
    return out

def read_file_tags(
    path: Path, ID3, ID3NoHeaderError, MutagenFile=None,
) -> FileTags:
    """Every tag an album's sample file has to give, from ONE open of it.

    The five `_read_*_from_file` readers each opened the same file
    independently, so `_album_meta_from_dir` parsed one sample file five
    times -- six when the release-key reader also fell through to Vorbis.
    Across the production collection that is ~338k ID3 parses per walk where
    ~68k would do.

    The behaviour is unchanged, deliberately including the quirk that the
    release keys (and only the release keys) get a second look at the Vorbis
    comments when the ID3 frames carry none: an MP3 tagged by something that
    wrote them as Vorbis comments is a real case, and dropping it here would
    be a silent regression in the reference sets rather than a speed-up.
    """
    tags = _open_id3(path, ID3, ID3NoHeaderError)

    flat: Optional[dict] = None

    def _flat() -> dict:
        # Lazy and memoised: an MP3 that carries its release keys in ID3
        # never opens the file a second time, and one that doesn't opens it
        # exactly once more.
        nonlocal flat
        if flat is None:
            flat = _flatten_vorbis_tags(path, MutagenFile)
        return flat

    if tags is None:
        one = _flat()
        rg_ids, album_ids = _album_ids_from_flat(one)
        return FileTags(
            artist_ids=_artist_ids_from_flat(one),
            mb_release_group_ids=rg_ids,
            tag_album_ids=album_ids,
            genres=_genres_from_flat(one),
            is_compilation=_is_compilation_from_flat(one),
            release_keys=_release_keys_with_fallback(None, _flat),
        )

    rg_ids, album_ids = _album_ids_from_id3(tags)
    return FileTags(
        artist_ids=_artist_ids_from_id3(tags),
        mb_release_group_ids=rg_ids,
        tag_album_ids=album_ids,
        genres=_genres_from_id3(tags),
        is_compilation=_is_compilation_from_id3(tags),
        release_keys=_release_keys_with_fallback(tags, _flat),
    )

def read_track_signal(album_dir: Path, MutagenFile,
                       *, max_files: Optional[int] = None) -> tuple:
    """(titles, durations) for the audio files in one album folder.

    THE EXPENSIVE ONE. Everything else here reads a single sample file per
    album; this reads them all, turning ~68k parses into ~800k across a full
    collection. `max_files` caps that per album; the caller
    (`_fill_track_signals`) supplies it, and its docstring records why the
    read is now unconditional and why the cost is paid only once.

    Duration is NOT a tag -- TLEN is absent in practice -- so it comes from
    the decoded audio header. Titles and durations are returned as a pair or
    not at all: the bridge matches them together, and a list that does not
    line up is worse than no list.
    """
    if MutagenFile is None:
        return [], []
    try:
        files = sorted(p for p in album_dir.iterdir()
                       if p.is_file() and p.suffix.lower() in MUSIC_EXTENSIONS)
    except (PermissionError, OSError):
        return [], []
    if max_files is not None:
        files = files[:max_files]

    titles: list[str] = []
    durations: list[int] = []
    for path in files:
        try:
            handle = MutagenFile(str(path))
            if handle is None:
                continue
            title = ""
            tag_map = getattr(handle, "tags", None)
            if tag_map:
                for key in ("TIT2", "title", "\xa9nam"):
                    try:
                        value = tag_map.get(key)
                    except Exception:
                        value = None
                    if value:
                        first = value[0] if isinstance(value, list) else value
                        title = str(first).strip()
                        if title:
                            break
            length = int(round(getattr(getattr(handle, "info", None),
                                       "length", 0) or 0))
        except Exception:
            continue
        if title and length > 0:
            titles.append(title)
            durations.append(length)

    if len(titles) != len(durations):
        return [], []
    return titles, durations


#: Tag keys per field, in preference order. Read out of what mutagen's
#: format-sniffing loader actually exposes rather than assumed: ID3 frame
#: names for MP3, Vorbis comment names for FLAC/Ogg, iTunes atoms for MP4.
_TAG_KEYS = {
    "title":  ("TIT2", "title", "\xa9nam"),
    "artist": ("TPE1", "artist", "\xa9ART"),
    "disc":   ("TPOS", "discnumber", "disk"),
    "track":  ("TRCK", "tracknumber", "trkn"),
}


def _tag_first(tag_map, keys) -> Optional[str]:
    """The first non-empty value among `keys`, as a stripped string."""
    if not tag_map:
        return None
    for key in keys:
        try:
            value = tag_map.get(key)
        except Exception:
            value = None
        if not value:
            continue
        first = value[0] if isinstance(value, (list, tuple)) else value
        # MP4 disk/trkn are (number, total) tuples rather than "3/12" text.
        if isinstance(first, (list, tuple)):
            first = first[0] if first else None
        text = str(first).strip() if first is not None else ""
        if text:
            return text
    return None


def _tag_number(tag_map, keys) -> Optional[int]:
    """A track or disc number as an int. "3/12" is 3; anything unparseable
    is None rather than 0 -- see the m041 note on nullability."""
    text = _tag_first(tag_map, keys)
    if not text:
        return None
    head = text.split("/", 1)[0].strip()
    try:
        return int(head)
    except ValueError:
        return None


def read_track_tags(album_dir: Path, MutagenFile,
                    *, max_files: Optional[int] = None) -> list:
    """Per-file tags for one album folder, as index rows.

    Returns (relpath, title, track_artist, disc_no, track_no, duration_s)
    sorted by relpath -- exactly the tuple `set_album_track_tags_bulk` takes.
    `relpath` is POSIX and relative to `album_dir`, the same spelling
    :func:`read_album_files` produces, because that identity is the join key
    between `album_track_tags` and `album_files`. A test asserts it directly.

    **This is the expensive one, and it is the same cost as
    :func:`read_track_signal`** -- one mutagen open and one header decode per
    audio file. Measured 2026-09-10 on the production collection: the track
    signal was 87% of all per-folder work, 462ms per album against 57ms for
    the sample-file tags, taking a full run from ~89min to ~10.5h over 24,916
    folders. Only a caller that has been told to index may ask for it.

    **Why this is not read_track_signal.** That function serves
    identity-proof stage 3, and serves it correctly, by returning two
    parallel lists of titles and durations. For an index it is wrong three
    ways: nothing can be keyed back to a file, a file lacking either a title
    or a duration is dropped (an index must still be able to PLAY it), and it
    does not recurse into disc subdirectories the way the file manifest does.
    It is also called with `TRACK_SIGNAL_FILE_CAP` (24), which would silently
    lose every track past the 24th of an album. `max_files` here defaults to
    None -- uncapped -- and no caller in the tree passes it.

    Missing fields are None, never a placeholder. Duration comes from the
    decoded audio header, not from TLEN, which is absent in practice.
    """
    if MutagenFile is None:
        return []
    out: list = []
    for dirpath, dirnames, filenames in os.walk(album_dir, followlinks=False):
        dirnames.sort()
        for name in sorted(filenames):
            path = Path(dirpath) / name
            if path.suffix.lower() not in MUSIC_EXTENSIONS:
                continue
            try:
                if path.is_symlink() or not path.is_file():
                    continue
                rel = path.relative_to(album_dir).as_posix()
            except OSError:
                continue
            try:
                handle = MutagenFile(str(path))
            except Exception:
                continue  # unreadable or undecodable: not an index row
            if handle is None:
                continue
            tag_map = getattr(handle, "tags", None)
            length = getattr(getattr(handle, "info", None), "length", 0) or 0
            out.append((
                rel,
                _tag_first(tag_map, _TAG_KEYS["title"]),
                _tag_first(tag_map, _TAG_KEYS["artist"]),
                _tag_number(tag_map, _TAG_KEYS["disc"]),
                _tag_number(tag_map, _TAG_KEYS["track"]),
                int(round(length)) or None,
            ))
    out.sort(key=lambda t: t[0])
    if max_files is not None:
        out = out[:max_files]
    return out


def classify_id(value: str) -> str:
    v = value.strip()
    if not v:
        return "unknown"
    if _UUID_RE.match(v):
        return "musicbrainz"
    if v.isdigit():
        return "numeric"
    return "unknown"


def require_deps() -> tuple[Any, Any, Any, Any]:
    """Lazy-import mutagen. Returns (ID3, ID3NoHeaderError, tqdm, MutagenFile).

    The fourth is mutagen's format-sniffing loader, which is the only way to
    get a track's DURATION: TLEN is absent in practice, so duration comes from
    the decoded audio header rather than from any tag.

    **This is the one function here that is NOT a verbatim port.** The CLI's
    `_require_collection_deps` ends in `error(...)`, which prints an install
    hint and calls sys.exit -- correct for a one-shot command, catastrophic in
    a server: it would take the whole process down mid-request. It raises here
    instead.

    `tqdm` is returned as None rather than imported. It was the CLI's progress
    bar; the server reports progress through the panel's poll, and making a
    library depend on a terminal-drawing package to read a tag is backwards.
    The slot is kept so the tuple still unpacks the way every ported caller
    expects.
    """
    try:
        from mutagen import File as MutagenFile  # noqa: WPS433
        from mutagen.id3 import ID3, ID3NoHeaderError  # noqa: WPS433
    except ImportError as exc:  # pragma: no cover - a packaging failure
        raise ImportError(
            f"collectioninv needs the `{exc.name or 'mutagen'}` package to "
            f"read collection tags. It is declared in requirements.txt and in "
            f"collection-agent/requirements.txt; a missing one here means the "
            f"image was built without it."
        ) from exc
    return ID3, ID3NoHeaderError, None, MutagenFile


# ---------------------------------------------------------------------------
# The inventory: one artist directory as a single, serialisable observation.
#
# This is the only part of the module that is new rather than ported. It exists
# because the server needs the whole folder in one answer: a full remote scan
# then costs roughly one request per artist directory, instead of one per album
# (or, if the server read file heads itself, one per file).
# ---------------------------------------------------------------------------

#: Bumped whenever the inventory payload's shape changes. The server refuses an
#: agent whose version it does not know rather than reading a truncated
#: inventory as "the collection shrank" -- these are separately deployed
#: containers on different boxes and they WILL diverge in practice.
INVENTORY_VERSION = 2   # 2: albums carry track_tags (the m041 index)

#: Duplicated from matching.py rather than imported, deliberately: this module
#: is copied into the collection-agent image, which has no reason to carry the
#: server's matcher. The two are pinned equal by
#: tests/test_collectioninv.py::YearDirRegexTest.
YEAR_DIR_RE = re.compile(r"^(.*?)\s*\((\d{4})\)\s*$")


@dataclass(slots=True)
class AlbumObservation:
    """One album directory, as observed on disk. No decisions, only facts."""
    title: str
    year: Optional[int]
    reldir: str
    signature: Optional[tuple] = None
    artist_ids: list = field(default_factory=list)
    mb_release_group_ids: list = field(default_factory=list)
    tag_album_ids: list = field(default_factory=list)
    genres: list = field(default_factory=list)
    is_compilation: bool = False
    barcode: Optional[str] = None
    catalognum: Optional[str] = None
    label: Optional[str] = None
    isrc: Optional[str] = None
    track_titles: list = field(default_factory=list)
    track_durations: list = field(default_factory=list)
    #: The m041 index rows for this album: (relpath, title, track_artist,
    #: disc_no, track_no, duration_s). Populated only when the caller asked
    #: for the track signal, and empty otherwise -- an empty list means "not
    #: read", never "no tags", which is why the scan skips the write rather
    #: than clearing the index when the flag is off.
    track_tags: list = field(default_factory=list)
    files: list = field(default_factory=list)
    #: A STUB: the album was still at the signature the caller sent, so
    #: nothing but title, year, reldir and signature was read, and every
    #: other field is empty for that reason alone. The scan never matches a
    #: stub. False on every payload from an agent that predates stubs.
    unchanged: bool = False


@dataclass(slots=True)
class ArtistInventory:
    version: int
    reldir: str
    name: str
    albums: list = field(default_factory=list)


def list_artist_dirs(root: Path) -> list:
    """Top-level directory names under the collection root, sorted.

    Dotfiles are skipped and loose files are not artists. Returns [] rather
    than raising when the root is unreadable: this is the observer, and the
    STORAGE BACKEND decides whether "I can see nothing" is an error. That
    distinction matters -- storage.LocalStorage/RemoteStorage raise OSError,
    because a scan that cannot tell an empty collection from an unreachable one
    will record signatures for folders it never actually looked at.
    """
    try:
        return sorted(
            d.name for d in root.iterdir()
            if d.is_dir() and not d.name.startswith(".")
        )
    except (PermissionError, OSError):
        return []


def inventory_for_artist_dir(root: Path, artist_reldir: str, *,
                             with_track_signal: bool = True,
                             with_track_tags: bool = False,
                             known_signatures: Optional[dict] = None,
                             ) -> ArtistInventory:
    """Everything on disk under one artist directory.

    `known_signatures` (album reldir -> signature) names albums whose tags
    the caller already holds at that signature: the incremental scan's
    cache. An album still at its known signature comes back as a STUB
    (`unchanged=True`): title, year, reldir and signature, and nothing else
    read -- no tags, no track index, no manifest. The scan's change filter
    needs only the signature and drops the album before reading any other
    field. Without this the filter ran AFTER the read, and an incremental
    scan parsed every unchanged album only to discard the result: its track
    tags at first (the same ~10.5h as a full scan, fixed 2026-09-29), then
    its sample-file tags and manifest (fixed 2026-10-01).

    `with_track_tags` decides whether :func:`read_track_tags` runs, and it is
    deliberately a SEPARATE switch from `with_track_signal` even though both
    read the same bytes. They have different consumers (identity-proof stage
    3 against the m041 index), different shapes and different callers, and
    folding them into one flag means every caller that wants either pays for
    both -- which is two full parses of every audio file, not one.

    `with_track_signal` decides whether :func:`read_track_signal` runs. It is
    the expensive half of this function BY FAR -- measured 2026-09-10 against
    the production collection (24,916 folders): 78.5s of 91.4s, **87% of all
    per-folder work**, at 462ms per album against 57ms for the sample-file
    tags, 9ms for the signature and 2ms for the file manifest. Everything else
    here opens ONE file per album; this one opens up to
    TRACK_SIGNAL_FILE_CAP of them and decodes each header.

    Turning it off is a decision for the CALLER, and only a caller that knows
    nothing will read the result may make it: the titles and durations are the
    only evidence identity-proof stage 3 has, so a missing signal is a weaker
    proof, not a faster one.

    **This is not the conditional skip that was removed.** That one keyed on a
    property of the ALBUM -- skip it when the album already carries a global
    identifier -- which was right for stage 1 and exactly wrong for stage 3,
    which has no other source. This keys on whether a consumer runs at all,
    which cannot make a proof weaker because there is no proof to weaken.
    """
    ID3, NoHeader, _tqdm, MutagenFile = require_deps()
    artist_dir = root / artist_reldir
    albums: list = []
    try:
        album_dirs = sorted(
            d for d in artist_dir.iterdir()
            if d.is_dir() and not d.name.startswith(".")
        )
    except (PermissionError, OSError):
        album_dirs = []

    for album_dir in album_dirs:
        # ONE traversal for the signature, the sample and the manifest; they
        # were three walks of the same folder. See walk_album.
        walk = walk_album(album_dir)
        signature = walk.signature
        if signature is None:
            continue  # no audio anywhere under it: not an album
        raw = album_dir.name.strip()
        m = YEAR_DIR_RE.match(raw)
        title, year = (m.group(1).strip(), int(m.group(2))) if m else (raw, None)
        reldir = album_dir.relative_to(root).as_posix()

        # Still at the signature the caller holds: a STUB, and nothing else
        # is read. The scan drops such an album before it reads any field,
        # so the sample-file tags (57ms of the ~68ms an unchanged album cost,
        # measured 2026-09-10), the track signal, the track tags and the
        # manifest -- most of the payload -- were all thrown away. Title,
        # year and reldir stay because an older server's deserialiser
        # requires them; `unchanged` says, explicitly, that the empty fields
        # mean "not read", where an empty manifest or tag list already means
        # other things.
        #
        # tuple(): over the agent's wire a known signature is a JSON array.
        known = (known_signatures or {}).get(reldir)
        if known is not None and tuple(known) == signature:
            albums.append(AlbumObservation(
                title=title, year=year, reldir=reldir, signature=signature,
                unchanged=True))
            continue

        # ONE open of the sample file for all six answers. A multi-disc rip
        # keeps its audio in subdirectories, so there is no sample at this
        # level -- the album still counts, it just arrives untagged.
        sample = walk.sample
        tags = (read_file_tags(sample, ID3, NoHeader, MutagenFile)
                if sample is not None else FileTags())
        titles, durations = (
            read_track_signal(album_dir, MutagenFile,
                              max_files=TRACK_SIGNAL_FILE_CAP)
            if with_track_signal else ([], []))
        # Its OWN flag, not the signal's. Both open and decode every audio
        # file, so sharing one flag made an indexing read parse each file
        # TWICE -- and made the artist-add path (which always asks for the
        # signal) pay for an index nobody asked it for.
        #
        # UNCAPPED, unlike the signal above: the cap is right for stage 3's
        # evidence sample and wrong for an index, which would silently lose
        # every track past the 24th.
        track_tags = (read_track_tags(album_dir, MutagenFile)
                      if with_track_tags else [])

        albums.append(AlbumObservation(
            title=title, year=year,
            reldir=reldir,
            signature=signature,
            artist_ids=tags.artist_ids,
            mb_release_group_ids=tags.mb_release_group_ids,
            tag_album_ids=tags.tag_album_ids,
            genres=tags.genres,
            is_compilation=tags.is_compilation,
            barcode=tags.release_keys.get("barcode"),
            catalognum=tags.release_keys.get("catalognum"),
            label=tags.release_keys.get("label"),
            isrc=tags.release_keys.get("isrc"),
            track_titles=titles, track_durations=durations,
            track_tags=track_tags,
            files=walk.files,
        ))

    return ArtistInventory(
        version=INVENTORY_VERSION, reldir=artist_reldir,
        name=artist_dir.name.strip(), albums=albums,
    )


def _album_to_json(a: AlbumObservation) -> dict:
    identity = {
        "title": a.title, "year": a.year, "reldir": a.reldir,
        "signature": list(a.signature) if a.signature else None,
    }
    if a.unchanged:
        # A stub ships ONLY its identity. Every other key would be empty,
        # and spelling the empties out was ~400 bytes per album -- most of a
        # no-change incremental scan's traffic. inventory_from_json .get()s
        # all of them, in this version and every older one; `title` and
        # `reldir` are the only keys it indexes outright.
        return {**identity, "unchanged": True}
    return {
        **identity,
        "artist_ids": a.artist_ids,
        "mb_release_group_ids": a.mb_release_group_ids,
        "tag_album_ids": a.tag_album_ids,
        "genres": a.genres, "is_compilation": a.is_compilation,
        "barcode": a.barcode, "catalognum": a.catalognum,
        "label": a.label, "isrc": a.isrc,
        "track_titles": a.track_titles,
        "track_durations": a.track_durations,
        "track_tags": [list(t) for t in a.track_tags],
        "files": [list(f) for f in a.files],
        "unchanged": False,
    }


def inventory_to_json(inv: ArtistInventory) -> dict:
    return {
        "version": inv.version, "reldir": inv.reldir, "name": inv.name,
        "albums": [_album_to_json(a) for a in inv.albums],
    }


def inventory_from_json(payload: dict) -> ArtistInventory:
    """Rebuild an inventory from the agent JSON.

    The signature comes back as a TUPLE, not the list JSON gave us: it is
    compared against the cached signature to decide whether an album changed,
    and a list would never compare equal, so --incremental would silently stop
    skipping anything on every remote scan. Same for each manifest entry, which
    callers unpack positionally the way the Members of storage._walk are.
    """
    albums: list = []
    for a in payload.get("albums") or []:
        sig = a.get("signature")
        albums.append(AlbumObservation(
            title=a["title"], year=a.get("year"), reldir=a["reldir"],
            signature=tuple(sig) if sig else None,
            artist_ids=list(a.get("artist_ids") or []),
            mb_release_group_ids=list(a.get("mb_release_group_ids") or []),
            tag_album_ids=list(a.get("tag_album_ids") or []),
            genres=list(a.get("genres") or []),
            is_compilation=bool(a.get("is_compilation")),
            barcode=a.get("barcode"), catalognum=a.get("catalognum"),
            label=a.get("label"), isrc=a.get("isrc"),
            track_titles=list(a.get("track_titles") or []),
            track_durations=list(a.get("track_durations") or []),
            track_tags=[tuple(t) for t in (a.get("track_tags") or [])],
            files=[tuple(f) for f in (a.get("files") or [])],
            unchanged=bool(a.get("unchanged")),
        ))
    return ArtistInventory(
        version=int(payload.get("version", 0)),
        reldir=payload.get("reldir", ""), name=payload.get("name", ""),
        albums=albums,
    )
