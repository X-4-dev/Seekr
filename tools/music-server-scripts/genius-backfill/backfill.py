#!/usr/bin/env python3
#
# backfill.py - the database side of the Genius lyrics backfill (see README.md).
#
# Usage: backfill.py snapshot --library PROD_DB --out SNAPSHOT_DB [--replace]
#                             [--no-wal]
#        backfill.py preflight --overlay OVERLAY --library PROD_DB
#        backfill.py checkquery --overlay OVERLAY -- QUERY...
#        backfill.py export --snapshot SNAPSHOT_DB --out EXPORT_DB
#        backfill.py merge --snapshot SNAPSHOT_DB --library PROD_DB
#                          [--backend genius ...] [--report TSV]
#                          [--ids-out FILE] [--apply]
#        backfill.py owed --library PROD_DB IDS_FILE
#        backfill.py partition --snapshot SNAPSHOT_DB --parts N
#                              [--since DATETIME|previous] [--skip-file FILE ...]
#
#   snapshot   copy the production library to SNAPSHOT_DB with VACUUM INTO: one
#              read transaction, so the copy is consistent even while beets
#              writes, and production is never locked (WAL readers block no
#              writer). The copy's highest item id and the time go to
#              SNAPSHOT_DB.info (--replace keeps the one it replaces as
#              SNAPSHOT_DB.prev.info, for `partition --since previous`).
#              --no-wal leaves the copy in rollback-journal mode: one
#              self-contained file to carry to another host (the export of a
#              run's snapshot).
#   preflight  load the beets config the run would use (the user's config plus
#              OVERLAY, as `beet -c OVERLAY` does) and refuse (exit 1) unless
#              it points at a snapshot rather than PROD_DB, never writes tags
#              and asks lrcmux and/or Genius only (in that order). Needs beets:
#              run it with the beets venv's python.
#   checkquery parse QUERY as the run will (the config of preflight) and count
#              its tracks in one SQL statement; refused when beets cannot
#              parse it or SQL alone cannot answer it (the run would then
#              hold every match in memory).
#   export     copy what merge reads from a run host's snapshot to EXPORT_DB:
#              the items with lrcmux/Genius lyrics and their attributes, in
#              one read transaction (the run may keep going). A few MB, not a
#              copy of the whole snapshot.
#   merge      copy the lyrics the run found from the snapshot into production.
#              An item is copied only when its snapshot lyrics came from one of
#              the --backend sources (default lrcmux and genius, the run's
#              sources) and production still has
#              the same item id AT THE SAME PATH with empty lyrics: beets reuses
#              ids, and lyrics production got since the snapshot (the import's
#              own lyrics step) always win. The lyrics_* fields go with the
#              text, and each copied item is flagged lyrics_write_failed, which
#              is how the lyrics fork marks "stored, not yet in the file's
#              tags": `beet lyrics -w` on those items writes the stored text
#              without asking any source. Dry run unless --apply. --ids-out
#              appends the ids that owe a tag write (copied now, or copied by
#              an earlier merge and still flagged). The --report lists every
#              item but the `already` ones (lyrics an earlier import already
#              put in both).
#   owed       print the ids in IDS_FILE whose tag write is still owed (still
#              flagged lyrics_write_failed in production).
#   partition  print N beets queries (id ranges) that split the snapshot's
#              tracks without lyrics, minus those in the skip files, evenly
#              between N run hosts: "<n>/<N> <query> <tracks> tracks", the
#              query being shell-quoted beets arguments for `start`. --since
#              counts only tracks imported (beets' `added`) at or after
#              DATETIME (ISO 8601; without a UTC offset it is this host's local
#              time), or after the snapshot this one replaced ("previous"), and
#              adds `added:<UTC time>..` to every query: a periodic update.
#              The run evaluates that in UTC (genius-backfill.sh sets TZ=UTC).
#
# Exit codes: 0 done, 1 refused (the reason is printed), 2 bad usage.

