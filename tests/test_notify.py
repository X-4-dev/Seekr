"""The alert transport. Knows nothing about workers -- see fleet.alert_sweep."""

from __future__ import annotations

import unittest
from unittest.mock import MagicMock, patch

import notify


class _FakeSettings:
    """Stands in for settings_catalog: only resolve_effective is used."""

    def __init__(self, **values):
        self._values = values

    def resolve_effective(self, db, key):
        return self._values.get(key)


class ConfiguredTest(unittest.TestCase):
    def test_a_blank_url_is_not_configured(self):
        self.assertFalse(notify.configured(None, _FakeSettings(SEEKR_NTFY_URL="")))

    def test_a_missing_key_is_not_configured(self):
        self.assertFalse(notify.configured(None, _FakeSettings()))

    def test_a_url_is_configured(self):
        self.assertTrue(
            notify.configured(None, _FakeSettings(SEEKR_NTFY_URL="https://ntfy.sh/x")))


class SendTest(unittest.TestCase):
    def test_it_posts_the_message_body_to_the_url(self):
        s = _FakeSettings(SEEKR_NTFY_URL="https://ntfy.sh/seekr")
        with patch("notify.requests.post") as post:
            post.return_value = MagicMock(status_code=200)
            ok = notify.send(None, s, "Worker down", "stack2 has stopped")
        self.assertTrue(ok)
        args, kwargs = post.call_args
        self.assertEqual(args[0], "https://ntfy.sh/seekr")
        self.assertEqual(kwargs["data"], "stack2 has stopped".encode("utf-8"))
        self.assertEqual(kwargs["headers"]["Title"], "Worker down")

    def test_an_unconfigured_url_sends_nothing_and_says_so(self):
        with patch("notify.requests.post") as post:
            ok = notify.send(None, _FakeSettings(), "t", "m")
        self.assertFalse(ok)
        post.assert_not_called()

    def test_a_transport_failure_NEVER_raises(self):
        """Alerting must not be able to break the thing it is watching. A
        notification that cannot be delivered is worth a log line, never an
        exception into a background sweep."""
        s = _FakeSettings(SEEKR_NTFY_URL="https://ntfy.sh/x")
        with patch("notify.requests.post", side_effect=OSError("network down")):
            ok = notify.send(None, s, "t", "m")
        self.assertFalse(ok)

    def test_failure_logs_never_carry_the_url_password(self):
        url = "https://alerts:hunter2@ntfy.example/topic"
        s = _FakeSettings(SEEKR_NTFY_URL=url)
        for side_effect, status in ((OSError(f"cannot reach {url}"), None),
                                    (None, 503)):
            with patch("notify.requests.post") as post, \
                    self.assertLogs("seekr.notify", "WARNING") as logs:
                if side_effect is not None:
                    post.side_effect = side_effect
                else:
                    post.return_value = MagicMock(status_code=status)
                self.assertFalse(notify.send(None, s, "t", "m"))
            text = "\n".join(logs.output)
            self.assertNotIn("hunter2", text)
            self.assertIn("alerts:", text)

    def test_an_http_error_status_is_a_failure_not_an_exception(self):
        s = _FakeSettings(SEEKR_NTFY_URL="https://ntfy.sh/x")
        with patch("notify.requests.post") as post:
            post.return_value = MagicMock(status_code=503)
            ok = notify.send(None, s, "t", "m")
        self.assertFalse(ok)

    def test_a_token_becomes_a_bearer_header(self):
        """ntfy protects a topic with a bearer token. Without this there is no
        way to alert to a private topic at all -- and a public one is readable
        and writable by anybody who guesses the name."""
        s = _FakeSettings(SEEKR_NTFY_URL="https://ntfy.sh/x",
                          SEEKR_NTFY_TOKEN="tk_secret")
        with patch("notify.requests.post") as post:
            post.return_value = MagicMock(status_code=200)
            notify.send(None, s, "t", "m")
        _args, kwargs = post.call_args
        self.assertEqual(kwargs["headers"]["Authorization"], "Bearer tk_secret")

    def test_no_token_sends_NO_authorization_header(self):
        """The default is an unprotected topic. An empty Authorization header
        is not the same as none: some servers reject it outright."""
        s = _FakeSettings(SEEKR_NTFY_URL="https://ntfy.sh/x")
        with patch("notify.requests.post") as post:
            post.return_value = MagicMock(status_code=200)
            notify.send(None, s, "t", "m")
        _args, kwargs = post.call_args
        self.assertNotIn("Authorization", kwargs["headers"])

    def test_a_blank_token_sends_NO_authorization_header(self):
        s = _FakeSettings(SEEKR_NTFY_URL="https://ntfy.sh/x", SEEKR_NTFY_TOKEN="   ")
        with patch("notify.requests.post") as post:
            post.return_value = MagicMock(status_code=200)
            notify.send(None, s, "t", "m")
        _args, kwargs = post.call_args
        self.assertNotIn("Authorization", kwargs["headers"])

    def test_the_title_is_ascii_folded_for_the_header(self):
        """ntfy carries Title as an HTTP HEADER, and a raw non-ASCII header
        raises in requests or is silently mangled by the server. The BODY is
        UTF-8 and keeps everything; only the header is folded."""
        s = _FakeSettings(SEEKR_NTFY_URL="https://ntfy.sh/x")
        with patch("notify.requests.post") as post:
            post.return_value = MagicMock(status_code=200)
            notify.send(None, s, "Wörker dôwn", "body stays: Wörker")
        _args, kwargs = post.call_args
        kwargs["headers"]["Title"].encode("ascii")      # must not raise
        self.assertIn("Wörker".encode("utf-8"), kwargs["data"])
