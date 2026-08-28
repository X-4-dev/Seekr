"""§4.9 — tier A: resolve a release group and hand beets `--search-id`.

Seekr stores a release GROUP id; `beet --search-id` needs RELEASE ids
(album_for_id calls get_release, so a group id 404s and yields None -- silently,
as "no candidates", which looks identical to a weak match). The resolution step
bridges that, against the local mirror, for free.

The load-bearing constraint: beets applies `search_ids` as SESSION config to
every task in the run (beets/importer/stages.py:153), so an ID-directed album
must be imported ALONE. Batching it with others would apply its release ids to
their albums too.
"""

from __future__ import annotations

import os

import pytest

import soularr
from soularr import beets_import
from tests.test_beets_import import _fake_run, _make_staging

RGID = "48140466-cff6-3222-bd55-63c27e43190d"
REL_A = "76df3287-6cda-33eb-8e9a-044b5e15ffdd"
REL_B = "f3f1fbda-df20-4ee3-af8b-b64ebf9605cf"


class _Resp:
    def __init__(self, payload, status=200):
        self._payload = payload
        self.status_code = status

    def json(self):
        return self._payload

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


class TestResolveReleaseIds:
    """rgid -> member release MBIDs, via the forwarder."""

    def test_returns_member_release_ids(self, s, monkeypatch):
        s.musicbrainz_host = "100.64.10.3:5001"
        monkeypatch.setattr(
            beets_import.requests, "get",
            lambda *a, **k: _Resp({"releases": [{"id": REL_A}, {"id": REL_B}]}),
        )
        assert beets_import.resolve_release_ids(RGID) == [REL_A, REL_B]

    def test_hits_the_configured_forwarder(self, s, monkeypatch):
        s.musicbrainz_host = "100.64.10.3:5001"
        seen = {}

        def fake_get(url, **kwargs):
            seen["url"] = url
            seen["params"] = kwargs.get("params")
            return _Resp({"releases": [{"id": REL_A}]})

        monkeypatch.setattr(beets_import.requests, "get", fake_get)
        beets_import.resolve_release_ids(RGID)
        assert seen["url"] == f"http://100.64.10.3:5001/ws/2/release-group/{RGID}"
        assert seen["params"]["inc"] == "releases"

    def test_capped_so_one_group_cannot_flood_the_matcher(self, s, monkeypatch):
        # A popular group carries 50+ editions. Each is a free local lookup but
        # still costs a distance computation, and beets holds them all in memory.
        s.musicbrainz_host = "100.64.10.3:5001"
        many = [{"id": f"{i:08d}-0000-0000-0000-000000000000"} for i in range(60)]
        monkeypatch.setattr(
            beets_import.requests, "get", lambda *a, **k: _Resp({"releases": many})
        )
        assert len(beets_import.resolve_release_ids(RGID)) == beets_import.TIER_A_MAX_RELEASES

    def test_no_host_configured_returns_nothing(self, s):
        # Tier A is additive. Without a mirror there is nothing free to resolve
        # against, and doing it over the public API would cost the request it saves.
        s.musicbrainz_host = ""
        assert beets_import.resolve_release_ids(RGID) == []

    def test_empty_group_returns_nothing(self, s, monkeypatch):
        s.musicbrainz_host = "100.64.10.3:5001"
        monkeypatch.setattr(
            beets_import.requests, "get", lambda *a, **k: _Resp({"releases": []})
        )
        assert beets_import.resolve_release_ids(RGID) == []

    def test_transport_failure_returns_nothing_and_does_not_raise(self, s, monkeypatch):
        # Tier A must NEVER block an import that would otherwise have worked.
        s.musicbrainz_host = "100.64.10.3:5001"

        def boom(*a, **k):
            raise beets_import.requests.RequestException("down")

        monkeypatch.setattr(beets_import.requests, "get", boom)
        assert beets_import.resolve_release_ids(RGID) == []

    def test_http_error_returns_nothing(self, s, monkeypatch):
        s.musicbrainz_host = "100.64.10.3:5001"
        monkeypatch.setattr(
            beets_import.requests, "get", lambda *a, **k: _Resp({}, status=503)
        )
        assert beets_import.resolve_release_ids(RGID) == []

    def test_no_rgid_returns_nothing(self, s):
        s.musicbrainz_host = "100.64.10.3:5001"
        assert beets_import.resolve_release_ids(None) == []
        assert beets_import.resolve_release_ids("") == []


