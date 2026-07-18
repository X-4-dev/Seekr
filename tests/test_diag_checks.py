"""Tests for the diagnostics check framework (diagnostics/checks/__init__.py).

The framework is the contract every sweep (db / files / doctor) builds on:
checks register into a Registry with role tags, the runner filters by role,
an exception inside a check becomes a FAIL (never an abort), and the exit
code is non-zero iff any FAIL — WARN stays exit 0 so cron wrappers only page
on real trouble.
"""

from __future__ import annotations

import json
import unittest

from diagnostics.checks import (
    CheckResult,
    Registry,
    exit_code,
    ok,
    warn,
    fail,
    skip,
    render_json,
    render_text,
)


def _registry_with(*specs):
    """Build a registry from (name, roles, fn) tuples."""
    reg = Registry()
    for name, roles, fn in specs:
        reg.check(name, roles=roles)(fn)
    return reg


class ResultHelperTest(unittest.TestCase):
    def test_helpers_build_results_with_status(self):
        self.assertEqual(ok("fine").status, "OK")
        self.assertEqual(warn("meh").status, "WARN")
        self.assertEqual(fail("bad").status, "FAIL")
        self.assertEqual(skip("n/a").status, "SKIP")
        r = fail("bad", details=["line1", "line2"])
        self.assertEqual(r.summary, "bad")
        self.assertEqual(r.details, ["line1", "line2"])


class RegistryRunTest(unittest.TestCase):
    def test_runs_checks_in_registration_order_and_names_results(self):
        reg = _registry_with(
            ("first", ("server",), lambda ctx: ok("one")),
            ("second", ("server",), lambda ctx: warn("two")),
        )
        results = reg.run(role="server", ctx={})
        self.assertEqual([r.name for r in results], ["first", "second"])
        self.assertEqual([r.status for r in results], ["OK", "WARN"])

    def test_role_filtering_excludes_non_matching_checks(self):
        reg = _registry_with(
            ("server-only", ("server",), lambda ctx: ok("s")),
            ("agent-only", ("agent",), lambda ctx: ok("a")),
            ("both", ("server", "agent"), lambda ctx: ok("b")),
        )
        names = [r.name for r in reg.run(role="agent", ctx={})]
        self.assertEqual(names, ["agent-only", "both"])

    def test_no_role_runs_everything(self):
        reg = _registry_with(
            ("server-only", ("server",), lambda ctx: ok("s")),
            ("agent-only", ("agent",), lambda ctx: ok("a")),
        )
        names = [r.name for r in reg.run(role=None, ctx={})]
        self.assertEqual(names, ["server-only", "agent-only"])

    def test_ctx_is_passed_to_checks(self):
        reg = _registry_with(
            ("uses-ctx", ("server",), lambda ctx: ok(f"root={ctx['root']}")),
        )
        results = reg.run(role="server", ctx={"root": "/music"})
        self.assertEqual(results[0].summary, "root=/music")

    def test_exception_in_check_becomes_fail_and_sweep_continues(self):
        def boom(ctx):
            raise RuntimeError("probe exploded")

        reg = _registry_with(
            ("boom", ("server",), boom),
            ("after", ("server",), lambda ctx: ok("still ran")),
        )
        results = reg.run(role="server", ctx={})
        self.assertEqual(results[0].status, "FAIL")
        self.assertIn("probe exploded", results[0].summary)
        self.assertEqual(results[1].status, "OK")


class ExitCodeTest(unittest.TestCase):
    def test_fail_is_nonzero(self):
        self.assertEqual(exit_code([ok("a"), fail("b")]), 1)

    def test_warn_and_skip_are_zero(self):
        self.assertEqual(exit_code([ok("a"), warn("b"), skip("c")]), 0)

    def test_empty_is_zero(self):
        self.assertEqual(exit_code([]), 0)


class RenderTest(unittest.TestCase):
    def _results(self):
        return [
            CheckResult(name="alpha", status="OK", summary="fine", details=[]),
            CheckResult(name="beta", status="FAIL", summary="broken",
                        details=["detail one", "detail two"]),
        ]

    def test_render_json_is_machine_readable(self):
        payload = json.loads(render_json(self._results()))
        self.assertEqual(payload, [
            {"name": "alpha", "status": "OK", "summary": "fine",
             "details": []},
            {"name": "beta", "status": "FAIL", "summary": "broken",
             "details": ["detail one", "detail two"]},
        ])

    def test_render_text_shows_status_name_summary_and_details(self):
        text = render_text(self._results())
        self.assertIn("OK", text)
        self.assertIn("alpha", text)
        self.assertIn("FAIL", text)
        self.assertIn("broken", text)
        self.assertIn("detail one", text)


if __name__ == "__main__":
    unittest.main()
