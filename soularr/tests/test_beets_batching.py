"""`beet import` batching, and the absence of `--search-id`.

Tier A (resolve Seekr's release group, hand beets `--search-id`) was removed on
2026-09-23. It had never run: no grab entry carried the release group id, so the
importer always resolved None. Measured once it was made to work, it was not the
additive step it claimed to be -- with search ids beets never searches, so every
album with an id would have been limited to the first 25 member releases
MusicBrainz happened to return, with Discogs and Deezer candidates excluded.
beets matches on the files' own tags and names, as it always has in practice.
"""

from __future__ import annotations

import os

from soularr import beets_import
from tests.test_beets_import import _fake_run, _make_staging


def _import_cmd(fake):
    """The `beet import` invocation, not a preflight (`beet config -d`,
    `beet version` also go through subprocess.run)."""
    for cmd, _kwargs in fake.calls:
        if "import" in cmd:
            return cmd
    raise AssertionError(f"no `beet import` invocation in {fake.calls!r}")


def test_beets_is_never_handed_search_ids(s, tmp_path, monkeypatch):
    s.beets_config_dir = str(tmp_path / "beetsdir")
    os.makedirs(s.beets_config_dir, exist_ok=True)
    fake = _fake_run(empties=True)
    monkeypatch.setattr(s.subprocess, "run", fake)
    s.beets_import_album(str(_make_staging(tmp_path)))
    assert "--search-id" not in _import_cmd(fake)


def test_entries_batch_together():
    entries = [beets_import._PendingImport(f"/{i}") for i in range(5)]
    assert beets_import._take_batch(entries) == entries


def test_batching_respects_the_max():
    entries = [beets_import._PendingImport(f"/{i}")
               for i in range(beets_import.BEETS_BATCH_MAX + 3)]
    assert len(beets_import._take_batch(entries)) == beets_import.BEETS_BATCH_MAX


def test_an_empty_queue_is_an_empty_batch():
    assert beets_import._take_batch([]) == []
