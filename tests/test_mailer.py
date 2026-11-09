"""Unit tests for mailer.py -- the stdlib SMTP sender behind password reset."""

from __future__ import annotations

import smtplib
import ssl
import unittest
from unittest.mock import patch

import mailer

_FULL = {
    "SEEKR_SMTP_HOST": "smtp.example.com",
    "SEEKR_SMTP_FROM": "seekr@example.com",
    "SEEKR_BASE_URL": "https://seekr.example.com",
}


def _lookup(values):
    return lambda db, key: values.get(key)


class _FakeSMTP:
    """Records what the sender does; shared across instances via `last`."""

    last = None
    fail = None

    def __init__(self, host, port, timeout=None, **kw):
        self.host, self.port, self.timeout = host, port, timeout
        self.init_context = kw.get("context")
        self.starttls_context = None
        self.calls = []
        self.messages = []
        _FakeSMTP.last = self

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def starttls(self, *a, **kw):
        self.starttls_context = kw.get("context")
        self.calls.append(("starttls",))

    def login(self, user, pw):
        self.calls.append(("login", user, pw))

    def send_message(self, msg):
        if _FakeSMTP.fail:
            raise _FakeSMTP.fail
        self.calls.append(("send_message",))
        self.messages.append(msg)


class _FakeSMTPSSL(_FakeSMTP):
    pass


def _cfg(**over):
    base = dict(host="smtp.example.com", port=587, security="starttls",
                username="", password="", sender="seekr@example.com",
                base_url="https://seekr.example.com")
    base.update(over)
    return mailer.MailConfig(**base)


class LoadConfigTest(unittest.TestCase):
    def _load(self, values):
        with patch("settings.resolve_effective", _lookup(values)):
            return mailer.load_config(None)

    def test_load_config_none_without_host_from_or_base_url(self):
        self.assertIsNotNone(self._load(_FULL))
        for key in _FULL:
            values = dict(_FULL)
            values[key] = "   "
            self.assertIsNone(self._load(values), key)
            del values[key]
            self.assertIsNone(self._load(values), key)

    def test_load_config_defaults_port_and_security(self):
        cfg = self._load(_FULL)
        self.assertEqual(cfg.port, 587)
        self.assertEqual(cfg.security, "starttls")
        self.assertEqual(cfg.username, "")
        self.assertEqual(cfg.password, "")

    def test_unknown_security_treated_as_starttls(self):
        with self.assertLogs("seekr.mailer", "WARNING"):
            cfg = self._load({**_FULL, "SEEKR_SMTP_SECURITY": "tls13"})
        self.assertEqual(cfg.security, "starttls")

    def test_security_and_port_read(self):
        cfg = self._load({**_FULL, "SEEKR_SMTP_SECURITY": "SSL",
                          "SEEKR_SMTP_PORT": "465"})
        self.assertEqual((cfg.security, cfg.port), ("ssl", 465))

    def test_ssl_without_port_defaults_to_465(self):
        cfg = self._load({**_FULL, "SEEKR_SMTP_SECURITY": "ssl"})
        self.assertEqual((cfg.security, cfg.port), ("ssl", 465))
        with self.assertLogs("seekr.mailer", "WARNING"):
            cfg = self._load({**_FULL, "SEEKR_SMTP_SECURITY": "ssl",
                              "SEEKR_SMTP_PORT": "junk"})
        self.assertEqual(cfg.port, 465)

    def test_base_url_trailing_slash_stripped(self):
        cfg = self._load({**_FULL, "SEEKR_BASE_URL": "https://s.example.com//"})
        self.assertEqual(cfg.base_url, "https://s.example.com")

    def test_temp_password_days(self):
        with patch("settings.resolve_effective", _lookup({})):
            self.assertEqual(mailer.temp_password_days(None), 7)
        with patch("settings.resolve_effective",
                   _lookup({"SEEKR_TEMP_PASSWORD_DAYS": "3"})):
            self.assertEqual(mailer.temp_password_days(None), 3)
        for bad in ("abc", "0", "-2"):
            with patch("settings.resolve_effective",
                       _lookup({"SEEKR_TEMP_PASSWORD_DAYS": bad})):
                with self.assertLogs("seekr.mailer", "WARNING"):
                    self.assertEqual(mailer.temp_password_days(None), 7)


