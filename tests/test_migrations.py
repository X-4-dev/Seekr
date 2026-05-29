"""Tests for migrations.run() — the migration runner's bookkeeping:
idempotency, the legacy 2-tuple entry form, and the self-managed
(manages_own_tx) branch including the "forgot to record" safety net."""

from __future__ import annotations

import sqlite3
import unittest
from unittest.mock import patch

import migrations


def _conn() -> sqlite3.Connection:
    c = sqlite3.connect(":memory:")
    c.row_factory = sqlite3.Row
    return c


class RunTest(unittest.TestCase):
    def _applied(self, conn):
        return {
            r["name"] for r in conn.execute("SELECT name FROM schema_migrations")
        }

    def test_managed_migration_recorded(self):
        calls = []
        entry = ("m_test", lambda conn: calls.append("ran"), False)
        with patch.object(migrations, "MIGRATIONS", [entry]):
            conn = _conn()
            migrations.run(conn)
        self.assertEqual(calls, ["ran"])
        self.assertIn("m_test", self._applied(conn))

    def test_idempotent_skips_already_applied(self):
        calls = []
        entry = ("m_once", lambda conn: calls.append(1), False)
        with patch.object(migrations, "MIGRATIONS", [entry]):
            conn = _conn()
            migrations.run(conn)
            migrations.run(conn)  # second pass must not re-run
        self.assertEqual(calls, [1])

    def test_legacy_two_tuple_form(self):
        entry = ("m_legacy", lambda conn: None)  # 2-tuple, no manages_own_tx
        with patch.object(migrations, "MIGRATIONS", [entry]):
            conn = _conn()
            migrations.run(conn)
        self.assertIn("m_legacy", self._applied(conn))

    def test_self_managed_records_itself(self):
        def fn(conn):
            with conn:
                migrations._record(conn, "m_self")

        entry = ("m_self", fn, True)
        with patch.object(migrations, "MIGRATIONS", [entry]):
            conn = _conn()
            migrations.run(conn)
        self.assertIn("m_self", self._applied(conn))

    def test_self_managed_safety_net_records_when_forgotten(self):
        # manages_own_tx=True but the fn neglects to _record itself — the
        # runner's safety net must still mark it applied.
        entry = ("m_forgot", lambda conn: None, True)
        with patch.object(migrations, "MIGRATIONS", [entry]):
            conn = _conn()
            migrations.run(conn)
        self.assertIn("m_forgot", self._applied(conn))


if __name__ == "__main__":
    unittest.main()
