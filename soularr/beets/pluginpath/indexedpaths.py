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

The music server's copy is tools/beets-plugs/indexedpaths.py, kept byte-identical.
"""
import sqlite3

from beets.dbcore import query as dbquery
from beets.dbcore.db import DBAccessError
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


class IndexedPaths(BeetsPlugin):
    def __init__(self):
        super().__init__()
        dbquery.PathQuery.col_clause = _indexed_col_clause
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
