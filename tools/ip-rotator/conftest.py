"""Put tools/ip-rotator on sys.path so tests can `import manager.*`.

`ip-rotator` contains a hyphen and so cannot be a Python package; this shim is
what makes the manager importable without renaming the directory.
"""
import os
import socket as _socket
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))


# This suite is offline by design -- every network edge is injectable. A default
# argument that falls through to the real resolver is easy to add and invisible
# afterwards: it happened once, and 12s of runtime silently became 39s of live
# DNS on fixture names like "a". Fail loudly instead.
#
# Scoped as an autouse FIXTURE, not a pytest_configure hook. pytest_configure is
# session-global: it fires once for the whole run, so patching there also blocked
# DNS for every other suite in the repo whenever they were collected together.
# `pytest tests/ tools/ip-rotator/tests/` then failed 11 tests in tests/ that do
# their own resolution -- art_cache's SSRF guard, the resolution-provider
# contract and the forwarder integration -- all of which pass on their own.
# A conftest fixture applies only to tests under this directory, which is the
# scope this guard always meant to have.
@pytest.fixture(autouse=True)
def _offline_by_design(monkeypatch):
    def _blocked(*args, **kwargs):
        raise AssertionError(
            "the ip-rotator suite is offline by design, but something called "
            f"socket.getaddrinfo{args[:2]!r}. Inject the resolver instead."
        )
    monkeypatch.setattr(_socket, "getaddrinfo", _blocked)
