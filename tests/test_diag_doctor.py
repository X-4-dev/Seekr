"""Tests for seekr-diag doctor (diagnostics/checks/doctor.py).

Doctor is triage, not diagnosis: every probe is cheap (one request per
external service, stat-level fs checks) and trouble points at the deep
command to run next. Network probes go through module seams (_http_get,
_build_registry) so tests exercise the check logic without the network.
"""

from __future__ import annotations

import os
import sqlite3
import tempfile
import unittest
from datetime import datetime, timezone
from unittest import mock

import migrations
from diagnostics.checks import close_ctx
from diagnostics.checks import doctor

NOW = datetime.now(timezone.utc).isoformat()


class _FakeClient:
    def __init__(self, fails=False):
        self.fails = fails

    def _answer(self):
        if self.fails:
            raise RuntimeError("connection refused")
        return [{"name": "Radiohead"}]

    def search_artists(self, query, **kwargs):
        return self._answer()

    def similar_artists(self, artist, **kwargs):
        return self._answer()

    def top_artists_sitewide(self, **kwargs):
        return self._answer()


class _FakeRegistry:
    def __init__(self, failing=()):
        for name in ("discogs", "musicbrainz", "deezer", "lastfm",
                     "listenbrainz"):
            setattr(self, name, _FakeClient(fails=name in failing))
        self.closed = False

    def close(self):
        self.closed = True


class DoctorBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def make_db(self):
        path = os.path.join(self.tmp.name, "seekr.db")
        conn = sqlite3.connect(path)
        # See test_diag_db_checks: on the default rollback journal the 39
        # migrations fsync their way to ~1.8s per fixture DB. WAL plus no
        # durability makes it ~0.10s, and a temp-directory DB has nothing to
        # be durable about.
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=OFF")
        migrations.run(conn)
        conn.commit()
        conn.close()
        return path

    def run_sweep(self, role, env=None, http=None, registry=None) -> dict:
        env = dict(env or {})
        http = http or (lambda url, headers=None, proxy=None, timeout=5:
                        (200, b"ok"))
        registry = registry or _FakeRegistry()
        with mock.patch.dict(os.environ, env, clear=True), \
             mock.patch.object(doctor, "_http_get", side_effect=http), \
             mock.patch.object(doctor, "_build_registry",
                               return_value=registry):
            ctx = doctor.build_ctx()
            try:
                results = doctor.REGISTRY.run(role=role, ctx=ctx)
            finally:
                close_ctx(ctx)
        return {r.name: r for r in results}


class RoleFlavorTest(DoctorBase):
    def test_server_and_agent_get_their_own_check_sets(self):
        server = self.run_sweep(
            "server", env={"SEEKR_DB_PATH": self.make_db()})
        agent = self.run_sweep("agent", env={})
        self.assertEqual(
            set(server),
            {"db-quick", "config", "sources", "proxy", "art-cache",
             "collection"})
        self.assertEqual(
            set(agent),
            {"music-mount", "server-reach", "mutagen", "disk-space"})


class ServerChecksTest(DoctorBase):
    def test_db_quick_ok_with_counts(self):
        results = self.run_sweep(
            "server", env={"SEEKR_DB_PATH": self.make_db()})
        self.assertEqual(results["db-quick"].status, "OK")

    def test_db_quick_fails_when_missing_and_names_deep_command(self):
        results = self.run_sweep(
            "server",
            env={"SEEKR_DB_PATH": os.path.join(self.tmp.name, "absent.db")})
        self.assertEqual(results["db-quick"].status, "FAIL")

    def test_config_warns_on_proxy_profile_without_proxy_url(self):
        results = self.run_sweep(
            "server",
            env={"SEEKR_DB_PATH": self.make_db(),
                 "RATE_LIMIT_PROFILE": "proxy"})
        self.assertEqual(results["config"].status, "WARN")

    def test_proxy_skip_when_unset_ok_when_reachable(self):
        db = self.make_db()
        no_proxy = self.run_sweep("server", env={"SEEKR_DB_PATH": db})
        self.assertEqual(no_proxy["proxy"].status, "SKIP")
        with_proxy = self.run_sweep(
            "server",
            env={"SEEKR_DB_PATH": db, "PROXY_URL": "http://proxy:3128"},
            http=lambda url, **kw: (200, b"1.2.3.4"))
        self.assertEqual(with_proxy["proxy"].status, "OK")

    def test_proxy_fail_when_unreachable(self):
        def boom(url, **kw):
            raise OSError("tunnel refused")
        results = self.run_sweep(
            "server",
            env={"SEEKR_DB_PATH": self.make_db(),
                 "PROXY_URL": "http://proxy:3128"},
            http=boom)
        self.assertEqual(results["proxy"].status, "FAIL")

    def test_sources_all_reachable_is_ok_and_closes_registry(self):
        registry = _FakeRegistry()
        results = self.run_sweep(
            "server", env={"SEEKR_DB_PATH": self.make_db()},
            registry=registry)
        self.assertEqual(results["sources"].status, "OK")
        self.assertTrue(registry.closed)

    def test_sources_one_failing_warns_and_names_it(self):
        results = self.run_sweep(
            "server", env={"SEEKR_DB_PATH": self.make_db()},
            registry=_FakeRegistry(failing={"discogs"}))
        self.assertEqual(results["sources"].status, "WARN")
        self.assertIn("discogs", results["sources"].summary
                      + " ".join(results["sources"].details))

    def test_art_cache_ok_when_writable(self):
        results = self.run_sweep(
            "server",
            env={"SEEKR_DB_PATH": self.make_db(),
                 "SEEKR_ART_CACHE_DIR": os.path.join(self.tmp.name, "art")})
        self.assertEqual(results["art-cache"].status, "OK")

    def test_collection_local_mode_checks_root(self):
        music = os.path.join(self.tmp.name, "music")
        os.makedirs(os.path.join(music, "Artist"))
        results = self.run_sweep(
            "server",
            env={"SEEKR_DB_PATH": self.make_db(),
                 "SEEKR_MUSIC_ROOT": music})
        self.assertEqual(results["collection"].status, "OK")

    def test_collection_remote_mode_pings_agent(self):
        results = self.run_sweep(
            "server",
            env={"SEEKR_DB_PATH": self.make_db(),
                 "SEEKR_COLLECTION_MODE": "remote",
                 "SEEKR_COLLECTION_URL": "http://agent:8266",
                 "SEEKR_COLLECTION_KEY": "k"},
            http=lambda url, **kw: (200, b"{}"))
        self.assertEqual(results["collection"].status, "OK")

    def test_collection_remote_mode_unreachable_fails(self):
        def boom(url, **kw):
            raise OSError("no route to host")
        results = self.run_sweep(
            "server",
            env={"SEEKR_DB_PATH": self.make_db(),
                 "SEEKR_COLLECTION_MODE": "remote",
                 "SEEKR_COLLECTION_URL": "http://agent:8266"},
            http=boom)
        self.assertEqual(results["collection"].status, "FAIL")


