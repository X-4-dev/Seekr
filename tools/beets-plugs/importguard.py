"""importguard: stop a `beet import` without leaving half-imported albums, and
find and repair the ones a crash left behind.

Why. beets adds an album to the library (the `user_query` stage) before later
stages fetch its art and move and tag its files (`manipulate_files`), and
several albums sit between those stages at any moment. Killed there (SIGKILL,
OOM, or SIGTERM, which Python does not handle), an album is left with library
rows pointing at files still in the inbox. On the next run beets resumes past
it, and whatever it does with the leftover files makes it worse: in a live
drive (2026-10-09) the 3 unmoved tracks of a 5-track album were re-imported as
a new album and discarded by discard_weak, splitting the album between the
library and discarded/. Ctrl-C is no better: beets aborts every pipeline thread
and drops albums queued between stages, added ones included.

1. A stop that drains (during `beet import`). The first SIGINT or SIGTERM
   (SIGBREAK on Windows) no longer kills or aborts: beets stops reading new
   albums, albums not yet added to the library are dropped (their files stay in
   the inbox for the next run; nothing about them was written), and every album
   already added finishes: art, file moves, tags. Then beets exits 130. A second
   signal (5 s or more after the first; ones sooner are the same request, as
   `systemctl stop` + `timeout` deliver two at once) aborts the way beets' own
   Ctrl-C does, exiting 143 (beets alone would exit 0 there). Signals are only
   taken over while a quiet (-q) import runs: other commands (`beet lyrics`) and
   interactive imports, where a drain would wait on a prompt, keep their Ctrl-C.

2. `beet importcheck [--repair] [--since-item ID]`, for what a stop that could
   not drain (SIGKILL, OOM, power loss) left:
   - albums with items whose path is still inside the inbox (--inbox, or
     `importguard: {inbox: [...]}`): their files were never moved. With
     --repair, when every such file still exists, or already sits at its
     library path (moved, row not yet updated): put in place and recorded, one
     item at a time with SIGTERM/SIGINT held, tags written to the whole album,
     art fetched and embedded if missing. Re-running it after a kill is safe.
     Items stored outside the library on purpose are not the inbox: ignored.
   - items whose file does not exist anywhere (checked for the albums above,
     and for every item with id > --since-item): cannot be repaired here.
   - with --since-item, albums with an item above that id and no cover art (or
     a cover file that is gone): with --repair, art is fetched and embedded.
   - with --repair --art-backfill N, up to N more albums anywhere in the
     library without cover art: newest first those with none recorded, then
     those whose recorded cover file is gone (looked for in a window of 5000
     albums per run that moves down the library, its place kept in
     <beets config dir>/importguard-artscan). Art is fetched and embedded.
     An album no source had art for is stamped `art_tried` and left out of the
     backfill for --art-retry-days (default 7), so each run reaches new ones.
   Exit 0: nothing that needs a human (albums without art are reported but
   never fail the check, with or without --repair); 2: something needs a
   human (an unmoved album without --repair, or a file that is gone). Run it
   before the next import, so beets does not resume over a half-moved album.

Put `importguard` LAST in `plugins:` (it must wrap the importer stages after
every other plugin has loaded, and its exit code is raised after discard_weak
has disposed of its albums on cli_exit).
"""
import os
import signal
import sys
import threading
import time
from contextlib import contextmanager

from beets import config, plugins, ui
from beets.plugins import BeetsPlugin
from beets.util import MoveOperation, pipeline, syspath

EXIT_STOPPED = 130
# A second, deliberate stop aborts as beets' own Ctrl-C does, but beets swallows
# KeyboardInterrupt and exits 0, which reads as a finished import. SystemExit
# aborts the pipeline the same way (it catches BaseException) and keeps a
# non-zero code, so autotag.sh knows to run importcheck.
EXIT_ABORTED = 143
DEBOUNCE = 5.0
# `stopped_at` is None until a stop is requested. Plain values, set by plain
# assignments: a signal handler can be re-entered between any two bytecodes.
_state = {"stopped_at": None, "dropped": 0, "previous": {},
          "log": None, "exit_hooked": False}


def _signals():
    wanted = ["SIGINT", "SIGTERM", "SIGBREAK"]
    return [getattr(signal, name) for name in wanted if hasattr(signal, name)]


def stopping():
    return _state["stopped_at"] is not None


