"""Stack self-registration: schema, collision rule, validators. Design D7-D10, D16."""
import sqlite3
import tempfile
import unittest
from pathlib import Path

import db as db_module
import fleet
import migrations
from datetime import datetime, timezone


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


class TestBaseUrlParserDifferential(unittest.TestCase):
    """The host the bound CHECKS must be the host downloader.py CONNECTS to.

    urlsplit read 'http://evil.example\\@100.64.0.9:8265' as 100.64.0.9 and
    accepted it; requests/urllib3 read the backslash as '/' and connected to
    evil.example, carrying the row's api_key on the queue and command paths.
    """

    def test_backslash_userinfo_trick_is_rejected(self):
        for url in ("http://evil.example\\@100.64.0.9:8265",
                    "http://evil.example\\@100.64.0.9:8265/"):
            with self.assertRaises(fleet.BaseUrlRejected, msg=url):
                fleet.validate_checkin_base_url(url)

    def test_the_rejected_url_really_would_have_reached_another_host(self):
        # Pins the premise, so this test class cannot quietly go stale if a
        # future urllib3 stops treating '\\' as '/'.
        import requests
        from urllib3.util import parse_url
        prepared = requests.Request(
            "GET", "http://evil.example\\@100.64.0.9:8265/api/queue",
        ).prepare().url
        self.assertEqual(parse_url(prepared).host, "evil.example")

    def test_userinfo_whitespace_and_control_characters_are_rejected(self):
        for url in ("http://user@100.64.0.9:8265",
                    "http://user:pw@100.64.0.9:8265",
                    "http://100.64.0.9:8265/a b",
                    "http://100.64.0.9:8265/\x01"):
            with self.assertRaises(fleet.BaseUrlRejected, msg=repr(url)):
                fleet.validate_checkin_base_url(url)

    def test_an_ordinary_path_is_still_accepted(self):
        self.assertEqual(
            fleet.validate_checkin_base_url("http://100.64.0.9:8265/soularr"),
            "http://100.64.0.9:8265/soularr")


class TestAllowlistIsCaseInsensitive(unittest.TestCase):
    """RFC 4343: hostnames do not have a case.

    urlsplit().hostname lower-cases the host it returns, so an allowlist entry
    written with a capital never matched -- and the rejection then told the
    operator to add a name they had just added. An error message that asks for
    something already done sends people looking for a fault that is not there.
    """

    def test_an_allowlist_entry_with_capitals_matches(self):
        self.assertEqual(
            fleet.validate_checkin_base_url("http://PN-Box.local:8265",
                                            allowlist=["PN-Box.local"]),
            "http://PN-Box.local:8265")

    def test_a_lower_case_entry_still_matches_a_mixed_case_url(self):
        fleet.validate_checkin_base_url("http://PN-Box.local:8265",
                                        allowlist=["pn-box.local"])

    def test_a_name_that_is_genuinely_absent_is_still_refused(self):
        # The fold must not turn the allowlist into a pass-through.
        with self.assertRaises(fleet.BaseUrlRejected):
            fleet.validate_checkin_base_url("http://other.local:8265",
                                            allowlist=["PN-Box.local"])

    def test_a_CIDR_entry_is_unaffected_by_the_fold(self):
        fleet.validate_checkin_base_url("http://10.1.2.3:8265",
                                        allowlist=["10.0.0.0/8"])


class TestHostKeyShape(unittest.TestCase):
    def test_what_scan_hostkey_actually_prints_is_accepted(self):
        # THE REGRESSION. WinSCP's Session.ScanFingerprint(opts, 'SHA-256') --
        # which pn-pipeline.ps1 scan-hostkey calls, and which is the only
        # supported way to obtain this value -- emits NO 'SHA256:' marker.
        # Requiring one rejected every real fingerprint while the error message
        # told the operator to paste that very output unchanged. Both strings
        # below are from real hosts, refused in production on 2026-09-04.
        for value in (
            "ssh-ed25519 255 vxYmDj9UbSCIhia/Ir3A+w8dna5CLy+B/nrgavFv5Jk",
            "ssh-ed25519 255 xznkBvhLyckxb7Izz7bNJlkDSG5M4GZOq62wbk2kObA",
        ):
            self.assertEqual(fleet.validate_host_key(value), value)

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
                      "ssh-ed25519 255 MD5:ab:cd:ef",     # an MD5 digest
                      "ssh-ed25519 255 ab:cd:ef:01:23",   # bare MD5, colons
                      "ssh-ed25519 255 abcdef",           # digest far too short
                      # `ssh-keygen -lf` output: the bit count sits where the
                      # keytype belongs, and it says 256 for a key WinSCP calls
                      # 255. Structurally wrong with or without the marker,
                      # which is why making 'SHA256:' optional does not let it
                      # through.
                      "256 SHA256:vxYmDj9UbSCIhia/Ir3A+w8dna5CLy+B/nrgavFv5Jk "
                      "root@nl3 (ED25519)",
                      # The .psd1 assignment pasted whole into config.ini.
                      "'ssh-ed25519 255 vxYmDj9UbSCIhia/Ir3A+w8dna5CLy+B/nrgavFv5Jk'"):
            with self.assertRaises(fleet.HostKeyRejected,
                                   msg=f"{value!r} must be rejected"):
                fleet.validate_host_key(value)

    def test_a_quoted_value_says_so_rather_than_only_wrong_shape(self):
        # The generic message sends an operator to re-scan a fingerprint that
        # was correct all along; only the quotes were wrong.
        with self.assertRaises(fleet.HostKeyRejected) as caught:
            fleet.validate_host_key(
                "'ssh-ed25519 255 vxYmDj9UbSCIhia/Ir3A+w8dna5CLy+B/nrgavFv5Jk'")
        self.assertIn("QUOTES", str(caught.exception))


