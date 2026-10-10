"""Let beets find a path in the library by index, not by full scan.

Every path lookup in beets is a `PathQuery`, and its SQL,
`(path = ?) || (substr(path, 1, ?) = ?)`, can never use an index: each one is a full
scan of `items`, twice (the row query and the flexible-attribute subquery). The worst
caller is the importer. Before adding an album it looks up every imported track's path
(`ImportTask.record_replaced`) inside the transaction that holds beets' only DB lock,
so every other thread's DB write (each file move stores the item) waits too.

Measured by beettiming on the music server (beets 2.12.0, 2026-09-25): 1.8s per track,
~18s per album, `library_add` busy 94% of a 13h import, and 98.8% of slow moves ending
within 0.25s of a `library_add` ending. On a 720k-item copy of that library the query
took 1.5-2.2s; the rewritten one below took 0.05ms and returned the same rows. The
Soularr stacks import against copies of that same library.

This plugin replaces `PathQuery.col_clause` with SQL that means exactly the same (this
path, or anything under `path/`) in a form SQLite can answer from an index:

    (path = ?) OR (path >= 'dir/' AND path < 'dir0')

and creates that index when the library opens. Paths are BLOBs, compared bytewise, so
the range holds exactly the paths that start with `dir/` ('0' is the byte after '/').
Every path query benefits: the importer's, `beet ls/rm/move path:...`, and other
plugins'. Case-insensitive filesystems keep beets' own query: it compares
BYTELOWER(path), which no index can serve.

Second, a bigger SQLite page cache on every connection beets opens (`cache_mb`,
default 64 MB, 0 = SQLite's own 2 MB). Measured by beettiming on the music server
(run 939a8918, 2026-10-10, ~1.9M items): adding an album to the library took about
45-50 ms per track, inside the transaction that holds beets' only DB lock, so the
next file move waited for it (~10 minutes of a 56-minute import). A 2 MB cache
holds a sliver of the items table's indexes: each insert reads index pages back
from disk, and a transaction whose changes outgrow the cache spills them to the
file early, which costs an extra journal sync each time. The cache lives as long
as the connection and holds only pages read, so it costs memory only as it is used,
per thread that touches the library.

    indexedpaths:
        cache_mb: 64

The music server's copy is tools/beets-plugs/indexedpaths.py, kept byte-identical.
"""
import functools
import sqlite3

from beets.dbcore import query as dbquery
from beets.dbcore.db import Database, DBAccessError
from beets.plugins import BeetsPlugin

# The music server's library already had this exact index, made by hand at some point.
# Any existing index on `path` alone is reused whatever its name (`_has_path_index`);
# `IF NOT EXISTS` covers a race with another beets process building it.
INDEX_NAME = "idx_items_path"
INDEX_SQL = f"CREATE INDEX IF NOT EXISTS {INDEX_NAME} ON items (path)"

_beets_col_clause = dbquery.PathQuery.col_clause


def _indexed_col_clause(self):
    if not self.case_sensitive:
        return _beets_col_clause(self)
    dir_path = self.dir_path
    dir_end = dir_path[:-1] + bytes([dir_path[-1] + 1])
    return (
        f"({self.field} = ?) OR ({self.field} >= ? AND {self.field} < ?)",
        [self.pattern, dir_path, dir_end],
    )


def install_cache(cache_mb):
    """Give every connection beets opens from now on a `cache_mb` page cache.
    beets opens one per thread, on first use; plugins load before the library
    opens, so this covers all of them."""
    orig = Database._create_connection
    orig = getattr(orig, "_indexedpaths_orig", orig)
    if cache_mb <= 0:
        Database._create_connection = orig  # undo an earlier install
        return

    @functools.wraps(orig)
    def create_connection(self):
        conn = orig(self)
        try:
            # Negative: KiB rather than pages.
            conn.execute(f"PRAGMA cache_size = -{int(cache_mb) * 1024}")
        except sqlite3.Error:
            pass  # a smaller cache is only slower
        return conn

    create_connection._indexedpaths_orig = orig
    Database._create_connection = create_connection


class IndexedPaths(BeetsPlugin):
    def __init__(self):
        super().__init__()
        self.config.add({"cache_mb": 64})
        dbquery.PathQuery.col_clause = _indexed_col_clause
        try:
            install_cache(self.config["cache_mb"].get(int))
        except Exception as exc:  # a typo must not stop every beet command
            self._log.warning("page cache not set: {}", exc)
        self.register_listener("library_opened", self.create_index)

    def create_index(self, lib):
        # The index only speeds path lookups up; failing to build it (a read-only
        # library, or another beets process holding the write lock past beets'
        # timeout) must not stop every beet command from running.
        try:
            with lib.transaction() as tx:
                if not _has_path_index(tx):
                    tx.mutate(INDEX_SQL)
        except (sqlite3.OperationalError, DBAccessError) as exc:
            # beets prefixes plugin log lines with the plugin name already.
            self._log.warning("could not create {}: {}", INDEX_NAME, exc)


def _has_path_index(tx):
    """Whether `items` already has an index on `path` alone, under any name, that the
    rewritten query can use: in SQLite's default BINARY collation. An index on
    `path COLLATE NOCASE` names the same column but SQLite will not search it for a
    BINARY comparison, so it does not count."""
    for (name,) in tx.query("SELECT name FROM pragma_index_list('items') WHERE NOT partial"):
        cols = [(col, (coll or "").upper()) for (col, coll) in tx.query(
            "SELECT name, coll FROM pragma_index_xinfo(?) WHERE key", (name,))]
        if cols == [("path", "BINARY")]:
            return True
    return False