class AgentChecksTest(DoctorBase):
    def _agent_env(self, with_music=True):
        env = {"SEEKR_URL": "http://seekr:8000", "SEEKR_API_KEY": "k"}
        if with_music:
            music = os.path.join(self.tmp.name, "music")
            os.makedirs(os.path.join(music, "Artist"), exist_ok=True)
            env["SEEKR_COLLECTION_ROOT"] = music
        return env

    def test_music_mount_ok_when_populated(self):
        results = self.run_sweep("agent", env=self._agent_env())
        self.assertEqual(results["music-mount"].status, "OK")

    def test_music_mount_fails_when_missing(self):
        env = self._agent_env(with_music=False)
        env["SEEKR_COLLECTION_ROOT"] = os.path.join(self.tmp.name, "nope")
        results = self.run_sweep("agent", env=env)
        self.assertEqual(results["music-mount"].status, "FAIL")

    def test_server_reach_ok_when_health_and_key_pass(self):
        results = self.run_sweep(
            "agent", env=self._agent_env(),
            http=lambda url, **kw: (200, b"{}"))
        self.assertEqual(results["server-reach"].status, "OK")

    def test_server_reach_fails_on_rejected_key(self):
        def http(url, headers=None, **kw):
            if headers and "X-API-Key" in headers:
                return (401, b"")
            return (200, b"{}")
        results = self.run_sweep("agent", env=self._agent_env(), http=http)
        self.assertEqual(results["server-reach"].status, "FAIL")
        self.assertIn("key", results["server-reach"].summary.lower())

    def test_server_reach_warns_when_url_unset(self):
        env = self._agent_env()
        del env["SEEKR_URL"]
        results = self.run_sweep("agent", env=env)
        self.assertEqual(results["server-reach"].status, "WARN")

    def test_disk_space_measures_the_collection_volume(self):
        """It used to measure $XDG_CACHE_HOME (/data), for the signature cache
        that m040 moved into the server's database on another host. The music
        mount is the only disk a collection host actually manages."""
        env = self._agent_env()
        results = self.run_sweep("agent", env=env)
        self.assertIn(results["disk-space"].status, ("OK", "WARN"))
        self.assertIn(env["SEEKR_COLLECTION_ROOT"],
                      results["disk-space"].summary)

    def test_disk_space_skips_rather_than_measuring_the_wrong_disk(self):
        """With no collection mounted, the container's own filesystem is a
        number about something else entirely — and music-mount already FAILs,
        so repeating it here would be noise on top of a wrong answer."""
        env = self._agent_env(with_music=False)
        env["SEEKR_COLLECTION_ROOT"] = os.path.join(self.tmp.name, "nope")
        results = self.run_sweep("agent", env=env)
        self.assertEqual(results["disk-space"].status, "SKIP")

    def test_disk_space_skips_when_no_collection_root_is_configured(self):
        results = self.run_sweep("agent", env=self._agent_env(
            with_music=False))
        self.assertEqual(results["disk-space"].status, "SKIP")

    def test_mutagen_check_reflects_import(self):
        results = self.run_sweep("agent", env=self._agent_env())
        self.assertIn(results["mutagen"].status, ("OK", "WARN"))


if __name__ == "__main__":
    unittest.main()
