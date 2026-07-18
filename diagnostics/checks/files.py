"""
seekr-diag files — collection/file sweep (server + agent roles).

Walks the collection root for unreadable / zero-byte audio, album folders
with no audio, permission problems, and junk at the root; in server local
mode it also compares the DB's file manifests against on-disk reality.
"""

from __future__ import annotations

from typing import Optional

from . import Registry, sweep_main

REGISTRY = Registry()


def main(argv: Optional[list[str]] = None) -> int:
    return sweep_main(REGISTRY, argv, prog="seekr-diag files",
                      description=__doc__)


if __name__ == "__main__":
    raise SystemExit(main())
