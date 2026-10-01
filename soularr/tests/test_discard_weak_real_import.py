"""discard_weak inside a REAL `beet import`: the plugin actually disposes.

test_discard_weak.py drives every function with SimpleNamespace fakes, which
proves the logic but not the plumbing. Everything this plugin depends on to be
reached at all is beets API surface that fakes cannot check:

  * that `import_task_choice` fires with `task=` for an album beets skips,
  * that `task.paths` is the staging folder (as bytes) at that moment,
  * that `task.choice_flag` really is an enum whose member name is "SKIP",
  * that `cli_exit` fires at the end of a `beet import` run,
  * and that `config["directory"].as_filename()` expands, so rail 1 is live.

A renamed attribute or a moved event does not fail an import -- the plugin's
own try/except sees to that, deliberately -- it silently stops discarding, and
every fake-driven test still passes. These tests turn that silence into a
failure, and are acceptance criteria for bumping the beets pin, like
test_beets_verdict_real_import.py and test_beets_path_collision.py.

The fake metadata source and audio fixtures are the same shape as the verdict
suite's: offline, deterministic, one candidate per album. "Weak Album" gets a
candidate with the wrong title and an extra track, so beets parks it on track
count -- the class discard_weak disposes of by default.
"""
import os
import subprocess
import sys
import wave

import pytest

beets = pytest.importorskip("beets", reason="needs the interpreter that has beets (py -3.14)")
mediafile = pytest.importorskip("mediafile")

pytestmark = pytest.mark.beets_subprocess

_PLUGINPATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "..", "tools", "beets-plugs",
)

_FAKESRC = '''
from beets.autotag.hooks import AlbumInfo, TrackInfo
from beets.metadata_plugins import MetadataSourcePlugin


class FakeSrc(MetadataSourcePlugin):
    """One candidate per album. A folder named 'weak' gets a candidate with the
    wrong album title and one track too many; 'Park Me' gets none. 'Mismatch
    Album' gets a full, correctly titled candidate by ANOTHER artist, and
    'Spare Album' the right artist and title with every track title wrong."""

    def candidates(self, items, artist, album, va_likely):
        if album == "Park Me":
            return      # no candidate at all: parks under no_candidates: park
        weak = album == "Weak Album"
        tracks = [
            TrackInfo(title=i.title, track_id=f"t{n}", index=n, length=i.length)
            for n, i in enumerate(items, 1)
        ]
        if weak:
            tracks.append(TrackInfo(title="Bonus", track_id="tx",
                                    index=len(tracks) + 1, length=1.0))
        if album == "Spare Album":
            for t in tracks:
                t.title = "Nothing Like " + t.title
        yield AlbumInfo(
            tracks=tracks,
            album="Something Else Entirely" if weak else album,
            album_id="fake-weak" if weak else "fake-strong",
            artist="Someone Else" if album == "Mismatch Album" else artist,
            artist_id="fake-artist",
            data_source=self.data_source,
        )

    def item_candidates(self, item, artist, title):
        return []

    def album_for_id(self, album_id):
        return None

    def track_for_id(self, track_id):
        return None
'''

_CONFIG = """directory: {directory}
library: {library}
pluginpath: [{plugins}, {fakedir}]
plugins: fakesrc discard_weak
fakesrc:
  data_source_mismatch_penalty: 0.0
discard_weak:
  enabled: yes
  track_count: discard
  no_candidates: park
  max_distance: {max_distance}
  path_check: {path_check}
{path_dry_line}  path_min_similarity: {min_similarity}
  dest: {dest}
  log: {log}
  sources: [{sources}]
  dry_run: {dry_run}
  relabel_import_log: {relabel}
import:
  move: yes
  write: yes
  quiet: yes
  quiet_fallback: skip
  resume: no
  incremental: no
"""


def _posix(path):
    return str(path).replace("\\", "/")


