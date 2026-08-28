"""forwarder/metrics.py - counters.

The concurrency high-water mark is the number that settles whether the lane
fan-out is doing anything or is decorative.
"""

from __future__ import annotations

import threading
import unittest

from forwarder.metrics import Metrics


class MetricsTest(unittest.TestCase):
    def setUp(self):
        self.m = Metrics()

    def test_incr_and_render(self):
        self.m.incr("requests", route="mirror")
        self.m.incr("requests", route="mirror")
        self.m.incr("requests", route="cache")
        out = self.m.render()
        self.assertIn('mbf_requests{route="mirror"} 2', out)
        self.assertIn('mbf_requests{route="cache"} 1', out)

    def test_unlabelled_counter_renders_without_braces(self):
        self.m.incr("rate_limit_hits")
        self.assertIn("mbf_rate_limit_hits 1", self.m.render())

    def test_high_water_tracks_peak_not_current(self):
        self.m.enter_flight()
        self.m.enter_flight()
        self.m.exit_flight()
        self.assertEqual(self.m.high_water, 2)
        self.assertIn("mbf_inflight_high_water 2", self.m.render())

    def test_render_is_prometheus_text_with_type(self):
        self.m.incr("requests", route="mirror")
        self.assertIn("# TYPE mbf_requests counter", self.m.render())

    def test_wait_observation_records_max(self):
        self.m.observe_wait(1.5)
        self.m.observe_wait(0.5)
        self.assertIn("mbf_queue_wait_max_seconds 1.5", self.m.render())

    def test_multiple_labels_render_sorted(self):
        self.m.incr("upstream", route="lane", status="200")
        self.assertIn('mbf_upstream{route="lane",status="200"} 1', self.m.render())

    def test_counters_are_thread_safe(self):
        def bump():
            for _ in range(500):
                self.m.incr("requests", route="mirror")

        threads = [threading.Thread(target=bump) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertIn('mbf_requests{route="mirror"} 2000', self.m.render())


if __name__ == "__main__":
    unittest.main()
