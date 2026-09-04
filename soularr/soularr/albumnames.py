"""
Album name registry: resolves a Seekr album id back to "Artist - Title".

Most of this codebase's state is keyed by album id — the grab list, the search
denylist, the download blocklist, the claim leases, the pending wanted-list
deletes — so the code that acts on an album very often holds nothing but its id,
and the log lines it wrote said nothing but that id. An id is not actionable: to
decide whether an album is even present on the Soulseek network (and so whether
the fleet should keep spending searches on it) an operator needs the name, and
`grep` needs it too.

Every album enters this process through a small number of doors — the wanted-list
fetch, the claim, a resumed claim, and the persisted in-flight journal on
start-up — so those doors record the name here, and any log site downstream can
ask for it by id with album_label().

A miss is normal and never fatal: album_label() falls back to the bare id, which
is exactly the line that was being written before.
"""
import threading

# album id (as str) -> "Artist - Title"
_names = {}
_names_lock = threading.Lock()
# The population is the wanted list, which is tens of thousands of short strings
# at most; the cap only stops a long-running process from growing without bound.
# Eviction is oldest-first (dicts keep insertion order) and costs nothing worse
# than a log line falling back to the bare id.
_MAX_REMEMBERED = 100_000


def _name_of(album):
    """
    "Artist - Title" from an album mapping, or None if it carries neither.

    Album dicts arrive in two shapes and both reach log sites: Seekr's wanted
    record uses artistName/title, while a grab_list journal entry uses
    artist/title. Accepting both is what lets one helper serve every caller.
    """
    if not isinstance(album, dict):
        return None
    artist = album.get("artistName") or album.get("artist")
    title = album.get("title")
    if artist and title:
        return f"{artist} - {title}"
    return title or None


def _id_of(album, album_id=None):
    """The album id from an explicit argument, a mapping, or a bare id value."""
    if album_id is not None:
        return album_id
    if isinstance(album, dict):
        aid = album.get("id")
        if aid is None:
            aid = album.get("album_id")
        return aid
    return album


def remember_album(album, album_id=None):
    """
    Record one album's name against its id. No-op unless both are known.

    Thread-safe: the wanted-list fetch, the search workers and the import threads
    all reach this.
    """
    aid = _id_of(album, album_id)
    name = _name_of(album)
    if aid is None or not name:
        return
    key = str(aid)
    with _names_lock:
        if key not in _names and len(_names) >= _MAX_REMEMBERED:
            for stale in list(_names)[:_MAX_REMEMBERED // 10]:
                del _names[stale]
        _names[key] = name


def remember_albums(albums):
    """Record every album in an iterable of wanted records / claim grants."""
    for album in albums or []:
        if isinstance(album, dict):
            remember_album(album)


def remember_grab_list(grab_list):
    """
    Record the names in a persisted in-flight journal, whose entries are keyed by
    album id and hold artist/title but no id field of their own. This is what
    keeps removal and import log lines named across a restart, when nothing has
    been fetched from Seekr yet.
    """
    for album_id, entry in (grab_list or {}).items():
        if isinstance(entry, dict):
            remember_album(entry, album_id)


def album_label(album, album_id=None):
    """
    "Artist - Title (ID: n)" for a log line, from an album mapping or a bare id.

    Prefers the name on the mapping the caller already holds, then the registry,
    then falls back to "ID: n" — a log line must never be the thing that raises,
    and an unknown name is not worth suppressing the id over.
    """
    aid = _id_of(album, album_id)
    name = _name_of(album)
    if not name and aid is not None:
        with _names_lock:
            name = _names.get(str(aid))
    if name:
        return f"{name} (ID: {aid})"
    return f"ID: {aid}"


def forget_album_names():
    """Drop every remembered name. For tests; nothing in the run needs it."""
    with _names_lock:
        _names.clear()
