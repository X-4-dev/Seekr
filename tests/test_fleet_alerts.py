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


class _FakeSettings:
    def __init__(self, **values):
        self._values = values

    def resolve_effective(self, db, key):
        return self._values.get(key)


_ON = {"SEEKR_NTFY_URL": "https://ntfy.sh/x", "SEEKR_ALERT_ON_WORKER_DOWN": "1"}


class _Notifier:
    """Records what it was asked to send; says it succeeded."""

    def __init__(self, ok=True):
        self.sent = []
        self.ok = ok

    def __call__(self, db, settings_catalog, title, message, **kw):
        self.sent.append((title, message))
        return self.ok


class AlertSweepTest(_DBFixture):
    def _worker(self, name, *, silent_minutes, enabled=True):
        stamp = (datetime.now(timezone.utc)
                 - timedelta(minutes=silent_minutes)).isoformat()
        self.db.upsert_worker(name, base_url=f"http://{name}:8265", enabled=enabled)
        with self.db._tx() as conn:
            conn.execute("UPDATE download_workers SET last_seen = ? WHERE name = ?",
                         (stamp, name))

    def test_a_newly_silent_worker_alerts_once(self):
        self._worker("stack2", silent_minutes=45)
        n = _Notifier()
        first = fleet.alert_sweep(self.db, _FakeSettings(**_ON), notifier=n)
        self.assertEqual([a["kind"] for a in first], ["down"])
        self.assertEqual(len(n.sent), 1)
        self.assertIn("stack2", n.sent[0][1])

        # ...and the SECOND sweep says nothing, because nothing changed.
        second = fleet.alert_sweep(self.db, _FakeSettings(**_ON), notifier=n)
        self.assertEqual(second, [])
        self.assertEqual(len(n.sent), 1)

    def test_a_recovered_worker_alerts_once_then_goes_quiet(self):
        self._worker("stack2", silent_minutes=45)
        n = _Notifier()
        fleet.alert_sweep(self.db, _FakeSettings(**_ON), notifier=n)
        self._worker("stack2", silent_minutes=0)          # it came back
        rec = fleet.alert_sweep(self.db, _FakeSettings(**_ON), notifier=n)
        self.assertEqual([a["kind"] for a in rec], ["recovered"])
        self.assertEqual(len(n.sent), 2)
        again = fleet.alert_sweep(self.db, _FakeSettings(**_ON), notifier=n)
        self.assertEqual(again, [])
        self.assertEqual(len(n.sent), 2)

    def test_a_healthy_worker_never_alerts(self):
        self._worker("stack1", silent_minutes=1)
        n = _Notifier()
        self.assertEqual(fleet.alert_sweep(self.db, _FakeSettings(**_ON), notifier=n), [])
        self.assertEqual(n.sent, [])

    def test_a_disabled_worker_never_alerts(self):
        """An operator who took a stack out does not want telling about it. An
        alert that fires for an intended state teaches people to ignore it."""
        self._worker("stack2", silent_minutes=45, enabled=False)
        n = _Notifier()
        self.assertEqual(fleet.alert_sweep(self.db, _FakeSettings(**_ON), notifier=n), [])
        self.assertEqual(n.sent, [])

    def test_alerting_is_OFF_unless_switched_on(self):
        """The default is off. Setting SEEKR_NTFY_URL for some other purpose
        must not silently start paging somebody about download stacks."""
        self._worker("stack2", silent_minutes=45)
        n = _Notifier()
        unset = {"SEEKR_NTFY_URL": "https://ntfy.sh/x"}   # no switch at all
        self.assertEqual(
            fleet.alert_sweep(self.db, _FakeSettings(**unset), notifier=n), [])
        self.assertEqual(n.sent, [])

    def test_the_feature_switch_turns_it_off(self):
        self._worker("stack2", silent_minutes=45)
        n = _Notifier()
        off = dict(_ON, SEEKR_ALERT_ON_WORKER_DOWN="0")
        self.assertEqual(fleet.alert_sweep(self.db, _FakeSettings(**off), notifier=n), [])
        self.assertEqual(n.sent, [])

    def test_no_ntfy_url_means_no_sweep_at_all(self):
        self._worker("stack2", silent_minutes=45)
        n = _Notifier()
        none = {"SEEKR_ALERT_ON_WORKER_DOWN": "1"}
        self.assertEqual(fleet.alert_sweep(self.db, _FakeSettings(**none), notifier=n), [])
        self.assertEqual(n.sent, [])

    def test_a_failed_send_is_NOT_recorded_as_said(self):
        """Otherwise one ntfy blip loses the alert for ever: the state would say
        'down' was announced, and the transition never happens again."""
        self._worker("stack2", silent_minutes=45)
        failing = _Notifier(ok=False)
        fleet.alert_sweep(self.db, _FakeSettings(**_ON), notifier=failing)
        self.assertIsNone(self.db.get_alert_state("worker:stack2"))

        working = _Notifier()
        fleet.alert_sweep(self.db, _FakeSettings(**_ON), notifier=working)
        self.assertEqual(len(working.sent), 1)

    def test_a_raising_notifier_cannot_break_the_sweep(self):
        """The sweep runs on a background thread. An exception out of it would
        kill that thread and silence every future alert -- the failure the
        alert exists to prevent, caused by the alert."""
        self._worker("stack2", silent_minutes=45)

        def _boom(*a, **k):
            raise RuntimeError("notifier exploded")

        self.assertEqual(fleet.alert_sweep(self.db, _FakeSettings(**_ON),
                                           notifier=_boom), [])

    def test_a_worker_the_operator_never_REGISTERED_does_not_alert(self):
        """touch_worker creates a row for ANY name that calls a claim endpoint,
        enabled, with an empty base_url. Those belong in the PANEL -- an
        unexpected stack is exactly what an operator needs to see -- but one
        typo'd worker name in one API call would otherwise alert for ever.

        MEASURED 2026-09-01: two rows named `x` and `probeResume`, left by
        ad-hoc curl calls while testing an endpoint, were being reported as
        stalled download stacks. An alert that fires for something nobody
        deployed is how people learn to ignore the alert.
        """
        self._worker("stack2", silent_minutes=45)
        # A row as touch_worker leaves it: enabled, silent, NO base_url.
        self.db.touch_worker("typo-in-a-curl")
        with self.db._tx() as conn:
            conn.execute("UPDATE download_workers SET last_seen = ? "
                         "WHERE name = 'typo-in-a-curl'",
                         ((datetime.now(timezone.utc)
                           - timedelta(minutes=90)).isoformat(),))
        n = _Notifier()
        sent = fleet.alert_sweep(self.db, _FakeSettings(**_ON), notifier=n)
        self.assertEqual([a["key"] for a in sent], ["worker:stack2"])

    def test_stale_workers_itself_still_reports_the_unregistered_one(self):
        """The PANEL keeps showing it. Only alerting is narrowed -- narrowing
        the detection too would hide a stack that is claiming but was never
        registered, which is a thing an operator wants to see."""
        self.db.touch_worker("typo-in-a-curl")
        with self.db._tx() as conn:
            conn.execute("UPDATE download_workers SET last_seen = ? "
                         "WHERE name = 'typo-in-a-curl'",
                         ((datetime.now(timezone.utc)
                           - timedelta(minutes=90)).isoformat(),))
        names = [w["name"] for w in fleet.stale_workers(self.db)]
        self.assertIn("typo-in-a-curl", names)

    def test_forgetting_a_DOWN_worker_does_not_silence_it_for_ever(self):
        """A worker forgotten while marked down leaves its fleet_alerts row
        behind. Re-register that name later and the sweep reads `was == "down"`
        for a worker nobody has heard from since -- so the transition never
        happens again and it NEVER alerts, silently, for the life of the
        deployment. The registry row is gone; the memory of what was said about
        it must go too.
        """
        self._worker("stack2", silent_minutes=45)
        n = _Notifier()
        fleet.alert_sweep(self.db, _FakeSettings(**_ON), notifier=n)
        self.assertEqual(len(n.sent), 1)

        # The operator removes the stack, then later puts it back.
        self.db.forget_worker("stack2")
        self.assertIsNone(self.db.get_alert_state("worker:stack2"))

        self._worker("stack2", silent_minutes=45)
        again = fleet.alert_sweep(self.db, _FakeSettings(**_ON), notifier=n)
        self.assertEqual([a["kind"] for a in again], ["down"])
        self.assertEqual(len(n.sent), 2)

    def test_two_processes_sweeping_at_once_alert_ONCE(self):
        """Two Seekr processes against one DB would each see the transition and
        each send, so the operator gets the same page twice -- and N times for
        N processes. The sweep takes a short lock; the loser does nothing.

        Simulated by running two sweeps with no intervening state change, which
        is what concurrency looks like from the DB's point of view: the second
        sweep must find the lock held and decline.
        """
        self._worker("stack2", silent_minutes=45)

        # The first sweep's notifier FAILS, so it records nothing -- the state
        # is exactly as it was and the second sweep has every reason to alert.
        # That is what makes this a test of the LOCK: with the lock removed the
        # second sweep does alert, which an already-announced first sweep would
        # have hidden. (Checked: the first version of this test passed with the
        # lock deleted, because the second sweep had nothing left to say.)
        failed = _Notifier(ok=False)
        fleet.alert_sweep(self.db, _FakeSettings(**_ON), notifier=failed,
                          release_lock=False)
        self.assertEqual(len(failed.sent), 1)
        self.assertIsNone(self.db.get_alert_state("worker:stack2"))

        working = _Notifier()
        second = fleet.alert_sweep(self.db, _FakeSettings(**_ON), notifier=working)
        self.assertEqual(second, [], "a concurrent sweep ran while one held the lock")
        self.assertEqual(working.sent, [])

    def test_a_lock_left_behind_by_a_crash_is_reclaimed(self):
        """A process that dies holding the lock must not silence alerting for
        ever. The lock ages out; it is a guard against a stampede, not a
        distributed mutex."""
        self._worker("stack2", silent_minutes=45)
        # A lock stamped long ago, as a crashed process would leave.
        self.db.set_alert_state(
            "sweep:lock",
            (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat())
        n = _Notifier()
        got = fleet.alert_sweep(self.db, _FakeSettings(**_ON), notifier=n)
        self.assertEqual([a["kind"] for a in got], ["down"])

    def test_the_lock_is_released_so_the_next_sweep_runs(self):
        self._worker("stack1", silent_minutes=1)
        s = _FakeSettings(**_ON)
        fleet.alert_sweep(self.db, s, notifier=_Notifier())
        self.assertIsNone(self.db.get_alert_state("sweep:lock"))

    def test_the_message_names_the_worker_and_how_long(self):
        self._worker("stack2", silent_minutes=45)
        n = _Notifier()
        fleet.alert_sweep(self.db, _FakeSettings(**_ON), notifier=n)
        _title, message = n.sent[0]
        self.assertIn("stack2", message)
        self.assertIn("45", message)          # minutes of silence, rounded


class SweepLoopTest(unittest.TestCase):
    """The daemon thread that runs the sweep, modelled on the claim reaper."""

    def test_a_sweep_that_raises_does_not_propagate(self):
        """_reap_claims_once's rule: a background thread that dies takes the
        feature with it for the life of the process, and nothing says so."""
        import main
        with unittest.mock.patch("main.fleet.alert_sweep",
                                 side_effect=RuntimeError("boom")):
            self.assertEqual(main._fleet_alert_once(), 0)

    def test_it_reports_how_many_alerts_it_sent(self):
        import main
        with unittest.mock.patch("main.fleet.alert_sweep",
                                 return_value=[{"kind": "down", "message": "a"},
                                               {"kind": "down", "message": "b"}]):
            self.assertEqual(main._fleet_alert_once(), 2)

    def test_the_interval_is_shorter_than_the_silence_threshold(self):
        """A sweep slower than the threshold would let a stack be down for two
        thresholds before anybody heard. Pinned as a relationship, not a
        number, so tuning one forces a look at the other."""
        import main
        self.assertLess(main.FLEET_ALERT_INTERVAL_SECONDS,
                        fleet.STALE_WORKER_SECONDS)