import argparse
import json
import os
import shlex
import sqlite3
import sys
import time
from collections import Counter
from datetime import datetime
from urllib.parse import quote

#: The flexible fields the lyrics fork stores with the text (its item_types,
#: minus lyrics_write_failed, which the merge sets itself).
LYRICS_FIELDS = (
    "lyrics_backend",
    "lyrics_url",
    "lyrics_instrumental",
    "lyrics_language",
    "lyrics_translation_language",
)
WRITE_FLAG = "lyrics_write_failed"
#: The run's sources, in the order it may ask them. The import asks the local
#: LRCLIB mirror; the backfill asks what the mirror cannot answer.
RUN_SOURCES = ("lrcmux", "genius")
#: Items per production transaction: the write lock is held for one batch.
BATCH = 500
#: How long a production statement waits for beets' lock before failing.
BUSY_TIMEOUT_MS = 60_000

OUTCOMES = (
    "merged",        # copied (or would be, in a dry run)
    "owed",          # an earlier merge copied it; its tag write is still owed
    "already",       # production has this text already, nothing owed
    "has_lyrics",    # production has other lyrics: they win
    "moved",         # same id, different path: not the same track any more
    "gone",          # the id is no longer in production
)


class Refused(Exception):
    """A check failed: print the reason, exit 1."""


def sqlite_uri(path):
    """``path`` as an SQLite ``file:`` URI: ``?``, ``#`` and ``%`` (and
    anything else URI-special) escaped, or SQLite would cut the name there."""
    return "file:" + quote(os.path.abspath(path), safe="/\\:")


def connect_ro(path):
    if not os.path.isfile(path):
        raise Refused(f"{path}: no such database")
    conn = sqlite3.connect(sqlite_uri(path) + "?mode=ro", uri=True)
    conn.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
    return conn


def same_file(a, b):
    try:
        return os.path.samefile(a, b)
    except OSError:
        return os.path.abspath(a) == os.path.abspath(b)


def check_schema(conn, what):
    cols = {r[1] for r in conn.execute("PRAGMA table_info(items)")}
    if not {"id", "path", "lyrics"} <= cols:
        raise Refused(f"{what}: not a beets library (items lacks id/path/lyrics)")
    if not conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table'"
        " AND name = 'item_attributes'"
    ).fetchone():
        raise Refused(f"{what}: not a beets library (no item_attributes)")


# --- export ------------------------------------------------------------------

def export(snapshot_db, out, backends=RUN_SOURCES):
    """What `merge` reads from a run host's snapshot, and nothing else: the
    items whose lyrics came from ``backends`` (found_ids()) with all their
    columns and flexible attributes, in tables defined as the snapshot's.

    A copy of the whole snapshot (VACUUM INTO) was 5.9 GB per export for
    1.85M items, to carry a few thousand found tracks. Read in one
    transaction, so a run still committing cannot change it half way. One
    file in rollback-journal mode: nothing beside it to copy."""
    if same_file(snapshot_db, out):
        raise Refused("the export cannot be the snapshot itself")
    if os.path.exists(out):
        raise Refused(f"{out} exists")
    src = connect_ro(snapshot_db)
    try:
        check_schema(src, snapshot_db)
        tables = dict(src.execute(
            "SELECT name, sql FROM sqlite_master WHERE type = 'table'"
            " AND name IN ('items', 'item_attributes')"))
    finally:
        src.close()
    tmp = out + ".tmp"
    for leftover in (tmp, tmp + "-journal"):
        if os.path.exists(leftover):
            os.remove(leftover)
    # URI mode, or ATTACH would take the snapshot's "file:...?mode=ro" as a
    # file name.
    dst = sqlite3.connect(sqlite_uri(tmp), uri=True, isolation_level=None)
    try:
        for name in ("items", "item_attributes"):
            dst.execute(tables[name])
        dst.execute("ATTACH DATABASE ? AS snap",
                    (sqlite_uri(snapshot_db) + "?mode=ro",))
        dst.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
        marks = ",".join("?" * len(backends))
        found = (
            "SELECT i.id FROM snap.items i"
            " JOIN snap.item_attributes a ON a.entity_id = i.id"
            f" AND a.key = 'lyrics_backend' AND a.value IN ({marks})"
            " WHERE i.lyrics IS NOT NULL AND i.lyrics != ''"
        )
        dst.execute("BEGIN")
        dst.execute(f"INSERT INTO main.items SELECT * FROM snap.items"
                    f" WHERE id IN ({found})", backends)
        dst.execute("INSERT INTO main.item_attributes SELECT * FROM"
                    " snap.item_attributes WHERE entity_id IN"
                    " (SELECT id FROM main.items)")
        dst.execute("COMMIT")
        dst.execute("DETACH DATABASE snap")
        items = dst.execute("SELECT COUNT(*) FROM items").fetchone()[0]
    finally:
        dst.close()
    os.replace(tmp, out)
    print(f"export: {items} item(s) with {'/'.join(backends)} lyrics,"
          f" {os.path.getsize(out) / 1e6:.1f} MB -> {out}")
    return items


