"""Tests for the discard_weak beets plugin (beets/pluginpath/discard_weak.py).

The plugin runs inside the `beet` process, so it lives outside the soularr
package and imports nothing from it. Tests reach it by putting its pluginpath
directory on sys.path and importing it as a top-level module, exactly as beets
does. No real import session is constructed: the decision functions take
task-shaped objects, so SimpleNamespace fakes exercise them fully.
"""
import os
import sys
from types import SimpleNamespace

_PLUGINPATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "beets", "pluginpath",
)
sys.path.insert(0, _PLUGINPATH)

import discard_weak  # noqa: E402


class _Distance:
    """Stands in for beets' Distance: a float-able object."""

    def __init__(self, value):
        self._value = value

    def __float__(self):
        return self._value


def _match(distance=0.02, missing=0, unmatched=0):
    return SimpleNamespace(
        info=SimpleNamespace(
            data_source="MusicBrainz", album_id="mb-1",
            artist="Boards of Canada", album="Geogaddi",
        ),
        distance=_Distance(distance),
        extra_tracks=[object()] * missing,
        extra_items=[object()] * unmatched,
    )


def _task(candidates=None, paths=(b"/downloads/.staging/8412/Artist - Album",),
          action="SKIP", items=3):
    return SimpleNamespace(
        is_album=True,
        items=[object()] * items,
        paths=list(paths),
        candidates=list(candidates or []),
        choice_flag=SimpleNamespace(name=action),
    )


_POLICY = {"no_candidates": "park", "track_count": "discard", "max_distance": 0.85}


class TestClassify:
    def test_no_candidates_at_all(self):
        assert discard_weak.classify(_task(candidates=[])) == "no_candidates"

    def test_missing_tracks_is_track_count(self):
        task = _task(candidates=[_match(distance=0.05, missing=1)])
        assert discard_weak.classify(task) == "track_count"

    def test_unmatched_tracks_is_track_count(self):
        task = _task(candidates=[_match(distance=0.05, unmatched=2)])
        assert discard_weak.classify(task) == "track_count"

    def test_otherwise_distance(self):
        assert discard_weak.classify(_task(candidates=[_match(0.9)])) == "distance"


class TestShouldDiscard:
    def test_no_candidates_parks_under_default_policy(self):
        assert discard_weak.should_discard(_task(candidates=[]), _POLICY) is False

    def test_no_candidates_discards_when_policy_says_so(self):
        policy = dict(_POLICY, no_candidates="discard")
        assert discard_weak.should_discard(_task(candidates=[]), policy) is True

    def test_track_count_discards_regardless_of_distance(self):
        task = _task(candidates=[_match(distance=0.01, missing=1)])
        assert discard_weak.should_discard(task, _POLICY) is True

    def test_track_count_parks_when_policy_says_so(self):
        policy = dict(_POLICY, track_count="park")
        task = _task(candidates=[_match(distance=0.01, missing=1)])
        assert discard_weak.should_discard(task, policy) is False

    def test_distance_worse_than_threshold_discards(self):
        task = _task(candidates=[_match(distance=0.86)])
        assert discard_weak.should_discard(task, _POLICY) is True

    def test_distance_at_threshold_parks(self):
        # Strictly greater than. A candidate exactly at the threshold is kept:
        # the boundary belongs to the safe side.
        task = _task(candidates=[_match(distance=0.85)])
        assert discard_weak.should_discard(task, _POLICY) is False

    def test_typical_parked_album_is_never_touched(self):
        # strong_rec_thresh is 0.18, so everything that parks scores at least
        # that. A real album with imperfect tags must survive the default.
        task = _task(candidates=[_match(distance=0.25)])
        assert discard_weak.should_discard(task, _POLICY) is False

    def test_unreadable_distance_parks(self):
        bad = SimpleNamespace(distance=object(), extra_tracks=[], extra_items=[])
        assert discard_weak.should_discard(_task(candidates=[bad]), _POLICY) is False


class TestIsSkipped:
    """beets resolves duplicates AFTER import_task_choice, so an album it is
    about to skip as a duplicate still carries APPLY here. Considering only
    already-skipped tasks is what excludes duplicates structurally."""

    def test_skip_is_ours(self):
        assert discard_weak.is_skipped(_task(action="SKIP")) is True

    def test_apply_is_not_ours(self):
        assert discard_weak.is_skipped(_task(action="APPLY")) is False

    def test_asis_is_not_ours(self):
        assert discard_weak.is_skipped(_task(action="ASIS")) is False

    def test_missing_choice_flag_is_not_ours(self):
        assert discard_weak.is_skipped(SimpleNamespace()) is False


