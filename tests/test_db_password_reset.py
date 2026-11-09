"""DB helpers for email password reset, temporary passwords (m052)."""

from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path

from db import Database


class PasswordResetDbTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db = Database(str(Path(self._tmp.name) / "test.db"))
        self.db.init()
        self.uid = self.db.create_user("bob", "h0", "user", "Bob")

    def tearDown(self):
        self.db.close()
        self._tmp.cleanup()

    def test_create_user_temporary_sets_flag_and_timestamp(self):
        uid = self.db.create_user(
            "tmp", "h", "user", "Tmp", email="t@x.com", temporary=True)
        u = self.db.get_user(uid)
        self.assertEqual(u["must_change_password"], 1)
        self.assertTrue(u["temp_password_set_at"])
        self.assertEqual(u["email"], "t@x.com")
        plain = self.db.get_user(self.uid)
        self.assertEqual(plain["must_change_password"], 0)
        self.assertIsNone(plain["temp_password_set_at"])
        self.assertIsNone(plain["email"])

    def test_update_password_non_temporary_clears_flag(self):
        self.db.update_user_password(self.uid, "h1", temporary=True)
        u = self.db.get_user(self.uid)
        self.assertEqual(u["must_change_password"], 1)
        self.assertTrue(u["temp_password_set_at"])
        self.db.update_user_password(self.uid, "h2")
        u = self.db.get_user(self.uid)
        self.assertEqual(u["password_hash"], "h2")
        self.assertEqual(u["must_change_password"], 0)
        self.assertIsNone(u["temp_password_set_at"])

    def test_email_unique_case_insensitive(self):
        other = self.db.create_user("amy", "h", "user", "Amy")
        self.db.update_user_email(self.uid, "Bob@X.com")
        with self.assertRaises(sqlite3.IntegrityError):
            self.db.update_user_email(other, "bob@x.com")
        # Two NULLs are fine.
        self.db.update_user_email(self.uid, None)
        self.db.update_user_email(other, None)
        self.assertIsNone(self.db.get_user(other)["email"])

    def test_get_user_by_login_username_then_email(self):
        self.db.update_user_email(self.uid, "Bob@X.com")
        self.assertEqual(self.db.get_user_by_login("BOB")["id"], self.uid)
        self.assertEqual(self.db.get_user_by_login("bob@x.com")["id"], self.uid)
        self.assertIsNone(self.db.get_user_by_login("nobody"))
        # A username that equals someone else's email wins as a username.
        other = self.db.create_user("bob@x.com", "h", "user", "Odd")
        self.assertEqual(self.db.get_user_by_login("bob@x.com")["id"], other)

    def test_issue_reset_token_caps_three_per_hour(self):
        now = 1_000_000.0
        for i in range(3):
            self.assertTrue(
                self.db.issue_reset_token(self.uid, f"t{i}", now=now + i))
        self.assertFalse(
            self.db.issue_reset_token(self.uid, "t3", now=now + 10))
        self.assertIsNone(self.db.get_valid_reset_token("t3", now=now + 10))
        self.assertTrue(
            self.db.issue_reset_token(self.uid, "t4", now=now + 3601))

    def test_issue_invalidates_older_token(self):
        now = 1_000_000.0
        self.assertTrue(self.db.issue_reset_token(self.uid, "a", now=now))
        self.assertTrue(self.db.issue_reset_token(self.uid, "b", now=now + 1))
        self.assertIsNone(self.db.get_valid_reset_token("a", now=now + 2))
        self.assertIsNotNone(self.db.get_valid_reset_token("b", now=now + 2))

    def test_token_expires_after_ttl(self):
        now = 1_000_000.0
        self.db.issue_reset_token(self.uid, "a", now=now)
        self.assertIsNotNone(self.db.get_valid_reset_token("a", now=now + 3599))
        self.assertIsNone(self.db.get_valid_reset_token("a", now=now + 3601))

    def test_consume_is_single_use(self):
        now = 1_000_000.0
        self.db.issue_reset_token(self.uid, "a", now=now)
        self.assertEqual(
            self._consume("a", "newhash", now=now + 5), self.uid)
        self.assertEqual(self.db.get_user(self.uid)["password_hash"], "newhash")
        self.assertIsNone(
            self._consume("a", "other", now=now + 6))
        self.assertEqual(self.db.get_user(self.uid)["password_hash"], "newhash")

    def test_consume_clears_must_change(self):
        now = 1_000_000.0
        self.db.update_user_password(self.uid, "tmp", temporary=True)
        self.db.issue_reset_token(self.uid, "a", now=now)
        self._consume("a", "real", now=now + 1)
        self.assertEqual(self.db.get_user(self.uid)["must_change_password"], 0)

    def test_consume_expired_returns_none(self):
        now = 1_000_000.0
        self.db.issue_reset_token(self.uid, "a", now=now)
        self.assertIsNone(
            self._consume("a", "x", now=now + 3601))
        self.assertEqual(self.db.get_user(self.uid)["password_hash"], "h0")

    def test_any_password_update_invalidates_tokens(self):
        now = 1_000_000.0
        self.db.issue_reset_token(self.uid, "a")
        self.assertIsNotNone(self.db.get_valid_reset_token("a"))
        self.db.update_user_password(self.uid, "adminset", temporary=True)
        self.assertIsNone(self.db.get_valid_reset_token("a"))
        del now

    def test_invalidation_keeps_rows_for_hourly_count(self):
        now = 1_000_000.0
        for i in range(3):
            self.db.issue_reset_token(self.uid, f"t{i}", now=now + i)
        self.db.update_user_password(self.uid, "x")
        # Rows survive invalidation, so the cap still counts them.
        self.assertFalse(
            self.db.issue_reset_token(self.uid, "t9", now=now + 10))

    def test_issue_purges_rows_older_than_24h(self):
        now = 1_000_000.0
        self.db.issue_reset_token(self.uid, "old", now=now)
        self.db.issue_reset_token(self.uid, "new", now=now + 86401)
        with self.db._ro() as conn:
            hashes = {r[0] for r in conn.execute(
                "SELECT token_hash FROM password_reset_tokens")}
        self.assertEqual(hashes, {"new"})

    # --- account-security changes retire pending links -------------------

    _ROLES = ("user",)  # bob's role; consume_reset_token's allowlist

    def _consume(self, token, pw="new", roles=None, now=None):
        return self.db.consume_reset_token(
            token, pw, allowed_roles=self._ROLES if roles is None else roles,
            now=now)

    def test_email_change_kills_pending_token(self):
        self.db.update_user_email(self.uid, "bob@x.com")
        self.db.issue_reset_token(self.uid, "a")
        self.db.update_user_email(self.uid, "new@x.com")
        self.assertIsNone(self.db.get_valid_reset_token("a"))
        self.assertIsNone(self._consume("a"))
        self.assertEqual(self.db.get_user(self.uid)["password_hash"], "h0")

    def test_email_removal_kills_pending_token(self):
        self.db.update_user_email(self.uid, "bob@x.com")
        self.db.issue_reset_token(self.uid, "a")
        self.db.update_user_email(self.uid, None)
        self.assertIsNone(self.db.get_valid_reset_token("a"))

    def test_email_resave_same_value_keeps_token(self):
        self.db.update_user_email(self.uid, "Bob@X.com")
        self.db.issue_reset_token(self.uid, "a")
        self.db.update_user_email(self.uid, "bob@x.COM")
        self.assertIsNotNone(self.db.get_valid_reset_token("a"))

    def test_disable_then_reenable_kills_pending_token(self):
        self.db.issue_reset_token(self.uid, "a")
        self.db.set_user_disabled(self.uid, True)
        self.db.set_user_disabled(self.uid, False)
        self.assertIsNone(self.db.get_valid_reset_token("a"))
        self.assertIsNone(self._consume("a"))
        self.assertEqual(self.db.get_user(self.uid)["password_hash"], "h0")

    def test_role_change_kills_pending_token(self):
        self.db.issue_reset_token(self.uid, "a")
        self.db.update_user_role(self.uid, "downloader")
        self.db.update_user_role(self.uid, "user")
        self.assertIsNone(self.db.get_valid_reset_token("a"))
        self.assertIsNone(self._consume("a"))

    def test_same_role_rewrite_keeps_token(self):
        self.db.issue_reset_token(self.uid, "a")
        self.db.update_user_role(self.uid, "user")
        self.assertIsNotNone(self.db.get_valid_reset_token("a"))

    def test_consume_refuses_role_not_allowed(self):
        self.db.issue_reset_token(self.uid, "a")
        self.assertIsNone(self._consume("a", roles=("downloader",)))
        self.assertEqual(self.db.get_user(self.uid)["password_hash"], "h0")
        # Refusal does not spend the token: still valid for the right role.
        self.assertEqual(self._consume("a"), self.uid)

    def test_consume_refuses_disabled_even_if_token_live(self):
        self.db.issue_reset_token(self.uid, "a")
        # Bypass set_user_disabled (which retires tokens) to prove the
        # consume itself checks the row.
        with self.db._tx() as conn:
            conn.execute("UPDATE users SET disabled = 1 WHERE id = ?",
                         (self.uid,))
        self.assertIsNone(self._consume("a"))
        self.assertEqual(self.db.get_user(self.uid)["password_hash"], "h0")

    def test_consume_requires_allowed_roles(self):
        self.db.issue_reset_token(self.uid, "a")
        with self.assertRaises(TypeError):
            self.db.consume_reset_token("a", "x")

    def test_delete_user_cascades_tokens(self):
        other = self.db.create_user("amy", "h", "admin", "Amy")
        self.db.issue_reset_token(self.uid, "a")
        self.db.delete_user(self.uid)
        with self.db._ro() as conn:
            n = conn.execute(
                "SELECT COUNT(*) FROM password_reset_tokens").fetchone()[0]
        self.assertEqual(n, 0)
        self.assertIsNotNone(self.db.get_user(other))


if __name__ == "__main__":
    unittest.main()
