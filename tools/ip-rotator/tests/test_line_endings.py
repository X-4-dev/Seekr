"""Guard the line endings of config files that Linux daemons parse verbatim.

This repo is developed on Windows with `core.autocrlf=true`, so the working
tree holds CRLF unless `.gitattributes` says otherwise -- and the deploy path
for this stack copies the tree to the Debian host rather than cloning it, so
whatever the working tree holds is what the container parses.

tinyproxy 1.11.2 rejects CRLF outright. Its directive regexes are anchored
with `[[:space:]]*$`, but it matches against the buffer *including* the
trailing CR, and the whole file dies on the first line:

    ERROR: Syntax error on line 1
    Unable to parse config file. Not starting.

which restart-loops the lane with exit code 70. Measured both ways against
`registry.example/proxy-vpn:latest`: identical content parses clean with LF.

HAProxy 2.8 and the YAML files tolerate CRLF today, but they are covered here
too -- they are mounted into the same Linux containers by the same copy, and
finding out which parser is lenient one crash at a time is the failure mode
this test exists to end.
"""
import io
import os

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)

# Every file this stack bind-mounts into a Linux container.
MOUNTED_CONFIGS = [
    "tinyproxy.conf",
    "haproxy.cfg",
    "docker-compose.yaml",
    "manager/config.yaml",
]


@pytest.mark.parametrize("relpath", MOUNTED_CONFIGS)
def test_mounted_config_has_no_carriage_returns(relpath):
    path = os.path.join(ROOT, relpath)
    with io.open(path, "rb") as fh:
        raw = fh.read()

    if b"\r" not in raw:
        return

    lineno = raw[: raw.index(b"\r")].count(b"\n") + 1
    pytest.fail(
        f"{relpath} holds CRLF (first CR on line {lineno}). A Linux daemon "
        f"parses this file byte-for-byte; tinyproxy refuses to start at all. "
        f"Add an `eol=lf` rule for it in .gitattributes, then re-normalise "
        f"with `git add --renormalize .`."
    )
