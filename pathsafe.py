"""Path-safety helpers shared by the music-serving code paths.

Both the server (resolving an owned album's directory under the music mount)
and the collection agent (resolving a requested file under its own root) must
refuse the same class of hostile relative paths — absolute paths, Windows
backslashes, and ``..`` escapes — and confirm the resolved target still lives
under the intended root even after symlinks are followed. Keeping that logic
in one stdlib-only module means the two enforcers can't drift apart.
"""

from __future__ import annotations

from pathlib import Path
from typing import Optional


def is_safe_rel(rel: str) -> bool:
    """Whether ``rel`` is a syntactically safe collection-relative path.

    Rejects empty strings, absolute paths (leading ``/``), Windows-style
    backslashes, and any ``..`` path segment. This is the cheap syntactic
    gate; ``resolve_under`` adds the post-resolution containment check.
    """
    if not rel:
        return False
    if rel.startswith("/") or "\\" in rel:
        return False
    return ".." not in rel.split("/")


def resolve_under(root: Path, rel: str) -> Optional[Path]:
    """Resolve ``rel`` under ``root`` and return it only if it stays inside.

    Returns ``None`` when ``rel`` fails the syntactic gate, when resolving it
    (following symlinks) escapes ``root``, or when the filesystem call fails.
    The containment check uses the resolved forms of both paths so a symlink
    planted inside the tree can't point the caller at a file outside it.
    """
    if not is_safe_rel(rel):
        return None
    try:
        resolved = (root / rel).resolve()
        if not resolved.is_relative_to(root.resolve()):
            return None
    except OSError:
        return None
    return resolved
