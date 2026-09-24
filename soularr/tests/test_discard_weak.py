"""Tests for the discard_weak beets plugin (beets/pluginpath/discard_weak.py).

The plugin runs inside the `beet` process, so it lives outside the soularr
package and imports nothing from it. Tests reach it by putting its pluginpath
directory on sys.path and importing it as a top-level module, exactly as beets
does. No real import session is constructed: the decision functions take
task-shaped objects, so SimpleNamespace fakes exercise them fully.
"""
import os
import sys
import time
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

    def test_the_source_root_itself_is_refused(self, tmp_path):
        """beets makes a task out of any folder with audio directly in it,
        including the one it was handed. On the music server that is the
        whole inbox: loose tracks at its top level parked on track count and
        took every other parked album in the inbox with them, and the next
        autotag.sh run died on a missing inbox. Measured 2026-09-24."""
        src = tmp_path / "inbox"
        src.mkdir()
        assert discard_weak.path_is_eligible(str(src), "", [str(src)]) is False

    def test_the_source_root_is_refused_in_any_spelling(self, tmp_path, monkeypatch):
        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.setenv("USERPROFILE", str(tmp_path))
        src = tmp_path / "inbox"
        src.mkdir()
        assert discard_weak.path_is_eligible(
            str(src) + os.sep, "", ["~/inbox"]) is False


class TestHoldsOtherAlbums:
    """A folder may be disposed of only when nothing below it could be another
    album: beets makes a separate task of every audio-bearing subfolder, and
    moving the parent would take those along unlogged."""

    def _album(self, tmp_path):
        album = tmp_path / "Artist - Album"
        album.mkdir()
        (album / "01.flac").write_text("audio", encoding="utf-8")
        return album

    def test_a_flat_album(self, tmp_path):
        assert discard_weak.holds_other_albums(str(self._album(tmp_path))) is False

    def test_artwork_and_scans_subfolders_do_not_count(self, tmp_path):
        album = self._album(tmp_path)
        for rel in ("Artwork/front.JPG", "Artwork/back.png", "Scans/booklet.pdf",
                    "Scans/Thumbs.db", "Scans/.DS_Store", "Info/rip.log",
                    "Info/rip.cue", "Info/album.nfo"):
            (album / rel).parent.mkdir(exist_ok=True)
            (album / rel).write_text("x", encoding="utf-8")
        assert discard_weak.holds_other_albums(str(album)) is False

    def test_an_empty_subfolder_does_not_count(self, tmp_path):
        """What an imported album leaves behind: beets moves the files out and
        leaves the folder."""
        album = self._album(tmp_path)
        (album / "Imported Album").mkdir()
        assert discard_weak.holds_other_albums(str(album)) is False

    def test_a_subfolder_with_audio(self, tmp_path):
        album = self._album(tmp_path)
        (album / "Parked Album").mkdir()
        (album / "Parked Album" / "01.mp3").write_text("audio", encoding="utf-8")
        assert discard_weak.holds_other_albums(str(album)) is True

    def test_audio_several_levels_down(self, tmp_path):
        album = self._album(tmp_path)
        deep = album / "a" / "b" / "c"
        deep.mkdir(parents=True)
        (deep / "01.flac").write_text("audio", encoding="utf-8")
        assert discard_weak.holds_other_albums(str(album)) is True

    def test_an_unrecognised_file_counts_as_audio(self, tmp_path):
        """mutagen sniffs content, not extensions, so beets can import a file
        whatever it is called. Only files known NOT to be audio are passed."""
        album = self._album(tmp_path)
        (album / "Other").mkdir()
        (album / "Other" / "01.xyz").write_text("audio?", encoding="utf-8")
        assert discard_weak.holds_other_albums(str(album)) is True

    def test_a_folder_that_cannot_be_read_counts(self, tmp_path):
        assert discard_weak.holds_other_albums(str(tmp_path / "missing")) is True

    def test_loose_files_in_the_folder_itself_do_not_count(self, tmp_path):
        """Those ARE the task being disposed of."""
        album = self._album(tmp_path)
        (album / "02.xyz").write_text("x", encoding="utf-8")
        assert discard_weak.holds_other_albums(str(album)) is False


class TestSentinel:
    def test_folder_without_sentinel(self, tmp_path):
        assert discard_weak.has_sentinel(str(tmp_path)) is False

    def test_folder_with_sentinel(self, tmp_path):
        (tmp_path / discard_weak.SENTINEL).write_text("x", encoding="utf-8")
        assert discard_weak.has_sentinel(str(tmp_path)) is True