try:
    from starlette.testclient import TestClient
    _HAS_TESTCLIENT = True
except ImportError:                                   # pragma: no cover
    _HAS_TESTCLIENT = False

_GOOD_KEY = "ssh-ed25519 255 SHA256:oHY3yJo7fj/FnOoFgmyWpB9onEk0K6szFAhFm5srdZI"


_KEY = "testkey"
_HEADERS = {"X-API-Key": _KEY}


@unittest.skipUnless(_HAS_TESTCLIENT, "httpx/TestClient not installed")
class _APIFixture(_DBFixture):
    """The TestClient pattern from tests/test_fleet.py's registry API tests.

    SEEKR_API_KEY must be set: /downloader is in webauth's
    _PROTECTED_API_PREFIXES, so an unauthenticated call is 403'd before it
    ever reaches a route -- which reads as "the endpoint does not exist".
    """

    def setUp(self):
        super().setUp()
        import main
        self._main = main
        self._saved = (main.db, main.SEEKR_API_KEY)
        main.db = self.db
        main.SEEKR_API_KEY = _KEY
        self.client = TestClient(main.app)

    def tearDown(self):
        self._main.db, self._main.SEEKR_API_KEY = self._saved
        super().tearDown()

    def checkin(self, name, instance_id, *, base_url=None,
                host_key=_GOOD_KEY, api_key="soularr-key", headers=_HEADERS):
        return self.client.post(
            f"/downloader/workers/{name}/checkin", headers=headers,
            json={"instance_id": instance_id,
                  "base_url": base_url or "http://100.64.10.12:8265",
                  "api_key": api_key, "host_key": host_key})

    def checkout(self, name, instance_id, headers=_HEADERS):
        return self.client.post(f"/downloader/workers/{name}/checkout",
                                headers=headers,
                                json={"instance_id": instance_id})


class TestCheckinEndpoint(_APIFixture):
    def test_neither_endpoint_is_open_to_an_anonymous_caller(self):
        # The registry holds every stack's api_key and drives their
        # run/pause/import. Self-registration relaxes WHO may write a row --
        # it does not relax the machine-API boundary around the whole prefix.
        self.assertEqual(self.checkin("stack1", "uuid-a",
                                      headers={}).status_code, 403)
        self.assertEqual(self.checkout("stack1", headers={},
                                       instance_id="uuid-a").status_code, 403)

    def test_a_first_checkin_returns_200_and_creates_the_row(self):
        r = self.checkin("stack1", "uuid-a")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["outcome"], "created")
        self.assertEqual(self.row()["base_url"], "http://100.64.10.12:8265")

    def test_a_colliding_checkin_returns_409_naming_the_fix(self):
        self.checkin("stack1", "uuid-a")
        r = self.checkin("stack1", "uuid-b", base_url="http://100.64.10.13:8265")
        self.assertEqual(r.status_code, 409)
        detail = r.json()["detail"]
        # THE MESSAGE IS THE WHOLE OPERATOR SURFACE. The refused stack exits,
        # so it is invisible on the panel; this text and the container log are
        # all there is.
        self.assertIn("stack1", detail)
        self.assertIn("worker_name", detail)

    def test_an_out_of_range_base_url_returns_422(self):
        r = self.checkin("stack1", "uuid-a", base_url="http://8.8.8.8:8265")
        self.assertEqual(r.status_code, 422)
        self.assertIn("advertise_url", r.json()["detail"])

    def test_a_malformed_host_key_returns_422(self):
        r = self.checkin("stack1", "uuid-a", host_key="nonsense")
        self.assertEqual(r.status_code, 422)
        self.assertIn("scan-hostkey", r.json()["detail"])

    def test_a_blank_instance_id_returns_422(self):
        # '' is the ADOPTABLE sentinel in the stored column. A stack presenting
        # it would adopt any row it named -- the collision rule inverted.
        r = self.checkin("stack1", "  ")
        self.assertEqual(r.status_code, 422)

    def test_a_checkin_against_a_disabled_row_succeeds_and_stays_disabled(self):
        # A disabled stack that restarts must NOT exit: `enabled` is the
        # operator's switch, and a 4xx here would crash-loop a stack the
        # operator deliberately parked.
        self.db.upsert_worker("stack1", base_url="http://old:8265",
                              api_key="k", enabled=False)
        r = self.checkin("stack1", "uuid-a")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(self.row()["enabled"], 0)


