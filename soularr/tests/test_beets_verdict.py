"""Tests for the beets verdict-telemetry plugin (tools/beets-plugs/soularr_verdict.py).

The plugin runs inside the `beet` process, so it lives outside the soularr package
and imports nothing from it. Tests reach it by putting its pluginpath directory on
sys.path and importing it as a top-level module, exactly as beets does (beets
prepends every `pluginpath` entry to `beetsplug.__path__` and to sys.path).

No real beets import session is ever constructed: `build_record` takes a
task-shaped object, so SimpleNamespace fakes exercise it fully.
"""
import os
import re
import sys
from types import SimpleNamespace

_PLUGINPATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "..", "tools", "beets-plugs",
)
sys.path.insert(0, _PLUGINPATH)

import soularr_verdict  # noqa: E402


class _Distance:
    """Stands in for beets' Distance: a float-able object whose items() yields
    (penalty_key, weighted_distance) pairs, largest first, zeroes excluded."""

    def __init__(self, value, penalties=()):
        self._value = value
        self._penalties = list(penalties)

    def __float__(self):
        return self._value

    def items(self):
        return list(self._penalties)


def _match(distance=0.02, penalties=(), missing=0, unmatched=0,
           data_source="MusicBrainz", album_id="mb-1",
           artist="Boards of Canada", album="Geogaddi"):
    return SimpleNamespace(
        info=SimpleNamespace(
            data_source=data_source, album_id=album_id,
            artist=artist, album=album,
        ),
        distance=_Distance(distance, penalties),
        extra_tracks=[object()] * missing,
        extra_items=[object()] * unmatched,
    )


def _task(paths=(b"/downloads/.staging/8412/Artist - Album (2020)",),
          action="APPLY", rec="strong", cur_artist="Artist",
          cur_album="Album", items=3, candidates=None):
    """A beets < 2.14 album task: the read tags are cur_artist/cur_album."""
    return SimpleNamespace(
        paths=list(paths),
        is_album=True,
        choice_flag=SimpleNamespace(name=action),
        rec=SimpleNamespace(name=rec),
        cur_artist=cur_artist,
        cur_album=cur_album,
        items=[object()] * items,
        candidates=list(candidates or []),
    )


def _task_214(artist="Artist", album="Album", **kw):
    """A beets >= 2.14 album task: cur_artist/cur_album are gone and the read
    tags live on `task.source` (Source.artist / Source.name)."""
    task = _task(**kw)
    del task.cur_artist, task.cur_album
    task.source = SimpleNamespace(type="album", artist=artist, name=album)
    return task


class TestSplitStagingPath:
    def test_extracts_album_id_and_folder_from_staging_path(self):
        assert soularr_verdict._split_staging_path(
            "/downloads/.staging/8412/Artist - Album (2020)"
        ) == ("8412", "Artist - Album (2020)")

    def test_legacy_path_without_staging_dir_has_no_album_id(self):
        # Imports interrupted before the .staging/<id>/ change staged directly
        # into download_dir/<name>; those must still record, just without an id.
        assert soularr_verdict._split_staging_path(
            "/downloads/Artist - Album (2020)"
        ) == (None, "Artist - Album (2020)")

    def test_tolerates_trailing_separator(self):
        assert soularr_verdict._split_staging_path(
            "/downloads/.staging/8412/Artist - Album (2020)/"
        ) == ("8412", "Artist - Album (2020)")


class TestIsAlbumTask:
    def test_album_task_is_recognised(self):
        assert soularr_verdict._is_album_task(_task()) is True
        assert soularr_verdict._is_album_task(_task_214()) is True

    def test_singleton_and_sentinel_tasks_are_rejected(self):
        # Shaped as beets builds them: every task has `items` (BaseImportTask), and
        # before 2.14 every task also had a class-level `cur_album`, so neither
        # attribute tells them apart. A SingletonImportTask sets is_album False; a
        # SentinelImportTask leaves it True but has no items.
        singleton = SimpleNamespace(paths=[b"/x/y.flac"], item=object(),
                                    items=[object()], cur_album=None, is_album=False)
        sentinel = SimpleNamespace(paths=[], items=[], cur_album=None, is_album=True)
        assert soularr_verdict._is_album_task(singleton) is False
        assert soularr_verdict._is_album_task(sentinel) is False