class TestDispose:
    def test_move_to_dest(self, tmp_path):
        album = tmp_path / "src" / "Artist - Album"
        album.mkdir(parents=True)
        (album / "01.flac").write_text("audio", encoding="utf-8")
        dest = tmp_path / "discarded"
        landed = discard_weak.dispose(str(album), str(dest))
        assert landed == str(dest / "Artist - Album")
        assert (dest / "Artist - Album" / "01.flac").exists()
        assert not album.exists()

    def test_move_creates_dest(self, tmp_path):
        album = tmp_path / "src" / "A"
        album.mkdir(parents=True)
        dest = tmp_path / "not" / "there" / "yet"
        assert discard_weak.dispose(str(album), str(dest)) is not None
        assert (dest / "A").is_dir()

    def test_name_collision_does_not_overwrite(self, tmp_path):
        dest = tmp_path / "discarded"
        (dest / "Artist - Album").mkdir(parents=True)
        (dest / "Artist - Album" / "first.flac").write_text("1", encoding="utf-8")
        album = tmp_path / "src" / "Artist - Album"
        album.mkdir(parents=True)
        (album / "second.flac").write_text("2", encoding="utf-8")
        landed = discard_weak.dispose(str(album), str(dest))
        assert landed != str(dest / "Artist - Album")
        assert (dest / "Artist - Album" / "first.flac").exists()
        assert os.path.exists(os.path.join(landed, "second.flac"))

    def test_empty_dest_deletes(self, tmp_path):
        album = tmp_path / "src" / "Artist - Album"
        album.mkdir(parents=True)
        (album / "01.flac").write_text("audio", encoding="utf-8")
        assert discard_weak.dispose(str(album), "") == ""
        assert not album.exists()

    def test_failure_returns_none(self, tmp_path):
        assert discard_weak.dispose(str(tmp_path / "gone"), "") is None

    def test_disposal_is_stamped_with_now(self, tmp_path):
        """The reaper ages a discarded album by the newest mtime in its tree and
        shutil.move preserves the old ones, so without a fresh file the
        retention window measures time-since-download, not time-since-disposal.
        """
        album = tmp_path / "src" / "Artist - Album"
        album.mkdir(parents=True)
        track = album / "01.flac"
        track.write_text("audio", encoding="utf-8")
        long_ago = time.time() - (400 * 86400)
        os.utime(track, (long_ago, long_ago))
        os.utime(album, (long_ago, long_ago))

        landed = discard_weak.dispose(str(album), str(tmp_path / "discarded"))

        marker = os.path.join(landed, discard_weak.DISPOSED_MARKER)
        assert os.path.exists(marker)
        assert os.path.getmtime(marker) > time.time() - 120
        # The evidence the window exists to preserve is untouched.
        assert abs(os.path.getmtime(
            os.path.join(landed, "01.flac")) - long_ago) < 2

    def test_unstampable_disposal_still_succeeds(self, tmp_path, monkeypatch):
        """The move has already happened by the time the stamp is written, so a
        stamp that fails must not read as a failed disposal -- that would
        account a vanished album as parked."""
        album = tmp_path / "src" / "A"
        album.mkdir(parents=True)
        monkeypatch.setattr(discard_weak, "mark_disposed", lambda folder: False)
        landed = discard_weak.dispose(str(album), str(tmp_path / "d"))
        assert landed == str(tmp_path / "d" / "A")
        assert os.path.isdir(landed)

    def test_mark_disposed_swallows_an_unwritable_folder(self, tmp_path):
        assert discard_weak.mark_disposed(str(tmp_path / "nope")) is False

    def test_deletion_needs_no_stamp(self, tmp_path):
        album = tmp_path / "src" / "A"
        album.mkdir(parents=True)
        assert discard_weak.dispose(str(album), "") == ""


class TestAppendLog:
    def test_writes_tag_and_path(self, tmp_path):
        log = tmp_path / "logs" / "discarded.log"
        discard_weak.append_log(str(log), "distance", "/staging/8412/A")
        assert log.read_text(encoding="utf-8") == "distance /staging/8412/A\n"

    def test_appends(self, tmp_path):
        log = tmp_path / "discarded.log"
        discard_weak.append_log(str(log), "distance", "/a")
        discard_weak.append_log(str(log), "track_count", "/b")
        assert log.read_text(encoding="utf-8").splitlines() == [
            "distance /a", "track_count /b",
        ]