class TestIsAlbumTask:
    def test_album_task(self):
        assert discard_weak._is_album_task(_task()) is True

    def test_singleton_task(self):
        task = _task()
        task.is_album = False
        assert discard_weak._is_album_task(task) is False

    def test_sentinel_task_carries_no_items(self):
        task = _task(items=0)
        assert discard_weak._is_album_task(task) is False


class TestRails:
    def test_path_inside_a_source_is_eligible(self, tmp_path):
        src = tmp_path / "staging"
        album = src / "8412" / "Artist - Album"
        album.mkdir(parents=True)
        lib = tmp_path / "library"
        lib.mkdir()
        assert discard_weak.path_is_eligible(str(album), str(lib), [str(src)]) is True

    def test_path_inside_the_library_is_refused(self, tmp_path):
        # Rail 1. This is what stops a re-import of an already-tagged library
        # deleting the library.
        lib = tmp_path / "library"
        album = lib / "Artist" / "Album"
        album.mkdir(parents=True)
        assert discard_weak.path_is_eligible(
            str(album), str(lib), [str(lib)]) is False

    def test_path_outside_every_source_is_refused(self, tmp_path):
        src = tmp_path / "staging"
        src.mkdir()
        other = tmp_path / "elsewhere"
        other.mkdir()
        lib = tmp_path / "library"
        lib.mkdir()
        assert discard_weak.path_is_eligible(
            str(other), str(lib), [str(src)]) is False

    def test_empty_sources_makes_nothing_eligible(self, tmp_path):
        album = tmp_path / "album"
        album.mkdir()
        assert discard_weak.path_is_eligible(str(album), "", []) is False

    def test_symlink_out_of_a_source_is_refused(self, tmp_path):
        # The rails claim realpath semantics; prove it. A symlink sitting in an
        # allowed source but pointing into the library must not be eligible.
        lib = tmp_path / "library"
        real = lib / "Artist" / "Album"
        real.mkdir(parents=True)
        src = tmp_path / "staging"
        src.mkdir()
        link = src / "Artist - Album"
        try:
            link.symlink_to(real, target_is_directory=True)
        except (OSError, NotImplementedError):
            import pytest
            pytest.skip("symlinks unavailable (Windows without privilege)")
        assert discard_weak.path_is_eligible(
            str(link), str(lib), [str(src)]) is False

    def test_tilde_library_dir_still_blocks(self, tmp_path, monkeypatch):
        """Rail 1 against a config that writes `directory: ~/Music`.

        beets stores the literal "~/Music", and os.path.realpath does not expand
        it — so a rail that forgot expanduser would compare against
        "<cwd>/~/Music", match nothing, and pass a path that IS in the library.
        """
        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.setenv("USERPROFILE", str(tmp_path))   # Windows
        album = tmp_path / "Music" / "Artist" / "Album"
        album.mkdir(parents=True)
        assert discard_weak.path_is_eligible(
            str(album), "~/Music", [str(tmp_path)]) is False

    def test_tilde_source_still_matches(self, tmp_path, monkeypatch):
        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.setenv("USERPROFILE", str(tmp_path))
        album = tmp_path / "dl" / ".staging" / "8412" / "A"
        album.mkdir(parents=True)
        assert discard_weak.path_is_eligible(
            str(album), str(tmp_path / "library"), ["~/dl"]) is True

    def test_sibling_prefix_is_not_containment(self, tmp_path):
        # "/x/staging-old" must not count as inside "/x/staging". A string
        # prefix check would get this wrong.
        src = tmp_path / "staging"
        src.mkdir()
        sibling = tmp_path / "staging-old"
        sibling.mkdir()
        assert discard_weak.path_is_eligible(str(sibling), "", [str(src)]) is False


class TestSentinel:
    def test_folder_without_sentinel(self, tmp_path):
        assert discard_weak.has_sentinel(str(tmp_path)) is False

    def test_folder_with_sentinel(self, tmp_path):
        (tmp_path / discard_weak.SENTINEL).write_text("x", encoding="utf-8")
        assert discard_weak.has_sentinel(str(tmp_path)) is True
