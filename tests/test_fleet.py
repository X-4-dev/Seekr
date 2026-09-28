"""Worker resolution and downloader fan-out (fleet phase 2)."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock

import fleet
from db import Database


class _FakeSettings:
    """Stands in for settings_catalog: only resolve_effective is used."""

    def __init__(self, **values):
        self._values = values

    def resolve_effective(self, db, key):
        return self._values.get(key)


class _DBFixture(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db = Database(str(Path(self._tmp.name) / "test.db"))
        self.db.init()

    def tearDown(self):
        self.db.close()
        self._tmp.cleanup()


class ResolveWorkersTest(_DBFixture):
    def test_an_empty_registry_falls_back_to_soularr_url(self):
        """A deployment that never touches the registry must behave exactly as
        it does today. This is the whole back-compat contract."""
        s = _FakeSettings(SOULARR_URL="http://old:8265", SOULARR_API_KEY="k")
        got = fleet.resolve_workers(self.db, s)
        self.assertEqual(got, [fleet.Worker("default", "http://old:8265", "k", registered=False)])

    def test_no_registry_and_no_setting_is_no_workers(self):
        s = _FakeSettings()
        self.assertEqual(fleet.resolve_workers(self.db, s), [])

    def test_registry_rows_with_a_base_url_win(self):
        self.db.upsert_worker("s1", base_url="http://a:8265", api_key="ka")
        self.db.upsert_worker("s2", base_url="http://b:8265", api_key="kb")
        s = _FakeSettings(SOULARR_URL="http://old:8265")
        got = fleet.resolve_workers(self.db, s)
        self.assertEqual([w.name for w in got], ["s1", "s2"])

    def test_a_row_without_a_base_url_is_not_reachable_so_not_a_worker(self):
        """touch_worker creates rows for stacks that claim before being
        registered. They belong in the fleet VIEW but cannot be queried, so
        they must not enter the fan-out and appear as 'unreachable'."""
        self.db.touch_worker("surprise")
        s = _FakeSettings(SOULARR_URL="http://old:8265")
        got = fleet.resolve_workers(self.db, s)
        self.assertEqual(got, [fleet.Worker("default", "http://old:8265", "", registered=False)])

    def test_a_disabled_worker_is_excluded(self):
        self.db.upsert_worker("s1", base_url="http://a:8265")
        self.db.upsert_worker("s2", base_url="http://b:8265", enabled=False)
        s = _FakeSettings()
        self.assertEqual([w.name for w in fleet.resolve_workers(self.db, s)],
                         ["s1"])


class FanOutTest(unittest.TestCase):
    def test_every_worker_is_called_and_keyed_by_name(self):
        workers = [fleet.Worker("a", "http://a", ""),
                   fleet.Worker("b", "http://b", "")]
        got = fleet.fan_out(workers, lambda w: {"url": w.base_url})
        self.assertEqual(got, {"a": {"url": "http://a"},
                               "b": {"url": "http://b"}})

    def test_no_workers_is_an_empty_mapping_not_an_error(self):
        self.assertEqual(fleet.fan_out([], lambda w: {}), {})

    def test_one_raising_worker_does_not_take_down_the_others(self):
        """downloader.py's functions never raise, so this is a backstop -- but
        the status panel polls, and one malformed worker must not blank the
        page for the rest of the fleet."""
        def call(w):
            if w.name == "bad":
                raise RuntimeError("boom")
            return {"ok": True}

        workers = [fleet.Worker("good", "http://g", ""),
                   fleet.Worker("bad", "http://b", "")]
        got = fleet.fan_out(workers, call)
        self.assertEqual(got["good"], {"ok": True})
        self.assertFalse(got["bad"]["reachable"])
        self.assertIn("boom", got["bad"]["error"])


class FleetStatusTest(_DBFixture):
    def _settings(self):
        return _FakeSettings(SOULARR_URL="http://old:8265")

    def test_unconfigured_reads_as_the_existing_single_worker_shape(self):
        """web.py's panel reads flat keys. An empty fleet must render as the
        same 'not configured' state a single deployment shows today."""
        got = fleet.status(self.db, _FakeSettings(), status_fn=MagicMock())
        self.assertFalse(got["configured"])
        self.assertFalse(got["reachable"])
        self.assertEqual(got["workers"], {})

    def test_one_healthy_worker_reports_reachable(self):
        fn = MagicMock(return_value={"configured": True, "reachable": True,
                                     "heartbeat_age": 3, "stale": False})
        got = fleet.status(self.db, self._settings(), status_fn=fn)
        self.assertTrue(got["reachable"])
        self.assertEqual(got["worker_count"], 1)
        self.assertIn("default", got["workers"])

    def test_the_pool_is_healthy_while_ANY_worker_is(self):
        """Spec 7.2. A single dead stack must never read as a total outage --
        at N=2 that would be a 50% capacity loss reported as 100%."""
        self.db.upsert_worker("up", base_url="http://a")
        self.db.upsert_worker("down", base_url="http://b")

        def fn(base_url, **kw):
            ok = base_url == "http://a"
            return {"configured": True, "reachable": ok,
                    "error": None if ok else "connection refused"}

        got = fleet.status(self.db, _FakeSettings(),
                           status_fn=lambda b, **kw: fn(b, **kw))
        self.assertTrue(got["reachable"], got)
        self.assertFalse(got["workers"]["down"]["reachable"])
        self.assertTrue(got["workers"]["up"]["reachable"])

    def test_every_worker_down_reads_as_down(self):
        self.db.upsert_worker("a", base_url="http://a")
        self.db.upsert_worker("b", base_url="http://b")
        fn = MagicMock(return_value={"configured": True, "reachable": False,
                                     "error": "connection refused"})
        got = fleet.status(self.db, _FakeSettings(), status_fn=fn)
        self.assertFalse(got["reachable"])

    def test_the_pool_error_names_how_many_are_down(self):
        """'1 of 2 stacks unreachable' is actionable; 'connection refused'
        copied from whichever worker answered last is not."""
        self.db.upsert_worker("up", base_url="http://a")
        self.db.upsert_worker("down", base_url="http://b")
        got = fleet.status(
            self.db, _FakeSettings(),
            status_fn=lambda b, **kw: {
                "configured": True, "reachable": b == "http://a"})
        self.assertIn("1 of 2", got["error"])


class PoolFlatShapeTest(_DBFixture):
    """The pool view keeps the shape downloader.status returns for one stack.

    web.py's `_downloader_view` is an ALLOWLIST reading flat keys -- `exists`,
    `state`, `version`, `force_import`, the gauges. A pool dict carrying only
    configured/reachable would silently render every fleet as "No daemon",
    which is why these live here and not only in the web-route tests.
    """

    _LIVE = {"configured": True, "reachable": True, "exists": True,
             "state": "running", "heartbeat_age": 4.0, "stale": False,
             "admitted": 3, "transferring": 2, "pending": 17,
             "version": "abc1234"}

    def test_a_single_worker_pool_keeps_every_flat_key(self):
        got = fleet.status(self.db, _FakeSettings(SOULARR_URL="http://a"),
                           status_fn=lambda b, **kw: dict(self._LIVE))
        for key, value in self._LIVE.items():
            self.assertEqual(got[key], value, key)

    def test_the_gauges_are_summed_across_reachable_workers(self):
        """At N=2 one stack's `pending` is half the answer, and the panel has
        no other place to say so."""
        self.db.upsert_worker("a", base_url="http://a")
        self.db.upsert_worker("b", base_url="http://b")
        got = fleet.status(
            self.db, _FakeSettings(),
            status_fn=lambda b, **kw: dict(self._LIVE, pending=17 if
                                           b == "http://a" else 3))
        self.assertEqual(got["pending"], 20)
        self.assertEqual(got["admitted"], 6)

    def test_an_unreachable_worker_contributes_nothing_to_the_gauges(self):
        self.db.upsert_worker("a", base_url="http://a")
        self.db.upsert_worker("b", base_url="http://b")

        def fn(base_url, **kw):
            if base_url == "http://b":
                return {"configured": True, "reachable": False,
                        "error": "connection refused", "pending": 99}
            return dict(self._LIVE)

        got = fleet.status(self.db, _FakeSettings(), status_fn=fn)
        self.assertEqual(got["pending"], 17)

    def test_a_gauge_no_worker_reports_stays_absent(self):
        """Absent renders '—' in the panel; 0 renders '0'. A Soularr build
        that predates a field must keep reading '—', not claim an empty tail."""
        self.assertNotIn("importing", self._LIVE)
        got = fleet.status(self.db, _FakeSettings(SOULARR_URL="http://a"),
                           status_fn=lambda b, **kw: dict(self._LIVE))
        self.assertNotIn("importing", got)

    def test_the_pool_is_stale_only_when_every_live_worker_is(self):
        """One frozen daemon beside a healthy one is not a dead pool -- the
        panel renders `stale` as 'Down' regardless of state."""
        self.db.upsert_worker("a", base_url="http://a")
        self.db.upsert_worker("b", base_url="http://b")
        got = fleet.status(
            self.db, _FakeSettings(),
            status_fn=lambda b, **kw: dict(self._LIVE,
                                           stale=b == "http://b",
                                           heartbeat_age=5000.0
                                           if b == "http://b" else 4.0))
        self.assertFalse(got["stale"])
        self.assertEqual(got["heartbeat_age"], 4.0)   # the freshest, not the worst

    def test_every_worker_stale_is_a_stale_pool(self):
        self.db.upsert_worker("a", base_url="http://a")
        self.db.upsert_worker("b", base_url="http://b")
        got = fleet.status(self.db, _FakeSettings(),
                           status_fn=lambda b, **kw: dict(self._LIVE,
                                                          stale=True))
        self.assertTrue(got["stale"])


class FleetQueueTest(_DBFixture):
    def setUp(self):
        super().setUp()
        self.db.upsert_worker("s1", base_url="http://a")
        self.db.upsert_worker("s2", base_url="http://b")

    def _queue_fn(self, mapping):
        def fn(base_url, api_key=None, **kw):
            return {"configured": True, "reachable": True, "supported": True,
                    "albums": mapping.get(base_url, []), "error": None}
        return fn

    def test_albums_from_every_worker_are_unioned(self):
        got = fleet.queue(self.db, _FakeSettings(), queue_fn=self._queue_fn({
            "http://a": [{"album_id": 1}],
            "http://b": [{"album_id": 2}],
        }))
        self.assertEqual(sorted(a["album_id"] for a in got["albums"]), [1, 2])

    def test_every_album_carries_its_worker(self):
        """The Queue page's whole reason for this change: 'which stack is
        pulling this album'. An untagged union is strictly less useful than the
        single-stack view it replaces."""
        got = fleet.queue(self.db, _FakeSettings(), queue_fn=self._queue_fn({
            "http://a": [{"album_id": 1}],
            "http://b": [{"album_id": 2}],
        }))
        by_id = {a["album_id"]: a["worker"] for a in got["albums"]}
        self.assertEqual(by_id, {1: "s1", 2: "s2"})

    def test_a_worker_with_no_live_state_does_not_hide_the_others(self):
        def fn(base_url, api_key=None, **kw):
            if base_url == "http://b":
                return {"configured": True, "reachable": True,
                        "supported": False, "albums": [],
                        "error": "this Soularr has no /api/queue"}
            return {"configured": True, "reachable": True, "supported": True,
                    "albums": [{"album_id": 1}], "error": None}

        got = fleet.queue(self.db, _FakeSettings(), queue_fn=fn)
        self.assertTrue(got["supported"])
        self.assertEqual([a["album_id"] for a in got["albums"]], [1])

    def test_supported_is_false_only_when_no_worker_supports_it(self):
        got = fleet.queue(self.db, _FakeSettings(), queue_fn=lambda b, a=None, **k: {
            "configured": True, "reachable": True, "supported": False,
            "albums": [], "error": "no /api/queue"})
        self.assertFalse(got["supported"])

    def test_a_workers_own_dict_is_never_mutated(self):
        """The per-worker breakdown is rendered too; tagging albums in place
        would put a `worker` key inside the worker's own payload."""
        payload = {"album_id": 1}
        got = fleet.queue(self.db, _FakeSettings(),
                          queue_fn=self._queue_fn({"http://a": [payload]}))
        self.assertNotIn("worker", payload)
        self.assertEqual(got["albums"][0]["worker"], "s1")

    def test_a_reachable_workers_own_error_still_reaches_the_page(self):
        """A stale or too-old snapshot is reported by the WORKER, not by the
        pool: nothing is unreachable, so the pool has no message of its own,
        and swallowing the worker's would leave the Queue page's notice blank.
        """
        self.db.forget_worker("s2")
        got = fleet.queue(self.db, _FakeSettings(), queue_fn=lambda b, a=None, **k: {
            "configured": True, "reachable": True, "supported": True,
            "albums": [], "stale": True,
            "error": "the downloader stopped reporting its queue"})
        self.assertIn("stopped reporting", got["error"])
        self.assertTrue(got["stale"])

    def test_the_pool_is_stale_only_when_every_live_worker_is(self):
        def fn(base_url, api_key=None, **kw):
            return {"configured": True, "reachable": True, "supported": True,
                    "albums": [], "stale": base_url == "http://b",
                    "error": None}

        got = fleet.queue(self.db, _FakeSettings(), queue_fn=fn)
        self.assertFalse(got["stale"])

    def test_unknown_staleness_is_not_staleness(self):
        """downloader.queue reports stale=None for 'cannot tell'. Treating
        that as stale would cost the operator the live column for nothing."""
        got = fleet.queue(self.db, _FakeSettings(), queue_fn=lambda b, a=None, **k: {
            "configured": True, "reachable": True, "supported": True,
            "albums": [], "stale": None, "error": None})
        self.assertFalse(got["stale"])

    def test_an_empty_fleet_reports_what_the_single_stack_layer_reports(self):
        """No workers IS an unconfigured downloader, and downloader.py already
        owns that wording -- the Queue page renders it verbatim."""
        self.db.forget_worker("s1")
        self.db.forget_worker("s2")
        seen = []

        def fn(base_url, api_key=None, **kw):
            seen.append((base_url, api_key))
            return {"configured": False, "reachable": False,
                    "supported": False, "albums": [],
                    "error": "downloader not configured: set SOULARR_URL"}

        got = fleet.queue(self.db, _FakeSettings(), queue_fn=fn)
        self.assertEqual(seen, [(None, None)])
        self.assertFalse(got["configured"])
        self.assertEqual(got["worker_count"], 0)
        self.assertIn("set SOULARR_URL", got["error"])


