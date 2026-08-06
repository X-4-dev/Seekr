"""The §6.2 probe's candidate gate.

`assess` is the only thing standing between `--run --yes` and a deleted
production artist, so its blockers are tested rather than trusted. The docker
orchestration around it is not covered here — it cannot run without the
collection host — and that gap is stated in the tool's own docstring.
"""

from __future__ import annotations

import importlib.util
import sys
import unittest
import unittest.mock
from importlib.machinery import SourceFileLoader
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent


def _load_probe():
    cached = sys.modules.get("_probe_a3b_under_test")
    if cached is not None:
        return cached
    path = _REPO_ROOT / "tools" / "probe_a3b_one_artist.py"
    loader = SourceFileLoader("_probe_a3b_under_test", str(path))
    spec = importlib.util.spec_from_loader("_probe_a3b_under_test", loader)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["_probe_a3b_under_test"] = mod
    loader.exec_module(mod)
    return mod


probe = _load_probe()


def _artist(**kw):
    """A clean candidate: the shape the DB census said 151 artists have."""
    base = {
        "id": 309, "name": "Malibu Ken", "monitor_mode": "all",
        "added_at": "2026-05-23T17:03:53Z", "synced_at": "2026-05-23T17:04Z",
        "mb_id": "mb-1", "deezer_id": 2, "discogs_id": 3,
        "mb_id_origin": None, "deezer_id_origin": None,
        "discogs_id_origin": None,
        "albums": 1, "owned": 1, "wanted": 0, "same_named_rows": 0,
    }
    base.update(kw)
    return base


def _probe_result(**kw):
    base = {"mutagen": True, "n_releases": 1, "n_keyed": 1,
            "folder": "Malibu Ken", "album_dirs": ["Malibu Ken"]}
    base.update(kw)
    return base


class BlockerTest(unittest.TestCase):
    def test_a_clean_candidate_has_no_blockers(self):
        blockers, _ = probe.assess(_artist(), _probe_result())
        self.assertEqual(blockers, [])

    def test_no_evidence_key_blocks(self):
        """The whole point is to run the add path WITH evidence. A folder
        whose files carry no identifier measures nothing about proving."""
        blockers, _ = probe.assess(
            _artist(), _probe_result(n_releases=4, n_keyed=0))
        self.assertEqual(len(blockers), 1)
        self.assertIn("evidence key", blockers[0])

    def test_missing_mutagen_blocks(self):
        """Without a tag reader the scan resolves by name search only, so the
        run would measure the container rather than the fix -- the trap that
        hid a 91% fallback rate behind an ID3-only reader."""
        blockers, _ = probe.assess(_artist(), _probe_result(mutagen=False))
        self.assertTrue(any("mutagen" in b for b in blockers))

    def test_wanted_albums_block(self):
        """Deleting the row discards the Wanted queue and nothing re-derives
        it."""
        blockers, _ = probe.assess(_artist(wanted=3), _probe_result())
        self.assertTrue(any("WANTED" in b for b in blockers))

    def test_blockers_accumulate(self):
        blockers, _ = probe.assess(
            _artist(wanted=3), _probe_result(mutagen=False, n_keyed=0))
        self.assertEqual(len(blockers), 3)


class WarningTest(unittest.TestCase):
    def test_a_clean_candidate_warns_about_nothing(self):
        _, warnings = probe.assess(_artist(), _probe_result())
        self.assertEqual(warnings, [])

    def test_a_same_named_row_warns(self):
        """C66's population: the re-add may dedup against the sibling instead
        of proving anything."""
        _, warnings = probe.assess(_artist(same_named_rows=1), _probe_result())
        self.assertTrue(any("artist_lookup_key" in w for w in warnings))

    def test_the_same_name_warning_names_the_key_it_actually_used(self):
        """The probe counts siblings with the scan's NFC+casefold lookup key,
        which is what decides the dedup -- not the DB's normalized_name. C72
        is the cost of letting those two blur together."""
        _, warnings = probe.assess(_artist(same_named_rows=1), _probe_result())
        warning = next(w for w in warnings if "artist_lookup_key" in w)
        self.assertIn("NOT the DB's normalized_name", warning)

    def test_partial_ownership_warns(self):
        _, warnings = probe.assess(
            _artist(albums=10, owned=4), _probe_result())
        self.assertTrue(any("owned" in w for w in warnings))

    def test_a_large_catalogue_warns(self):
        _, warnings = probe.assess(
            _artist(albums=400, owned=400), _probe_result())
        self.assertTrue(any("400 albums" in w for w in warnings))

    def test_a_single_source_row_warns_there_is_little_to_regress(self):
        _, warnings = probe.assess(
            _artist(deezer_id=None, discogs_id=None), _probe_result())
        self.assertTrue(any("1 source id" in w for w in warnings))

    def test_a_non_default_monitor_mode_warns(self):
        _, warnings = probe.assess(
            _artist(monitor_mode="selected"), _probe_result())
        self.assertTrue(any("monitor_mode" in w for w in warnings))

    def test_warnings_never_block(self):
        """A messy candidate is still usable; only blockers stop the run."""
        blockers, warnings = probe.assess(
            _artist(albums=400, owned=4, same_named_rows=2,
                    monitor_mode="none"),
            _probe_result())
        self.assertEqual(blockers, [])
        self.assertGreaterEqual(len(warnings), 4)