def _import_cmd(fake):
    """The `beet import` invocation, not a preflight.

    The wrapper also shells out for config-drift and verdict preflights
    (`beet config -d`, `beet version`), so calls[0] is NOT the import -- an
    assertion against it passes for the wrong reason.
    """
    for cmd, _kwargs in fake.calls:
        if "import" in cmd:
            return cmd
    raise AssertionError(f"no `beet import` invocation in {fake.calls!r}")


class TestSearchIdsReachTheCommandLine:
    def test_search_id_args_are_passed_to_beet(self, s, tmp_path, monkeypatch):
        s.beets_config_dir = str(tmp_path / "beetsdir")
        os.makedirs(s.beets_config_dir, exist_ok=True)
        fake = _fake_run(empties=True)
        monkeypatch.setattr(s.subprocess, "run", fake)
        folder = _make_staging(tmp_path)
        s.beets_import_album(str(folder), search_ids=[REL_A, REL_B])

        cmd = _import_cmd(fake)
        assert cmd.count("--search-id") == 2
        assert REL_A in cmd and REL_B in cmd

    def test_search_ids_precede_the_folder(self, s, tmp_path, monkeypatch):
        # beets parses options before positionals; a --search-id after the folder
        # would be read as another path.
        s.beets_config_dir = str(tmp_path / "beetsdir")
        os.makedirs(s.beets_config_dir, exist_ok=True)
        fake = _fake_run(empties=True)
        monkeypatch.setattr(s.subprocess, "run", fake)
        folder = _make_staging(tmp_path)
        s.beets_import_album(str(folder), search_ids=[REL_A])

        cmd = _import_cmd(fake)
        assert cmd.index("--search-id") < cmd.index(str(folder))

    def test_no_search_ids_means_no_flag(self, s, tmp_path, monkeypatch):
        s.beets_config_dir = str(tmp_path / "beetsdir")
        os.makedirs(s.beets_config_dir, exist_ok=True)
        fake = _fake_run(empties=True)
        monkeypatch.setattr(s.subprocess, "run", fake)
        s.beets_import_album(str(_make_staging(tmp_path)))
        assert "--search-id" not in _import_cmd(fake)


class TestIdDirectedAlbumsImportAlone:
    """The gate: beets applies search_ids to EVERY task in the run.

    beets/importer/stages.py:153 reads them from session config, so an
    ID-directed album batched with others would have its release ids applied to
    their albums as well -- producing confident matches against the wrong record.
    """

    def test_an_id_directed_entry_is_never_batched_with_others(self):
        plain_a = beets_import._PendingImport("/a")
        directed = beets_import._PendingImport("/b", search_ids=[REL_A])
        plain_b = beets_import._PendingImport("/c")

        batch = beets_import._take_batch([plain_a, directed, plain_b])
        assert batch == [plain_a], "must stop before the ID-directed entry"

    def test_an_id_directed_entry_at_the_head_goes_alone(self):
        directed = beets_import._PendingImport("/b", search_ids=[REL_A])
        plain = beets_import._PendingImport("/c")

        batch = beets_import._take_batch([directed, plain])
        assert batch == [directed], "an ID-directed album imports by itself"

    def test_plain_entries_still_batch_together(self):
        entries = [beets_import._PendingImport(f"/{i}") for i in range(5)]
        assert beets_import._take_batch(entries) == entries

    def test_batching_still_respects_the_max(self):
        entries = [
            beets_import._PendingImport(f"/{i}")
            for i in range(beets_import.BEETS_BATCH_MAX + 3)
        ]
        assert len(beets_import._take_batch(entries)) == beets_import.BEETS_BATCH_MAX


