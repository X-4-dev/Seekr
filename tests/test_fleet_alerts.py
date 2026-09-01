"""Worker-down alerting (fleet phase 5b).

The alert must fire on the TRANSITION into silence and on the transition out of
it, and never in between. A stack stays down until somebody fixes it, so one
notification per sweep would train the operator to mute the channel -- which
costs every future alert too, including the ones about something else.
"""

from __future__ import annotations

import tempfile
import unittest
import unittest.mock
from datetime import datetime, timedelta, timezone
from pathlib import Path

import fleet
from db import Database


class _DBFixture(unittest.TestCase):
    def setUp(self):
        # ignore_cleanup_errors: _connect caches one connection per thread and
        # close() releases only the calling thread's, so Windows refuses to
        # unlink the file if anything else touched it.
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db = Database(str(Path(self._tmp.name) / "test.db"))
        self.db.init()

    def tearDown(self):
        self.db.close()
        self._tmp.cleanup()


class AlertStateTest(_DBFixture):
    def test_an_unknown_key_has_no_state(self):
        self.assertIsNone(self.db.get_alert_state("worker:nobody"))

    def test_a_state_round_trips(self):
        self.db.set_alert_state("worker:stack2", "down")
        self.assertEqual(self.db.get_alert_state("worker:stack2"), "down")

    def test_setting_twice_overwrites(self):
        self.db.set_alert_state("worker:stack2", "down")
        self.db.set_alert_state("worker:stack2", "up")
        self.assertEqual(self.db.get_alert_state("worker:stack2"), "up")

    def test_clearing_removes_it(self):
        self.db.set_alert_state("worker:stack2", "down")
        self.db.clear_alert_state("worker:stack2")
        self.assertIsNone(self.db.get_alert_state("worker:stack2"))

    def test_clearing_an_absent_key_is_not_an_error(self):
        self.db.clear_alert_state("worker:never-existed")

    def test_state_survives_a_reopen(self):
        """The whole point: a restart must not re-announce every stack that was
        already known to be down."""
        self.db.set_alert_state("worker:stack2", "down")
        self.db.close()
        self.db = Database(str(Path(self._tmp.name) / "test.db"))
        self.db.init()
        self.assertEqual(self.db.get_alert_state("worker:stack2"), "down")
