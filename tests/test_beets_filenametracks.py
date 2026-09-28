"""filenametracks (soularr/beets/pluginpath/filenametracks.py): track numbers and titles
from filenames, for downloads that carry neither in their tags.

With no track number and no title, beets tells an album's tracks apart by length alone,
and any difference inside `match.track_length_grace` (10s) costs nothing. Tracks within
10s of each other are exact ties, and beets hands them out in file order, so a correctly
identified album is imported with its tracks swapped. Seen on the Soularr stacks and the
music server (2026-09-28, Maria McKee - High Dive): 8 of 14 tracks swapped in pairs,
every pair within 10s.

beets' own `fromfilename` fixes `01 - Title.flac`, but not
`Artist - Album - 01 - Title.flac`: it reads that as artist - title - tag, gives up
because the "tag" differs per file, and falls back to the whole filename as the title
with no track number.

Skipped where beets isn't installed. Run under the repo .venv or py -3.14 (beets 2.14.1).
"""
import importlib.util
import json
import os
import re
import subprocess
import sys
import wave
from pathlib import Path
from types import SimpleNamespace

import pytest

beets = pytest.importorskip("beets", reason="needs an interpreter that has beets")
yaml = pytest.importorskip("yaml")
mediafile = pytest.importorskip("mediafile")

from beets import library  # noqa: E402

REPO = Path(__file__).resolve().parent.parent
PLUGIN = REPO / "soularr" / "beets" / "pluginpath" / "filenametracks.py"
SERVER_COPY = REPO / "tools" / "beets-plugs" / "filenametracks.py"
SOULARR_CONFIG = REPO / "soularr" / "beets" / "config.yaml"

# Maria McKee - High Dive (MusicBrainz 9ede9440-d062-4639-be30-3a293f92f1f6), with the
# lengths beets showed. Pairs within 10s: 2/6, 4/8, 5/14, 7/13 -- the ones it swapped.
HIGH_DIVE = [
    ("To the Open Spaces", 192), ("Life Is Sweet", 229), ("After Life", 93),
    ("Be My Joy", 254), ("High Dive", 242), ("My Friend Foe", 220),
    ("In Your Constellation", 259), ("Love Doesn't Love", 255), ("We Pair Off", 279),
    ("No Gala", 116), ("Non Religious Building", 309), ("Something Similar", 340),
    ("From Our T.V. Teens to the Tomb", 269), ("Worry Birds", 250),
]


@pytest.fixture(scope="module")
def plugin():
    spec = importlib.util.spec_from_file_location("filenametracks", PLUGIN)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.FilenameTracks()


def _items(names, folder="/music/in/Album", **tags):
    """Untagged items (track 0, empty title) at folder/name, unless tags say otherwise."""
    return [library.Item(path=os.fsencode(f"{folder}/{n}"), **{"title": "", "track": 0, **tags})
            for n in names]


def _run(plugin, items):
    plugin.filename_task(SimpleNamespace(items=items), None)
    return [(i.track, i.title) for i in items]


def test_track_and_title_from_a_plain_numbered_filename(plugin):
    items = _items(["01 - To the Open Spaces.flac", "02 - Life Is Sweet.flac"])
    assert _run(plugin, items) == [(1, "To the Open Spaces"), (2, "Life Is Sweet")]


def test_track_and_title_after_an_artist_and_album_prefix(plugin):
    # The shape fromfilename cannot read.
    items = _items(["Maria McKee - High Dive - 01 - To the Open Spaces.flac",
                    "Maria McKee - High Dive - 13 - From Our T.V. Teens to the Tomb.flac"])
    assert _run(plugin, items) == [(1, "To the Open Spaces"),
                                   (13, "From Our T.V. Teens to the Tomb")]


@pytest.mark.parametrize("names", [
    ["01. Alpha.mp3", "02. Beta.mp3"],
    ["01_Alpha.mp3", "02_Beta.mp3"],
    ["01 Alpha.mp3", "02 Beta.mp3"],
    ["(01) Alpha.mp3", "(02) Beta.mp3"],
    ["Artist - 01 Alpha.mp3", "Artist - 02 Beta.mp3"],
], ids=["dot", "underscore", "space", "parens", "artist-prefix"])
def test_common_separators(plugin, names):
    assert _run(plugin, _items(names)) == [(1, "Alpha"), (2, "Beta")]


def test_a_year_in_the_prefix_is_not_a_track_number(plugin):
    items = _items(["Maria McKee - High Dive (2003) - 01 - Alpha.flac",
                    "Maria McKee - High Dive (2003) - 02 - Beta.flac"])
    assert _run(plugin, items) == [(1, "Alpha"), (2, "Beta")]


def test_a_title_that_starts_with_a_number_keeps_it(plugin):
    items = _items(["01 - 99 Luftballons.flac", "02 - 7 Seconds.flac"])
    assert _run(plugin, items) == [(1, "99 Luftballons"), (2, "7 Seconds")]


