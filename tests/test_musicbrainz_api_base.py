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

    def test_forwarder_mode_shares_one_budget_across_a_few_lanes(self):
        # Lanes exist to spread load across exit IPs, and there is one
        # forwarder -- so not one lane per proxy IP. But one lane cannot spend
        # the budget either (it waits out each response before the next
        # call), so a few lanes share it: the floor is split between them and
        # the aggregate stays at the mirror's one rate.
        c = MusicBrainzClient(
            "", "ua/1.0", api_base=FORWARDER,
            proxy_url="http://100.64.10.14:3128", rate_limit_profile="proxy",
            proxy_ip_count=13,
        )
        try:
            lanes = c._pool._lanes
            self.assertEqual(len(lanes), 4)
            self.assertAlmostEqual(lanes[0].limiter.min_sleep / len(lanes), 0.05)
        finally:
            c.close()

    def test_one_lane_can_be_asked_for(self):
        c = MusicBrainzClient("", "ua/1.0", api_base=FORWARDER, local_lanes=1)
        try:
            self.assertEqual(len(c._pool._lanes), 1)
            self.assertAlmostEqual(c._pool._lanes[0].limiter.min_sleep, 0.05)
        finally:
            c.close()

    def test_the_local_floor_setting_means_all_lanes_together(self):
        # RATE_FLOOR_MUSICBRAINZ_LOCAL=0.1 is "10 calls a second to my
        # mirror", however many lanes share it.
        c = MusicBrainzClient("", "ua/1.0", api_base=FORWARDER)
        try:
            c.set_rate_floor(0.1)
            for lane in c._pool._lanes:
                self.assertAlmostEqual(lane.limiter.min_sleep, 0.4)
            c.set_rate_floor(None)  # back to the compiled, scaled default
            for lane in c._pool._lanes:
                self.assertAlmostEqual(lane.limiter.min_sleep, 0.2)
        finally:
            c.close()

    def test_the_public_floor_stays_per_lane(self):
        c = MusicBrainzClient(
            "", "ua/1.0",
            proxy_url="http://100.64.10.14:3128", rate_limit_profile="proxy",
            proxy_ip_count=13,
        )
        try:
            c.set_rate_floor(1.5)
            self.assertAlmostEqual(c._pool._lanes[0].limiter.min_sleep, 1.5)
        finally:
            c.close()

    def test_the_lanes_reach_the_rate_one_lane_could_not(self):
        # MEASURED 2026-10-02: one lane against an ~85 ms mirror achieved
        # 7 req/s of a 20/s floor. A fake mirror with the same latency;
        # several lanes must do clearly better on the same aggregate floor.
        import threading
        import time
        from concurrent.futures import ThreadPoolExecutor
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        class _Slow(BaseHTTPRequestHandler):
            def do_GET(self):
                time.sleep(0.085)
                body = b'{"id": "x"}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        srv = ThreadingHTTPServer(("127.0.0.1", 0), _Slow)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{srv.server_address[1]}/ws/2"

        def _rate(lanes: int) -> float:
            c = MusicBrainzClient("", "ua/1.0", api_base=base, local_lanes=lanes)
            try:
                started = time.monotonic()
                with ThreadPoolExecutor(8) as ex:
                    list(ex.map(lambda i: c.get(f"/release/{i}"), range(24)))
                return 24 / (time.monotonic() - started)
            finally:
                c.close()

        try:
            one, four = _rate(1), _rate(4)
        finally:
            srv.shutdown()
        self.assertGreater(four, 1.5 * one, f"1 lane {one:.1f}/s, 4 lanes {four:.1f}/s")

    def test_forwarder_mode_is_faster_than_the_per_ip_floor(self):
        c = MusicBrainzClient("", "ua/1.0", api_base=FORWARDER)
        direct = MusicBrainzClient("", "ua/1.0")
        try:
            # Aggregate across lanes: the comparison is the rate, not one
            # lane's share of it.
            local = (c._pool._lanes[0].limiter._min_sleep
                     / len(c._pool._lanes))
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

    def test_lane_count_override_reaches_the_client(self):
        reg = sync.build_sources_from_env(
            {"MUSICBRAINZ_API_BASE": FORWARDER, "MB_LOCAL_LANES": "2"})
        try:
            self.assertEqual(len(reg.musicbrainz._pool._lanes), 2)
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
                # The mirror's own lane count (MB_LOCAL_LANES), never one
                # lane per proxy IP.
                self.assertEqual(len(reg.musicbrainz._pool._lanes), 4)
                self.assertEqual(len(reg.discogs._pool._lanes), 13)
                self.assertEqual(len(reg.deezer._pool._lanes), 13)
            finally:
                reg.close()


if __name__ == "__main__":
    unittest.main()
