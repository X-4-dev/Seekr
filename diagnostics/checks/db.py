"""
seekr-diag db — deep, read-only DB integrity sweep (server role).

Every check opens the DB read-only (file: URI, mode=ro) so this can run
against a live server without ever taking the writer lock. Severity model:
FAIL for states the server cannot self-heal (corruption, FK violations,
missing migrations), WARN for drift the server repairs on its own or for
operational smells (genre drift — rebuilt on next startup/first read; stale
wanted albums; admin lockout risk; alias shadowing).
"""

from __future__ import annotations

import os
import sqlite3
import sys
from typing import Mapping, Optional

from . import Registry, fail, ok, skip, sweep_main, warn

# The sweep reuses app internals (the genre-aggregation SQL, the settings
# catalog, the migration registry) so it can never disagree with the server
# about what "correct" means.
sys.path.insert(0, os.path.dirname(os.path.dirname(
    os.path.dirname(os.path.abspath(__file__)))))

import migrations  # noqa: E402
import settings as settings_catalog  # noqa: E402

REGISTRY = Registry()

# Wanted albums older than this with no update are flagged as potentially
# stuck in the search black hole. Purely a reporting threshold.
STALE_WANTED_DAYS_DEFAULT = 30


def _resolve_db_path(explicit: Optional[str] = None) -> str:
    return explicit or os.environ.get("SEEKR_DB_PATH") or "./seekr.db"


def build_ctx(db_path: Optional[str] = None) -> dict:
    """Open one shared read-only connection for the whole sweep. A missing
    or unopenable DB leaves conn=None; db_open reports it and every other
    check SKIPs."""
    path = _resolve_db_path(db_path)
    conn = None
    error = None
    if not os.path.exists(path):
        error = f"no database file at {path}"
    else:
        try:
            conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
            conn.row_factory = sqlite3.Row
        except sqlite3.Error as exc:
            error = f"cannot open {path} read-only: {exc}"
    return {"db_path": path, "conn": conn, "error": error}


def _conn(ctx: Mapping) -> Optional[sqlite3.Connection]:
    return ctx.get("conn")


@REGISTRY.check("db-open", roles=("server",))
def db_open(ctx):
    if _conn(ctx) is None:
        return fail(ctx.get("error") or "database unavailable")
    return ok(f"opened {ctx['db_path']} read-only")


@REGISTRY.check("integrity", roles=("server",))
def integrity(ctx):
    conn = _conn(ctx)
    if conn is None:
        return skip("database unavailable")
    rows = [r[0] for r in conn.execute("PRAGMA integrity_check")]
    if rows == ["ok"]:
        return ok("PRAGMA integrity_check: ok")
    return fail(f"PRAGMA integrity_check reported {len(rows)} problem(s)",
                details=rows[:20])


@REGISTRY.check("foreign-keys", roles=("server",))
def foreign_keys(ctx):
    conn = _conn(ctx)
    if conn is None:
        return skip("database unavailable")
    rows = conn.execute("PRAGMA foreign_key_check").fetchall()
    if not rows:
        return ok("no foreign-key violations")
    details = [f"{r[0]} rowid {r[1]} -> missing {r[2]} row" for r in rows[:20]]
    return fail(f"{len(rows)} foreign-key violation(s) — orphan rows",
                details=details)


@REGISTRY.check("migrations", roles=("server",))
def migration_level(ctx):
    conn = _conn(ctx)
    if conn is None:
        return skip("database unavailable")
    expected = [name for name, *_ in migrations.MIGRATIONS]
    applied = {r[0] for r in
               conn.execute("SELECT name FROM schema_migrations")}
    missing = [name for name in expected if name not in applied]
    unknown = sorted(applied - set(expected))
    if missing:
        return fail(f"{len(missing)} migration(s) not applied "
                    f"(latest expected: {expected[-1]})", details=missing)
    if unknown:
        return warn("schema_migrations has entries this build doesn't know "
                    "(DB newer than code?)", details=unknown)
    return ok(f"all {len(expected)} migrations applied "
              f"(latest: {expected[-1]})")


