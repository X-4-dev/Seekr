"""Generate a lane's wgN.conf from the wg0.conf template.

Exactly one line changes: Endpoint. Everything else -- key material, Address,
DNS, AllowedIPs, ordering, whitespace -- is copied verbatim, which is what
keeps a key rotation a single-file edit for the operator.
"""
from __future__ import annotations

import os
import re

PROVENANCE_PREFIX = "# managed by rotator-manager"
_ENDPOINT_RE = re.compile(r"^Endpoint\s*=\s*(\S+)", re.MULTILINE)


def render_conf(template: str, endpoint_host: str, *, chosen_at: str, score: float,
                port: int = 51820) -> str:
    body = "\n".join(
        ln for ln in template.splitlines() if not ln.startswith(PROVENANCE_PREFIX)
    )
    if not _ENDPOINT_RE.search(body):
        raise ValueError("template has no Endpoint line; refusing to generate a conf")

    body = _ENDPOINT_RE.sub(f"Endpoint = {endpoint_host}:{port}", body)
    header = f"{PROVENANCE_PREFIX} - endpoint chosen {chosen_at}, score {score:.2f}"
    return f"{header}\n{body}"


def endpoint_of(conf_text: str) -> str | None:
    match = _ENDPOINT_RE.search(conf_text)
    if not match:
        return None
    return match.group(1).rsplit(":", 1)[0]


def write_conf_atomic(path: str, text: str) -> None:
    tmp = f"{path}.tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(text)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp, path)


def lane_conf_path(wg_dir: str, lane: int) -> str:
    return os.path.join(wg_dir, f"wg{lane}.conf")


def probe_conf_path(wg_dir: str) -> str:
    return os.path.join(wg_dir, "wg-probe.conf")
