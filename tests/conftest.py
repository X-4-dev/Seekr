"""Suite-wide guards against tests that are slow for reasons unrelated to
what they assert.

Everything here exists because of a measured cost, not a hunch. The numbers in
each fixture are from a full `--durations=0` run of this suite.
"""

from __future__ import annotations

import ipaddress
import os
import socket
import sys

import pytest

import webauth


# Run PBKDF2 at a token work factor for the whole session.
#
# `hash_password` ships at 600_000 iterations (~0.8s a call). The route
# fixtures create two users in setUp and then log in, so a single test spent
# ~2.3s on key stretching and nothing else; across the suite that measured
# ~200s, a fifth of the total runtime, to re-prove a stdlib primitive on every
# test that merely needs a session cookie.
#
# This is done at conftest IMPORT time rather than in a fixture because two
# hashes are computed while test modules are being imported, before any
# fixture could run: `web._DUMMY_HASH`, which every failed-login test then
# verifies against at full cost.
#
# Lowering it is safe: `verify_password` reads the work factor out of each
# stored hash, so hashes made at this factor verify at this factor
# (test_web_auth::test_a_hash_carries_the_work_factor_it_was_made_with). The
# production floor is pinned by
# test_web_auth::test_the_shipped_module_hashes_at_the_owasp_floor, which
# asserts `_PBKDF2_ITERATIONS` -- the constant this line does NOT touch.
webauth._hash_iterations = 1_000


@pytest.fixture(autouse=True)
def _no_leaked_cli_http_client():
    """Drop the `seekr` CLI's memoised HTTP client after every test.

    `cli.client()` caches a real `SeekrClient` in a module global, and the CLI
    module object is shared by every test file that loads it. One test that
    lets `client()` run for real (it only wants the object to hand to a patched
    callee) leaves a live, retrying HTTP client behind for the rest of the
    session. A later test whose only defence is patching `cli.SeekrClient`
    then gets the cached instance instead, and its unpatched call goes to
    SEEKR_URL (http://localhost:8000 by default) for real -- 5 connect retries
    with backoff, ~40s, swallowed by an `except Exception` so it still passes.

    That is exactly what `ImportCollectionCacheFlowTest` was doing: 11 tests x
    39.6s = 435s, half the entire suite, invisible unless the file was run in
    order after `test_cli_commands.py`.
    """
    yield
    mod = sys.modules.get("_seekr_cli_under_test")
    if mod is not None:
        mod._client = None


# ---------------------------------------------------------------------------
# No test may open a connection off this machine.
#
# Three fixtures were doing it without meaning to: `sync_artist` ends by
# warming the art cache, which turns each album's MB release-group id into a
# Cover Art Archive URL and fetches it, so ten tests were making live HTTPS
# requests to coverartarchive.org. Warm-up failures are swallowed, so the only
# symptom was ~1.5s per test and a suite that behaved differently offline.
#
# Loopback stays open: several tests deliberately stand up a local HTTP server,
# and Starlette's TestClient talks to itself over a socket pair. Anything else
# raises here, naming the test, rather than being paid for silently.
#
# Set SEEKR_TESTS_ALLOW_NETWORK=1 to lift this (tests/test_forwarder_golden.py
# is opt-in and network-touching by design; it is also run through
# `python -m unittest`, which never loads this file).
# ---------------------------------------------------------------------------
_ALLOW_NETWORK = os.environ.get("SEEKR_TESTS_ALLOW_NETWORK") == "1"
_real_socket_connect = socket.socket.connect
_real_socket_connect_ex = socket.socket.connect_ex
_current_test = {"id": "<collection>"}


def _is_local(address) -> bool:
    if not isinstance(address, tuple) or not address:
        return True  # AF_UNIX and friends never leave the machine
    host = address[0]
    try:
        # is_loopback unwraps IPv4-mapped IPv6 (::ffff:127.0.0.1) already.
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return host in ("localhost", "")


def _refuse(address):
    raise AssertionError(
        f"{_current_test['id']} tried to connect to {address!r}. Tests must "
        f"not touch the network: fake the client, or patch the fetch. Set "
        f"SEEKR_TESTS_ALLOW_NETWORK=1 if a test genuinely needs it."
    )


def _guarded_connect(self, address):
    if not _ALLOW_NETWORK and not _is_local(address):
        _refuse(address)
    return _real_socket_connect(self, address)


def _guarded_connect_ex(self, address):
    # connect_ex reports failure as an errno rather than raising, so without
    # this it would be a silent way around the guard above.
    if not _ALLOW_NETWORK and not _is_local(address):
        _refuse(address)
    return _real_socket_connect_ex(self, address)


socket.socket.connect = _guarded_connect
socket.socket.connect_ex = _guarded_connect_ex


@pytest.hookimpl(tryfirst=True)
def pytest_runtest_protocol(item, nextitem):
    _current_test["id"] = item.nodeid
    return None