class _RoSettings:
    """The minimal Database surface settings.resolve_typed needs, backed by
    the sweep's read-only connection — same precedence (DB override -> env ->
    default) the server resolves with."""

    def __init__(self, conn: sqlite3.Connection):
        self._conn = conn

    def get_setting(self, key: str) -> Optional[str]:
        row = self._conn.execute(
            "SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else None


@REGISTRY.check("genre-drift", roles=("server",))
def genre_drift(ctx):
    conn = _conn(ctx)
    if conn is None:
        return skip("database unavailable")
    import db as app_db  # deferred: heavy import, only this check needs it

    resolver = _RoSettings(conn)
    params = [
        settings_catalog.resolve_typed(resolver, "SEEKR_GENRE_MIN_ALBUMS_FOR_AGG"),
        settings_catalog.resolve_typed(resolver, "SEEKR_GENRE_MIN_SHARE"),
        settings_catalog.resolve_typed(resolver, "SEEKR_GENRE_MAX_PER_ARTIST"),
    ]
    expected = set(conn.execute(app_db._ARTIST_GENRE_PAIRS_SQL, params))
    actual = set(conn.execute("SELECT artist_id, genre_id FROM artist_genres"))
    missing, extra = expected - actual, actual - expected
    if not missing and not extra:
        return ok(f"artist_genres in sync ({len(actual)} pair(s))")
    return warn(
        f"artist_genres drifted from the album_genres aggregation "
        f"({len(missing)} missing, {len(extra)} extra pair(s)) — "
        f"self-heals on next server startup/first genre read",
        details=[f"missing pair: artist {a} genre {g}"
                 for a, g in sorted(missing)[:10]]
              + [f"extra pair: artist {a} genre {g}"
                 for a, g in sorted(extra)[:10]])


@REGISTRY.check("stale-wanted", roles=("server",))
def stale_wanted(ctx):
    conn = _conn(ctx)
    if conn is None:
        return skip("database unavailable")
    days = int(os.environ.get("SEEKR_DIAG_WANTED_STALE_DAYS")
               or STALE_WANTED_DAYS_DEFAULT)
    rows = conn.execute(
        """
        SELECT ar.name, al.title,
               datetime(COALESCE(al.updated_at, al.added_at)) AS last_touch
        FROM albums al JOIN artists ar ON ar.id = al.artist_id
        WHERE al.wanted = 1 AND al.owned = 0
          AND datetime(COALESCE(al.updated_at, al.added_at))
              < datetime('now', ?)
        ORDER BY last_touch
        """, (f"-{days} days",)).fetchall()
    if not rows:
        return ok(f"no wanted album stuck longer than {days} days")
    details = [f"{r['name']} — {r['title']} (since {r['last_touch']})"
               for r in rows[:20]]
    return warn(
        f"{len(rows)} wanted album(s) untouched for over {days} days — "
        f"possible search black hole (check the downloader/Soularr side)",
        details=details)


@REGISTRY.check("admin-account", roles=("server",))
def admin_account(ctx):
    conn = _conn(ctx)
    if conn is None:
        return skip("database unavailable")
    total = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
    if total == 0:
        return warn("users table is empty — no bootstrap admin has been "
                    "seeded yet (server seeds one from SEEKR_UI_PASSWORD "
                    "on boot)")
    active = conn.execute(
        "SELECT COUNT(*) FROM users "
        "WHERE role = 'admin' AND disabled = 0").fetchone()[0]
    if active == 0:
        return warn("no enabled admin account — UI administration is "
                    "locked out until one is re-enabled")
    return ok(f"{active} enabled admin account(s)")


@REGISTRY.check("alias-shadow", roles=("server",))
def alias_shadow(ctx):
    conn = _conn(ctx)
    if conn is None:
        return skip("database unavailable")
    rows = conn.execute(
        """
        SELECT aa.artist_id, aa.normalized_title, aa.album_id, al.id
        FROM album_aliases aa
        JOIN albums al ON al.artist_id = aa.artist_id
                      AND al.normalized_title = aa.normalized_title
        WHERE al.id != aa.album_id
        """).fetchall()
    if not rows:
        return ok("no alias shadows a live album row")
    details = [f"artist {r[0]}: alias '{r[1]}' -> album {r[2]} but live "
               f"album {r[3]} has that title" for r in rows[:20]]
    return warn(
        f"{len(rows)} alias(es) shadow a live album row — dedupe and sync "
        f"may disagree on which row owns the title "
        f"(seekr-diag dedupe to inspect)", details=details)


def main(argv: Optional[list[str]] = None) -> int:
    return sweep_main(REGISTRY, argv, prog="seekr-diag db",
                      description=__doc__, ctx_factory=build_ctx)


if __name__ == "__main__":
    raise SystemExit(main())