class TestDisposePending:
    """The cli_exit half, driven directly. A plugin instance is not constructed
    (that needs a beets config); `_Plug` supplies the three config values
    dispose_pending reads and the logger it writes through."""

    class _Plug:
        """Everything dispose_pending touches on `self`, and nothing else.

        `_cfg` lives here rather than being monkeypatched onto the real class:
        the method is looked up on the stand-in, which is not a subclass of
        DiscardWeakPlugin, so patching the class would never take effect. That
        is also the point of factoring the three config reads into `_cfg` — the
        disposal loop is drivable without a beets config.
        """

        def __init__(self, tmp_path, dest, dry_run=False):
            self._pending = []
            self._log = SimpleNamespace(
                info=lambda *a, **kw: None,
                warning=lambda *a, **kw: None,
                debug=lambda *a, **kw: None,
            )
            self.log_path = str(tmp_path / "discarded.log")
            self.dest = dest
            self.dry_run = dry_run

        def _cfg(self):
            return (self.log_path, self.dest, self.dry_run)

    def _run(self, plug):
        # Bind the real, unmodified method to the stand-in.
        discard_weak.DiscardWeakPlugin.dispose_pending.__get__(plug)()

    def test_dry_run_logs_and_disposes_nothing(self, tmp_path):
        album = tmp_path / "src" / "A"
        album.mkdir(parents=True)
        (album / "01.flac").write_text("audio", encoding="utf-8")
        plug = self._Plug(tmp_path, dest="", dry_run=True)
        plug._pending = [("distance", str(album))]
        self._run(plug)
        assert album.exists()                       # nothing disposed
        assert (tmp_path / "discarded.log").read_text(
            encoding="utf-8") == "would-distance %s\n" % album

    def test_failed_disposal_writes_no_log_line(self, tmp_path):
        """A log line means the album is GONE. Writing one for a failed move
        would drop a still-staged album out of Soularr's accounting."""
        plug = self._Plug(tmp_path, dest="", dry_run=False)
        plug._pending = [("distance", str(tmp_path / "does-not-exist"))]
        self._run(plug)
        assert not (tmp_path / "discarded.log").exists()

    def test_disposal_writes_the_log_line(self, tmp_path):
        album = tmp_path / "src" / "A"
        album.mkdir(parents=True)
        (album / "01.flac").write_text("audio", encoding="utf-8")
        plug = self._Plug(tmp_path, dest="", dry_run=False)
        plug._pending = [("track_count", str(album))]
        self._run(plug)
        assert not album.exists()
        assert (tmp_path / "discarded.log").read_text(
            encoding="utf-8") == "track_count %s\n" % album

    def _artist_with_parked_album(self, tmp_path):
        artist = tmp_path / "inbox" / "Artist"
        (artist / "Parked Album").mkdir(parents=True)
        (artist / "01.flac").write_text("audio", encoding="utf-8")
        (artist / "Parked Album" / "01.flac").write_text("audio", encoding="utf-8")
        return artist

    def test_a_folder_holding_another_album_is_not_disposed_of(self, tmp_path):
        artist = self._artist_with_parked_album(tmp_path)
        plug = self._Plug(tmp_path, dest=str(tmp_path / "discarded"))
        plug._pending = [("track_count", str(artist))]
        self._run(plug)
        assert (artist / "01.flac").exists()
        assert (artist / "Parked Album" / "01.flac").exists()
        assert not (tmp_path / "discarded").exists()
        assert not (tmp_path / "discarded.log").exists()

    def test_the_dry_run_refuses_it_too(self, tmp_path):
        """The dry run exists to preview what a live run would do."""
        artist = self._artist_with_parked_album(tmp_path)
        plug = self._Plug(tmp_path, dest="", dry_run=True)
        plug._pending = [("track_count", str(artist))]
        self._run(plug)
        assert not (tmp_path / "discarded.log").exists()

    def test_the_refusal_does_not_stop_the_others(self, tmp_path):
        artist = self._artist_with_parked_album(tmp_path)
        album = tmp_path / "inbox" / "Other - Album"
        album.mkdir()
        (album / "01.flac").write_text("audio", encoding="utf-8")
        plug = self._Plug(tmp_path, dest="")
        plug._pending = [("track_count", str(artist)), ("distance", str(album))]
        self._run(plug)
        assert artist.exists()
        assert not album.exists()
        assert (tmp_path / "discarded.log").read_text(
            encoding="utf-8") == "distance %s\n" % album

    def test_pending_is_cleared(self, tmp_path):
        plug = self._Plug(tmp_path, dest="", dry_run=True)
        plug._pending = [("distance", str(tmp_path / "x"))]
        self._run(plug)
        assert plug._pending == []