class FleetCommandTest(_DBFixture):
    def setUp(self):
        super().setUp()
        self.db.upsert_worker("s1", base_url="http://a", api_key="ka")
        self.db.upsert_worker("s2", base_url="http://b", api_key="kb")

    def test_a_command_reaches_every_worker_by_default(self):
        seen = []

        def fn(base_url, api_key, action):
            seen.append((base_url, action))
            return 200, {"status": "ok"}

        code, body = fleet.command(self.db, _FakeSettings(), "pause",
                                   command_fn=fn)
        self.assertEqual(code, 200)
        self.assertEqual(sorted(u for u, _ in seen), ["http://a", "http://b"])
        self.assertEqual(body["ok"], 2)

    def test_a_worker_selector_targets_exactly_one(self):
        seen = []

        def fn(base_url, api_key, action):
            seen.append(base_url)
            return 200, {"status": "ok"}

        fleet.command(self.db, _FakeSettings(), "pause", worker="s2",
                      command_fn=fn)
        self.assertEqual(seen, ["http://b"])

    def test_an_unknown_worker_is_a_404_not_a_silent_no_op(self):
        """Pausing a typo'd worker name must not report success -- an operator
        would believe a stack was paused while it kept downloading."""
        code, body = fleet.command(self.db, _FakeSettings(), "pause",
                                   worker="nope",
                                   command_fn=MagicMock())
        self.assertEqual(code, 404)

    def test_a_partial_failure_is_reported_as_partial(self):
        """207, not 200 and not 502: some stacks took the command and some did
        not, and an operator must be able to tell that from both."""
        def fn(base_url, api_key, action):
            if base_url == "http://b":
                return 502, {"error": "unreachable"}
            return 200, {"status": "ok"}

        code, body = fleet.command(self.db, _FakeSettings(), "pause",
                                   command_fn=fn)
        self.assertEqual(code, 207)
        self.assertEqual(body["ok"], 1)
        self.assertEqual(body["failed"], ["s2"])

    def test_every_worker_failing_is_a_502(self):
        code, body = fleet.command(
            self.db, _FakeSettings(), "pause",
            command_fn=lambda b, k, a: (502, {"error": "down"}))
        self.assertEqual(code, 502)

    def test_one_stacks_own_reason_survives(self):
        """At N=1 "1 of 1 stack(s) did not accept 'pause'" tells an operator
        nothing they did not already know, and hides the reason that would."""
        self.db.forget_worker("s2")
        _, body = fleet.command(
            self.db, _FakeSettings(), "pause",
            command_fn=lambda b, k, a: (502, {
                "ok": False, "error": "Soularr unreachable: timed out"}))
        self.assertEqual(body["error"], "Soularr unreachable: timed out")

    def test_a_fleets_error_leads_with_the_shape_and_names_each_reason(self):
        def fn(base_url, api_key, action):
            if base_url == "http://b":
                return 502, {"ok": False, "error": "timed out"}
            return 200, {"ok": True}

        _, body = fleet.command(self.db, _FakeSettings(), "pause",
                                command_fn=fn)
        self.assertIn("1 of 2", body["error"])
        self.assertIn("s2 (timed out)", body["error"])

    def test_a_raising_worker_counts_as_failed(self):
        """fan_out's backstop returns a dict with no `code`. It must not be
        mistaken for a success -- an operator would read a crashed call as a
        stack that accepted the command."""
        def fn(base_url, api_key, action):
            if base_url == "http://b":
                raise RuntimeError("boom")
            return 200, {"status": "ok"}

        code, body = fleet.command(self.db, _FakeSettings(), "pause",
                                   command_fn=fn)
        self.assertEqual(code, 207)
        self.assertEqual(body["failed"], ["s2"])