def _write_track(path, n, album):
    with wave.open(path, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(44100)
        w.writeframes(b"\x00\x00" * 44100)
    f = mediafile.MediaFile(path)
    f.albumartist = f.artist = "Discard Artist"
    f.album = album
    f.title = f"Song {n}"
    f.track = n
    f.save()


def _path_dry_line(path_dry):
    """The `path_check_dry_run` line, or none at all for None -- which is how
    a hand-written music-server config that never mentions it reads."""
    if path_dry is None:
        return ""
    return "  path_check_dry_run: %s\n" % ("yes" if path_dry else "no")


_DEFAULT_ALBUMS = (("101", "Strong Folder", "Strong Album"),
                   ("102", "Weak Folder", "Weak Album"))


def _run_import(root, *, sources=None, dry_run=False, dest=None, directory=None,
                albums=_DEFAULT_ALBUMS, max_distance=0.85, path_check=False,
                path_dry=False, min_similarity=0.8, relabel=False,
                import_log=None):
    """Import `albums` ((album id, folder, album tag), ...), by default one
    strong and one weak album. Returns (result, paths dict).

    `directory` overrides beets' library root, which is what rail 1 guards.
    `import_log` is handed to beets as `-l`, the way autotag.sh runs it.
    """
    beetsdir = root / "beetsdir"
    fakedir = root / "fakeplugs"
    for d in (beetsdir, fakedir, root / "processed"):
        d.mkdir(parents=True, exist_ok=True)
    (fakedir / "fakesrc.py").write_text(_FAKESRC, encoding="utf-8")
    log = root / "discarded.log"
    discarded = root / "discarded" if dest is None else dest
    downloads = root / "downloads"
    (beetsdir / "config.yaml").write_text(
        _CONFIG.format(
            directory=_posix((root / "processed") if directory is None
                             else directory),
            library=_posix(root / "lib.db"),
            plugins=_posix(_PLUGINPATH),
            fakedir=_posix(fakedir),
            dest=_posix(discarded),
            log=_posix(log),
            sources=_posix(downloads if sources is None else sources),
            dry_run="yes" if dry_run else "no",
            max_distance=max_distance,
            path_check="yes" if path_check else "no",
            path_dry_line=_path_dry_line(path_dry),
            min_similarity=min_similarity,
            relabel="yes" if relabel else "no",
        ),
        encoding="utf-8",
    )
    # Soularr's staging layout: <download_dir>/.staging/<seekr album id>/<folder>.
    folders = {}
    for album_id, folder, album in albums:
        d = downloads / ".staging" / album_id / folder
        d.mkdir(parents=True)
        for n in (1, 2):
            _write_track(str(d / f"0{n}.wav"), n, album)
        folders[folder] = d
    result = subprocess.run(
        [sys.executable, "-m", "beets", "import"]
        + (["-l", str(import_log)] if import_log is not None else [])
        + [str(p) for p in folders.values()],
        env={**os.environ, "BEETSDIR": str(beetsdir), "PYTHONUTF8": "1"},
        capture_output=True, text=True, timeout=180,
    )
    assert result.returncode == 0, result.stderr
    return result, {"log": log, "discarded": discarded, "folders": folders,
                    "processed": root / "processed"}


@pytest.fixture(scope="module")
def imported(tmp_path_factory):
    return _run_import(tmp_path_factory.mktemp("discard"))


class TestTheWeakAlbumIsDisposedOf:
    def test_the_plugin_logged_the_disposal(self, imported):
        _result, paths = imported
        assert paths["log"].exists(), (
            "discard_weak wrote no log -- the plugin did not reach disposal. "
            "Either import_task_choice or cli_exit is not firing as expected."
        )
        lines = paths["log"].read_text(encoding="utf-8").splitlines()
        assert len(lines) == 1, lines
        tag, _, path = lines[0].partition(" ")
        assert tag == "track_count"
        assert path.endswith("Weak Folder")

    def test_the_weak_folder_left_staging(self, imported):
        _result, paths = imported
        assert not paths["folders"]["Weak Folder"].exists()

    def test_it_landed_in_the_discard_dir_intact(self, imported):
        _result, paths = imported
        landed = paths["discarded"] / "Weak Folder"
        assert landed.is_dir()
        # Every audio file, plus the disposal stamp the reaper's retention
        # window is measured from.
        assert sorted(p.name for p in landed.iterdir()) == [
            ".discarded-at", "01.wav", "02.wav"]

    def test_the_strong_album_was_imported_normally(self, imported):
        """The guard on the whole feature: a confident match is untouched.

        Note the asymmetry, and it is the one Soularr's accounting turns on.
        beets `move: yes` moves an imported album's FILES out and leaves the
        (now empty) staging folder behind; the plugin moves the whole FOLDER.
        Both leave no audio in staging, which is exactly why the discard log
        has to be read -- _audio_files_present cannot tell them apart.
        """
        _result, paths = imported
        strong = paths["folders"]["Strong Folder"]
        assert strong.is_dir()                       # the empty dir remains
        assert list(strong.iterdir()) == []          # ...but the audio is gone
        assert not (paths["discarded"] / "Strong Folder").exists()
        filed = sorted(paths["processed"].rglob("*.wav"))
        assert len(filed) == 2, filed
        assert "Strong Album" in str(filed[0])

    def test_the_discarded_album_leaves_no_folder_at_all(self, imported):
        """The other half of that asymmetry: unlike an import, and unlike a
        park, a discard leaves nothing behind to find the album by. That is why
        the stats column and the summary readback are the only record."""
        _result, paths = imported
        assert not paths["folders"]["Weak Folder"].exists()
        assert not (paths["processed"] / "Discard Artist" /
                    "Something Else Entirely").exists()


class TestDryRun:
    def test_decides_and_logs_but_disposes_of_nothing(self, tmp_path):
        _result, paths = _run_import(tmp_path / "dry", dry_run=True)
        assert paths["log"].read_text(encoding="utf-8").splitlines() == [
            "would-track_count %s" % paths["folders"]["Weak Folder"]
        ]
        # The audio is exactly where beets left it, so Soularr parks it.
        assert paths["folders"]["Weak Folder"].is_dir()
        assert not paths["discarded"].exists()


class TestRailsUnderRealBeets:
    def test_an_empty_source_allowlist_disposes_of_nothing(self, tmp_path):
        """Rail 2 fails closed: the plugin is inert until pointed at something."""
        root = tmp_path / "norails"
        _result, paths = _run_import(root, sources="")
        assert not paths["log"].exists()
        assert paths["folders"]["Weak Folder"].is_dir()

    def test_a_source_inside_the_library_is_refused(self, tmp_path):
        """Rail 1, against real beets: `directory` is read through as_filename()
        and wins over the source allowlist. This is the rail that stops a
        library re-import deleting the library -- the irreversible risk on the
        music server, where `directory` IS the library."""
        root = tmp_path / "rail1"
        root.mkdir(parents=True, exist_ok=True)
        # `directory` is the whole root, so the staging folders under
        # root/downloads/ ARE inside the library -- the music-server shape,
        # where directory is /mnt/data/music and a re-import hands beets paths
        # already in it. The allowlist points at that same root, so rail 2
        # would say yes; rail 1 must refuse anyway.
        _result, paths = _run_import(
            root, sources=_posix(root), directory=_posix(root))
        assert not paths["log"].exists(), (
            "rail 1 did not refuse a path under beets `directory` -- a library "
            "re-import would delete the library"
        )
        assert paths["folders"]["Weak Folder"].is_dir()
        assert (paths["folders"]["Weak Folder"] / "01.wav").exists()

    def test_the_tilde_form_of_directory_still_blocks(self, tmp_path, monkeypatch):
        """The defect found by execution while this was designed: beets stores
        `directory` as written, so a stock config hands back the literal
        "~/Music", and os.path.realpath does NOT expand "~" -- it yields
        "<cwd>/~/Music", which is inside nothing. A rail written the obvious
        way matches nothing and passes every path in the library.

        The expansion is deliberately redundant: the key is read through
        as_filename() (confuse expands) AND _resolved() expanduser-s again for
        the `sources` entries, which have no as_filename equivalent. Verified
        2026-09-20 by breaking each in turn -- either alone still blocks, and
        this test fails only when both are gone. It is a backstop on the
        property, not on one mechanism; TestRails in test_discard_weak.py
        pins _resolved's half directly.
        """
        home = tmp_path / "tilde"
        # root IS ~/Music, so the staging folders under root/downloads/ sit
        # inside the library -- while the config only ever says "~/Music".
        root = home / "Music"
        root.mkdir(parents=True)
        monkeypatch.setenv("HOME", str(home))
        monkeypatch.setenv("USERPROFILE", str(home))
        _result, paths = _run_import(
            root, sources=_posix(root), directory="~/Music")
        assert not paths["log"].exists(), (
            "rail 1 was inert against a tilde-form `directory`"
        )
        assert paths["folders"]["Weak Folder"].is_dir()


# Folders named the way Soularr names them, from the wanted record: the
# candidate's names are compared with THESE, never with the files' tags.
_MISMATCH = ("103", "Discard Artist - Mismatch Album (2001)", "Mismatch Album")
_SPARE = ("104", "Discard Artist - Spare Album (2002)", "Spare Album")


def _lines(paths):
    log = paths["log"]
    return log.read_text(encoding="utf-8").splitlines() if log.exists() else []


class TestPathMismatchUnderRealBeets:
    """The candidate is another artist's release: beets parks it on distance,
    well inside max_distance, so without the path check it would sit in the
    review queue."""

    def test_off_it_parks(self, tmp_path):
        _result, paths = _run_import(tmp_path / "off", albums=(_MISMATCH,))
        assert _lines(paths) == []
        assert paths["folders"][_MISMATCH[1]].is_dir()

    def test_on_it_is_discarded(self, tmp_path):
        _result, paths = _run_import(
            tmp_path / "on", albums=(_MISMATCH,), path_check=True)
        folder = paths["folders"][_MISMATCH[1]]
        assert _lines(paths) == ["path_mismatch %s" % folder]
        assert not folder.exists()
        assert (paths["discarded"] / _MISMATCH[1] / "01.wav").exists()

    def test_its_own_dry_run_previews_it(self, tmp_path):
        _result, paths = _run_import(
            tmp_path / "dry", albums=(_MISMATCH,), path_check=True, path_dry=True)
        folder = paths["folders"][_MISMATCH[1]]
        assert _lines(paths) == ["would-path_mismatch %s" % folder]
        assert (folder / "01.wav").exists()

    def test_its_dry_run_is_on_unless_the_config_turns_it_off(self, tmp_path):
        """A music-server config.yaml is written by hand. One that adds only
        `path_check: yes` must preview before it deletes anything."""
        _result, paths = _run_import(
            tmp_path / "default", albums=(_MISMATCH,), path_check=True,
            path_dry=None)
        folder = paths["folders"][_MISMATCH[1]]
        assert _lines(paths) == ["would-path_mismatch %s" % folder]
        assert (folder / "01.wav").exists()

    def test_its_dry_run_leaves_the_existing_classes_acting(self, tmp_path):
        """The point of a separate dry run: previewing the path check must not
        switch off the discarding that is already live."""
        _result, paths = _run_import(
            tmp_path / "both", albums=_DEFAULT_ALBUMS + (_MISMATCH,),
            path_check=True, path_dry=True)
        weak = paths["folders"]["Weak Folder"]
        mismatch = paths["folders"][_MISMATCH[1]]
        assert sorted(_lines(paths)) == sorted([
            "track_count %s" % weak, "would-path_mismatch %s" % mismatch])
        assert not weak.exists()
        assert (mismatch / "01.wav").exists()

    def test_an_out_of_range_similarity_is_clamped_by_the_plugin(self, tmp_path):
        """The music server configures the plugin directly, with no Soularr
        loader to clamp it. `80` (a percentage typed where a fraction belongs)
        unclamped means no title can ever agree, so a correctly named parked
        album would be discarded as a mismatch."""
        _result, paths = _run_import(
            tmp_path / "clamp", albums=(_SPARE,), path_check=True,
            min_similarity=80)
        assert _lines(paths) == []
        assert (paths["folders"][_SPARE[1]] / "01.wav").exists()

    def test_a_matching_folder_is_left_to_the_existing_policy(self, tmp_path):
        """'Weak Folder' names nobody, so it disagrees -- but track_count
        already discards it, and keeps its own class."""
        _result, paths = _run_import(tmp_path / "weak", path_check=True)
        assert _lines(paths) == [
            "track_count %s" % paths["folders"]["Weak Folder"]]


class TestSpareUnderRealBeets:
    """Right artist, right title, wrong track titles: a distance discard at a
    low max_distance, which the folder name contradicts."""

    def test_off_the_distance_class_discards_it(self, tmp_path):
        _result, paths = _run_import(
            tmp_path / "off", albums=(_SPARE,), max_distance=0.05)
        assert _lines(paths) == ["distance %s" % paths["folders"][_SPARE[1]]]

    def test_on_it_is_spared_and_parks(self, tmp_path):
        _result, paths = _run_import(
            tmp_path / "on", albums=(_SPARE,), max_distance=0.05, path_check=True)
        folder = paths["folders"][_SPARE[1]]
        assert _lines(paths) == ["spare %s" % folder]
        assert (folder / "01.wav").exists()

    def test_its_dry_run_notes_the_spare_and_still_discards(self, tmp_path):
        _result, paths = _run_import(
            tmp_path / "dry", albums=(_SPARE,), max_distance=0.05,
            path_check=True, path_dry=True)
        folder = paths["folders"][_SPARE[1]]
        assert _lines(paths) == ["would-spare %s" % folder, "distance %s" % folder]
        assert not folder.exists()


def _import_inbox(root, layout):
    """One `beet import <inbox>` of a whole inbox, the way the music server's
    autotag.sh runs it -- not one folder per album, as Soularr does.

    `layout` maps a path relative to the inbox to the album tag its two tracks
    carry. Returns (inbox, discarded dir, discarded.log).
    """
    beetsdir, fakedir, inbox = root / "beetsdir", root / "fakeplugs", root / "inbox"
    for d in (beetsdir, fakedir, inbox, root / "music"):
        d.mkdir(parents=True, exist_ok=True)
    (fakedir / "fakesrc.py").write_text(_FAKESRC, encoding="utf-8")
    log, discarded = root / "discarded.log", root / "discarded"
    (beetsdir / "config.yaml").write_text(
        _CONFIG.format(
            directory=_posix(root / "music"), library=_posix(root / "lib.db"),
            plugins=_posix(_PLUGINPATH), fakedir=_posix(fakedir),
            dest=_posix(discarded), log=_posix(log), sources=_posix(inbox),
            dry_run="no", max_distance=0.85, path_check="no",
            path_dry_line=_path_dry_line(False), min_similarity=0.8,
            relabel="no"),
        encoding="utf-8")
    for rel, album in layout.items():
        folder = inbox / rel
        folder.mkdir(parents=True, exist_ok=True)
        for n in (1, 2):
            _write_track(str(folder / f"0{n}.wav"), n, album)
    result = subprocess.run(
        [sys.executable, "-m", "beets", "import", str(inbox)],
        env={**os.environ, "BEETSDIR": str(beetsdir), "PYTHONUTF8": "1"},
        capture_output=True, text=True, timeout=180,
    )
    assert result.returncode == 0, result.stderr
    return inbox, discarded, log


class TestAWholeInboxImport:
    """The music-server shape. beets makes a task of every folder with audio
    directly in it -- the inbox itself included -- so a task's folder can hold
    other albums' folders. Before the fix both cases below moved the parked
    album away with the weak one, logged as a single line, and the first moved
    the whole inbox (measured 2026-09-24)."""

    def test_loose_tracks_at_the_top_park_and_the_inbox_stays(self, tmp_path):
        inbox, discarded, log = _import_inbox(
            tmp_path, {".": "Weak Album", "Parked Album": "Park Me"})
        assert (inbox / "01.wav").exists()
        assert (inbox / "Parked Album" / "01.wav").exists()
        assert not discarded.exists()
        assert not log.exists()

    def test_an_artist_folder_holding_a_parked_album_parks(self, tmp_path):
        inbox, discarded, log = _import_inbox(
            tmp_path, {"Artist": "Weak Album", "Artist/Parked Album": "Park Me"})
        assert (inbox / "Artist" / "01.wav").exists()
        assert (inbox / "Artist" / "Parked Album" / "01.wav").exists()
        assert not discarded.exists()
        assert not log.exists()

    def test_an_artist_album_folder_is_still_discarded(self, tmp_path):
        """The control: the refusals must not make the plugin inert on the
        server's normal Artist/Album layout."""
        inbox, discarded, log = _import_inbox(
            tmp_path, {"Artist/Weak": "Weak Album", "Artist/Parked": "Park Me"})
        assert log.read_text(encoding="utf-8").splitlines() == [
            "track_count %s" % (inbox / "Artist" / "Weak")]
        assert sorted(p.name for p in (discarded / "Weak").iterdir()) == [
            ".discarded-at", "01.wav", "02.wav"]
        assert (inbox / "Artist" / "Parked" / "01.wav").exists()


class TestRelabelImportLog:
    """beets writes `skip <path>` into its `-l` log before import_task_choice
    fires, so a discarded album is listed there as a skip. On the music server
    the script that works through that log then chases a folder that is gone."""

    def _skip_lines(self, log):
        return [l for l in log.read_text(encoding="utf-8").splitlines()
                if not l.startswith("import started")]

    def test_the_skip_line_of_a_discarded_album_is_relabelled(self, tmp_path):
        root = tmp_path / "on"
        root.mkdir()
        # Written earlier, like the append-only log Soularr keeps: untouched.
        skipped = root / "skipped.log"
        weak = root / "downloads" / ".staging" / "102" / "Weak Folder"
        skipped.write_text("skip %s\n" % weak, encoding="utf-8")
        _result, paths = _run_import(root, relabel=True, import_log=skipped)
        assert not paths["folders"]["Weak Folder"].exists()
        assert self._skip_lines(skipped) == [
            "skip %s" % weak, "discarded-track_count %s" % weak]

    def test_off_by_default_beets_line_stays(self, tmp_path):
        """Soularr leaves it off: its review already skips a folder that is gone."""
        skipped = tmp_path / "skipped.log"
        tmp_path.joinpath("off").mkdir()
        _result, paths = _run_import(tmp_path / "off", import_log=skipped)
        assert self._skip_lines(skipped) == [
            "skip %s" % paths["folders"]["Weak Folder"]]

    def test_a_dry_run_keeps_the_skip(self, tmp_path):
        """The album is still in the inbox, so `skip` is still true."""
        skipped = tmp_path / "skipped.log"
        tmp_path.joinpath("dry").mkdir()
        _result, paths = _run_import(tmp_path / "dry", dry_run=True, relabel=True,
                                     import_log=skipped)
        assert self._skip_lines(skipped) == [
            "skip %s" % paths["folders"]["Weak Folder"]]