class TestCheckoutEndpoint(_APIFixture):
    def test_a_checkout_returns_200_and_departs_the_row(self):
        self.checkin("stack1", "uuid-a")
        r = self.checkout("stack1", "uuid-a")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["outcome"], "departed")
        self.assertIsNotNone(self.row()["departed_at"])

    def test_a_repeat_checkout_returns_200_already(self):
        self.checkin("stack1", "uuid-a")
        self.checkout("stack1", "uuid-a")
        r = self.checkout("stack1", "uuid-a")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["outcome"], "already")

    def test_another_instance_checking_out_returns_409(self):
        self.checkin("stack1", "uuid-a")
        r = self.checkout("stack1", "uuid-b")
        self.assertEqual(r.status_code, 409)
        self.assertIsNone(self.row()["departed_at"])

    def test_checking_out_an_unknown_worker_returns_404(self):
        r = self.checkout("ghost", "uuid-a")
        self.assertEqual(r.status_code, 404)


class _FakeSettings:
    """Stands in for settings_catalog: only resolve_effective is used."""

    def __init__(self, **values):
        self._values = values

    def resolve_effective(self, db, key):
        return self._values.get(key)


class TestDepartedConsumers(_DBFixture):
    """departed_at's three consumers, which deliberately DISAGREE."""

    def setUp(self):
        super().setUp()
        self.catalog = _FakeSettings()
        for name, ip in (("stack1", "12"), ("stack2", "13")):
            self.db.checkin_worker(name, instance_id=f"uuid-{name}",
                                   base_url=f"http://100.64.0.{ip}:8265",
                                   api_key="k", host_key=_GOOD_KEY)

    def test_resolve_workers_excludes_a_departed_worker(self):
        # It is gone. Polling it produces a permanently-unreachable row and
        # control buttons that cannot work.
        self.db.checkout_worker("stack2", instance_id="uuid-stack2")
        names = [w.name for w in fleet.resolve_workers(self.db, self.catalog)]
        self.assertEqual(names, ["stack1"])

    def test_stale_workers_never_reports_a_departed_worker(self):
        # A stack that announced it was leaving and then stopped taking work
        # has done nothing wrong. Alerting on an intended state is how the
        # alert that matters stops being read.
        self.db.checkout_worker("stack2", instance_id="uuid-stack2")
        # A pinned future `now`, not max_silence_seconds=0 against the wall
        # clock: silence must be strictly greater than the limit, and a clock
        # that has not ticked since the check-in (15.6 ms on Windows' 3.12)
        # measures zero -- stack1 then reads as present and the test fails.
        stale = fleet.stale_workers(
            self.db, now=datetime(2030, 1, 1, tzinfo=timezone.utc))
        self.assertNotIn("stack2", [w["name"] for w in stale])
        # ...and the present one IS still reported, or this test would pass
        # just as well against a stale_workers that reported nothing at all.
        self.assertIn("stack1", [w["name"] for w in stale])

    def test_the_panel_still_shows_a_departed_worker(self):
        # A row that silently vanishes is worse than one that says what
        # happened -- the rule that already keeps empty-base_url rows visible.
        import web
        self.db.checkout_worker("stack2", instance_id="uuid-stack2")
        rows = {r["name"]: r for r in _fleet_rows(web, self.db)}
        self.assertIn("stack2", rows)
        self.assertIsNotNone(rows["stack2"]["departed_at"])
        self.assertIsNone(rows["stack1"]["departed_at"])

    def test_a_departed_worker_returning_rejoins_the_fan_out(self):
        self.db.checkout_worker("stack2", instance_id="uuid-stack2")
        self.db.checkin_worker("stack2", instance_id="uuid-stack2",
                               base_url="http://100.64.10.13:8265",
                               api_key="k", host_key=_GOOD_KEY)
        names = [w.name for w in fleet.resolve_workers(self.db, self.catalog)]
        self.assertIn("stack2", names)

    def test_the_last_departure_does_not_fall_back_to_SOULARR_URL(self):
        # THE TRAP IN THIS TASK. resolve_workers falls back to the single
        # SOULARR_URL pair when NO row qualifies -- correct for a deployment
        # that never touched the registry, and catastrophic here: taking the
        # last stack down would silently re-point the whole fan-out at
        # whatever SOULARR_URL happens to hold. A fleet that has DEPARTED is
        # an EMPTY fleet, not an unconfigured one.
        catalog = _FakeSettings(SOULARR_URL="http://legacy:8265",
                                SOULARR_API_KEY="k")
        for name in ("stack1", "stack2"):
            self.db.checkout_worker(name, instance_id=f"uuid-{name}")
        self.assertEqual(fleet.resolve_workers(self.db, catalog), [])

    def test_an_EMPTY_registry_still_falls_back(self):
        # The back-compat contract this must not break: a deployment that
        # never touched the registry behaves exactly as it did before phase 2.
        empty = db_module.Database(str(Path(self._tmp.name) / "empty.db"))
        empty.init()
        try:
            catalog = _FakeSettings(SOULARR_URL="http://legacy:8265",
                                    SOULARR_API_KEY="k")
            self.assertEqual(
                [w.name for w in fleet.resolve_workers(empty, catalog)],
                ["default"])
        finally:
            empty.close()


def _fleet_rows(web, db):
    """_fleet_worker_rows with an empty live-status result."""
    return web._fleet_worker_rows(db, {"workers": {}})