class DescribeTest(unittest.TestCase):
    def test_a_null_origin_is_shown_not_omitted(self):
        """Every production row's origins are NULL, so a blank would read as
        'not fetched' rather than 'never proved'."""
        self.assertIn("mb=mb-1(NULL)", probe.describe(_artist()))

    def test_a_proved_origin_is_shown(self):
        self.assertIn("mb=mb-1(proved)",
                      probe.describe(_artist(mb_id_origin="proved")))

    def test_an_absent_id_is_omitted(self):
        text = probe.describe(_artist(deezer_id=None))
        self.assertNotIn("deezer=", text)


if __name__ == "__main__":
    unittest.main()


class ServerRouteTest(unittest.TestCase):
    """How the probe decides it can reach the Seekr container.

    This is what makes the backup automatic or makes `--backup-taken`
    necessary, so it gates the mutation just as `assess` does. The topology is
    detected rather than assumed: the collection-agent exists for split-host
    setups but does not imply one — the server may well be the same box.
    """

    def _args(self, ssh=None, container="seekr"):
        import argparse
        return argparse.Namespace(server_container=container, server_ssh=ssh)

    def test_a_local_container_needs_no_ssh(self):
        with unittest.mock.patch.object(probe, "_container_is_local",
                                        return_value=True):
            ssh, label = probe.server_route(self._args())
        self.assertIsNone(ssh)
        self.assertIn("local docker", label)

    def test_local_wins_over_ssh(self):
        """An ssh hop to reach a container on this host is theatre."""
        with unittest.mock.patch.object(probe, "_container_is_local",
                                        return_value=True):
            ssh, label = probe.server_route(self._args(ssh="user@host"))
        self.assertIsNone(ssh)
        self.assertIn("local docker", label)

    def test_ssh_is_used_when_the_container_is_elsewhere(self):
        with unittest.mock.patch.object(probe, "_container_is_local",
                                        return_value=False):
            ssh, label = probe.server_route(self._args(ssh="user@host"))
        self.assertEqual(ssh, "user@host")
        self.assertIn("ssh user@host", label)

    def test_neither_route_reports_unreachable(self):
        """The literal 'unreachable' is load-bearing: every caller branches on
        it, and it is what forces --backup-taken."""
        with unittest.mock.patch.object(probe, "_container_is_local",
                                        return_value=False):
            ssh, label = probe.server_route(self._args())
        self.assertIsNone(ssh)
        self.assertEqual(label, "unreachable")

    def test_a_dead_docker_is_not_a_local_container(self):
        """docker ps exiting non-zero (no daemon, no permission) must read as
        'not here', never as a match.

        The stdout deliberately CONTAINS the name: an empty-stdout fixture
        passes whether or not the return code is checked, which is how the
        first version of this test failed to catch its own mutation.
        """
        import subprocess
        with unittest.mock.patch.object(
                probe.subprocess, "run",
                return_value=subprocess.CompletedProcess(
                    [], 1, "seekr\n", "cannot connect to the docker daemon")):
            self.assertFalse(probe._container_is_local("seekr"))

    def test_a_missing_docker_binary_is_not_a_local_container(self):
        with unittest.mock.patch.object(probe.subprocess, "run",
                                        side_effect=OSError("no docker")):
            self.assertFalse(probe._container_is_local("seekr"))

    def test_a_substring_name_does_not_count_as_a_match(self):
        """'seekr' must not match a container called 'seekr-test'."""
        import subprocess
        with unittest.mock.patch.object(
                probe.subprocess, "run",
                return_value=subprocess.CompletedProcess(
                    [], 0, "seekr-test\ncollection-agent\n", "")):
            self.assertFalse(probe._container_is_local("seekr"))

    def test_an_exact_name_matches(self):
        import subprocess
        with unittest.mock.patch.object(
                probe.subprocess, "run",
                return_value=subprocess.CompletedProcess(
                    [], 0, "seekr-test\nseekr\n", "")):
            self.assertTrue(probe._container_is_local("seekr"))
