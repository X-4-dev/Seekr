"""Put tools/ip-rotator on sys.path so tests can `import manager.*`.

`ip-rotator` contains a hyphen and so cannot be a Python package; this shim is
what makes the manager importable without renaming the directory.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))


# This suite is offline by design -- every network edge is injectable. A default
# argument that falls through to the real resolver is easy to add and invisible
# afterwards: it happened once, and 12s of runtime silently became 39s of live
# DNS on fixture names like "a". Fail loudly instead.
import socket as _socket

_real_getaddrinfo = _socket.getaddrinfo


def pytest_configure(config):
    def _blocked(*args, **kwargs):
        raise AssertionError(
            "the ip-rotator suite is offline by design, but something called "
            f"socket.getaddrinfo{args[:2]!r}. Inject the resolver instead."
        )
    _socket.getaddrinfo = _blocked


def pytest_unconfigure(config):
    _socket.getaddrinfo = _real_getaddrinfo