# --- snapshot ----------------------------------------------------------------

def snapshot(library, out, replace=False, wal=True):
    if same_file(library, out):
        raise Refused("the snapshot cannot be the production library")
    if os.path.exists(out) and not replace:
        raise Refused(
            f"{out} exists: a run may still be using it. Merge what it found"
            " first, then pass --replace to start over"
        )
    src = connect_ro(library)
    try:
        check_schema(src, library)
        tmp = out + ".tmp"
        for leftover in (tmp, tmp + "-journal"):
            if os.path.exists(leftover):
                os.remove(leftover)
        started = time.time()
        src.execute("VACUUM INTO ?", (tmp,))
    finally:
        src.close()
    copy = sqlite3.connect(tmp)
    try:
        max_id, items = copy.execute(
            "SELECT COALESCE(MAX(id), 0), COUNT(*) FROM items"
        ).fetchone()
        missing = copy.execute(
            "SELECT COUNT(*) FROM items WHERE lyrics IS NULL OR lyrics = ''"
        ).fetchone()[0]
        if wal:
            # beets opens it in WAL mode itself; set it now so the first
            # `beet` does not need an exclusive moment for the switch.
            copy.execute("PRAGMA journal_mode = WAL")
    finally:
        copy.close()
    for stale in (out + "-wal", out + "-shm"):
        if os.path.exists(stale):
            os.remove(stale)
    os.replace(tmp, out)
    if os.path.exists(out + ".info"):
        # For `partition --since previous`: when the replaced one was taken.
        os.replace(out + ".info", out + ".prev.info")
    info = {
        "library": os.path.abspath(library),
        "taken": time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(started)),
        "taken_epoch": int(started),
        "max_item_id": max_id,
        "items": items,
        "without_lyrics": missing,
    }
    with open(out + ".info", "w", encoding="utf-8") as fh:
        json.dump(info, fh, indent=1)
        fh.write("\n")
    print(
        f"snapshot: {items} items, {missing} without lyrics, highest id"
        f" {max_id}, took {time.time() - started:.0f}s -> {out}"
    )


# --- preflight ---------------------------------------------------------------