@pytest.mark.parametrize("name, expected", [
    ("Maria McKee - High Dive (2003) - 01 - Alpha.flac", (1, "Alpha")),
    ("01 - 99 Luftballons.flac", (1, "99 Luftballons")),
], ids=["year", "numbered-title"])
def test_a_single_file(plugin, name, expected):
    # One file shares every prefix with itself and cannot repeat a number, so only
    # the number rules pick the column: not `003` out of `(2003)`, not the `99`.
    assert _run(plugin, _items([name])) == [expected]


def test_a_track_00_intro_does_not_block_the_album(plugin):
    items = _items(["00 - Intro.flac", "01 - Alpha.flac"])
    assert _run(plugin, items) == [(0, "Intro"), (1, "Alpha")]


def test_replaces_the_whole_filename_title_fromfilename_falls_back_to(plugin):
    names = ["Maria McKee - High Dive - 01 - Alpha.flac",
             "Maria McKee - High Dive - 02 - Beta.flac"]
    items = _items(names)
    for item, name in zip(items, names):
        item.title = os.path.splitext(name)[0]  # what fromfilename leaves behind
    assert _run(plugin, items) == [(1, "Alpha"), (2, "Beta")]


def test_real_tags_are_never_overwritten(plugin):
    items = _items(["01 - Alpha.flac", "02 - Beta.flac"])
    items[0].title, items[0].track = "Tagged Title", 7
    assert _run(plugin, items) == [(7, "Tagged Title"), (2, "Beta")]


def test_a_tagged_title_with_no_track_number_gets_only_the_number(plugin):
    items = _items(["01 - Alpha.flac", "02 - Beta.flac"], title="From Tags")
    assert _run(plugin, items) == [(1, "From Tags"), (2, "From Tags")]


def test_nothing_changes_when_one_filename_does_not_fit(plugin):
    items = _items(["01 - Alpha.flac", "02 - Beta.flac", "Gamma.flac"])
    assert _run(plugin, items) == [(0, ""), (0, ""), (0, "")]


def test_nothing_changes_when_the_prefix_differs_between_files(plugin):
    # A number after a different prefix per file is not a track-number column.
    items = _items(["Alpha - 1 - x.flac", "Beta - 2 - y.flac"])
    assert _run(plugin, items) == [(0, ""), (0, "")]


def test_nothing_changes_when_numbers_repeat_in_one_folder(plugin):
    items = _items(["2 Unlimited - Alpha.flac", "2 Unlimited - Beta.flac"])
    assert _run(plugin, items) == [(0, ""), (0, "")]


def test_each_disc_folder_numbers_from_one(plugin):
    items = (_items(["01 - Alpha.flac", "02 - Beta.flac"], folder="/in/Album/CD1")
             + _items(["01 - Gamma.flac", "02 - Delta.flac"], folder="/in/Album/CD2"))
    assert _run(plugin, items) == [(1, "Alpha"), (2, "Beta"), (1, "Gamma"), (2, "Delta")]


def test_disc_dash_track_numbers(plugin):
    items = _items(["1-01 Alpha.flac", "1-02 Beta.flac", "2-01 Gamma.flac"])
    _run(plugin, items)
    assert [(i.disc, i.track, i.title) for i in items] == [
        (1, 1, "Alpha"), (1, 2, "Beta"), (2, 1, "Gamma")]


def test_fully_tagged_album_is_left_alone(plugin):
    items = _items(["Alpha.flac", "Beta.flac"])
    items[0].title, items[0].track = "Alpha", 1
    items[1].title, items[1].track = "Beta", 2
    assert _run(plugin, items) == [(1, "Alpha"), (2, "Beta")]


# ---- inside a real `beet import` --------------------------------------------------

_FAKESRC = '''
from beets.autotag.hooks import AlbumInfo, TrackInfo
from beets.metadata_plugins import MetadataSourcePlugin

TRACKS = {tracks!r}


class FakeSrc(MetadataSourcePlugin):
    """Offline: every album is High Dive."""

    def candidates(self, items, artist, album, va_likely):
        yield AlbumInfo(
            tracks=[TrackInfo(title=t, track_id=f"t{{n}}", index=n, medium_index=n,
                              medium=1, length=float(s))
                    for n, (t, s) in enumerate(TRACKS, 1)],
            album="High Dive", album_id="fake-high-dive", mediums=1,
            artist="Maria McKee", artist_id="fake-artist",
            data_source=self.data_source,
        )

    def item_candidates(self, item, artist, title):
        return []

    def album_for_id(self, album_id):
        return None

    def track_for_id(self, track_id):
        return None
'''


def _yaml_path(p):
    return json.dumps(str(p).replace("\\", "/"))


def _write_untagged(path, seconds):
    # 1kHz mono is enough for mediafile to report the length and keeps the files small.
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(1000)
        w.writeframes(b"\x00\x00" * 1000 * seconds)