class TestDepartureAndAlertState(_DBFixture):
    """A departure must not be announced as a RECOVERY.

    The interaction that produces it is not obvious, and it only exists once
    stale_workers starts skipping departed rows:

      1. a stack goes silent  -> alerted "stopped taking work", state = "down"
      2. it departs (check-out, or D16's expiry)
      3. next sweep: the row is STILL in list_workers(enabled_only=True),
         which does not filter departed -- but stale_workers now skips it,
         so `name not in stale`
      4. `was == "down"` and the name is not stale, which is exactly the
         RECOVERY condition

    So the operator is told "X is claiming again" about a stack that has
    departed and is claiming nothing at all. Worse than noise: it is a
    positive statement that the fleet is healthy when a stack has left it.
    """

    def setUp(self):
        super().setUp()
        self.catalog = _FakeSettings(SEEKR_ALERT_ON_WORKER_DOWN="1",
                                     SEEKR_NTFY_URL="http://ntfy.test/t",
                                     SEEKR_EXPIRE_STALE_CHECKINS="")
        self.sent = []

        def _notifier(db, catalog, title, message, **kw):
            self.sent.append({"title": title, "message": message})
            return True

        self.notifier = _notifier
        self.db.checkin_worker("stack1", instance_id="uuid-a",
                               base_url="http://100.64.10.12:8265",
                               api_key="k", host_key=_GOOD_KEY)

    def _sweep(self, now):
        return fleet.alert_sweep(self.db, self.catalog,
                                 notifier=self.notifier, now=now)

    def test_a_departed_stack_never_announces_a_RECOVERY(self):
        # Drive it through the real transition rather than seeding the alert
        # state by hand: a test that writes "down" directly would still pass
        # if the down-alert stopped firing, and would then be asserting
        # nothing about the sequence that actually occurs.
        far = datetime(2030, 1, 1, tzinfo=timezone.utc)
        self._sweep(far)
        self.assertEqual([s["title"] for s in self.sent],
                         ["Download stack stopped taking work"])

        self.db.checkout_worker("stack1", instance_id="uuid-a")
        self.sent.clear()
        self._sweep(far)
        self.assertEqual(
            self.sent, [],
            "a departed stack must say nothing -- it did not recover, it left")

    def test_a_stack_that_REALLY_recovers_still_announces_it(self):
        # The guard must not be a blanket "never alert about this row again":
        # a stack that departs, comes back and starts claiming HAS recovered,
        # and suppressing that would leave the alert state stuck at "down"
        # for the life of the deployment.
        far = datetime(2030, 1, 1, tzinfo=timezone.utc)
        self._sweep(far)
        self.sent.clear()
        self.db.checkout_worker("stack1", instance_id="uuid-a")
        self._sweep(far)
        self.db.checkin_worker("stack1", instance_id="uuid-a",
                               base_url="http://100.64.10.12:8265",
                               api_key="k", host_key=_GOOD_KEY)
        self.db.touch_worker("stack1")          # it is claiming again
        self._sweep(datetime.now(timezone.utc))
        self.assertEqual([s["title"] for s in self.sent],
                         ["Download stack is taking work again"])