def request_stop(signum=None, frame=None):
    """First call: drain. A later one: abort, as beets' own Ctrl-C does, exit 143.

    Signals within DEBOUNCE seconds of the first are the same request: under
    `systemctl stop`, systemd SIGTERMs every process of the unit and `timeout`
    forwards its own SIGTERM to beets, so beets gets two at once."""
    log = _state["log"]
    now = time.monotonic()
    first = _state["stopped_at"]
    if first is not None:
        if now - first < DEBOUNCE:
            return
        _restore_signals()
        if log:
            log.warning("second stop signal: aborting now (albums in flight may "
                        "be left half-imported; run `beet importcheck --repair`)")
        raise SystemExit(EXIT_ABORTED)
    # One store, before anything that can be interrupted: a second signal
    # arriving from here on sees the stop and its time together.
    _state["stopped_at"] = now
    if log:
        log.warning("stop requested: finishing the albums already added to the "
                    "library; the rest stay in the inbox for the next run")
    if not _state["exit_hooked"]:
        # Registered now, so it runs after every listener already on cli_exit
        # (discard_weak disposes of its albums there).
        _state["exit_hooked"] = True
        BeetsPlugin.listeners.setdefault("cli_exit", []).append(_exit_stopped)


def _exit_stopped(lib=None, **_kwargs):
    if not stopping():
        return
    log = _state["log"]
    if log:
        log.warning("import stopped early: {} album(s) not started, left for the "
                    "next run", _state["dropped"])
    if lib is not None:
        lib._close()
    sys.exit(EXIT_STOPPED)


def _install_signals():
    if threading.current_thread() is not threading.main_thread():
        return
    for sig in _signals():
        try:
            _state["previous"][sig] = signal.signal(sig, request_stop)
        except (OSError, ValueError):
            pass


def _restore_signals():
    for sig, handler in _state["previous"].items():
        try:
            signal.signal(sig, handler)
        except (OSError, ValueError):
            pass
    _state["previous"].clear()


# ----------------------------------------------------------------- stage gates


def _is_sentinel(msg):
    from beets.importer.tasks import SentinelImportTask
    return isinstance(msg, SentinelImportTask)


def _gate(inner, name):
    """Pass messages to `inner`, except, once a stop is requested, albums: those
    are dropped before this stage touches them. Sentinels (the end of a
    folder) still pass."""
    out = next(inner)
    while True:
        msg = yield out
        if stopping() and msg is not None and not _is_sentinel(msg):
            _state["dropped"] += 1
            out = pipeline.BUBBLE
            continue
        out = inner.send(msg)


def _stop_reading(inner):
    for msg in inner:
        if stopping():
            return
        yield msg


def install_gates():
    """Wrap the importer's stage factories. session.run builds its pipeline from
    the module's attributes, so the wrappers are picked up by every import."""
    from beets.importer import stages

    if getattr(stages.user_query, "_importguard", False):
        return
    orig_read = stages.read_tasks
    orig_lookup = stages.lookup_candidates
    orig_query = stages.user_query

    def read_tasks(session):
        return _stop_reading(orig_read(session))

    def lookup_candidates(session):
        # Not needed for safety (nothing is written before user_query); saves
        # looking up albums that would be dropped anyway.
        return _gate(orig_lookup(session), "lookup")

    def user_query(session):
        # The album is added to the library inside this stage: one that has
        # not reached it yet is dropped whole.
        return _gate(orig_query(session), "user_query")

    for fn in (read_tasks, lookup_candidates, user_query):
        fn._importguard = True
    stages.read_tasks = read_tasks
    stages.lookup_candidates = lookup_candidates
    stages.user_query = user_query


# ----------------------------------------------------------------- importcheck


def _raw_path(item):
    path = item.path
    return path if isinstance(path, bytes) else os.fsencode(path)


def _inside(path, directory):
    path = os.path.normcase(os.path.abspath(os.fsdecode(path)))
    directory = os.path.normcase(os.path.abspath(os.fsdecode(directory)))
    return path == directory or path.startswith(directory.rstrip(os.sep) + os.sep)