def preflight(overlay, library):
    try:
        from beets import config
    except ImportError:
        raise Refused("preflight needs beets: run it with the beets venv's python")
    # Fresh, as `beet` starts: sources an earlier read left would sit above
    # the user's config (confuse adds a re-read config at the bottom).
    config.clear()
    config.read()
    config.set_file(overlay)
    run_lib = config["library"].as_filename()
    lyr = config["lyrics"]
    sources = lyr["sources"].as_str_seq() if lyr["sources"].exists() else []
    genius = "genius" in sources
    problems = missing_dependencies(genius)
    if same_file(run_lib, library):
        problems.append(f"library is the production library ({run_lib})")
    elif not os.path.isfile(run_lib):
        problems.append(f"library {run_lib} does not exist: take the snapshot first")
    if config["import"]["write"].get(bool):
        problems.append("import.write is on: the run would write tags to the files")
    plugins = config["plugins"].as_str_seq()
    if "lyrics" not in plugins:
        problems.append("plugins does not list lyrics")
    problems += fork_problems(config["pluginpath"].as_str_seq())

    def opt(key):
        # The plugin is not loaded here, so its defaults are not either: a
        # key no config sets raises NotFoundError on .get().
        return lyr[key].get() if lyr[key].exists() else None

    if not sources or sources != [s for s in RUN_SOURCES if s in sources]:
        problems.append(
            f"lyrics.sources is {sources}, expected {list(RUN_SOURCES)} or"
            " one of them"
        )
    elif len(sources) > 1 and not opt("wait_for_every_source"):
        # Without it, a Genius pause fails every track lrcmux misses.
        problems.append(
            "lyrics.wait_for_every_source is off with more than one source"
        )
    keys_file = opt("genius_api_keys_file")
    if not genius:
        pass
    elif keys_file and not os.path.isfile(os.path.expanduser(keys_file)):
        problems.append(f"genius_api_keys_file {keys_file} does not exist")
    elif not (keys_file or opt("genius_api_key")):
        problems.append("no genius_api_keys_file / genius_api_key")
    if lyr["auto"].exists() and lyr["auto"].get(bool):
        problems.append("lyrics.auto is on")

    # The fork asks Genius through genius_proxy, else proxy: a genius_proxy
    # from the user's config would override the exit the overlay chose.
    genius_proxy, base_proxy = opt("genius_proxy"), opt("proxy")
    if genius_proxy and genius_proxy != base_proxy:
        problems.append(
            f"lyrics.genius_proxy ({mask(genius_proxy)}) overrides the"
            " overlay's proxy for Genius: set genius_proxy: '' in the overlay"
        )
    proxy = genius_proxy or base_proxy
    threads = lyr["threads"].get(int) if lyr["threads"].exists() else 1
    interval = (
        lyr["genius_min_interval"].as_number()
        if lyr["genius_min_interval"].exists() else None
    )
    print(f"library:  {run_lib}")
    print(f"sources:  {', '.join(sources)}")
    route = mask(proxy) if proxy else "DIRECT (this host's own IP)"
    print(f"genius:   via {route}")
    if "lrcmux" in sources:
        lrcmux_route = mask(base_proxy) if base_proxy else "DIRECT"
        print(f"lrcmux:   via {lrcmux_route}")
    if interval and proxy:
        print(
            f"pace:     {threads} thread(s) x 1 request / {interval:g}s ="
            f" at most {threads / interval:.2f} requests/s in all"
        )
    elif interval:
        # Direct: the fork paces every client together (one IP).
        print(
            f"pace:     1 request / {interval:g}s for this host's IP, shared by"
            f" {threads} thread(s) = at most {1 / interval:.2f} requests/s"
        )
    if problems:
        raise Refused("; ".join(problems))
    print("preflight: OK")


def check_query(overlay, parts):
    """The `start` check of a host's query, before the unit starts: beets
    parses it as the run will, and it is counted in one SQL statement on the
    run's library. Refused when beets cannot parse it, or when SQL alone
    cannot answer it (a flexible attribute, an album field): the run would
    then load every match into memory. The fork's item_query_clause() makes
    the same call."""
    try:
        from beets import config
        from beets.library import Item, Library, parse_query_parts
    except ImportError:
        raise Refused("checkquery needs beets: run it with the beets venv's python")
    try:  # beets 2.14; the preflight accepts 2.13
        from beets.context import music_dir
    except ImportError:
        from contextlib import nullcontext as music_dir
    config.clear()
    config.read()
    config.set_file(overlay)
    words = " ".join(parts)
    # Opened as `beet` opens it (with the music directory) and the query
    # parsed under that root, as the run parses it: a path query is stored
    # relative to it.
    lib = Library(config["library"].as_filename(),
                  config["directory"].as_filename())
    try:
        try:
            with music_dir(lib.directory):
                query, _ = parse_query_parts(list(parts), Item)
            where, subvals = query.clause()
        except Exception as exc:  # beets' InvalidQueryError, ParsingError, ...
            raise Refused(f"beets cannot parse the query '{words}': {exc}")
        if where is None or not query.field_names <= set(Item._fields):
            raise Refused(
                f"the query '{words}' needs more than the items table (a"
                " flexible attribute or an album field): the run would load"
                " every matching track into memory. Use the query `partition`"
                " printed")
        with lib.transaction() as tx:
            total, owed = tx.query(
                "SELECT COUNT(*), COALESCE(SUM(lyrics IS NULL OR lyrics = ''), 0)"
                f" FROM items WHERE {where}", subvals)[0]
    finally:
        lib._close()
    print(f"query:    {words}: {total} tracks, {owed} without lyrics")
    return total, owed