class TestCheckinExpiry(_DBFixture):
    """D16. Nothing expired a registry row before this."""

    def test_a_stack_that_stopped_checking_in_is_departed(self):
        self.db.checkin_worker("stack1", instance_id="uuid-a",
                               base_url="http://100.64.10.12:8265",
                               api_key="k", host_key=_GOOD_KEY,
                               now="2026-01-01T00:00:00+00:00")
        departed = fleet.expire_stale_checkins(
            self.db, now=datetime(2026, 1, 1, 1, 0, tzinfo=timezone.utc))
        self.assertEqual(departed, ["stack1"])
        self.assertIsNotNone(self.row("stack1")["departed_at"])

    def test_a_stack_still_checking_in_is_left_alone(self):
        self.db.checkin_worker("stack1", instance_id="uuid-a",
                               base_url="http://100.64.10.12:8265",
                               api_key="k", host_key=_GOOD_KEY,
                               now="2026-01-01T00:00:00+00:00")
        departed = fleet.expire_stale_checkins(
            self.db, now=datetime(2026, 1, 1, 0, 5, tzinfo=timezone.utc))
        self.assertEqual(departed, [])
        self.assertIsNone(self.row("stack1")["departed_at"])

    def test_a_row_that_has_NEVER_checked_in_is_never_departed(self):
        # THE DEPLOY-DAY GUARD. An operator row, or one touch_worker left, has
        # a NULL last_checkin -- and an absence of history is not evidence of
        # silence. Without this, the first sweep after deploy departs every
        # pre-existing row and empties the fan-out.
        self.db.upsert_worker("legacy", base_url="http://100.64.0.9:8265",
                              api_key="k")
        departed = fleet.expire_stale_checkins(
            self.db, now=datetime(2030, 1, 1, tzinfo=timezone.utc))
        self.assertEqual(departed, [])
        self.assertIsNone(self.row("legacy")["departed_at"])

    def test_an_already_departed_row_keeps_its_original_stamp(self):
        self.db.checkin_worker("stack1", instance_id="uuid-a",
                               base_url="http://100.64.10.12:8265",
                               api_key="k", host_key=_GOOD_KEY,
                               now="2026-01-01T00:00:00+00:00")
        self.db.checkout_worker("stack1", instance_id="uuid-a",
                                now="2026-01-01T00:10:00+00:00")
        fleet.expire_stale_checkins(
            self.db, now=datetime(2026, 1, 1, 5, 0, tzinfo=timezone.utc))
        self.assertEqual(self.row("stack1")["departed_at"],
                         "2026-01-01T00:10:00+00:00")

    def test_an_expired_stack_rejoins_on_its_next_checkin(self):
        # An expiry is a DEPARTURE, not a deletion. The stack comes back by
        # registering, with no operator step.
        self.db.checkin_worker("stack1", instance_id="uuid-a",
                               base_url="http://100.64.10.12:8265",
                               api_key="k", host_key=_GOOD_KEY,
                               now="2026-01-01T00:00:00+00:00")
        fleet.expire_stale_checkins(
            self.db, now=datetime(2026, 1, 1, 1, 0, tzinfo=timezone.utc))
        self.db.checkin_worker("stack1", instance_id="uuid-a",
                               base_url="http://100.64.10.12:8265",
                               api_key="k", host_key=_GOOD_KEY)
        self.assertIsNone(self.row("stack1")["departed_at"])

    def test_the_stamp_is_the_last_checkin_not_the_cutoff(self):
        # departed_at must answer "when do we last KNOW it was here", and the
        # last check-in is the only moment we actually observed. Stamping the
        # cutoff instead asserts a departure time nobody saw, and -- worse --
        # its meaning silently shifts if WORKER_CHECKIN_EXPIRY_SECONDS is
        # retuned, so identical rows would mean different things across a
        # config change.
        self.db.checkin_worker("stack1", instance_id="uuid-a",
                               base_url="http://100.64.10.12:8265",
                               api_key="k", host_key=_GOOD_KEY,
                               now="2026-01-01T00:00:00+00:00")
        fleet.expire_stale_checkins(
            self.db, now=datetime(2026, 1, 1, 4, 0, tzinfo=timezone.utc))
        self.assertEqual(self.row("stack1")["departed_at"],
                         "2026-01-01T00:00:00+00:00")

    def test_the_expiry_window_is_much_longer_than_the_reassert_interval(self):
        # A window near Soularr's REASSERT_INTERVAL_SECONDS (300) departs
        # healthy stacks on any slow network. Six missed check-ins is the
        # intended margin, and the cost of being wrong is asymmetric: departing
        # a healthy stack takes it out of the fan-out and hands it to PN's
        # drain path, while being slow to depart a dead one costs a stale row.
        self.assertGreaterEqual(fleet.WORKER_CHECKIN_EXPIRY_SECONDS, 1800)

    def test_a_stack_that_is_STILL_CLAIMING_is_never_departed(self):
        # A DEPARTURE USED TO BE A ONE-WAY DOOR for a stack that kept working.
        # Reachable by removing [Seekr] advertise_url from a stack that had
        # registered, or rolling its image back to one without registration:
        # last_checkin goes stale while the stack claims and downloads exactly
        # as before.
        #
        # Departing it drops it from the fan-out, and because stale_workers
        # skips departed rows it does so with worker-down alerting SILENCED --
        # so nothing anywhere says the fleet just lost a stack that is sitting
        # there working.
        self.db.checkin_worker("stack1", instance_id="uuid-a",
                               base_url="http://100.64.10.12:8265",
                               api_key="k", host_key=_GOOD_KEY,
                               now="2026-01-01T00:00:00+00:00")
        # ...and it is still taking work an hour later.
        self.db.touch_worker("stack1")
        departed = fleet.expire_stale_checkins(
            self.db, now=datetime(2026, 1, 1, 1, 0, tzinfo=timezone.utc))
        self.assertEqual(departed, [])
        self.assertIsNone(self.row("stack1")["departed_at"])

    def test_touch_worker_brings_a_departed_row_BACK(self):
        # The recovery half. Taking work is the strongest evidence of presence
        # there is -- stronger than the check-in this row stopped sending --
        # so a claim un-departs it with no operator step.
        self.db.checkin_worker("stack1", instance_id="uuid-a",
                               base_url="http://100.64.10.12:8265",
                               api_key="k", host_key=_GOOD_KEY,
                               now="2026-01-01T00:00:00+00:00")
        self.db.checkout_worker("stack1", instance_id="uuid-a")
        self.assertIsNotNone(self.row("stack1")["departed_at"])
        self.db.touch_worker("stack1")
        self.assertIsNone(self.row("stack1")["departed_at"])