class TestBuildRecord:
    def test_applied_match_records_action_and_distance(self):
        rec = soularr_verdict.build_record(
            _task(candidates=[_match(distance=0.02)]))
        assert rec["action"] == "apply"
        assert rec["rec"] == "strong"
        assert rec["n_candidates"] == 1
        assert rec["candidates"][0]["distance"] == 0.02
        assert rec["album_id"] == "8412"
        assert rec["folder"] == "Artist - Album (2020)"
        assert rec["n_items"] == 3

    def test_bytes_paths_are_decoded(self):
        rec = soularr_verdict.build_record(_task())
        assert rec["path"] == "/downloads/.staging/8412/Artist - Album (2020)"

    def test_skip_with_no_candidates(self):
        rec = soularr_verdict.build_record(
            _task(action="SKIP", rec="none", candidates=[]))
        assert rec["action"] == "skip"
        assert rec["n_candidates"] == 0
        assert rec["candidates"] == []

    def test_missing_and_unmatched_tracks_are_counted(self):
        rec = soularr_verdict.build_record(_task(
            action="SKIP", rec="medium",
            candidates=[_match(distance=0.31,
                               penalties=[("missing_tracks", 0.29),
                                          ("track_title", 0.02)],
                               missing=1)],
        ))
        best = rec["candidates"][0]
        assert best["missing_tracks"] == 1
        assert best["unmatched_tracks"] == 0
        assert best["penalties"] == [["missing_tracks", 0.29], ["track_title", 0.02]]

    def test_empty_tags_survive_as_empty_strings(self):
        # The direct measurement of "beets had no tags to search on".
        rec = soularr_verdict.build_record(
            _task(cur_artist="", cur_album=None, candidates=[]))
        assert rec["read_artist"] == ""
        assert rec["read_album"] == ""

    def test_read_tags_come_from_task_source_on_beets_214(self):
        rec = soularr_verdict.build_record(_task_214(artist="Seefeel", album="Quique"))
        assert (rec["read_artist"], rec["read_album"]) == ("Seefeel", "Quique")

    def test_read_tags_survive_a_source_that_cannot_build(self):
        # task.source is a cached_property over the items; if it raises, the
        # record must still be written (with empty read tags).
        class Task:
            paths = [b"/downloads/.staging/1/A - B"]
            items = [object()]
            is_album = True

            @property
            def source(self):
                raise ValueError("no items to read")

        rec = soularr_verdict.build_record(Task())
        assert (rec["read_artist"], rec["read_album"]) == ("", "")
        assert rec["folder"] == "A - B"

    def test_candidates_are_truncated_in_order(self):
        cands = [_match(album_id=f"mb-{i}", distance=i / 100) for i in range(5)]
        rec = soularr_verdict.build_record(_task(candidates=cands), max_candidates=2)
        assert rec["n_candidates"] == 5
        assert [c["album_id"] for c in rec["candidates"]] == ["mb-0", "mb-1"]

    def test_record_is_json_serialisable(self):
        import json
        rec = soularr_verdict.build_record(
            _task(candidates=[_match(penalties=[("artist", 0.1)])]))
        assert json.loads(json.dumps(rec))["folder"] == "Artist - Album (2020)"

    def test_timestamp_is_recorded_in_the_documented_format(self):
        # `ts` is what dates a verdict when two generations of the log are read
        # back together, so its format is part of the on-disk contract.
        from datetime import datetime
        rec = soularr_verdict.build_record(
            _task(), now=datetime(2026, 7, 26, 14, 2, 11))
        assert rec["ts"] == "2026-07-26T14:02:11"

    def test_missing_attributes_do_not_raise(self):
        # A future beets may drop or rename a field; a diagnostic must degrade,
        # never fail an import.
        bare = SimpleNamespace(paths=[b"/downloads/X - Y (2020)"],
                               items=[], cur_album="Y")
        rec = soularr_verdict.build_record(bare)
        assert rec["action"] is None
        assert rec["rec"] is None
        assert rec["n_candidates"] == 0


class TestAppendRecord:
    def test_appends_one_json_line_per_call(self, tmp_path):
        import json
        path = str(tmp_path / "verdicts.jsonl")
        soularr_verdict.append_record(path, {"folder": "A"}, 0)
        soularr_verdict.append_record(path, {"folder": "B"}, 0)
        lines = open(path, encoding="utf-8").read().splitlines()
        assert [json.loads(line)["folder"] for line in lines] == ["A", "B"]

    def test_creates_missing_parent_directory(self, tmp_path):
        path = str(tmp_path / "nested" / "verdicts.jsonl")
        soularr_verdict.append_record(path, {"folder": "A"}, 0)
        assert os.path.isfile(path)

    def test_rotates_past_max_bytes_keeping_one_generation(self, tmp_path):
        path = str(tmp_path / "verdicts.jsonl")
        soularr_verdict.append_record(path, {"folder": "first"}, 0)
        # max_bytes below the existing size forces a rotation on the next append.
        soularr_verdict.append_record(path, {"folder": "second"}, 1)
        assert "first" in open(path + ".1", encoding="utf-8").read()
        assert "second" in open(path, encoding="utf-8").read()
        assert "first" not in open(path, encoding="utf-8").read()

    def test_rotation_replaces_the_previous_generation(self, tmp_path):
        path = str(tmp_path / "verdicts.jsonl")
        soularr_verdict.append_record(path, {"folder": "one"}, 0)
        soularr_verdict.append_record(path, {"folder": "two"}, 1)
        soularr_verdict.append_record(path, {"folder": "three"}, 1)
        assert "two" in open(path + ".1", encoding="utf-8").read()
        assert not os.path.exists(path + ".2")

    def test_rotation_enabled_on_a_not_yet_existing_file(self, tmp_path):
        # The very first append of a fresh deploy runs with the default
        # max_bytes; there is nothing to rotate yet and it must not trip on that.
        path = str(tmp_path / "verdicts.jsonl")
        soularr_verdict.append_record(path, {"folder": "first"}, 5000000)
        assert "first" in open(path, encoding="utf-8").read()
        assert not os.path.exists(path + ".1")

    def test_max_bytes_zero_never_rotates(self, tmp_path):
        path = str(tmp_path / "verdicts.jsonl")
        for name in ("a", "b", "c"):
            soularr_verdict.append_record(path, {"folder": name}, 0)
        assert not os.path.exists(path + ".1")
        assert len(open(path, encoding="utf-8").read().splitlines()) == 3


