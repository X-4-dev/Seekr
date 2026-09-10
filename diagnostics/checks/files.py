"""
seekr-diag files — collection/file sweep (server + agent roles).

Walks the collection root for unreadable / zero-byte audio, album folders
with no audio, and junk at the root; in server local mode it also compares
the DB's file manifests (album_files, m017) against on-disk reality.

Stat-based on purpose: no per-file opens, so a 600k-track library is a
directory walk, not 600k reads. "Unreadable" therefore means stat failed.
"""

from __future__ import annotations

import os
import sqlite3
import sys
from typing import Mapping, Optional

from . import Registry, fail, ok, skip, sweep_main, warn

sys.path.insert(0, os.path.dirname(os.path.dirname(
    os.path.dirname(os.path.abspath(__file__)))))

# THE scanner's definition of audio, imported rather than mirrored. This was a
# hand-copy of the same set in the `seekr` CLI, with a comment asking whoever
# came next to "keep the two in step" and nothing to make them -- which is the
# exact arrangement the CLI deprecation existed to end, left behind in the
# diagnostics. collectioninv.py is on the COPY line of BOTH images, for the
# same reason: this sweep decides "album folder with no audio" and the scan
# decides "this directory is an album", and the two answers have to come from
# one set or the sweep reports folders the scan is perfectly happy with.
from collectioninv import MUSIC_EXTENSIONS as AUDIO_EXTENSIONS  # noqa: E402

REGISTRY = Registry()

_DETAIL_CAP = 20


def _resolve_root(explicit) -> Optional[str]:
    if explicit is not None:
        return explicit or None
    return (os.environ.get("SEEKR_MUSIC_ROOT")
            or os.environ.get("SEEKR_COLLECTION_ROOT")
            or None)


def build_ctx(root=..., db_path: Optional[str] = None) -> dict:
    """Resolve the collection root and (server role) a read-only DB handle
    for the manifest check. root=None explicitly means "unconfigured"."""
    resolved = _resolve_root(None if root is ... else root)
    usable = resolved is not None and os.path.isdir(resolved)

    conn = None
    path = db_path or os.environ.get("SEEKR_DB_PATH") or "./seekr.db"
    if os.path.exists(path):
        try:
            conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
            conn.row_factory = sqlite3.Row
        except sqlite3.Error:
            conn = None
    return {"root": resolved, "root_usable": usable, "conn": conn,
            "db_path": path}


def _walk_stats(root: str) -> dict:
    """One pass over the tree, shared by every walk check via the ctx cache:
    zero-byte audio, stat failures, album dirs without audio, root junk."""
    zero: list[str] = []
    unstattable: list[str] = []
    root_junk: list[str] = []
    audioless_albums: list[str] = []

    for entry in sorted(os.listdir(root)):
        full = os.path.join(root, entry)
        if not os.path.isdir(full):
            root_junk.append(entry)

    for dirpath, dirnames, filenames in os.walk(root):
        rel_dir = os.path.relpath(dirpath, root)
        has_audio = False
        for name in filenames:
            rel = os.path.join(rel_dir, name) if rel_dir != "." else name
            ext = os.path.splitext(name)[1].lower()
            if ext not in AUDIO_EXTENSIONS:
                continue
            has_audio = True
            try:
                size = os.stat(os.path.join(dirpath, name)).st_size
            except OSError:
                unstattable.append(rel)
                continue
            if size == 0:
                zero.append(rel)
        # An album folder is any leaf directory below an artist folder.
        # No audio anywhere in it (and no subdirs that might hold discs)
        # means a broken/incomplete rip or a failed move.
        depth = 0 if rel_dir == "." else rel_dir.count(os.sep) + 1
        if depth >= 2 and not dirnames and not has_audio:
            audioless_albums.append(rel_dir)

    return {"zero": zero, "unstattable": unstattable,
            "root_junk": root_junk, "audioless_albums": audioless_albums}


def _stats(ctx: Mapping) -> Optional[dict]:
    """Walk once per sweep; every check reads the cached result."""
    if not ctx.get("root_usable"):
        return None
    cache = ctx.get("_walk_cache")
    if cache is None:
        cache = _walk_stats(ctx["root"])
        # ctx is a plain dict built by build_ctx; cache in place
        ctx["_walk_cache"] = cache  # type: ignore[index]
    return cache