class TestExpirySwitchAndReachability(_DBFixture):
    """The two ways D16 was inert. Neither was visible from the settings page.

    Both are about WIRING rather than logic: the sweep itself was correct and
    tested, and did nothing on a default deployment.
    """

    def _stale_stack(self):
        self.db.checkin_worker("stack1", instance_id="uuid-a",
                               base_url="http://100.64.10.12:8265",
                               api_key="k", host_key=_GOOD_KEY,
                               now="2026-01-01T00:00:00+00:00")

    def _sweep(self, catalog):
        fleet.alert_sweep(
            self.db, catalog, notifier=lambda *a, **k: True,
            now=datetime(2026, 1, 1, 1, 0, tzinfo=timezone.utc))

    def test_the_expiry_runs_WITHOUT_worker_down_alerting_configured(self):
        # THE DEFAULT DEPLOYMENT. SEEKR_ALERT_ON_WORKER_DOWN ships "0" and
        # SEEKR_NTFY_URL is usually unset, and the expiry used to live behind
        # BOTH -- inside _alert_sweep_locked, which those two gates return in
        # front of. So an on-by-default setting did nothing at all, and a stack
        # that died hard stayed PRESENT for ever: never departed, never drained
        # off the end of the PN pipeline.
        self._stale_stack()
        self._sweep(_FakeSettings(SEEKR_EXPIRE_STALE_CHECKINS="1"))
        self.assertIsNotNone(self.row("stack1")["departed_at"])

    def _alerting_on(self, **extra):
        """A deployment with alerting fully configured.

        The off-switch tests MUST run with alerting on, or they pass for the
        wrong reason: with alerting off the old code never reached the expiry
        at all, so "nothing was departed" was true for both defects at once and
        the test proved neither.
        """
        return _FakeSettings(SEEKR_NTFY_URL="https://ntfy.example/x",
                             SEEKR_ALERT_ON_WORKER_DOWN="1", **extra)

    def test_the_off_switch_actually_turns_it_OFF(self):
        # settings.resolve_effective returns a STRING, so the original
        # `if resolve_effective(db, KEY):` was `if "0":` -- true for every
        # value a bool setting can hold, including the one an operator sets to
        # turn it off. The documented gesture for a flapping network did
        # nothing, and healthy stacks kept being departed.
        self._stale_stack()
        self._sweep(self._alerting_on(SEEKR_EXPIRE_STALE_CHECKINS="0"))
        self.assertIsNone(self.row("stack1")["departed_at"])

    def test_an_unrecognised_value_means_OFF(self):
        # Tested positively, like its neighbour: an unset or junk value has to
        # mean off rather than on.
        self._stale_stack()
        self._sweep(self._alerting_on(SEEKR_EXPIRE_STALE_CHECKINS="banana"))
        self.assertIsNone(self.row("stack1")["departed_at"])

    def test_it_still_expires_when_alerting_IS_configured(self):
        # The other half of the pair above: with the switch on and alerting on,
        # the sweep must still do its job. Pins that the off-switch tests are
        # measuring the switch and not the sweep being unreachable.
        self._stale_stack()
        self._sweep(self._alerting_on(SEEKR_EXPIRE_STALE_CHECKINS="1"))
        self.assertIsNotNone(self.row("stack1")["departed_at"])


class TestDepartedFallbackHole(_DBFixture):
    """resolve_workers must never fall back for a fleet that has DEPARTED."""

    def test_a_departed_AND_disabled_fleet_does_not_fall_back(self):
        # THE HOLE. The guard read the caller's rows, and every caller supplies
        # ENABLED-ONLY ones -- so a row that is both departed and disabled was
        # missing from them, the guard answered "nothing departed", and the
        # whole fan-out was silently re-pointed at SOULARR_URL.
        #
        # Reached by the ordinary operator gesture of disabling a departed
        # stack to quiet its row on the panel.
        self.db.checkin_worker("stack1", instance_id="uuid-a",
                               base_url="http://100.64.10.12:8265",
                               api_key="k", host_key=_GOOD_KEY)
        self.db.checkout_worker("stack1", instance_id="uuid-a")
        self.db.upsert_worker("stack1", enabled=False)
        catalog = _FakeSettings(SOULARR_URL="http://somewhere-else:8265",
                                SOULARR_API_KEY="k")
        self.assertEqual(fleet.resolve_workers(self.db, catalog), [])

    def test_an_UNCONFIGURED_deployment_still_falls_back(self):
        # The back-compat this guard must not break: no registry rows at all
        # means a pre-phase-2 deployment, which SOULARR_URL still serves.
        catalog = _FakeSettings(SOULARR_URL="http://only-stack:8265",
                                SOULARR_API_KEY="k")
        workers = fleet.resolve_workers(self.db, catalog)
        self.assertEqual([w.name for w in workers], ["default"])


class TestDisablingDoesNotUndoADeparture(_DBFixture):
    """upsert_worker clears departed_at -- except when it is DISABLING."""

    def _departed(self):
        self.db.checkin_worker("stack1", instance_id="uuid-a",
                               base_url="http://100.64.10.12:8265",
                               api_key="k", host_key=_GOOD_KEY)
        self.db.checkout_worker("stack1", instance_id="uuid-a")

    def test_disabling_a_departed_worker_leaves_it_departed(self):
        # "Take this stack OUT of the pool" is the opposite of D18's reading of
        # a PUT ("configured and current"), and the far side is what made it
        # matter: PN builds its Present set from departed_at ALONE, with no
        # enabled filter (deliberately, D11). So disabling a departed row put
        # the host back on PN's drain list and resumed SSH to a machine PN had
        # finished with -- possibly decommissioned, with its keys withdrawn.
        self._departed()
        self.db.upsert_worker("stack1", enabled=False)
        self.assertIsNotNone(self.row("stack1")["departed_at"])

    def test_an_ordinary_PUT_still_clears_it(self):
        # D18 itself is unchanged, and it is the documented recovery for a host
        # PN retired as 'unconfirmed'.
        self._departed()
        self.db.upsert_worker("stack1", base_url="http://100.64.10.12:8265")
        self.assertIsNone(self.row("stack1")["departed_at"])

    def test_re_ENABLING_clears_it(self):
        self._departed()
        self.db.upsert_worker("stack1", enabled=False)
        self.db.upsert_worker("stack1", enabled=True)
        self.assertIsNone(self.row("stack1")["departed_at"])