class FleetStatsTest(_DBFixture):
    def setUp(self):
        super().setUp()
        self.db.upsert_worker("s1", base_url="http://a")
        self.db.upsert_worker("s2", base_url="http://b")

    def test_numeric_totals_are_summed_across_workers(self):
        def fn(base_url, api_key, window=None, **kw):
            n = 3 if base_url == "http://a" else 4
            return {"configured": True, "reachable": True,
                    "totals": {"imported": n, "failed": 1}}

        got = fleet.stats(self.db, _FakeSettings(), stats_fn=fn)
        self.assertEqual(got["totals"]["imported"], 7)
        self.assertEqual(got["totals"]["failed"], 2)

    def test_the_per_worker_breakdown_survives(self):
        """'Which stack is actually producing' is the first question a fleet
        invites, and a summed total cannot answer it."""
        def fn(base_url, api_key, window=None, **kw):
            n = 3 if base_url == "http://a" else 4
            return {"configured": True, "reachable": True,
                    "totals": {"imported": n}}

        got = fleet.stats(self.db, _FakeSettings(), stats_fn=fn)
        self.assertEqual(got["workers"]["s1"]["totals"]["imported"], 3)
        self.assertEqual(got["workers"]["s2"]["totals"]["imported"], 4)

    def test_an_unreachable_worker_contributes_nothing_but_is_listed(self):
        """It must not silently vanish from the breakdown: a stack producing
        zero and a stack Seekr cannot reach look identical in a total, and are
        completely different problems."""
        def fn(base_url, api_key, window=None, **kw):
            if base_url == "http://b":
                return {"configured": True, "reachable": False,
                        "error": "connection refused"}
            return {"configured": True, "reachable": True,
                    "totals": {"imported": 3}}

        got = fleet.stats(self.db, _FakeSettings(), stats_fn=fn)
        self.assertEqual(got["totals"]["imported"], 3)
        self.assertIn("s2", got["workers"])
        self.assertFalse(got["workers"]["s2"]["reachable"])

    def test_non_numeric_values_are_not_summed(self):
        """Summing must never invent a value. A string or a list in totals is
        left out rather than concatenated into nonsense."""
        def fn(base_url, api_key, window=None, **kw):
            return {"configured": True, "reachable": True,
                    "totals": {"imported": 1, "window": "24h"}}

        got = fleet.stats(self.db, _FakeSettings(), stats_fn=fn)
        self.assertEqual(got["totals"]["imported"], 2)
        self.assertNotIn("window", got["totals"])

    def test_the_window_is_forwarded_to_every_worker(self):
        seen = []

        def fn(base_url, api_key, window=None, **kw):
            seen.append(window)
            return {"configured": True, "reachable": True, "totals": {}}

        fleet.stats(self.db, _FakeSettings(), window="7d", stats_fn=fn)
        self.assertEqual(seen, ["7d", "7d"])

    def test_no_workers_reports_what_the_single_stack_layer_reports(self):
        """As with queue() and command(): downloader.py owns the wording for
        an unconfigured downloader, so the stats page renders it verbatim."""
        self.db.forget_worker("s1")
        self.db.forget_worker("s2")
        seen = []

        def fn(base_url, api_key, window=None, **kw):
            seen.append((base_url, api_key))
            return {"configured": False, "reachable": False,
                    "error": "downloader not configured: set SOULARR_URL"}

        got = fleet.stats(self.db, _FakeSettings(), stats_fn=fn)
        self.assertEqual(seen, [(None, None)])
        self.assertEqual(got["totals"], {})
        self.assertFalse(got["reachable"])
        self.assertEqual(got["worker_count"], 0)
        self.assertIn("set SOULARR_URL", got["error"])