class TestPlugin:
    def _plugin(self, tmp_path, **cfg):
        plugin = soularr_verdict.SoularrVerdictPlugin()
        plugin.config.set({
            "path": str(tmp_path / "verdicts.jsonl"),
            "candidates": 3,
            "max_bytes": 0,
            **cfg,
        })
        return plugin

    def test_records_an_album_task(self, tmp_path):
        import json
        plugin = self._plugin(tmp_path)
        plugin.record_choice(session=None, task=_task(candidates=[_match()]))
        line = open(tmp_path / "verdicts.jsonl", encoding="utf-8").read().strip()
        assert json.loads(line)["folder"] == "Artist - Album (2020)"

    def test_ignores_non_album_tasks(self, tmp_path):
        plugin = self._plugin(tmp_path)
        plugin.record_choice(session=None, task=SimpleNamespace(paths=[]))
        assert not os.path.exists(tmp_path / "verdicts.jsonl")

    def test_swallows_any_failure(self, tmp_path):
        # A diagnostic must never be the reason an album fails to import.
        plugin = self._plugin(tmp_path)

        class Exploding:
            # An album task, so it gets past _is_album_task and actually
            # reaches build_record, where it blows up.
            paths = [b"/downloads/A - B (2020)"]
            items = [object()]
            is_album = True

            @property
            def candidates(self):
                raise RuntimeError("boom")

        plugin.record_choice(session=None, task=Exploding())  # must not raise
        assert not os.path.exists(tmp_path / "verdicts.jsonl")

    def test_registers_on_import_task_choice(self, tmp_path):
        # Check `_raw_listeners`, not `listeners`: register_listener stores the
        # raw callable in the former and a log-level-wrapping closure in the
        # latter, so an identity check against `listeners` would never match.
        plugin = self._plugin(tmp_path)
        raw = soularr_verdict.BeetsPlugin._raw_listeners["import_task_choice"]
        assert plugin.record_choice in raw


class TestBakedConfig:
    """The image-baked beets config must enable the plugin, and the pluginpath it
    names must be the directory the plugin actually ships in. Getting either wrong
    is silent: beets loads fine and simply records nothing."""

    _SOULARR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

    def _config_text(self):
        path = os.path.join(self._SOULARR, "beets", "config.yaml")
        return open(path, encoding="utf-8").read()

    def _image_plugins(self):
        """The file names the Dockerfile copies from tools/beets-plugs/."""
        text = open(os.path.join(self._SOULARR, "Dockerfile"), encoding="utf-8").read()
        copy = re.search(r"^COPY --from=beets-plugs((?:.*\\\n)*.*)$", text, re.M)
        assert copy, "Dockerfile no longer copies from the beets-plugs context"
        words = copy.group(1).replace("\\\n", " ").split()
        assert words[-1] == "./beets/pluginpath/"
        return words[:-1]

    def test_plugin_is_listed(self):
        plugins_line = next(
            line for line in self._config_text().splitlines()
            if line.startswith("plugins:")
        )
        assert "soularr_verdict" in plugins_line.split()

    def test_pluginpath_points_at_the_shipped_directory(self):
        assert "pluginpath: [/app/beets/pluginpath]" in self._config_text()
        # The Dockerfile fills /app/beets/pluginpath from tools/beets-plugs/.
        assert "soularr_verdict.py" in self._image_plugins()

    def test_image_ships_every_enabled_repo_plugin(self):
        # The COPY list is by name. A plugin enabled in config.yaml that lives in
        # tools/beets-plugs/ but is missing from it builds fine and then fails every
        # beet run with "unable to load plugin" (or, for lyrics, silently loads
        # beets' stock plugin instead of the fork).
        plugins_line = next(
            line for line in self._config_text().splitlines()
            if line.startswith("plugins:")
        )
        ours = [name for name in plugins_line.split()[1:]
                if os.path.isfile(os.path.join(_PLUGINPATH, name + ".py"))]
        assert "soularr_verdict" in ours and "lyrics" in ours
        shipped = self._image_plugins()
        assert [n for n in ours if n + ".py" not in shipped] == []
        # And the build can't fail on a file that isn't there.
        assert [f for f in shipped
                if not os.path.isfile(os.path.join(_PLUGINPATH, f))] == []