def missing_dependencies(genius=True):
    """What this interpreter lacks to run the fork (and, with ``genius``,
    its Genius source). Without lyricsgenius the fork still starts, but logs
    every track `failed` - on a freshly built host the whole library in
    minutes."""
    import importlib.util

    import beets

    problems = []
    if tuple(int(p) for p in beets.__version__.split(".")[:2]) < (2, 13):
        problems.append(
            f"beets {beets.__version__}: the lyrics fork needs >= 2.13"
            " (the music server runs 2.14.1)"
        )
    for module, package in (("lyricsgenius", "lyricsgenius"),
                            ("bs4", "beautifulsoup4"),
                            ("requests", "requests")):
        if module == "lyricsgenius" and not genius:
            continue
        if importlib.util.find_spec(module) is None:
            problems.append(f"{package} is not installed in this venv")
    return problems


FORK_MARKERS = ("def paused_for", "wait_for_every_source", "missing_only",
                "def item_query_clause", "def _direct_adapter")


def fork_problems(pluginpath):
    """Whether `beet` will load the lyrics fork, new enough for this run.
    A pluginpath without lyrics.py (a config copied from another host) loads
    beets' bundled plugin instead, which lacks the run's options."""
    for directory in pluginpath:
        fork = os.path.join(os.path.expanduser(directory), "lyrics.py")
        if os.path.isfile(fork):
            with open(fork, encoding="utf-8") as fh:
                text = fh.read()
            # The options this backfill relies on: the pause wait (Genius),
            # waiting for every source (lrcmux + Genius), --missing-only
            # (partitions), a partition read as ids in SQL (an older fork
            # holds the whole partition in memory: 4.2 GB), and one Genius
            # pace for a direct route (an older one paces each key: N
            # threads would send N requests/s from one IP).
            if not all(m in text for m in FORK_MARKERS):
                return [
                    f"{fork} predates this backfill's options (Genius pause"
                    " wait, wait_for_every_source, --missing-only, partition"
                    " ids read in SQL, one direct Genius pace): deploy"
                    " tools/beets-plugs/lyrics.py there"
                ]
            return []
    return [
        f"no lyrics.py in pluginpath {list(pluginpath)}: beets would load its"
        " bundled lyrics plugin, not the fork"
    ]


def mask(url):
    """http://user:pass@host:port -> http://***@host:port"""
    if "@" in url and "://" in url:
        scheme, rest = url.split("://", 1)
        return f"{scheme}://***@{rest.rsplit('@', 1)[1]}"
    return url


# --- merge -------------------------------------------------------------------

def found_ids(snap, backends):
    """The ids of the snapshot's items whose lyrics came from one of
    ``backends``, sorted. Only ids: the texts are read a batch at a time
    (a full run finds hundreds of MB of them)."""
    marks = ",".join("?" * len(backends))
    return [r[0] for r in snap.execute(
        "SELECT i.id FROM items i"
        " JOIN item_attributes a ON a.entity_id = i.id"
        f" AND a.key = 'lyrics_backend' AND a.value IN ({marks})"
        " WHERE i.lyrics IS NOT NULL AND i.lyrics != '' ORDER BY i.id",
        backends,
    )]