try:
    from starlette.testclient import TestClient
    _HAS_TESTCLIENT = True
except ImportError:                                   # pragma: no cover
    _HAS_TESTCLIENT = False

_KEY = "testkey"
_HEADERS = {"X-API-Key": _KEY}


@unittest.skipUnless(_HAS_TESTCLIENT, "httpx/TestClient not installed")
class FleetRoutesTest(_DBFixture):
    """The registry CRUD and the fleet-shaped downloader endpoints.

    Every request carries X-API-Key: /downloader is in webauth's
    _PROTECTED_API_PREFIXES, so it is never open to an anonymous caller even
    when SEEKR_API_KEY is unset. The registry inherits that boundary -- it
    holds each stack's api_key.
    """

    def setUp(self):
        super().setUp()
        import main
        self._main = main
        self._saved = (main.db, main.SEEKR_API_KEY)
        main.db = self.db
        main.SEEKR_API_KEY = _KEY
        self.client = TestClient(main.app)

    def tearDown(self):
        self._main.db, self._main.SEEKR_API_KEY = self._saved
        super().tearDown()

    def test_the_registry_is_never_open_to_an_anonymous_caller(self):
        """It holds every stack's api_key and drives their run/pause/import."""
        self.assertEqual(self.client.get("/downloader/workers").status_code,
                         403)

    def test_workers_can_be_registered_listed_and_forgotten(self):
        r = self.client.put("/downloader/workers/s1", headers=_HEADERS,
                            json={"base_url": "http://a:8265", "api_key": "k"})
        self.assertEqual(r.status_code, 200)
        listed = self.client.get("/downloader/workers",
                                 headers=_HEADERS).json()["workers"]
        self.assertEqual([w["name"] for w in listed], ["s1"])
        self.assertEqual(self.client.delete("/downloader/workers/s1",
                                            headers=_HEADERS).status_code, 200)
        self.assertEqual(self.client.delete("/downloader/workers/s1",
                                            headers=_HEADERS).status_code, 404)

    def test_the_api_key_is_never_listed_back(self):
        """It is a secret in the settings catalogue (KIND_SECRET) and must not
        become readable just because it moved into a table."""
        self.client.put("/downloader/workers/s1", headers=_HEADERS,
                        json={"base_url": "http://a", "api_key": "supersecret"})
        body = self.client.get("/downloader/workers", headers=_HEADERS).text
        self.assertNotIn("supersecret", body)
        listed = self.client.get("/downloader/workers",
                                 headers=_HEADERS).json()["workers"]
        self.assertTrue(listed[0]["has_api_key"])

    def test_a_put_naming_only_enabled_keeps_the_base_url(self):
        """The operator-facing half of the None-means-unchanged rule: a PUT
        that disables a stack must not silently disconnect it."""
        self.client.put("/downloader/workers/s1", headers=_HEADERS,
                        json={"base_url": "http://a", "api_key": "k"})
        self.client.put("/downloader/workers/s1", headers=_HEADERS,
                        json={"enabled": False})
        row = self.db.list_workers()[0]
        self.assertEqual(row["base_url"], "http://a")
        self.assertEqual(row["enabled"], 0)

    def test_status_is_always_200_even_with_no_workers(self):
        r = self.client.get("/downloader/status", headers=_HEADERS)
        self.assertEqual(r.status_code, 200)
        self.assertFalse(r.json()["reachable"])

    def test_status_is_fleet_shaped(self):
        r = self.client.get("/downloader/status", headers=_HEADERS).json()
        self.assertIn("workers", r)
        self.assertIn("worker_count", r)

    def test_a_blank_worker_name_is_rejected(self):
        self.assertEqual(
            self.client.put("/downloader/workers/%20", headers=_HEADERS,
                            json={"base_url": "http://a"}).status_code, 422)

    def test_a_command_takes_an_optional_worker_selector(self):
        """?worker= is how an operator pauses ONE stack. A name that is not a
        registered, enabled, reachable worker is a 404, never a quiet no-op."""
        r = self.client.post("/downloader/pause?worker=nope", headers=_HEADERS)
        self.assertEqual(r.status_code, 404)