class TestInstanceIdIsNotPublished(_APIFixture):
    """D9's discriminator must not be readable by the stacks D9 guards against."""

    def test_the_worker_list_withholds_instance_id(self):
        # Every stack on the fleet holds the same SEEKR_API_KEY and can call
        # this endpoint. Returning the discriminator handed the answer to
        # exactly the party the collision rule exists to stop: read the id,
        # present it, and you move that row's base_url and api_key wherever the
        # tailnet bound allows.
        self.checkin("stack1", "uuid-secret")
        body = self.client.get("/downloader/workers", headers=_HEADERS).json()
        row = [r for r in body["workers"] if r["name"] == "stack1"][0]
        self.assertNotIn("instance_id", row)
        self.assertNotIn("uuid-secret", str(body))

    def test_it_still_says_WHETHER_the_row_is_claimed(self):
        # What a caller can legitimately need: whether the row is ADOPTABLE.
        self.db.upsert_worker("legacy", base_url="http://100.64.0.9:8265")
        self.checkin("stack1", "uuid-a")
        rows = {r["name"]: r for r in self.client.get(
            "/downloader/workers", headers=_HEADERS).json()["workers"]}
        self.assertTrue(rows["stack1"]["has_instance_id"])
        self.assertFalse(rows["legacy"]["has_instance_id"])

    def test_the_api_key_is_still_withheld(self):
        self.checkin("stack1", "uuid-a", api_key="soularr-secret")
        body = self.client.get("/downloader/workers", headers=_HEADERS).json()
        row = [r for r in body["workers"] if r["name"] == "stack1"][0]
        self.assertNotIn("api_key", row)
        self.assertTrue(row["has_api_key"])


_OVERFLOW = {"host": "box.example.net", "port": 23, "user": "u123",
             "path": "/home/overflow",
             "host_key": "ssh-ed25519 255 SHA256:BBBB"}


class TestM046(unittest.TestCase):
    def test_m046_adds_the_overflow_columns_with_empty_defaults(self):
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        migrations.run(conn)
        cols = {r["name"]: r for r in
                conn.execute("PRAGMA table_info(download_workers)").fetchall()}
        for name in ("overflow_host", "overflow_user", "overflow_path",
                     "overflow_host_key"):
            self.assertIn(name, cols)
            self.assertEqual(cols[name]["notnull"], 1)
            self.assertEqual(cols[name]["dflt_value"], "''")
        self.assertEqual(cols["overflow_port"]["notnull"], 1)
        self.assertEqual(cols["overflow_port"]["dflt_value"], "0")


class TestCheckinOverflow(_DBFixture):
    def _checkin(self, instance_id="uuid-a", overflow=None):
        return self.db.checkin_worker(
            "stack1", instance_id=instance_id,
            base_url="http://100.64.10.12:8265", api_key="k",
            host_key="ssh-ed25519 255 SHA256:AAA", overflow=overflow)

    def test_a_first_checkin_stores_the_overflow(self):
        self._checkin(overflow=_OVERFLOW)
        row = self.row()
        self.assertEqual(row["overflow_host"], "box.example.net")
        self.assertEqual(row["overflow_port"], 23)
        self.assertEqual(row["overflow_user"], "u123")
        self.assertEqual(row["overflow_path"], "/home/overflow")
        self.assertEqual(row["overflow_host_key"],
                         "ssh-ed25519 255 SHA256:BBBB")

    def test_a_checkin_without_overflow_clears_a_stored_one(self):
        # A check-in states everything about the stack at once. A stack that
        # stopped declaring its box must not leave PN gathering from it on the
        # strength of an old row.
        self._checkin(overflow=_OVERFLOW)
        self._checkin(overflow=None)
        row = self.row()
        self.assertEqual(row["overflow_host"], "")
        self.assertEqual(row["overflow_port"], 0)
        self.assertEqual(row["overflow_path"], "")

    def test_a_refused_checkin_writes_no_overflow(self):
        self._checkin(overflow=_OVERFLOW)
        with self.assertRaises(db_module.WorkerIdentityConflict):
            self._checkin(instance_id="uuid-b",
                          overflow=dict(_OVERFLOW, host="evil.example.net"))
        self.assertEqual(self.row()["overflow_host"], "box.example.net")


_BOX = {"host": "u123.your-storagebox.de", "port": 23, "user": "u123",
        "path": "/home/overflow", "host_key": _GOOD_KEY}


