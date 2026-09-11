"""MUSICBRAINZ_API_BASE: point Seekr's own MusicBrainz client at the forwarder.

Seekr issues three request shapes (docs/musicbrainz/README.md §5). Two of them
-- lookup and browse -- are served by the local mirror's Postgres, and browse is
the bulk of discography sync. The third, `?query=` artist resolution, needs Solr
and must still reach musicbrainz.org.

Only the forwarder knows that split, which is why this points at the FORWARDER and
never at the mirror directly.
"""

from __future__ import annotations

import os
import unittest
from unittest import mock

import sync
from sources.musicbrainz import API_BASE, MusicBrainzClient

FORWARDER = "http://100.64.10.3:5001/ws/2"


class ApiBaseTest(unittest.TestCase):
    def test_defaults_to_musicbrainz_org(self):
        c = MusicBrainzClient("", "ua/1.0")
        try:
            self.assertEqual(c.api_base, API_BASE)
            self.assertEqual(c.api_base, "https://musicbrainz.org/ws/2")
        finally:
            c.close()

    def test_override_is_used_to_build_urls(self):
        # Assert on the CONSTRUCTED URL, not on a successful call: a fallback to
        # the hardcoded default would still return 200 and pass a call-based test.
        c = MusicBrainzClient("", "ua/1.0", api_base=FORWARDER)
        try:
            self.assertEqual(c.api_base, FORWARDER)
            self.assertEqual(
                c._url("/release-group"), f"{FORWARDER}/release-group"
            )
        finally:
            c.close()

    def test_trailing_slash_is_normalised(self):
        c = MusicBrainzClient("", "ua/1.0", api_base=FORWARDER + "/")
        try:
            self.assertEqual(c._url("/artist"), f"{FORWARDER}/artist")
        finally:
            c.close()

    def test_absolute_urls_still_bypass_the_base(self):
        c = MusicBrainzClient("", "ua/1.0", api_base=FORWARDER)
        try:
            self.assertEqual(
                c._url("https://example.org/x"), "https://example.org/x"
            )
        finally:
            c.close()


class ForwarderModeTest(unittest.TestCase):
    """Pointing at the forwarder changes more than the URL.

    The forwarder is a TAILNET address. Routing it through the VPN proxy would be
    wrong (and would fail), and the 1 req/s per-IP floor exists to protect
    musicbrainz.org -- which this client no longer talks to for lookups. The
    forwarder does its own limiting and protects upstream on our behalf.
    """

    def test_forwarder_mode_does_not_proxy(self):
        c = MusicBrainzClient(
            "", "ua/1.0", api_base=FORWARDER,
            proxy_url="http://100.64.10.14:3128", rate_limit_profile="proxy",
            proxy_ip_count=13,
        )
        try:
            for lane in c._pool._lanes:
                self.assertEqual(
                    lane.session.proxies, {},
                    "a tailnet forwarder must not be reached through the VPN proxy",
                )
        finally:
            c.close()

    def test_forwarder_mode_uses_a_single_lane(self):
        # Lanes exist to spread load across exit IPs. There is one forwarder, so
        # extra lanes buy nothing and only multiply concurrent load on it.
        c = MusicBrainzClient(
            "", "ua/1.0", api_base=FORWARDER,
            proxy_url="http://100.64.10.14:3128", rate_limit_profile="proxy",
            proxy_ip_count=13,
        )
        try:
            self.assertEqual(len(c._pool._lanes), 1)
        finally:
            c.close()

    def test_forwarder_mode_is_faster_than_the_per_ip_floor(self):
        c = MusicBrainzClient("", "ua/1.0", api_base=FORWARDER)
        direct = MusicBrainzClient("", "ua/1.0")
        try:
            local = c._pool._lanes[0].limiter._min_sleep
            remote = direct._pool._lanes[0].limiter._min_sleep
            self.assertLess(
                local, remote,
                "local lookups must not be paced at MusicBrainz's per-IP floor",
            )
        finally:
            c.close()
            direct.close()

    def test_default_mode_still_proxies(self):
        # The change must not disturb the existing proxied path.
        c = MusicBrainzClient(
            "", "ua/1.0",
            proxy_url="http://100.64.10.14:3128", rate_limit_profile="proxy",
            proxy_ip_count=13,
        )
        try:
            self.assertEqual(len(c._pool._lanes), 13)
            self.assertTrue(c._pool._lanes[0].session.proxies)
        finally:
            c.close()


class RegistryWiringTest(unittest.TestCase):
    def test_env_override_reaches_the_client(self):
        reg = sync.build_sources_from_env({"MUSICBRAINZ_API_BASE": FORWARDER})
        try:
            self.assertEqual(reg.musicbrainz.api_base, FORWARDER)
        finally:
            reg.close()

    def test_unset_leaves_the_public_endpoint(self):
        reg = sync.build_sources_from_env({})
        try:
            self.assertEqual(reg.musicbrainz.api_base, API_BASE)
        finally:
            reg.close()

    def test_only_musicbrainz_is_redirected(self):
        # Discogs and Deezer have no mirror; they must keep their proxy lanes.
        #
        # PROXY_URL goes through the ENVIRONMENT, not the overrides dict: it is
        # deliberately env-only and never DB-backed, so an override for it is
        # ignored by construction (see build_sources_from_env's docstring).
        #
        # DEEZER_DIRECT is pinned off because Deezer's lane count is no longer
        # this test's variable: it now has a route of its own, and leaving it
        # at its default would make this assertion fail for a reason that has
        # nothing to do with the forwarder. Pinned rather than dropped —
        # "MUSICBRAINZ_API_BASE moved a client it does not own" is exactly
        # what this test is here to catch.
        env = {
            "PROXY_URL": "http://100.64.10.14:3128",
            "RATE_LIMIT_PROFILE": "proxy",
            "PROXY_IP_COUNT": "13",
        }
        with mock.patch.dict(os.environ, env, clear=False):
            reg = sync.build_sources_from_env({
                "MUSICBRAINZ_API_BASE": FORWARDER,
                "DEEZER_DIRECT": "0",
            })
            try:
                self.assertEqual(len(reg.musicbrainz._pool._lanes), 1)
                self.assertEqual(len(reg.discogs._pool._lanes), 13)
                self.assertEqual(len(reg.deezer._pool._lanes), 13)
            finally:
                reg.close()


if __name__ == "__main__":
    unittest.main()
