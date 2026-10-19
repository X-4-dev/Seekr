"""The fleet's worker registry (phase 2).

The registry answers "which stacks exist, and where does Seekr reach them".
`base_url`/`api_key` are OPERATOR-configured: a worker asserts its name on every
claim (identity is asserted, not authenticated -- design D6), so letting a claim
set base_url would let any worker point Seekr's control plane at a host of its
choosing. The tests below pin that boundary as hard as they pin the schema.
"""

from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path

import migrations
from db import Database


class _DBFixture(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db = Database(str(Path(self._tmp.name) / "test.db"))
        self.db.init()

    def tearDown(self):
        self.db.close()
        self._tmp.cleanup()


class MigrationTest(_DBFixture):
    def test_the_table_exists_with_its_columns(self):
        with self.db._ro() as conn:
            cols = {r[1] for r in conn.execute(
                "PRAGMA table_info(download_workers)").fetchall()}
        self.assertEqual(
            cols,
            # m037's six, m039's four, m046's five, m051's one. Deliberately still an EXHAUSTIVE
            # equality rather than a subset check: this test's whole job is to
            # notice a column arriving or leaving, and relaxing it to
            # assertLessEqual on the day m039 was written would have retired
            # the only guard that catches an unreviewed schema change.
            {"name", "base_url", "api_key", "enabled",
             "first_seen", "last_seen",
             "instance_id", "departed_at", "host_key", "last_checkin",
             "overflow_host", "overflow_port", "overflow_user",
             "overflow_path", "overflow_host_key", "offload_mode"},
        )

    def test_the_migration_is_idempotent(self):
        conn = sqlite3.connect(":memory:")
        try:
            migrations.run(conn)
            migrations.run(conn)
            n = conn.execute(
                "SELECT COUNT(*) FROM download_workers").fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(n, 0)

    def test_the_name_is_the_primary_key(self):
        """One row per worker name. Two rows for one name would make the
        control plane's answer to 'where do I reach stack1' depend on row
        order."""
        with self.db._tx() as conn:
            conn.execute(
                "INSERT INTO download_workers "
                "(name, base_url, api_key, enabled, first_seen, last_seen) "
                "VALUES ('s1', '', '', 1, 't', 't')")
        with self.assertRaises(sqlite3.IntegrityError):
            with self.db._tx() as conn:
                conn.execute(
                    "INSERT INTO download_workers "
                    "(name, base_url, api_key, enabled, first_seen, last_seen) "
                    "VALUES ('s1', '', '', 1, 't', 't')")


class RegistryTest(_DBFixture):
    def test_upsert_creates_then_updates_without_clobbering(self):
        self.db.upsert_worker("s1", base_url="http://a:8265", api_key="k")
        self.db.upsert_worker("s1", enabled=False)
        row = self.db.list_workers()[0]
        self.assertEqual(row["base_url"], "http://a:8265")
        self.assertEqual(row["api_key"], "k")
        self.assertEqual(row["enabled"], 0)

    def test_list_is_ordered_by_name(self):
        for name in ("zulu", "alpha", "mike"):
            self.db.upsert_worker(name)
        self.assertEqual([r["name"] for r in self.db.list_workers()],
                         ["alpha", "mike", "zulu"])

    def test_enabled_only_filters(self):
        self.db.upsert_worker("on")
        self.db.upsert_worker("off", enabled=False)
        self.assertEqual(
            [r["name"] for r in self.db.list_workers(enabled_only=True)],
            ["on"])

    def test_forget_reports_whether_a_row_went(self):
        self.db.upsert_worker("s1")
        self.assertTrue(self.db.forget_worker("s1"))
        self.assertFalse(self.db.forget_worker("s1"))

    def test_touch_creates_an_unknown_worker_with_no_base_url(self):
        """A stack that starts claiming before the operator registers it must
        become VISIBLE -- otherwise the fleet view cannot show the thing an
        operator most needs to see, a worker they did not expect. It must not
        become REACHABLE: base_url stays empty until a human sets it (D6)."""
        self.db.touch_worker("surprise")
        row = self.db.list_workers()[0]
        self.assertEqual(row["name"], "surprise")
        self.assertEqual(row["base_url"], "")
        self.assertEqual(row["enabled"], 1)

    def test_touch_never_overwrites_an_operator_set_base_url(self):
        """The D6 boundary. touch_worker runs from the claim path, which is
        driven by a worker's own assertion of its name."""
        self.db.upsert_worker("s1", base_url="http://trusted:8265", api_key="k")
        self.db.touch_worker("s1")
        row = self.db.list_workers()[0]
        self.assertEqual(row["base_url"], "http://trusted:8265")
        self.assertEqual(row["api_key"], "k")

    def test_touch_advances_last_seen_but_not_first_seen(self):
        self.db.touch_worker("s1")
        first = self.db.list_workers()[0]
        with self.db._tx() as conn:
            conn.execute(
                "UPDATE download_workers SET last_seen = '2000-01-01' "
                "WHERE name = 's1'")
        self.db.touch_worker("s1")
        second = self.db.list_workers()[0]
        self.assertEqual(second["first_seen"], first["first_seen"])
        self.assertGreater(second["last_seen"], "2000-01-01")


try:
    from starlette.testclient import TestClient
    _HAS_TESTCLIENT = True
except ImportError:                                   # pragma: no cover
    _HAS_TESTCLIENT = False


@unittest.skipUnless(_HAS_TESTCLIENT, "httpx/TestClient not installed")
class LastSeenStampingTest(_DBFixture):
    def setUp(self):
        super().setUp()
        import main
        self._main = main
        self._saved_db = main.db
        main.db = self.db
        self.client = TestClient(main.app)

    def tearDown(self):
        self._main.db = self._saved_db
        super().tearDown()

    def test_claiming_registers_and_stamps_the_worker(self):
        self.client.post("/wanted/claim", json={"worker": "s1", "limit": 1})
        names = [r["name"] for r in self.db.list_workers()]
        self.assertEqual(names, ["s1"])

    def test_renew_and_release_also_stamp(self):
        """A worker with a long-running album claims once and then only
        renews. If renew did not stamp, the fleet view would show it as last
        seen hours ago -- and worker-down alerting would fire on a stack that
        is working perfectly."""
        self.client.post("/wanted/claim/renew",
                         json={"worker": "s2", "album_ids": []})
        self.client.post("/wanted/claim/release",
                         json={"worker": "s3", "album_ids": []})
        names = sorted(r["name"] for r in self.db.list_workers())
        self.assertEqual(names, ["s2", "s3"])

    def test_a_claim_never_sets_base_url(self):
        """Design D6: identity is asserted, not authenticated. A worker that
        could write base_url could point Seekr's run/pause/log-stream calls at
        a host of its choosing."""
        self.client.post("/wanted/claim", json={"worker": "s1", "limit": 1})
        self.assertEqual(self.db.list_workers()[0]["base_url"], "")