def found_batch(snap, batch):
    """{id: (path, lyrics, {field: value})} for ``batch``'s ids."""
    marks = ",".join("?" * len(batch))
    found = {
        item_id: (path, text, {}) for item_id, path, text in snap.execute(
            f"SELECT id, path, lyrics FROM items WHERE id IN ({marks})", batch)
    }
    fields = ",".join("?" * len(LYRICS_FIELDS))
    for item_id, key, value in snap.execute(
        "SELECT entity_id, key, value FROM item_attributes"
        f" WHERE key IN ({fields}) AND entity_id IN ({marks})",
        [*LYRICS_FIELDS, *batch],
    ):
        found[item_id][2][key] = value
    return found


def merge(snapshot_db, library, backends, apply=False, report=None, ids_out=None):
    if same_file(snapshot_db, library):
        raise Refused("the snapshot and the production library are the same file")
    snap = connect_ro(snapshot_db)
    try:
        check_schema(snap, snapshot_db)
        # One read transaction for the whole merge: a run still writing the
        # snapshot cannot change what was listed under the merge.
        snap.execute("BEGIN")
        ids = found_ids(snap, backends)
        return _merge(snap, ids, library, backends, apply, report, ids_out)
    finally:
        snap.close()


def _merge(snap, ids, library, backends, apply, report, ids_out):
    if apply:
        prod = sqlite3.connect(library, isolation_level=None)
        prod.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
    else:
        prod = connect_ro(library)
    counts = Counter()
    owed_ids = []
    report_fh = open(report, "w", encoding="utf-8") if report else None
    try:
        check_schema(prod, library)
        if report_fh:
            report_fh.write("id\toutcome\tpath\n")
        for start in range(0, len(ids), BATCH):
            batch = ids[start:start + BATCH]
            marks = ",".join("?" * len(batch))
            found = found_batch(snap, batch)
            if apply:
                # The write lock for the whole batch: what is read below
                # cannot change before the updates.
                prod.execute("BEGIN IMMEDIATE")
            try:
                rows = {
                    r[0]: r[1:] for r in prod.execute(
                        f"SELECT id, path, lyrics FROM items WHERE id IN ({marks})",
                        batch,
                    )
                }
                flagged = {
                    r[0] for r in prod.execute(
                        "SELECT entity_id FROM item_attributes"
                        f" WHERE key = ? AND entity_id IN ({marks})",
                        [WRITE_FLAG, *batch],
                    )
                }
                outcomes = []
                for item_id in batch:
                    path, text, fields = found[item_id]
                    outcome = classify(rows.get(item_id), path, text,
                                       item_id in flagged)
                    if outcome == "merged" and apply:
                        store(prod, item_id, path, text, fields)
                    outcomes.append((item_id, outcome, path))
                if apply:
                    prod.execute("COMMIT")
            except BaseException:
                if apply and prod.in_transaction:
                    prod.execute("ROLLBACK")
                raise
            for item_id, outcome, path in outcomes:
                counts[outcome] += 1
                if outcome in ("merged", "owed"):
                    owed_ids.append(item_id)
                if report_fh and outcome != "already":
                    report_fh.write(f"{item_id}\t{outcome}\t{show(path)}\n")
    finally:
        prod.close()
        if report_fh:
            report_fh.close()

    if ids_out and apply and owed_ids:
        with open(ids_out, "a", encoding="utf-8") as fh:
            fh.writelines(f"{i}\n" for i in owed_ids)
            fh.flush()
            os.fsync(fh.fileno())
    mode = "merged" if apply else "DRY RUN, nothing written"
    print(
        f"merge ({mode}): {len(ids)} item(s) with {'/'.join(backends)} lyrics"
        " in the snapshot -> "
        + ", ".join(f"{o} {counts[o]}" for o in OUTCOMES)
    )
    if ids_out and apply:
        print(f"{len(owed_ids)} id(s) owing a tag write appended to {ids_out}")
    return counts


