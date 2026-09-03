"""Stack self-registration: schema, collision rule, validators. Design D7-D10, D16."""
import sqlite3
import tempfile
import unittest
from pathlib import Path

import db as db_module
import fleet
import migrations


class _DBFixture(unittest.TestCase):
    """A real file-backed Database, as tests/test_fleet.py does it.

    NOT ":memory:" -- Database caches one sqlite3 connection per THREAD, so an
    in-memory path gives each thread its own empty database and any test that
    crosses a thread boundary silently sees nothing.
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db = db_module.Database(str(Path(self._tmp.name) / "test.db"))
        self.db.init()

    def tearDown(self):
        self.db.close()
        self._tmp.cleanup()

    def row(self, name="stack1"):
        return [r for r in self.db.list_workers() if r["name"] == name][0]


class TestM039(unittest.TestCase):
    def _migrated(self):
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        migrations.run(conn)
        return conn

    def _cols(self, conn):
        return {r["name"]: r for r in
                conn.execute("PRAGMA table_info(download_workers)").fetchall()}

    def test_m039_adds_four_columns(self):
        cols = self._cols(self._migrated())
        for name in ("instance_id", "departed_at", "host_key", "last_checkin"):
            self.assertIn(name, cols, f"m039 must add {name}")

    def test_instance_id_and_host_key_default_to_empty_string(self):
        # '' is ADOPTABLE. An operator row registered before this feature must
        # be claimable by the first check-in presenting its name, or the
        # production stack loses its first_seen and its alert history.
        cols = self._cols(self._migrated())
        for name in ("instance_id", "host_key"):
            self.assertEqual(cols[name]["notnull"], 1, f"{name} must be NOT NULL")
            self.assertEqual(cols[name]["dflt_value"], "''",
                             f"{name} must default to the empty string")

    def test_departed_at_and_last_checkin_are_nullable(self):
        # NULL departed_at means PRESENT. NULL last_checkin means never checked
        # in -- which is NOT evidence of silence, so the expiry sweep skips it.
        cols = self._cols(self._migrated())
        for name in ("departed_at", "last_checkin"):
            self.assertEqual(cols[name]["notnull"], 0, f"{name} must be nullable")

    def test_an_existing_operator_row_survives_with_an_empty_instance_id(self):
        # The adoption path, asserted against a row that existed BEFORE m039.
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        migrations.run(conn)
        conn.execute(
            "INSERT INTO download_workers (name, base_url, api_key, enabled,"
            " first_seen, last_seen) VALUES ('stack1', 'http://h:8265', 'k', 1,"
            " '2026-01-01T00:00:00+00:00', '2026-01-01T00:00:00+00:00')")
        row = conn.execute(
            "SELECT * FROM download_workers WHERE name = 'stack1'").fetchone()
        self.assertEqual(row["instance_id"], "")
        self.assertIsNone(row["departed_at"])
        self.assertIsNone(row["last_checkin"])


class TestCheckinWorker(_DBFixture):
    def test_a_first_checkin_creates_the_row(self):
        outcome = self.db.checkin_worker(
            "stack1", instance_id="uuid-a", base_url="http://100.64.10.12:8265",
            api_key="soularr-key", host_key="ssh-ed25519 255 SHA256:AAA")
        self.assertEqual(outcome, "created")
        row = self.row()
        self.assertEqual(row["instance_id"], "uuid-a")
        self.assertEqual(row["base_url"], "http://100.64.10.12:8265")
        self.assertEqual(row["host_key"], "ssh-ed25519 255 SHA256:AAA")
        self.assertIsNone(row["departed_at"])
        self.assertIsNotNone(row["last_checkin"])

    def test_an_operator_row_is_adopted_and_keeps_its_first_seen(self):
        # THE MIGRATION'S WHOLE NO-OP CLAIM. The production stack was
        # registered by curl before this feature existed; its row has an empty
        # instance_id and must be claimable without losing its history.
        self.db.upsert_worker("stack1", base_url="http://old:8265",
                              api_key="k", enabled=True)
        first_seen = self.row()["first_seen"]
        outcome = self.db.checkin_worker(
            "stack1", instance_id="uuid-a", base_url="http://100.64.10.12:8265",
            api_key="new-key", host_key="ssh-ed25519 255 SHA256:AAA")
        self.assertEqual(outcome, "adopted")
        row = self.row()
        self.assertEqual(row["instance_id"], "uuid-a")
        self.assertEqual(row["base_url"], "http://100.64.10.12:8265")
        self.assertEqual(row["first_seen"], first_seen)

    def test_the_same_instance_may_move_its_address(self):
        # An address change SELF-HEALS. This is why the instance id exists at
        # all: without it, same-name-different-base_url is ambiguous between a
        # squatter and a stack whose tailnet address moved.
        self.db.checkin_worker("stack1", instance_id="uuid-a",
                               base_url="http://100.64.10.12:8265",
                               api_key="k", host_key="hk")
        outcome = self.db.checkin_worker("stack1", instance_id="uuid-a",
                                         base_url="http://100.64.0.99:8265",
                                         api_key="k", host_key="hk")
        self.assertEqual(outcome, "updated")
        self.assertEqual(self.row()["base_url"], "http://100.64.0.99:8265")

    def test_a_different_instance_is_refused(self):
        self.db.checkin_worker("stack1", instance_id="uuid-a",
                               base_url="http://100.64.10.12:8265",
                               api_key="k", host_key="hk")
        with self.assertRaises(db_module.WorkerIdentityConflict) as caught:
            self.db.checkin_worker("stack1", instance_id="uuid-b",
                                   base_url="http://100.64.10.13:8265",
                                   api_key="k2", host_key="hk2")
        self.assertEqual(caught.exception.held_by, "uuid-a")
        self.assertEqual(caught.exception.presented, "uuid-b")
        # AND IT CHANGED NOTHING. A refused check-in that had already written
        # base_url would be the exact lateral-movement path D10 exists to close.
        self.assertEqual(self.row()["base_url"], "http://100.64.10.12:8265")

    def test_a_checkin_never_writes_enabled(self):
        # The operator's switch. A stack re-enabling itself defeats it.
        self.db.upsert_worker("stack1", base_url="http://old:8265",
                              api_key="k", enabled=False)
        self.db.checkin_worker("stack1", instance_id="uuid-a",
                               base_url="http://100.64.10.12:8265",
                               api_key="k", host_key="hk")
        self.assertEqual(self.row()["enabled"], 0)

    def test_a_checkin_never_writes_last_seen(self):
        # last_seen means LAST TOOK WORK. A periodic check-in stamping it would
        # keep a daemon that had stopped claiming looking alive, and disable
        # worker-down alerting for the whole fleet.
        self.db.upsert_worker("stack1", base_url="http://old:8265", api_key="k")
        before = self.row()["last_seen"]
        self.db.checkin_worker("stack1", instance_id="uuid-a",
                               base_url="http://100.64.10.12:8265",
                               api_key="k", host_key="hk")
        self.assertEqual(self.row()["last_seen"], before)


class TestCheckoutWorker(_DBFixture):
    def setUp(self):
        super().setUp()
        self.db.checkin_worker("stack1", instance_id="uuid-a",
                               base_url="http://100.64.10.12:8265",
                               api_key="k", host_key="hk")

    def test_a_checkout_stamps_departed_at(self):
        self.assertEqual(
            self.db.checkout_worker("stack1", instance_id="uuid-a"),
            "departed")
        self.assertIsNotNone(self.row()["departed_at"])

    def test_a_repeat_checkout_keeps_the_ORIGINAL_stamp(self):
        # departed_at must answer "when did this stack leave", not "when did it
        # last say so". A restart loop would otherwise walk the stamp forward.
        self.db.checkout_worker("stack1", instance_id="uuid-a")
        first = self.row()["departed_at"]
        self.assertEqual(
            self.db.checkout_worker("stack1", instance_id="uuid-a"), "already")
        self.assertEqual(self.row()["departed_at"], first)

    def test_a_checkout_writes_nothing_else(self):
        before = dict(self.row())
        self.db.checkout_worker("stack1", instance_id="uuid-a")
        after = self.row()
        for field in ("enabled", "base_url", "api_key", "last_seen",
                      "first_seen", "host_key", "last_checkin"):
            self.assertEqual(after[field], before[field],
                             f"a check-out must not write {field}")

    def test_another_instance_may_not_retire_this_row(self):
        # Otherwise any stack could retire any other stack's row, which is the
        # D10 problem in a new place.
        with self.assertRaises(db_module.WorkerIdentityConflict):
            self.db.checkout_worker("stack1", instance_id="uuid-b")
        self.assertIsNone(self.row()["departed_at"])

    def test_checking_out_an_absent_row_raises_keyerror(self):
        with self.assertRaises(KeyError):
            self.db.checkout_worker("nosuch", instance_id="uuid-a")

    def test_a_later_checkin_clears_the_departure(self):
        # A stack that comes back is present again by the act of registering.
        self.db.checkout_worker("stack1", instance_id="uuid-a")
        self.db.checkin_worker("stack1", instance_id="uuid-a",
                               base_url="http://100.64.10.12:8265",
                               api_key="k", host_key="hk")
        self.assertIsNone(self.row()["departed_at"])

    def test_an_operator_PUT_clears_the_departure(self):
        # D18. The manual override: the recovery for a host retired as
        # 'unconfirmed' is to start the stack, and the case that produced that
        # retirement is a host that would not answer. This is the way back in
        # from Seekr's side.
        self.db.checkout_worker("stack1", instance_id="uuid-a")
        self.db.upsert_worker("stack1", base_url="http://100.64.10.12:8265")
        self.assertIsNone(self.row()["departed_at"])


class TestBaseUrlBound(unittest.TestCase):
    def test_a_tailnet_address_is_accepted(self):
        self.assertEqual(
            fleet.validate_checkin_base_url("http://100.64.10.12:8265"),
            "http://100.64.10.12:8265")

    def test_https_is_accepted(self):
        # Deviation from spec 5.2, recorded. No reason to refuse TLS on a
        # tailnet address.
        fleet.validate_checkin_base_url("https://100.64.10.12:8265")

    def test_the_whole_tailnet_range_is_accepted(self):
        # 100.64.0.0/10 -- the boundaries matter, and an off-by-one here
        # rejects real stacks at registration time.
        for host in ("100.64.0.1", "100.127.255.254", "100.100.100.100"):
            fleet.validate_checkin_base_url(f"http://{host}:8265")

    def test_a_public_address_is_rejected(self):
        for host in ("8.8.8.8", "203.0.113.5", "100.63.255.255",
                     "100.128.0.1"):
            with self.assertRaises(fleet.BaseUrlRejected,
                                   msg=f"{host} must be rejected"):
                fleet.validate_checkin_base_url(f"http://{host}:8265")

    def test_a_hostname_is_rejected_without_an_allowlist(self):
        # A name resolves to whatever DNS says at USE time, which is not a
        # bound at all. Named hosts must be opted into explicitly.
        with self.assertRaises(fleet.BaseUrlRejected):
            fleet.validate_checkin_base_url("http://stack2.example:8265")

    def test_an_allowlisted_hostname_is_accepted(self):
        fleet.validate_checkin_base_url("http://stack2.internal:8265",
                                        allowlist=("stack2.internal",))

    def test_an_allowlisted_cidr_is_accepted(self):
        fleet.validate_checkin_base_url("http://10.1.2.3:8265",
                                        allowlist=("10.0.0.0/8",))

    def test_a_non_http_scheme_is_rejected(self):
        for url in ("ftp://100.64.10.12:8265", "file:///etc/passwd",
                    "100.64.10.12:8265", ""):
            with self.assertRaises(fleet.BaseUrlRejected,
                                   msg=f"{url!r} must be rejected"):
                fleet.validate_checkin_base_url(url)


class TestHostKeyShape(unittest.TestCase):
    def test_a_winscp_fingerprint_is_accepted(self):
        value = "ssh-ed25519 255 SHA256:oHY3yJo7fj/FnOoFgmyWpB9onEk0K6szFAhFm5srdZI"
        self.assertEqual(fleet.validate_host_key(value), value)

    def test_rsa_and_ecdsa_shapes_are_accepted(self):
        fleet.validate_host_key(
            "ssh-rsa 2048 SHA256:oHY3yJo7fj/FnOoFgmyWpB9onEk0K6szFAhFm5srdZI")
        fleet.validate_host_key(
            "ecdsa-sha2-nistp256 256 SHA256:oHY3yJo7fj/FnOoFgmyWpB9onEk0K6szFAhFm5srdZI")

    def test_an_empty_host_key_is_rejected(self):
        for value in ("", "   ", None):
            with self.assertRaises(fleet.HostKeyRejected):
                fleet.validate_host_key(value)

    def test_a_malformed_host_key_is_rejected(self):
        # The failure this exists to move EARLIER. Each of these would be
        # accepted, stored, served to PN, and fail every gather as a WinSCP
        # host-key mismatch on a machine the operator is not looking at.
        for value in ("SHA256:abc",                       # no type or bits
                      "ssh-ed25519 SHA256:abc",           # no bit count
                      "ssh-ed25519 255 MD5:ab:cd:ef",     # not SHA256
                      "ssh-ed25519 255 abcdef"):          # no digest prefix
            with self.assertRaises(fleet.HostKeyRejected,
                                   msg=f"{value!r} must be rejected"):
                fleet.validate_host_key(value)


if __name__ == "__main__":
    unittest.main()