@REGISTRY.check("root-mount", roles=("server", "agent"))
def root_mount(ctx):
    root = ctx.get("root")
    if root is None:
        return skip("no collection root configured "
                    "(SEEKR_MUSIC_ROOT / SEEKR_COLLECTION_ROOT unset — "
                    "expected on a remote-mode server)")
    if not os.path.isdir(root):
        return fail(f"collection root {root} does not exist or is not a "
                    f"directory (unmounted volume?)")
    try:
        entries = os.listdir(root)
    except OSError as exc:
        return fail(f"collection root {root} is unreadable: {exc}")
    if not entries:
        return warn(f"collection root {root} is empty — wrong mount?")
    return ok(f"{root} mounted, {len(entries)} top-level entries")


@REGISTRY.check("zero-byte-audio", roles=("server", "agent"))
def zero_byte_audio(ctx):
    stats = _stats(ctx)
    if stats is None:
        return skip("collection root unavailable")
    bad = stats["zero"] + stats["unstattable"]
    if not bad:
        return ok("no zero-byte or unstattable audio files")
    return warn(f"{len(stats['zero'])} zero-byte and "
                f"{len(stats['unstattable'])} unstattable audio file(s)",
                details=bad[:_DETAIL_CAP])


@REGISTRY.check("empty-album-folders", roles=("server", "agent"))
def empty_album_folders(ctx):
    stats = _stats(ctx)
    if stats is None:
        return skip("collection root unavailable")
    bad = stats["audioless_albums"]
    if not bad:
        return ok("every album folder contains audio")
    return warn(f"{len(bad)} album folder(s) with no audio files "
                f"(failed move or incomplete rip?)",
                details=bad[:_DETAIL_CAP])


@REGISTRY.check("root-junk", roles=("server", "agent"))
def root_junk(ctx):
    stats = _stats(ctx)
    if stats is None:
        return skip("collection root unavailable")
    junk = stats["root_junk"]
    if not junk:
        return ok("root contains only artist folders")
    return warn(f"{len(junk)} non-folder entr(ies) at the collection root — "
                f"the scan ignores these", details=junk[:_DETAIL_CAP])


@REGISTRY.check("manifest-drift", roles=("server",))
def manifest_drift(ctx):
    """DB file manifests (what remote mode serves listings from) vs disk."""
    conn = ctx.get("conn")
    if conn is None:
        return skip(f"database unavailable at {ctx.get('db_path')}")
    if not ctx.get("root_usable"):
        return skip("collection root unavailable (remote-mode server "
                    "checks drift on the collection agent's side via scan)")
    root = ctx["root"]
    rows = conn.execute(
        """
        SELECT al.path AS album_path, af.relpath, af.size
        FROM album_files af JOIN albums al ON al.id = af.album_id
        WHERE al.path IS NOT NULL
        """).fetchall()
    if not rows:
        return ok("no file manifests recorded (nothing to compare)")
    missing: list[str] = []
    mismatched: list[str] = []
    for row in rows:
        disk = os.path.join(root, row["album_path"], row["relpath"])
        try:
            size = os.stat(disk).st_size
        except OSError:
            missing.append(f"{row['album_path']}/{row['relpath']}")
            continue
        if size != row["size"]:
            mismatched.append(
                f"{row['album_path']}/{row['relpath']} "
                f"(db {row['size']} B, disk {size} B)")
    if not missing and not mismatched:
        return ok(f"all {len(rows)} manifest file(s) match the disk")
    return warn(
        f"{len(missing)} manifest file(s) missing on disk, "
        f"{len(mismatched)} size mismatch(es) — re-run the collection "
        f"scan (the Scan collection page, or `seekr-agent scan`) "
        f"to refresh manifests",
        details=(missing + mismatched)[:_DETAIL_CAP])


def main(argv: Optional[list[str]] = None) -> int:
    return sweep_main(REGISTRY, argv, prog="seekr-diag files",
                      description=__doc__, ctx_factory=build_ctx)


if __name__ == "__main__":
    raise SystemExit(main())
