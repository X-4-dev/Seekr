"""
seekr-diag — umbrella dispatcher for the diagnostics suite.

Forwards argv untouched to each script's own argparse main, so
``seekr-diag proxy sticky --proxy …`` behaves exactly like
``python -m diagnostics.diagnose_proxy sticky --proxy …``.

Role gating: the Docker images set SEEKR_DIAG_ROLE (server / agent). --help
lists only the commands that can work in that role; invoking a command that
belongs to the other role exits 2 with a pointer instead of failing half-way
through on a missing DB or library. An unset role (host checkout) shows and
allows everything.
"""

from __future__ import annotations

import importlib
import os
import sys
from dataclasses import dataclass
from typing import Optional

# This module runs from inside the image (/app) and from a host checkout; put
# the repo root on sys.path so the target modules' own absolute imports
# (matching, db, sources.*) resolve either way.
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


@dataclass(frozen=True)
class Command:
    module: str
    roles: tuple[str, ...]
    help: str


COMMANDS: dict[str, Command] = {
    "proxy": Command(
        "diagnostics.diagnose_proxy", ("server",),
        "proxy stickiness / rotation / idle behaviour"),
    "sync": Command(
        "diagnostics.diagnose_sync", ("server",),
        "reproduce a real sync's HTTP through the proxy"),
    "albums": Command(
        "diagnostics.diagnose_albums", ("server",),
        "why a multi-source album merge failed"),
    "resolution": Command(
        "diagnostics.diagnose_resolution", ("server", "agent"),
        "collection folders the scan binds to the wrong artist"),
    "dedupe": Command(
        "tools.dedupe_albums", ("server",),
        "one-time cross-source duplicate-album merge (dry-run by default)"),
    "db": Command(
        "diagnostics.checks.db", ("server",),
        "deep read-only DB integrity sweep"),
    "files": Command(
        "diagnostics.checks.files", ("server", "agent"),
        "collection/file sweep (unreadable, empty, junk, manifest drift)"),
    "doctor": Command(
        "diagnostics.checks.doctor", ("server", "agent"),
        "quick health sweep; names the deep command to run next"),
}


def _role() -> Optional[str]:
    return os.environ.get("SEEKR_DIAG_ROLE") or None


def _usage(role: Optional[str]) -> str:
    lines = ["usage: seekr-diag <command> [args...]", "", "commands:"]
    for name, command in COMMANDS.items():
        if role is not None and role not in command.roles:
            continue
        lines.append(f"  {name:<12} {command.help}")
    lines.append("")
    lines.append("Each command takes its own --help for subcommands/options.")
    return "\n".join(lines)


def main(argv: Optional[list[str]] = None) -> int:
    argv = sys.argv[1:] if argv is None else list(argv)
    role = _role()

    if not argv:
        print(_usage(role), file=sys.stderr)
        return 2
    if argv[0] in ("-h", "--help"):
        print(_usage(role))
        return 0

    name, rest = argv[0], argv[1:]
    command = COMMANDS.get(name)
    if command is None:
        print(f"seekr-diag: unknown command '{name}'\n\n{_usage(role)}",
              file=sys.stderr)
        return 2
    if role is not None and role not in command.roles:
        print(f"seekr-diag: '{name}' is a server-side diagnostic; "
              f"run it in the seekr container "
              f"(docker exec seekr seekr-diag {name})", file=sys.stderr)
        return 2

    module = importlib.import_module(command.module)
    result = module.main(rest)
    return 0 if result is None else int(result)


if __name__ == "__main__":
    raise SystemExit(main())