def find_problems(lib, inboxes, since_item=None):
    """Returns (unmoved, missing, no_art):
    unmoved  {album_id: [item, ...]} items whose path is inside an inbox: added
             to the library by an import whose file stage never ran for them
    missing  [item, ...] items whose file does not exist
    no_art   [album, ...] albums with an item above since_item and no art

    Only the inbox counts as unmoved: an item kept outside the library on
    purpose (an in-place import, a legacy path) is none of importcheck's
    business. The scan reads only ids and raw paths, so it stays cheap on a
    library of a million items; only the few suspects are loaded as Items."""
    unmoved = {}
    if inboxes:
        with lib.transaction() as tx:
            rows = tx.query("SELECT id, path FROM items")
        for item_id, raw in rows:
            path = os.fsdecode(raw)
            # Relative: stored inside the library directory, so not an inbox.
            if os.path.isabs(path) and any(_inside(path, box) for box in inboxes):
                item = lib.get_item(item_id)
                if item is not None:
                    unmoved.setdefault(item.album_id, []).append(item)

    checked = {}
    for album_id, items in unmoved.items():
        album = lib.get_album(album_id) if album_id is not None else None
        for item in (album.items() if album else items):
            checked[item.id] = item
    no_art = []
    if since_item is not None:
        for item in lib.items(f"id:{since_item + 1}.."):
            checked[item.id] = item
        album_ids = sorted({i.album_id for i in checked.values()
                            if i.id > since_item and i.album_id is not None})
        for album_id in album_ids:
            album = lib.get_album(album_id)
            if album and not _has_art(album):
                no_art.append(album)
    missing = [item for item in checked.values()
               if not os.path.exists(os.fsdecode(_raw_path(item)))]
    return unmoved, missing, no_art


def _moved_unrecorded(lib, item):
    """The library path `item`'s file would have, if a file is already there
    and no other item claims it: a kill between a move and its store (beets'
    own, or an earlier --repair's) left the file moved and the row behind."""
    dest = item.destination()
    if not os.path.exists(os.fsdecode(dest)):
        return None
    rel = os.path.relpath(os.fsdecode(dest), os.fsdecode(lib.directory))
    with lib.transaction() as tx:
        claimed = tx.query("SELECT id FROM items WHERE (path = ? OR path = ?) AND id != ?",
                           (dest, os.fsencode(rel), item.id))
    return None if claimed else dest


@contextmanager
def _shielded():
    """Hold SIGTERM/SIGINT for a move and the store that records it, so a stop
    lands between items, not between a file and its row. (SIGKILL can't be
    held: _moved_unrecorded is what makes that case repairable.)"""
    if not hasattr(signal, "pthread_sigmask"):
        yield
        return
    old = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGTERM, signal.SIGINT})
    try:
        yield
    finally:
        signal.pthread_sigmask(signal.SIG_SETMASK, old)


def _has_art(album):
    """A cover file recorded and still there."""
    path = album.artpath
    return bool(path) and os.path.isfile(syspath(path))


# Albums with a recorded cover whose file is checked per backfill run. A
# rotating window (cursor_path keeps the place) rather than the whole library:
# a full stat sweep of every album on every import would cost more than the art.
ART_SCAN_WINDOW = 5000


def art_backfill_ids(lib, limit, retry_days, exclude=(), now=None,
                     scan=ART_SCAN_WINDOW, cursor_path=None):
    """Ids of up to `limit` albums without art, leaving out any an attempt found
    nothing for within `retry_days`: first those with no recorded cover, newest
    first; then those whose recorded cover file is gone (as _has_art counts it),
    looked for in a window of `scan` albums that moves down the library run by run."""
    limit = int(limit)
    cutoff = int((now if now is not None else time.time()) - retry_days * 86400)
    with lib.transaction() as tx:
        rows = tx.query(
            "SELECT a.id FROM albums a LEFT JOIN album_attributes f "
            "ON f.entity_id = a.id AND f.key = 'art_tried' "
            "WHERE (a.artpath IS NULL OR length(a.artpath) = 0) "
            "AND (f.value IS NULL OR CAST(f.value AS INTEGER) < ?) "
            "ORDER BY a.id DESC LIMIT ?", (cutoff, limit + len(exclude)))
    skip = set(exclude)
    picked = [album_id for (album_id,) in rows if album_id not in skip][:limit]
    if len(picked) < limit and scan > 0:
        picked += _gone_art_ids(lib, limit - len(picked), cutoff, skip | set(picked),
                                int(scan), cursor_path)
    return picked