def _import(tmp_path, plugins, prefix):
    """Import untagged High Dive files named prefix + 'NN - Title.wav'. Return
    ({filename: (track, title)} as beets stored them, beets' "Match (N%)" similarity)."""
    src = tmp_path / "in" / "High Dive"
    src.mkdir(parents=True)
    for n, (title, seconds) in enumerate(HIGH_DIVE, 1):
        _write_untagged(src / f"{prefix}{n:02d} - {title}.wav", seconds)
    fakedir = tmp_path / "fake"
    fakedir.mkdir()
    (fakedir / "fakesrc.py").write_text(_FAKESRC.format(tracks=HIGH_DIVE), encoding="utf-8")
    beetsdir = tmp_path / "beetsdir"
    beetsdir.mkdir()
    (beetsdir / "config.yaml").write_text(
        f"library: {_yaml_path(tmp_path / 'lib.db')}\n"
        f"directory: {_yaml_path(tmp_path / 'music')}\n"
        f"pluginpath: [{_yaml_path(PLUGIN.parent)}, {_yaml_path(fakedir)}]\n"
        f"plugins: fakesrc {plugins}\n"
        "fakesrc:\n  data_source_mismatch_penalty: 0.0\n"
        # Apply whatever beets matched, however weak: the question is which file gets
        # which track, not whether the album clears the threshold. It also keeps beets
        # printing the "Match (N%)" block, which it omits for a strong match.
        "match:\n  strong_rec_thresh: 0.99\n"
        "ui:\n  color: no\n"
        "import:\n  copy: no\n  move: no\n  write: no\n  quiet: yes\n"
        "  quiet_fallback: skip\n  resume: no\n  incremental: no\n",
        encoding="utf-8")
    env = {**os.environ, "BEETSDIR": str(beetsdir), "PYTHONUTF8": "1"}
    run = subprocess.run([sys.executable, "-m", "beets", "import", str(src)], env=env,
                         capture_output=True, text=True, timeout=120)
    assert run.returncode == 0, run.stderr
    similarity = re.search(r"Match \(([\d.]+)%\)", run.stdout)
    assert similarity, run.stdout
    ls = subprocess.run([sys.executable, "-m", "beets", "ls", "-f", "$path|$track|$title"],
                        env=env, capture_output=True, text=True, timeout=60)
    assert ls.returncode == 0, ls.stderr
    stored = {}
    for line in ls.stdout.splitlines():
        path, track, title = line.rsplit("|", 2)
        stored[os.path.basename(path)] = (int(track), title)
    assert len(stored) == len(HIGH_DIVE), (run.stdout, run.stderr, ls.stdout)
    return stored, float(similarity.group(1))


def _swapped(stored, prefix):
    expected = {f"{prefix}{n:02d} - {t}.wav": (n, t) for n, (t, _) in enumerate(HIGH_DIVE, 1)}
    return sorted(name for name, got in stored.items() if got != expected[name])


PREFIX = "Maria McKee - High Dive - "


def test_real_import_without_the_plugin_swaps_tracks(tmp_path):
    # Control: this harness reproduces the reported fault (the same 8 files, measured
    # 2026-09-28), so the tests below mean something.
    stored, _ = _import(tmp_path, "", PREFIX)
    assert len(_swapped(stored, PREFIX)) == 8


@pytest.mark.parametrize("prefix", ["", PREFIX], ids=["plain", "artist-album-prefix"])
def test_real_import_assigns_every_file_its_own_track(tmp_path, prefix):
    stored, _ = _import(tmp_path, "filenametracks", prefix)
    assert _swapped(stored, prefix) == []


def test_real_import_scores_a_prefixed_album_like_a_plain_one(tmp_path):
    # fromfilename alone does assign these tracks correctly, but with the whole filename
    # as each title and no track numbers the match scores 51.5%, not 82.4% (measured
    # 2026-09-28): low enough to park, or for discard_weak to throw away, an album beets
    # identified correctly. Listed after fromfilename, the plugin repairs what it left.
    plain = _import(tmp_path / "plain", "fromfilename", "")[1]
    fromfilename_only = _import(tmp_path / "ff", "fromfilename", PREFIX)[1]
    stored, both = _import(tmp_path / "both", "fromfilename filenametracks", PREFIX)
    assert fromfilename_only < plain
    assert both == plain
    assert _swapped(stored, PREFIX) == []


def test_the_music_server_copy_is_the_soularr_plugin():
    # One plugin, two deploy targets: tools/beets-plugs/ is copied to the music server,
    # soularr/beets/pluginpath/ ships in the image.
    assert SERVER_COPY.read_bytes() == PLUGIN.read_bytes()


def test_soularr_loads_the_plugin_before_fromfilename():
    # Both listen on import_task_start and run in plugins-line order; first, this one
    # fills titles before fromfilename can put a whole filename there.
    plugins = yaml.safe_load(SOULARR_CONFIG.read_text(encoding="utf-8"))["plugins"].split()
    assert "filenametracks" in plugins
    assert "fromfilename" not in plugins or (
        plugins.index("filenametracks") < plugins.index("fromfilename"))
