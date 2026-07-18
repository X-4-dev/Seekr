"""
seekr-diag db — deep, read-only DB integrity sweep (server role).

Every check opens the DB read-only (file: URI, mode=ro) so this can run
against a live server without ever taking the writer lock.
"""

from __future__ import annotations

from typing import Optional

from . import Registry, sweep_main

REGISTRY = Registry()


def main(argv: Optional[list[str]] = None) -> int:
    return sweep_main(REGISTRY, argv, prog="seekr-diag db",
                      description=__doc__)


if __name__ == "__main__":
    raise SystemExit(main())