def _read_cursor(path):
    try:
        with open(path, encoding="utf-8") as f:
            return int(f.read().strip())
    except (OSError, TypeError, ValueError):
        return None


def _write_cursor(path, value):
    if not path:
        return
    try:
        with open(path, "w", encoding="utf-8") as f:
            f.write("" if value is None else str(value))
    except OSError as exc:
        # Not silent: unsaved, every run checks the same newest window and the
        # rest of the library is never reached.
        ui.print_(f"importcheck: could not save the art-scan place to {path} ({exc}); "
                  f"the next run checks the newest albums again")


def _gone_art_ids(lib, want, cutoff, skip, window, cursor_path):
    """Up to `want` albums due a retry whose recorded cover file is missing,
    from the next `window` albums below the saved cursor (newest first,
    wrapping to the top once the bottom is reached)."""
    below = _read_cursor(cursor_path) if cursor_path else None
    with lib.transaction() as tx:
        rows = tx.query(
            "SELECT a.id, a.artpath FROM albums a LEFT JOIN album_attributes f "
            "ON f.entity_id = a.id AND f.key = 'art_tried' "
            "WHERE length(a.artpath) > 0 AND a.id < ? "
            "AND (f.value IS NULL OR CAST(f.value AS INTEGER) < ?) "
            "ORDER BY a.id DESC LIMIT ?", (below if below is not None else 1 << 62,
                                          cutoff, window))
    found, cursor = [], None
    for album_id, path in rows:
        cursor = album_id
        # Stored relative to the library directory (what album.artpath resolves).
        path = os.fsencode(path)
        if not os.path.isabs(path):
            path = os.path.join(os.fsencode(lib.directory), path)
        path = os.path.normpath(path)  # syspath's \\?\ form keeps "/" literal on Windows
        if album_id not in skip and not os.path.isfile(syspath(path)):
            found.append(album_id)
            if len(found) >= want:
                break
    else:
        if len(rows) < window:
            cursor = None  # reached the bottom: the next run starts at the top
    _write_cursor(cursor_path, cursor)
    return found


def _stamp_tried(albums):
    """Mark albums still without art as tried now (see art_backfill_ids)."""
    now = int(time.time())
    for album in albums:
        album.load()
        if not _has_art(album):
            album["art_tried"] = now
            album.store()


def _art(lib, albums, log):
    """Fetch missing cover art with fetchart's own code, then embed it as
    embedart's automatic embed does. Explicitly: when the cover file is
    already where beets keeps it (a kill after it was moved there), set_art
    only records it and sends no art_set, so embedart would never run.
    With embedart's `ifempty`, files that already carry art are left alone."""
    loaded = {p.name: p for p in plugins.find_plugins()}
    fetchart = loaded.get("fetchart")
    if fetchart is None:
        log.warning("importcheck: fetchart is not loaded; art not fetched")
        return
    fetchart.batch_fetch_art(lib, albums, force=False, quiet=True)
    embed = loaded.get("embedart")
    if embed is None or not (embed.config["auto"].get(bool) and ui.should_write()):
        return
    for album in albums:
        album.load()
        if album.artpath:
            embed.process_album(album)