class CommandConfigurationFaultTest(_DBFixture):
    """A configuration fault is not a bad gateway.

    downloader.command answers the single-stack version of "you have not set
    SOULARR_API_KEY" with a 400. Flattening that to 502 because the fleet layer
    only knows "nobody accepted it" would send an operator hunting for a dead
    host that does not exist.
    """

    def test_no_workers_at_all_reports_what_the_single_stack_layer_reports(self):
        """It asks downloader.command with no URL rather than inventing a
        second wording, so the 400 and its message stay identical to the
        single-stack answer an operator already knows."""
        seen = []

        def fn(base_url, api_key, action):
            seen.append((base_url, api_key, action))
            return 400, {"ok": False, "configured": False,
                         "error": "downloader not configured: set SOULARR_URL"}

        code, body = fleet.command(self.db, _FakeSettings(), "pause",
                                   command_fn=fn)
        self.assertEqual(seen, [(None, None, "pause")])
        self.assertEqual(code, 400)
        self.assertFalse(body["ok"])
        self.assertIn("set SOULARR_URL", body["error"])

    def test_a_unanimous_4xx_is_carried_up(self):
        self.db.upsert_worker("s1", base_url="http://a")
        self.db.upsert_worker("s2", base_url="http://b")
        code, _ = fleet.command(
            self.db, _FakeSettings(), "pause",
            command_fn=lambda b, k, a: (400, {"ok": False,
                                              "error": "set SOULARR_API_KEY"}))
        self.assertEqual(code, 400)

    def test_a_keyless_registered_stack_is_named_in_the_error(self):
        """F-02 (config drive 2026-09-28): the error said "set SOULARR_API_KEY",
        which an operator reads as Seekr's variable. For a registered stack the
        key is the one the STACK declared, so the error must say so."""
        import downloader
        self.db.upsert_worker("soularr2", base_url="http://b")
        code, body = fleet.command(self.db, _FakeSettings(), "pause",
                                   command_fn=downloader.command)
        self.assertEqual(code, 400)
        err = body["results"]["soularr2"]["body"]["error"]
        self.assertIn("stack soularr2 declared no control key", err)
        self.assertIn("[API] api_key", err)
        self.assertIn("stack soularr2", body["error"])

    def test_the_single_stack_stand_in_keeps_seekrs_wording(self):
        import downloader
        code, body = fleet.command(
            self.db, _FakeSettings(SOULARR_URL="http://a"), "pause",
            command_fn=downloader.command)
        self.assertEqual(code, 400)
        self.assertIn("set SOULARR_API_KEY",
                      body["results"]["default"]["body"]["error"])

    def test_a_rejected_declared_key_names_the_stack_not_seekrs_setting(self):
        """F-02, the 401 path: the stack refused the key it declared. Changing
        SOULARR_API_KEY on Seekr would change nothing."""
        self.db.upsert_worker("soularr2", base_url="http://b", api_key="k")
        _, body = fleet.command(
            self.db, _FakeSettings(), "pause",
            command_fn=lambda b, k, a: (502, {
                "ok": False, "upstream_status": 401,
                "error": "check SOULARR_API_KEY matches"}))
        err = body["results"]["soularr2"]["body"]["error"]
        self.assertIn("stack soularr2 rejected the key it declared", err)
        self.assertNotIn("SOULARR_API_KEY", err)

    def test_queue_and_stats_auth_errors_name_the_stack(self):
        self.db.upsert_worker("soularr2", base_url="http://b")
        auth = {"configured": True, "reachable": True, "auth_error": True,
                "albums": [], "totals": {}, "error": "set SOULARR_API_KEY"}
        q = fleet.queue(self.db, _FakeSettings(),
                        queue_fn=lambda b, a=None, **k: dict(auth))
        st = fleet.stats(self.db, _FakeSettings(),
                         stats_fn=lambda b, a=None, **k: dict(auth))
        for got in (q, st):
            err = got["workers"]["soularr2"]["error"]
            self.assertIn("stack soularr2 declared no control key", err)

    def test_the_stand_in_keeps_seekrs_wording_on_auth_errors(self):
        auth = {"configured": True, "reachable": True, "auth_error": True,
                "albums": [], "error": "set SOULARR_API_KEY"}
        q = fleet.queue(self.db, _FakeSettings(SOULARR_URL="http://a"),
                        queue_fn=lambda b, a=None, **k: dict(auth))
        self.assertEqual(q["workers"]["default"]["error"], "set SOULARR_API_KEY")

    def test_a_mixed_failure_is_still_a_502(self):
        """One stack misconfigured and one unreachable is not one fault."""
        self.db.upsert_worker("s1", base_url="http://a")
        self.db.upsert_worker("s2", base_url="http://b")

        def fn(base_url, api_key, action):
            return (400 if base_url == "http://a" else 502), {"ok": False}

        code, _ = fleet.command(self.db, _FakeSettings(), "pause",
                                command_fn=fn)
        self.assertEqual(code, 502)

    def test_a_unanimous_5xx_stays_a_502(self):
        self.db.upsert_worker("s1", base_url="http://a")
        code, _ = fleet.command(
            self.db, _FakeSettings(), "pause",
            command_fn=lambda b, k, a: (503, {"ok": False}))
        self.assertEqual(code, 502)


