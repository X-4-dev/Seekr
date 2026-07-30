"""Every slskd HTTP call must carry a timeout.

slskd_api mounts an HTTPAdapterTimeout whose send() OVERWRITES kwargs['timeout']
with the value the client was constructed with. So a client built without one
sends timeout=None on every request, and no call site can supply its own — the
adapter discards it.

That matters more here than in most codebases, because a peer/slskd that accepts
the connection and then never answers hangs the caller forever, and everything
soularr does to bound bad behaviour (ENQUEUE_STALL_POLLS, stalled_speed_polls,
folder_fetch_retries, DIRECTORY_FETCH_WAIT) sits ABOVE the call that never
returns. A wedged slskd would pin the monitor poll loop, hold
directory_fetch_semaphore against every other worker, and block the daemon's
admit_pool.shutdown(wait=True) indefinitely.
"""

import configparser
import io
import unittest

import soularr
from soularr import config_loader


class SlskdTimeoutTest(unittest.TestCase):
    def tearDown(self):
        soularr.slskd.configure(host="http://x", api_key="k", url_base="/")

    def _adapters(self):
        session = soularr.slskd._client().transfers.session
        return [a for a in session.adapters.values()]

    def test_configured_client_sends_a_timeout(self):
        soularr.slskd_timeout = 45
        config_loader.initialize_api_clients()
        for adapter in self._adapters():
            self.assertEqual(adapter.timeout, 45)

    def _resolve(self, body):
        cfg = configparser.ConfigParser()
        cfg.read_string(body)
        return config_loader.resolve_slskd_timeout(cfg)

    def test_omitted_setting_still_bounds_the_call(self):
        # The whole defect: an unset timeout means "block forever". Omission has
        # to land on the default, never on None.
        self.assertEqual(self._resolve("[Slskd]\nhost_url = http://x\n"),
                         config_loader.DEFAULT_SLSKD_TIMEOUT)
        self.assertGreater(config_loader.DEFAULT_SLSKD_TIMEOUT, 0)

    def test_explicit_value_is_honoured(self):
        self.assertEqual(self._resolve("[Slskd]\ntimeout = 90\n"), 90)

    def test_zero_disables_it_but_only_deliberately(self):
        # An operator with a genuinely slow peer browse can opt out — by saying
        # so, not by leaving the setting out.
        self.assertIsNone(self._resolve("[Slskd]\ntimeout = 0\n"))
        self.assertIsNone(self._resolve("[Slskd]\ntimeout = -1\n"))

    def test_unbounded_client_is_reachable_only_that_way(self):
        soularr.slskd_timeout = None
        config_loader.initialize_api_clients()
        for adapter in self._adapters():
            self.assertIsNone(adapter.timeout)


if __name__ == "__main__":
    unittest.main()