def classify(prod_row, path, text, flagged):
    if prod_row is None:
        return "gone"
    prod_path, prod_text = prod_row
    if prod_path != path:
        return "moved"
    if prod_text:
        if prod_text == text:
            return "owed" if flagged else "already"
        return "has_lyrics"
    return "merged"


def store(prod, item_id, path, text, fields):
    cur = prod.execute(
        "UPDATE items SET lyrics = ? WHERE id = ? AND path = ?"
        " AND (lyrics IS NULL OR lyrics = '')",
        (text, item_id, path),
    )
    if cur.rowcount != 1:  # cannot happen inside BEGIN IMMEDIATE
        raise RuntimeError(f"item {item_id} changed under the merge")
    keys = ",".join("?" * len(LYRICS_FIELDS))
    prod.execute(
        f"DELETE FROM item_attributes WHERE entity_id = ? AND key IN ({keys})",
        (item_id, *LYRICS_FIELDS),
    )
    # The table's UNIQUE(entity_id, key) ON CONFLICT REPLACE makes these
    # upserts, as beets' own store() relies on.
    prod.executemany(
        "INSERT INTO item_attributes (entity_id, key, value) VALUES (?, ?, ?)",
        [(item_id, k, v) for k, v in fields.items()] + [(item_id, WRITE_FLAG, 1)],
    )


def still_owed(library, ids_file):
    """The ids in ``ids_file`` that production still flags as owing a tag
    write, sorted, one per line on stdout."""
    with open(ids_file, encoding="utf-8") as fh:
        ids = sorted({int(x) for x in (ln.strip() for ln in fh) if x.isdigit()})
    prod = connect_ro(library)
    try:
        check_schema(prod, library)
        owed = []
        for start in range(0, len(ids), BATCH):
            batch = ids[start:start + BATCH]
            marks = ",".join("?" * len(batch))
            owed += [r[0] for r in prod.execute(
                "SELECT entity_id FROM item_attributes"
                f" WHERE key = ? AND entity_id IN ({marks})",
                [WRITE_FLAG, *batch],
            )]
    finally:
        prod.close()
    for i in sorted(owed):
        print(i)


def parse_since(value, snapshot_db):
    """``--since``: epoch seconds (whole) from an ISO 8601 time (local time
    when it has no offset), or "previous": when the snapshot that
    ``snapshot_db`` replaced was taken (its .prev.info)."""
    if value == "previous":
        prev = snapshot_db + ".prev.info"
        try:
            with open(prev, encoding="utf-8") as fh:
                info = json.load(fh)
        except OSError:
            raise Refused(
                f"--since previous: no {prev} (written when `snapshot"
                " --replace` replaces a snapshot)"
            )
        if "taken_epoch" in info:
            return int(info["taken_epoch"])
        return int(datetime.strptime(info["taken"], "%Y-%m-%dT%H:%M:%S%z")
                   .timestamp())
    try:
        return int(datetime.fromisoformat(value).timestamp())
    except ValueError:
        raise Refused(f"--since {value!r}: not an ISO 8601 time or 'previous'")


def utc_text(epoch):
    """beets' date-query form of ``epoch``, in UTC."""
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(epoch))


