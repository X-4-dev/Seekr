"""Tests for the seekr-diag dispatcher (diagnostics/cli.py).

The dispatcher's contract: forward argv untouched to the chosen script's own
main, gate commands by SEEKR_DIAG_ROLE (server / agent / unset = everything),
list only role-appropriate commands in help, and exit 2 with a pointer when a
command exists but belongs to the other role.
"""

from __future__ import annotations

import contextlib
import io
import sys
import types
import unittest
from unittest import mock

from diagnostics import cli


def _run(argv, role=None):
    """Run cli.main capturing stdout/stderr; returns (exit, out, err)."""
    env = {} if role is None else {"SEEKR_DIAG_ROLE": role}
    out, err = io.StringIO(), io.StringIO()
    with mock.patch.dict("os.environ", env, clear=False):
        if role is None:
            # make sure an inherited role doesn't leak into "unset" tests
            sys_env = __import__("os").environ
            sys_env.pop("SEEKR_DIAG_ROLE", None)
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(argv)
    return code, out.getvalue(), err.getvalue()


class CommandTableTest(unittest.TestCase):
    def test_all_spec_commands_are_registered(self):
        self.assertEqual(
            set(cli.COMMANDS),
            {"proxy", "sync", "albums", "resolution", "dedupe",
             "db", "files", "doctor"},
        )

    def test_role_assignments_match_spec(self):
        server_only = {"proxy", "sync", "albums", "dedupe", "db"}
        both = {"resolution", "files", "doctor"}
        for name in server_only:
            self.assertEqual(cli.COMMANDS[name].roles, ("server",), name)
        for name in both:
            self.assertEqual(cli.COMMANDS[name].roles, ("server", "agent"),
                             name)


class HelpTest(unittest.TestCase):
    def test_agent_help_lists_only_agent_commands(self):
        code, out, _ = _run(["--help"], role="agent")
        self.assertEqual(code, 0)
        for name in ("resolution", "files", "doctor"):
            self.assertIn(name, out)
        for name in ("proxy", "sync", "albums", "dedupe", "db"):
            self.assertNotIn(name, out)

    def test_unset_role_help_lists_everything(self):
        code, out, _ = _run(["--help"], role=None)
        self.assertEqual(code, 0)
        for name in cli.COMMANDS:
            self.assertIn(name, out)

    def test_no_args_prints_help_and_exits_2(self):
        code, _, err = _run([], role="server")
        self.assertEqual(code, 2)
        self.assertIn("doctor", err)


class GatingTest(unittest.TestCase):
    def test_unknown_command_exits_2(self):
        code, _, err = _run(["frobnicate"], role="server")
        self.assertEqual(code, 2)
        self.assertIn("frobnicate", err)

    def test_server_only_command_on_agent_exits_2_with_pointer(self):
        code, _, err = _run(["proxy", "sticky"], role="agent")
        self.assertEqual(code, 2)
        self.assertIn("server", err)
        self.assertIn("seekr container", err)


class DispatchTest(unittest.TestCase):
    def _stub_module(self, module_name, returns=0):
        stub = types.ModuleType(module_name)
        stub.calls = []

        def main(argv=None):
            stub.calls.append(argv)
            return returns

        stub.main = main
        return stub

    def test_forwards_remaining_argv_untouched(self):
        stub = self._stub_module("diagnostics.diagnose_proxy")
        with mock.patch.dict(sys.modules,
                             {"diagnostics.diagnose_proxy": stub}):
            code, _, _ = _run(["proxy", "sticky", "--proxy", "http://p:1"],
                              role="server")
        self.assertEqual(code, 0)
        self.assertEqual(stub.calls, [["sticky", "--proxy", "http://p:1"]])

    def test_propagates_exit_code(self):
        stub = self._stub_module("diagnostics.diagnose_sync", returns=3)
        with mock.patch.dict(sys.modules,
                             {"diagnostics.diagnose_sync": stub}):
            code, _, _ = _run(["sync", "all"], role="server")
        self.assertEqual(code, 3)

    def test_none_return_from_main_means_exit_0(self):
        stub = self._stub_module("tools.dedupe_albums", returns=None)
        with mock.patch.dict(sys.modules, {"tools.dedupe_albums": stub}):
            code, _, _ = _run(["dedupe"], role="server")
        self.assertEqual(code, 0)


class RealTargetsTest(unittest.TestCase):
    def test_every_command_target_module_has_argv_main(self):
        """Each table entry must point at an importable module whose main
        accepts an argv parameter — the forwarding contract."""
        import importlib
        import inspect

        for name, command in cli.COMMANDS.items():
            module = importlib.import_module(command.module)
            main = getattr(module, "main")
            params = inspect.signature(main).parameters
            self.assertIn("argv", params, f"{name} -> {command.module}")


if __name__ == "__main__":
    unittest.main()
