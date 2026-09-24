"""Suite-wide guards against tests that are slow for reasons unrelated to
what they assert.

Everything here exists because of a measured cost, not a hunch. The numbers in
each fixture are from a full `--durations=0` run of this suite.
"""

from __future__ import annotations

import ipaddress
import os
import shutil
import socket
import tempfile

import pytest

import db as _db_module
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


# ---------------------------------------------------------------------------
# A fresh database is a copy of one migrated once per session.
#
# Nearly every DB-backed fixture starts with Database(path).init() on a new
# file, which runs all 43 migrations: ~60ms, most of the setup of a typical
# test and, summed, the largest single cost in the suite. The schema it builds
# is the same every time. So the first fresh init builds a template with the
# real init(); every later one copies that file in (~2ms) and then runs the
# real init() on it, which finds every migration recorded and does the rest of
# what init does.
#
# The only difference a copy can show is two timestamps set during migration
# (schema_migrations.applied_at, the seeded artist_blocks.created_at), which
# carry the session's start rather than the test's; no test reads either.
#
# Migrations themselves stay tested from scratch: test_migrations*.py drive
# migrations.run on raw connections, and a test marked `real_migrations`
# (test_db.InitTest) gets the real init on an empty file.
# ---------------------------------------------------------------------------
_real_init = _db_module.Database.init
_template = {"path": None}


def _migrated_template() -> str:
    if _template["path"] is None:
        path = os.path.join(tempfile.mkdtemp(prefix="seekr-db-template-"),
                            "template.db")
        tpl = _db_module.Database(path)
        _real_init(tpl)
        tpl._connect().execute("PRAGMA wal_checkpoint(TRUNCATE)")
        tpl.close()
        # Everything must be in the main file: a copy of it alone is not the
        # database init() built if committed pages are still in the WAL.
        if os.path.exists(path + "-wal") and os.path.getsize(path + "-wal"):
            raise RuntimeError("template WAL was not checkpointed")
        _template["path"] = path
    return _template["path"]


def pytest_sessionfinish(session, exitstatus):
    if _template["path"] is not None:
        shutil.rmtree(os.path.dirname(_template["path"]), ignore_errors=True)


def _init_from_template(self) -> None:
    path = self.path if isinstance(self.path, str) else os.fspath(self.path)
    if (not _current_test.get("real_migrations")
            and not path.startswith(("file:", ":memory:"))
            and getattr(self._tls, "conn", None) is None
            and not os.path.exists(path)):
        shutil.copyfile(_migrated_template(), path)
    _real_init(self)


_db_module.Database.init = _init_from_template


def pytest_configure(config):
    config.addinivalue_line(
        "markers",
        "real_migrations: Database.init() on a fresh file runs every "
        "migration instead of copying the session's migrated template",
    )


@pytest.hookimpl(tryfirst=True)
def pytest_runtest_protocol(item, nextitem):
    _current_test["id"] = item.nodeid
    _current_test["real_migrations"] = (
        item.get_closest_marker("real_migrations") is not None)
    return None