class StaleWorkerTest(_DBFixture):
    def _silence(self, name):
        with self.db._tx() as conn:
            conn.execute("UPDATE download_workers "
                         "SET last_seen = '2000-01-01T00:00:00+00:00' "
                         "WHERE name = ?", (name,))

    def test_a_recently_seen_worker_is_not_stale(self):
        self.db.touch_worker("s1")
        self.assertEqual(fleet.stale_workers(self.db), [])

    def test_a_long_silent_worker_is_reported(self):
        self.db.upsert_worker("s1", base_url="http://a")
        self._silence("s1")
        got = fleet.stale_workers(self.db)
        self.assertEqual([w["name"] for w in got], ["s1"])
        self.assertGreater(got[0]["silent_for"], 1800)

    def test_a_disabled_worker_is_never_reported_stale(self):
        """An operator who disabled a stack does not want to be told about it
        every poll -- an alert that fires for an intended state trains people
        to ignore it."""
        self.db.upsert_worker("s1", base_url="http://a", enabled=False)
        self._silence("s1")
        self.assertEqual(fleet.stale_workers(self.db), [])

    def test_an_unparseable_stamp_is_not_evidence_of_silence(self):
        self.db.upsert_worker("s1", base_url="http://a")
        with self.db._tx() as conn:
            conn.execute("UPDATE download_workers SET last_seen = 'junk' "
                         "WHERE name = 's1'")
        self.assertEqual(fleet.stale_workers(self.db), [])

    def test_status_surfaces_stale_workers(self):
        self.db.upsert_worker("s1", base_url="http://a")
        self._silence("s1")
        got = fleet.status(
            self.db, _FakeSettings(),
            status_fn=lambda b, **kw: {"configured": True, "reachable": True})
        self.assertEqual([w["name"] for w in got["stale_workers"]], ["s1"])

    def test_status_always_carries_the_key(self):
        """The panel's allowlist copies it; an absent key would reach the
        template as Undefined and silently hide the warning forever."""
        got = fleet.status(self.db, _FakeSettings(), status_fn=MagicMock())
        self.assertEqual(got["stale_workers"], [])

    def test_a_reachable_but_silent_worker_is_still_reported(self):
        """THE case this exists for. A stack whose API answers but whose daemon
        stopped claiming is the silent half-capacity failure -- reachable looks
        fine, and only last_seen shows it."""
        self.db.upsert_worker("s1", base_url="http://a")
        self._silence("s1")
        got = fleet.status(
            self.db, _FakeSettings(),
            status_fn=lambda b, **kw: {"configured": True, "reachable": True})
        self.assertTrue(got["reachable"])
        self.assertTrue(got["stale_workers"])


