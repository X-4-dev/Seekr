"""forwarder/config.py - environment parsing."""

from __future__ import annotations

import unittest

from forwarder.config import Config


class ConfigTest(unittest.TestCase):
    def test_defaults_when_env_empty(self):
        cfg = Config.from_env({})
        self.assertEqual(cfg.mirror_url, "http://127.0.0.1:5000")
        self.assertEqual(cfg.upstream_url, "https://musicbrainz.org")
        self.assertIsNone(cfg.proxy_url)
        self.assertEqual(cfg.listen_port, 5001)
        self.assertEqual(cfg.cache_ttl_positive, 7 * 86400)
        self.assertEqual(cfg.cache_ttl_negative, 86400)

    def test_env_overrides(self):
        cfg = Config.from_env({
            "MBF_MIRROR_URL": "http://mirror:5000",
            "MBF_PROXY_URL": "http://100.64.10.14:3128",
            "MBF_LANE_COUNT": "4",
            "MBF_GLOBAL_RATE": "2.5",
        })
        self.assertEqual(cfg.mirror_url, "http://mirror:5000")
        self.assertEqual(cfg.proxy_url, "http://100.64.10.14:3128")
        self.assertEqual(cfg.lane_count, 4)
        self.assertEqual(cfg.global_rate, 2.5)

    def test_trailing_slashes_stripped(self):
        cfg = Config.from_env({"MBF_MIRROR_URL": "http://mirror:5000/"})
        self.assertEqual(cfg.mirror_url, "http://mirror:5000")

    def test_empty_proxy_url_is_none_not_empty_string(self):
        # An unset-but-present env var must not become a proxy of "".
        cfg = Config.from_env({"MBF_PROXY_URL": ""})
        self.assertIsNone(cfg.proxy_url)

    def test_user_agent_contact_comes_only_from_the_environment(self):
        # MusicBrainz asks for a contact, but nobody's address belongs in the
        # code: the operator sets one per deployment.
        self.assertNotIn("@", Config.from_env({}).user_agent)
        ua = "seekr-mb-forwarder/1.0 ( ops@example.com )"
        self.assertEqual(Config.from_env({"MBF_USER_AGENT": ua}).user_agent, ua)


if __name__ == "__main__":
    unittest.main()
