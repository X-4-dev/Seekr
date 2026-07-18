"""
seekr-diag doctor — quick, role-flavored health sweep (server + agent).

Runs only cheap probes (seconds, one request per external service) and names
the deep command to run next when it finds trouble. It never runs the slow
sweeps itself.
"""

from __future__ import annotations

from typing import Optional

from . import Registry, sweep_main

REGISTRY = Registry()


def main(argv: Optional[list[str]] = None) -> int:
    return sweep_main(REGISTRY, argv, prog="seekr-diag doctor",
                      description=__doc__)


if __name__ == "__main__":
    raise SystemExit(main())