def partition(snapshot_db, parts, skip_files=(), since=None):
    """Split the snapshot's tracks without lyrics into ``parts`` contiguous id
    ranges holding about as many each, for that many run hosts. Ids in the
    ``skip_files`` (tracks no source had lyrics for) do not count. The first
    range starts at 0 and the last is open above, so together they cover
    every id, including ones beets hands out after the snapshot.

    ``since`` (epoch seconds) counts only tracks added at or after it, and
    adds ``added:<UTC>..`` to every part's query.

    Returns [(query, tracks)], the query being a list of beets arguments."""
    if parts < 1:
        raise Refused("--parts must be at least 1")
    skipped = set()
    for path in skip_files:
        with open(path, encoding="utf-8") as fh:
            skipped.update(int(x) for x in (ln.strip() for ln in fh) if x.isdigit())
    snap = connect_ro(snapshot_db)
    try:
        check_schema(snap, snapshot_db)
        ids = [r[0] for r in snap.execute(
            "SELECT id FROM items WHERE (lyrics IS NULL OR lyrics = '')"
            " AND (? IS NULL OR added >= ?) ORDER BY id", (since, since))
            if r[0] not in skipped]
    finally:
        snap.close()
    if not ids:
        raise Refused(
            "no track without lyrics left to ask"
            + (f" added since {utc_text(since)} UTC" if since is not None else "")
        )
    added = [f"added:{utc_text(since)}.."] if since is not None else []
    parts = min(parts, len(ids))
    # Part k starts at the (k * n // parts)-th owed id: sizes differ by at
    # most one, the larger parts last.
    starts = [ids[k * len(ids) // parts] for k in range(parts)]
    result = []
    for k, start in enumerate(starts):
        end = starts[k + 1] - 1 if k + 1 < parts else None
        low = "0" if k == 0 else str(start)  # ids start at 1
        high = "" if end is None else str(end)
        count = sum(1 for i in ids if (k == 0 or i >= start)
                    and (end is None or i <= end))
        result.append(([f"id:{low}..{high}", *added], count))
    return result


def show(path):
    if isinstance(path, bytes):
        return path.decode("utf-8", "surrogateescape").encode(
            "utf-8", "backslashreplace").decode("utf-8")
    return str(path)


# --- main --------------------------------------------------------------------

def main(argv=None):
    parser = argparse.ArgumentParser(prog="backfill.py")
    sub = parser.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("snapshot")
    s.add_argument("--library", required=True)
    s.add_argument("--out", required=True)
    s.add_argument("--replace", action="store_true")
    s.add_argument("--no-wal", dest="wal", action="store_false")
    p = sub.add_parser("preflight")
    p.add_argument("--overlay", required=True)
    p.add_argument("--library", required=True)
    m = sub.add_parser("merge")
    m.add_argument("--snapshot", required=True)
    m.add_argument("--library", required=True)
    m.add_argument("--backend", action="append", dest="backends")
    m.add_argument("--report")
    m.add_argument("--ids-out")
    m.add_argument("--apply", action="store_true")
    t = sub.add_parser("partition")
    t.add_argument("--snapshot", required=True)
    t.add_argument("--parts", type=int, required=True)
    t.add_argument("--skip-file", action="append", dest="skip_files", default=[])
    t.add_argument("--since")
    c = sub.add_parser("checkquery")
    c.add_argument("--overlay", required=True)
    c.add_argument("query", nargs="+")
    e = sub.add_parser("export")
    e.add_argument("--snapshot", required=True)
    e.add_argument("--out", required=True)
    o = sub.add_parser("owed")
    o.add_argument("--library", required=True)
    o.add_argument("ids_file")
    args = parser.parse_args(argv)
    try:
        if args.cmd == "snapshot":
            snapshot(args.library, args.out, args.replace, args.wal)
        elif args.cmd == "preflight":
            preflight(args.overlay, args.library)
        elif args.cmd == "export":
            export(args.snapshot, args.out)
        elif args.cmd == "checkquery":
            check_query(args.overlay, args.query)
        elif args.cmd == "owed":
            still_owed(args.library, args.ids_file)
        elif args.cmd == "partition":
            since = (parse_since(args.since, args.snapshot)
                     if args.since else None)
            found = partition(args.snapshot, args.parts, args.skip_files,
                              since)
            if since is not None:
                print(f"# tracks added since {utc_text(since)} UTC")
            for n, (query, tracks) in enumerate(found, 1):
                words = " ".join(shlex.quote(q) for q in query)
                print(f"{n}/{len(found)}\t{words}\t{tracks} tracks")
        else:
            merge(args.snapshot, args.library,
                  args.backends or list(RUN_SOURCES),
                  args.apply, args.report, args.ids_out)
    except Refused as exc:
        print(f"{args.cmd}: refused: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