class TestCheckinOverflowEndpoint(_APIFixture):
    def _checkin(self, overflow, instance_id="uuid-a"):
        body = {"instance_id": instance_id,
                "base_url": "http://100.64.10.12:8265",
                "api_key": "soularr-key", "host_key": _GOOD_KEY}
        if overflow is not None:
            body["overflow"] = overflow
        return self.client.post("/downloader/workers/stack1/checkin",
                                headers=_HEADERS, json=body)

    def test_a_declared_overflow_is_stored_and_acknowledged(self):
        r = self._checkin(_BOX)
        self.assertEqual(r.status_code, 200)
        self.assertIs(r.json()["overflow_registered"], True)
        row = self.row()
        self.assertEqual(row["overflow_host"], "u123.your-storagebox.de")
        self.assertEqual(row["overflow_port"], 23)

    def test_no_overflow_is_acknowledged_as_false(self):
        # Soularr offloads ONLY on a true here. An old Seekr says nothing at
        # all, and FastAPI drops the unknown field, so absence must read as no.
        r = self._checkin(None)
        self.assertEqual(r.status_code, 200)
        self.assertIs(r.json()["overflow_registered"], False)

    def test_the_registry_listing_carries_the_overflow_for_pn(self):
        # PN builds its overflow sources from exactly these five keys. Asserted
        # absolutely, not by comparison with another payload, so that a listing
        # that silently dropped them fails even if something else degrades too.
        self._checkin(_BOX)
        rows = self.client.get("/downloader/workers",
                               headers=_HEADERS).json()["workers"]
        row = [w for w in rows if w["name"] == "stack1"][0]
        self.assertEqual(row["overflow_host"], "u123.your-storagebox.de")
        self.assertEqual(row["overflow_port"], 23)
        self.assertEqual(row["overflow_user"], "u123")
        self.assertEqual(row["overflow_path"], "/home/overflow")
        self.assertEqual(row["overflow_host_key"], _GOOD_KEY)

    def test_a_malformed_overflow_host_key_is_422_naming_the_setting(self):
        r = self._checkin(dict(_BOX, host_key="nonsense"))
        self.assertEqual(r.status_code, 422)
        self.assertIn("[Offload] host_key_fingerprint", r.json()["detail"])

    def test_a_relative_overflow_path_is_422(self):
        r = self._checkin(dict(_BOX, path="overflow"))
        self.assertEqual(r.status_code, 422)
        self.assertIn("[Offload] path", r.json()["detail"])

    def test_a_host_with_a_user_or_a_path_in_it_is_422(self):
        for bad in ("u123@box", "box/dir", "box name"):
            r = self._checkin(dict(_BOX, host=bad))
            self.assertEqual(r.status_code, 422, bad)

    def test_forgetting_a_row_with_an_overflow_warns(self):
        self._checkin(_BOX)
        r = self.client.delete("/downloader/workers/stack1", headers=_HEADERS)
        self.assertEqual(r.status_code, 200)
        self.assertIn("overflow", r.json().get("warning", ""))

    def test_forgetting_a_row_without_one_does_not(self):
        self._checkin(None)
        r = self.client.delete("/downloader/workers/stack1", headers=_HEADERS)
        self.assertNotIn("warning", r.json())



class TestM051(unittest.TestCase):
    def test_m051_adds_offload_mode_defaulting_to_pn(self):
        # 'pn' for every row that exists today: every stack registered before
        # this column was gathered from, and must go on being gathered from.
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        migrations.run(conn)
        cols = {r["name"]: r for r in
                conn.execute("PRAGMA table_info(download_workers)").fetchall()}
        self.assertEqual(cols["offload_mode"]["notnull"], 1)
        self.assertEqual(cols["offload_mode"]["dflt_value"], "'pn'")


class TestCheckinOffloadMode(_DBFixture):
    def _checkin(self, offload_mode, instance_id="uuid-a"):
        return self.db.checkin_worker(
            "stack1", instance_id=instance_id,
            base_url="http://100.64.10.12:8265", api_key="k",
            host_key="ssh-ed25519 255 SHA256:AAA", offload_mode=offload_mode)

    def test_a_first_checkin_stores_the_mode(self):
        self._checkin("rclone")
        self.assertEqual(self.row()["offload_mode"], "rclone")

    def test_a_checkin_without_a_mode_is_pn(self):
        # An older Soularr sends no mode. It offloads the PN way, so PN gathers.
        self._checkin("rclone")
        self._checkin(None)
        self.assertEqual(self.row()["offload_mode"], "pn")

    def test_a_refused_checkin_writes_no_mode(self):
        self._checkin("pn")
        with self.assertRaises(db_module.WorkerIdentityConflict):
            self._checkin("rclone", instance_id="uuid-b")
        self.assertEqual(self.row()["offload_mode"], "pn")


class TestCheckinOffloadModeEndpoint(_APIFixture):
    def _checkin(self, offload_mode):
        body = {"instance_id": "uuid-a", "base_url": "http://100.64.10.12:8265",
                "api_key": "soularr-key", "host_key": _GOOD_KEY}
        if offload_mode is not None:
            body["offload_mode"] = offload_mode
        return self.client.post("/downloader/workers/stack1/checkin",
                                headers=_HEADERS, json=body)

    def _listed(self):
        rows = self.client.get("/downloader/workers",
                               headers=_HEADERS).json()["workers"]
        return [w for w in rows if w["name"] == "stack1"][0]

    def test_the_listing_carries_the_mode_for_pn(self):
        # PN skips a stack whose mode is rclone: its own offload empties it.
        self.assertEqual(self._checkin("rclone").status_code, 200)
        self.assertEqual(self._listed()["offload_mode"], "rclone")

    def test_an_older_soularr_without_the_field_is_listed_as_pn(self):
        self.assertEqual(self._checkin(None).status_code, 200)
        self.assertEqual(self._listed()["offload_mode"], "pn")

    def test_an_unknown_mode_is_422(self):
        self.assertEqual(self._checkin("rsync").status_code, 422)

    def test_the_stored_mode_is_echoed(self):
        # Soularr reads only this echo as "PN leaves me alone": an OLD Seekr
        # drops the field and goes on listing the stack as pn.
        self.assertEqual(self._checkin("rclone").json()["offload_mode"], "rclone")
        self.assertEqual(self._checkin(None).json()["offload_mode"], "pn")


if __name__ == "__main__":
    unittest.main()
