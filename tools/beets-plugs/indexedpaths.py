"""Let beets find an imported track's path in the library by index, not by full scan.

Before adding an album, beets looks up every imported track's path in the library
(`ImportTask.record_replaced`) with a `PathQuery`. Its SQL,
`(path = ?) || (substr(path, 1, ?) = ?)`, can never use an index, so each track costs a
full scan of `items`, twice (the row query and the flexible-attribute subquery). That
happens inside the transaction that holds beets' only DB lock, so every other thread's
DB write (each file move stores the item) waits too.

Measured on the music server (720k items, beets 2.12.0, 2026-09-25): 1.8s per track,
~18s per album, `library_add` busy 94% of a 13h import, and 98.8% of slow moves ending
within 0.25s of a `library_add` ending. The query was 1.5s against 0.1ms for `path = ?`.

This plugin swaps the `PathQuery` that `beets.importer.tasks` uses for a subclass that
means exactly the same (this path, or anything under `path/`) in a form SQLite can
answer from an index:

    (path = ?) OR (path >= 'dir/' AND path < 'dir0')

and creates that index when the library opens. Paths are BLOBs, compared bytewise, so
the range holds exactly the paths that start with `dir/` ('0' is the byte after '/').
Case-insensitive filesystems keep beets' own query: it compares BYTELOWER(path), which
no index can serve.

Every other `path:` query (`beet ls path:...`, `beet rm`) is left alone.
"""
from beets.dbcore import query as dbquery
from beets.importer import tasks
from beets.plugins import BeetsPlugin

# `IF NOT EXISTS` by name: the music server's library already had this exact index,
# made by hand at some point.
INDEX_SQL = "CREATE INDEX IF NOT EXISTS idx_items_path ON items (path)"


class IndexedPathQuery(dbquery.PathQuery):
    def col_clause(self):
        if not self.case_sensitive:
            return super().col_clause()
        dir_path = self.dir_path
        dir_end = dir_path[:-1] + bytes([dir_path[-1] + 1])
        return (
            f"({self.field} = ?) OR ({self.field} >= ? AND {self.field} < ?)",
            [self.pattern, dir_path, dir_end],
        )


class IndexedPaths(BeetsPlugin):
    def __init__(self):
        super().__init__()
        tasks.PathQuery = IndexedPathQuery
        self.register_listener("library_opened", self.create_index)

    def create_index(self, lib):
        with lib.transaction() as tx:
            tx.mutate(INDEX_SQL)