def importcheck(lib, opts, log, inboxes):
    since = opts.since_item
    if not (config["import"]["move"].get(bool) or config["import"]["copy"].get(bool)):
        # Imports leave files where they are: nothing is ever "unmoved".
        ui.print_("importcheck: imports neither move nor copy; nothing to check")
        return
    if not inboxes:
        ui.print_("importcheck: no inbox given (--inbox, or importguard.inbox): "
                  "unmoved albums not looked for")
    operation = (MoveOperation.MOVE if config["import"]["move"].get(bool)
                 else MoveOperation.COPY)
    unmoved, missing, no_art = find_problems(lib, inboxes, since)
    missing_ids = {item.id for item in missing}
    broken = 0

    for album_id, items in sorted(unmoved.items(), key=lambda kv: str(kv[0])):
        album = lib.get_album(album_id) if album_id is not None else None
        label = (f"{album.albumartist} - {album.album} (album {album_id})" if album
                 else f"singleton item(s) {[i.id for i in items]}")
        lost = [i for i in items if i.id in missing_ids]
        # Moved but never recorded: the file is at its library path already.
        found = {i.id: _moved_unrecorded(lib, i) for i in lost}
        really_lost = [i for i in lost if found[i.id] is None]
        ui.print_(f"unmoved: {label}: {len(items)} item(s) still in the inbox"
                  + (f", {len(lost) - len(really_lost)} already moved but not recorded"
                     if len(lost) > len(really_lost) else "")
                  + (f", {len(really_lost)} with no file" if really_lost else ""))
        if really_lost or not opts.repair:
            broken += 1
            continue
        for item in items:
            with _shielded():
                if found.get(item.id):
                    item.path = found[item.id]
                else:
                    item.move(operation=operation)  # as the import was configured
                item.store()
        targets = album.items() if album else items
        for item in targets:
            item.try_write()
        if album:
            # Fetches only when missing; embeds into files that lack it.
            _art(lib, [album], log)
            album.load()
            # Leftover empty inbox folders are pruned by the next import.
        ui.print_(f"  repaired: {len(items)} file(s) in place, tags written"
                  + (", art in place" if album and album.artpath else ", no art found"))

    in_unmoved = {i.id for items in unmoved.values() for i in items}
    for item in missing:
        if item.id in in_unmoved:
            continue
        broken += 1
        ui.print_(f"missing file: item {item.id} {item.artist} - {item.title}: "
                  f"{os.fsdecode(_raw_path(item))}")

    if no_art:
        ui.print_(f"no cover art: {len(no_art)} album(s) with items above id {since}")
        if opts.repair:
            _art(lib, no_art, log)
            _stamp_tried(no_art)
            still = [a for a in no_art if not _has_art(a)]
            ui.print_(f"  art fetched for {len(no_art) - len(still)}; "
                      f"{len(still)} still without (no source had any)")

    if opts.repair and opts.art_backfill > 0:
        ids = art_backfill_ids(lib, opts.art_backfill, opts.art_retry_days,
                               exclude=[a.id for a in no_art],
                               cursor_path=os.path.join(config.config_dir(),
                                                        "importguard-artscan"))
        albums = [a for a in (lib.get_album(i) for i in ids) if a is not None]
        ui.print_(f"art backfill: {len(albums)} album(s) in the library without cover "
                  f"art (up to {opts.art_backfill}; not tried in "
                  f"{opts.art_retry_days} days)")
        if albums:
            _art(lib, albums, log)
            _stamp_tried(albums)
            still = [a for a in albums if not _has_art(a)]
            ui.print_(f"  art fetched for {len(albums) - len(still)}; "
                      f"{len(still)} still without")
    if broken:
        ui.print_(f"importcheck: {broken} problem(s) need a human")
        sys.exit(2)
    ui.print_("importcheck: ok")


class ImportGuard(BeetsPlugin):
    def __init__(self):
        super().__init__()
        self.config.add({"inbox": []})
        _state["log"] = self._log
        install_gates()
        # Only while an import runs: other commands keep their own Ctrl-C.
        self.register_listener("import_begin", self._begin)

    def _begin(self, session=None, **_kwargs):
        _state["stopped_at"] = None
        _state["dropped"] = 0
        # Quiet imports only. At an interactive prompt a drain would wait on
        # the person at the keyboard: there Ctrl-C keeps beets' own meaning.
        if config["import"]["quiet"].get(bool):
            _install_signals()

    def commands(self):
        cmd = ui.Subcommand(
            "importcheck",
            help="find (and --repair) albums a killed import left half-imported")
        cmd.parser.add_option("--repair", action="store_true", default=False,
                              help="move unmoved files into place, write tags, "
                                   "fetch missing art")
        cmd.parser.add_option("--since-item", type="int", default=None,
                              help="also check files and art of items above this id")
        cmd.parser.add_option("--art-backfill", type="int", default=0, metavar="N",
                              help="with --repair: also fetch art for up to N albums "
                                   "anywhere in the library that have none")
        cmd.parser.add_option("--art-retry-days", type="float", default=7.0,
                              metavar="DAYS",
                              help="leave an album no source had art for out of the "
                                   "backfill for this long (default 7)")
        cmd.parser.add_option("--inbox", action="append", default=[],
                              help="the import inbox (repeatable; default: "
                                   "importguard.inbox): items still inside it are unmoved")
        cmd.func = lambda lib, opts, args: importcheck(
            lib, opts, self._log,
            [os.path.abspath(os.path.expanduser(p))
             for p in (opts.inbox or self.config["inbox"].as_str_seq())])
        return [cmd]