class FleetStatsShapeTest(_DBFixture):
    """fleet.stats has to render through templates/_downloader_stats.html,
    which reads flat keys (`ok`, `exists`, `auth_error`, `quality`, `peers`,
    `imports`) exactly as _downloader_view does. Summing the numbers is only
    half the job; the lists have to be merged or the panel silently shows one
    stack's history as though it were the fleet's."""

    _BASE = {"configured": True, "reachable": True, "ok": True, "exists": True,
             "totals": {"imported": 2, "failed": 1}}

    def setUp(self):
        super().setUp()
        self.db.upsert_worker("s1", base_url="http://a")
        self.db.upsert_worker("s2", base_url="http://b")

    def _fn(self, a_extra, b_extra):
        def fn(base_url, api_key, window=None, limit=None, **kw):
            extra = a_extra if base_url == "http://a" else b_extra
            return {**self._BASE, **extra}
        return fn

    def test_the_flat_keys_a_single_stack_returns_survive(self):
        got = fleet.stats(self.db, _FakeSettings(), stats_fn=self._fn({}, {}))
        self.assertTrue(got["ok"])
        self.assertTrue(got["exists"])

    def test_recent_imports_are_merged_newest_first_and_tagged(self):
        """Showing one stack's recent imports as if they were the fleet's
        silently halves the history an operator is reading. The panel keeps
        its size: it shows the FLEET's most recent N, interleaved."""
        got = fleet.stats(self.db, _FakeSettings(), stats_fn=self._fn(
            {"imports": [{"title": "A1", "recorded_at": "2026-08-31T10:00"},
                         {"title": "A2", "recorded_at": "2026-08-31T08:00"}]},
            {"imports": [{"title": "B1", "recorded_at": "2026-08-31T11:00"},
                         {"title": "B2", "recorded_at": "2026-08-31T09:00"}]},
        ))
        self.assertEqual([i["title"] for i in got["imports"]], ["B1", "A1"])
        self.assertEqual([i["worker"] for i in got["imports"]], ["s2", "s1"])

    def test_a_merged_list_is_capped_so_the_panel_does_not_grow_n_times(self):
        a = [{"title": f"a{i}", "recorded_at": f"2026-08-31T0{i}:00:00"}
             for i in range(5)]
        b = [{"title": f"b{i}", "recorded_at": f"2026-08-31T1{i}:00:00"}
             for i in range(5)]
        got = fleet.stats(self.db, _FakeSettings(),
                          stats_fn=self._fn({"imports": a}, {"imports": b}))
        self.assertEqual(len(got["imports"]), 5)

    def test_the_limit_is_forwarded_to_every_worker(self):
        seen = []

        def fn(base_url, api_key, window=None, limit=None, **kw):
            seen.append(limit)
            return {**self._BASE}

        fleet.stats(self.db, _FakeSettings(), limit=250, stats_fn=fn)
        self.assertEqual(seen, [250, 250])

    def test_a_limit_caps_the_merged_list_instead_of_one_stacks_depth(self):
        """Without a limit the merge keeps the longest single stack's list, so
        the panel never grows N times taller than it was designed for. A caller
        that pages has asked for a depth outright: give it the FLEET's newest N,
        not one stack's worth of them."""
        a = [{"title": f"a{i}", "recorded_at": f"2026-08-31T0{i}:00:00"}
             for i in range(5)]
        b = [{"title": f"b{i}", "recorded_at": f"2026-08-31T1{i}:00:00"}
             for i in range(5)]
        got = fleet.stats(self.db, _FakeSettings(), limit=8,
                          stats_fn=self._fn({"imports": a}, {"imports": b}))
        self.assertEqual(len(got["imports"]), 8)

    def test_a_limit_never_pads_beyond_what_the_stacks_returned(self):
        got = fleet.stats(self.db, _FakeSettings(), limit=250,
                          stats_fn=self._fn(
                              {"imports": [{"title": "a",
                                            "recorded_at": "2026-08-31T01:00"}]},
                              {"imports": []}))
        self.assertEqual(len(got["imports"]), 1)

    def test_the_stats_history_review_list_is_merged_like_the_others(self):
        """`review` was the one recent list left un-merged, so the panel showed
        one stack's manual-import history as though it were the fleet's."""
        got = fleet.stats(self.db, _FakeSettings(), stats_fn=self._fn(
            {"review": [{"title": "A1", "recorded_at": "2026-08-31T10:00"},
                        {"title": "A2", "recorded_at": "2026-08-31T08:00"}]},
            {"review": [{"title": "B1", "recorded_at": "2026-08-31T11:00"},
                        {"title": "B2", "recorded_at": "2026-08-31T09:00"}]},
        ))
        # The fleet's newest N, interleaved, N being one stack's depth -- the
        # same cap the imports feed keeps, for the same reason.
        self.assertEqual([r["title"] for r in got["review"]], ["B1", "A1"])
        self.assertEqual([r["worker"] for r in got["review"]], ["s2", "s1"])

    def _review_dir(self, folders, total=None, configured=True):
        albums = [{"folder": f, "files": 1, "audio_files": 1, "bytes": 1,
                   "parked_at": p} for f, p in folders]
        rd = {"configured": configured, "albums": albums}
        if total is not None:
            rd["total"] = total
        return {"review_dir": rd}

    def test_the_live_review_queue_is_merged_across_stacks(self):
        """The queue is a to-do list of folders an operator must go and import
        by hand. Showing one stack's folder while another quietly accumulates
        its own is how a backlog goes unnoticed."""
        got = fleet.stats(self.db, _FakeSettings(), stats_fn=self._fn(
            self._review_dir([("A - Old", "2026-09-01T08:00:00")], total=1),
            self._review_dir([("B - New", "2026-09-02T08:00:00")], total=1),
        ))
        self.assertEqual([a["folder"] for a in got["review_dir"]["albums"]],
                         ["B - New", "A - Old"])

    def test_a_merged_queue_names_the_stack_each_folder_is_on(self):
        # The remedy is `beet import` on ONE box; a row that does not say which
        # is not actionable.
        got = fleet.stats(self.db, _FakeSettings(), stats_fn=self._fn(
            self._review_dir([("A - Old", "2026-09-01T08:00:00")], total=1),
            self._review_dir([("B - New", "2026-09-02T08:00:00")], total=1),
        ))
        self.assertEqual([a["worker"] for a in got["review_dir"]["albums"]],
                         ["s2", "s1"])

    def test_the_queue_total_is_summed_across_stacks(self):
        got = fleet.stats(self.db, _FakeSettings(), stats_fn=self._fn(
            self._review_dir([("A - Old", "2026-09-01T08:00:00")], total=400),
            self._review_dir([("B - New", "2026-09-02T08:00:00")], total=500),
        ))
        self.assertEqual(got["review_dir"]["total"], 900)

    def test_a_stack_without_a_review_dir_contributes_nothing(self):
        got = fleet.stats(self.db, _FakeSettings(), stats_fn=self._fn(
            self._review_dir([("A - Old", "2026-09-01T08:00:00")], total=1),
            self._review_dir([], total=0, configured=False),
        ))
        self.assertTrue(got["review_dir"]["configured"])
        self.assertEqual([a["folder"] for a in got["review_dir"]["albums"]],
                         ["A - Old"])
        self.assertEqual(got["review_dir"]["total"], 1)

    def test_an_older_payload_without_a_queue_is_left_alone(self):
        """No reachable stack reports a review_dir: the panel must read that as
        "unknown" and fall back to the stats-history list, which is what an
        absent key means. Inventing configured=False would say something
        stronger — that the queue is switched off."""
        got = fleet.stats(self.db, _FakeSettings(), stats_fn=self._fn({}, {}))
        self.assertNotIn("review_dir", got)

    def test_the_limit_caps_the_merged_queue_but_not_its_total(self):
        got = fleet.stats(self.db, _FakeSettings(), limit=3, stats_fn=self._fn(
            self._review_dir([(f"A{i}", f"2026-09-01T0{i}:00:00")
                              for i in range(5)], total=40),
            self._review_dir([(f"B{i}", f"2026-09-02T0{i}:00:00")
                              for i in range(5)], total=50),
        ))
        self.assertEqual(len(got["review_dir"]["albums"]), 3)
        self.assertEqual(got["review_dir"]["total"], 90)

    def test_a_stack_reporting_no_total_falls_back_to_its_listing(self):
        # An older Soularr sends review_dir without `total`; there its listing
        # IS the whole queue.
        got = fleet.stats(self.db, _FakeSettings(), stats_fn=self._fn(
            self._review_dir([("A - Old", "2026-09-01T08:00:00")]),
            self._review_dir([("B - New", "2026-09-02T08:00:00")], total=7),
        ))
        self.assertEqual(got["review_dir"]["total"], 8)

    def test_the_format_breakdown_is_summed_per_filetype(self):
        got = fleet.stats(self.db, _FakeSettings(), stats_fn=self._fn(
            {"quality": [{"filetype": "flac", "albums": 2, "bytes": 10}]},
            {"quality": [{"filetype": "flac", "albums": 3, "bytes": 5},
                         {"filetype": "mp3", "albums": 1, "bytes": 1}]},
        ))
        by_type = {q["filetype"]: q for q in got["quality"]}
        self.assertEqual(by_type["flac"]["albums"], 5)
        self.assertEqual(by_type["flac"]["bytes"], 15)
        self.assertEqual(by_type["mp3"]["albums"], 1)

    def test_a_peer_serving_both_stacks_is_one_row(self):
        """Two rows for one username would read as two peers, and the fleet's
        actual top peer could be neither of them."""
        got = fleet.stats(self.db, _FakeSettings(), stats_fn=self._fn(
            {"peers": [{"username": "bob", "files": 2, "bytes": 100,
                        "avg_speed": 50}]},
            {"peers": [{"username": "bob", "files": 2, "bytes": 300,
                        "avg_speed": 150}]},
        ))
        self.assertEqual(len(got["peers"]), 1)
        self.assertEqual(got["peers"][0]["files"], 4)
        self.assertEqual(got["peers"][0]["bytes"], 400)
        # Weighted by files, not a naive mean of the two averages.
        self.assertEqual(got["peers"][0]["avg_speed"], 100)

    def test_a_stack_reporting_no_speed_does_not_drag_the_average_down(self):
        """The weighted mean must divide by the files that CARRIED a speed.
        Dividing by the peer's total lets a stack that reports files but no
        avg_speed pull the mean toward zero in proportion to how much it
        moved -- reporting the fleet's fastest peer as its slowest."""
        got = fleet.stats(self.db, _FakeSettings(), stats_fn=self._fn(
            {"peers": [{"username": "bob", "files": 10, "bytes": 100,
                        "avg_speed": 100}]},
            {"peers": [{"username": "bob", "files": 10, "bytes": 100}]},
        ))
        self.assertEqual(got["peers"][0]["files"], 20)
        self.assertEqual(got["peers"][0]["avg_speed"], 100)

    def test_a_peer_no_stack_timed_reports_no_speed_rather_than_zero(self):
        """None renders as an em dash; 0 would claim a measured standstill."""
        got = fleet.stats(self.db, _FakeSettings(), stats_fn=self._fn(
            {"peers": [{"username": "bob", "files": 1, "bytes": 1}]},
            {"peers": []},
        ))
        self.assertIsNone(got["peers"][0]["avg_speed"])

    def test_peers_are_ordered_by_data_moved(self):
        got = fleet.stats(self.db, _FakeSettings(), stats_fn=self._fn(
            {"peers": [{"username": "small", "files": 1, "bytes": 1}]},
            {"peers": [{"username": "big", "files": 1, "bytes": 999}]},
        ))
        self.assertEqual([p["username"] for p in got["peers"]],
                         ["big", "small"])

    def test_an_unreachable_worker_contributes_no_list_entries(self):
        def fn(base_url, api_key, window=None, **kw):
            if base_url == "http://b":
                return {"configured": True, "reachable": False,
                        "error": "refused",
                        "imports": [{"title": "ghost",
                                     "recorded_at": "2026-08-31T23:00:00"}]}
            return {**self._BASE,
                    "imports": [{"title": "real",
                                 "recorded_at": "2026-08-31T10:00:00"}]}

        got = fleet.stats(self.db, _FakeSettings(), stats_fn=fn)
        self.assertEqual([i["title"] for i in got["imports"]], ["real"])