class SendTest(unittest.TestCase):
    def setUp(self):
        _FakeSMTP.last = None
        _FakeSMTP.fail = None

    def test_send_starttls_logs_in_and_sends(self):
        cfg = _cfg(username="u", password="pw")
        with patch("smtplib.SMTP", _FakeSMTP):
            mailer.send(cfg, "bob@example.com", "Hi", "Body")
        smtp = _FakeSMTP.last
        self.assertEqual(smtp.timeout, 15)
        self.assertEqual([c[0] for c in smtp.calls],
                         ["starttls", "login", "send_message"])
        self.assertIn(("login", "u", "pw"), smtp.calls)
        msg = smtp.messages[0]
        self.assertEqual(msg["To"], "bob@example.com")
        self.assertEqual(msg["From"], "seekr@example.com")
        self.assertEqual(msg["Subject"], "Hi")

    def test_send_ssl_uses_smtp_ssl_and_no_starttls(self):
        cfg = _cfg(security="ssl", port=465, username="u", password="pw")
        with patch("smtplib.SMTP_SSL", _FakeSMTPSSL), \
                patch("smtplib.SMTP", side_effect=AssertionError("plain")):
            mailer.send(cfg, "bob@example.com", "Hi", "Body")
        self.assertIsInstance(_FakeSMTP.last, _FakeSMTPSSL)
        self.assertNotIn(("starttls",), _FakeSMTP.last.calls)
        self.assertEqual(_FakeSMTP.last.port, 465)

    def _assert_verifying(self, ctx):
        self.assertIsNotNone(ctx)
        self.assertEqual(ctx.verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(ctx.check_hostname)

    def test_starttls_passes_verifying_context(self):
        with patch("smtplib.SMTP", _FakeSMTP):
            mailer.send(_cfg(), "b@example.com", "S", "B")
        self._assert_verifying(_FakeSMTP.last.starttls_context)

    def test_ssl_passes_verifying_context(self):
        with patch("smtplib.SMTP_SSL", _FakeSMTPSSL):
            mailer.send(_cfg(security="ssl", port=465), "b@example.com", "S", "B")
        self._assert_verifying(_FakeSMTP.last.init_context)

    def test_send_none_security_neither_starttls_nor_ssl(self):
        with patch("smtplib.SMTP", _FakeSMTP):
            mailer.send(_cfg(security="none"), "b@example.com", "S", "B")
        self.assertNotIn(("starttls",), _FakeSMTP.last.calls)

    def test_send_no_login_without_username(self):
        with patch("smtplib.SMTP", _FakeSMTP):
            mailer.send(_cfg(), "bob@example.com", "Hi", "Body")
        self.assertFalse([c for c in _FakeSMTP.last.calls if c[0] == "login"])

    def test_smtp_factory_override(self):
        with patch("smtplib.SMTP", side_effect=AssertionError("real")):
            mailer.send(_cfg(), "b@example.com", "S", "B",
                        smtp_factory=_FakeSMTP)
        self.assertEqual(_FakeSMTP.last.messages[0]["To"], "b@example.com")

    def test_header_injection_refused(self):
        with patch("smtplib.SMTP", _FakeSMTP):
            try:
                mailer.send(_cfg(), "bob@example.com",
                            "Hi\r\nBcc: x@y", "Body")
            except (ValueError, smtplib.SMTPException):
                return
        self.assertIsNone(_FakeSMTP.last.messages[0]["Bcc"])

    def test_background_failure_logged_without_password(self):
        _FakeSMTP.fail = smtplib.SMTPException("relay down")
        cfg = _cfg(username="u", password="hunter2-secret")
        with patch("smtplib.SMTP", _FakeSMTP), \
                self.assertLogs("seekr.mailer", "WARNING") as cm:
            t = mailer.send_in_background(cfg, "bob@example.com", "S", "B")
            t.join(5)
        self.assertFalse(t.is_alive())
        out = "\n".join(cm.output)
        self.assertIn("bob@example.com", out)
        self.assertNotIn("hunter2-secret", out)
        self.assertNotIn("hunter2-secret", repr(cfg))


class MessageTest(unittest.TestCase):
    def test_reset_message_contains_link_username_and_60(self):
        subject, body = mailer.reset_message(
            "bob", "https://seekr.example.com/ui/reset/abc")
        self.assertTrue(subject)
        self.assertIn("https://seekr.example.com/ui/reset/abc", body)
        self.assertIn("bob", body)
        self.assertIn("60", body)

    def test_password_changed_message(self):
        subject, body = mailer.password_changed_message("bob")
        self.assertTrue(subject)
        self.assertIn("bob", body)

    def test_email_changed_message(self):
        _, body = mailer.email_changed_message("bob", "new@example.com")
        self.assertIn("new@example.com", body)
        _, body = mailer.email_changed_message("bob", None)
        self.assertIn("bob", body)


if __name__ == "__main__":
    unittest.main()
