"""soularr_verdict inside a REAL `beet import`: every recorded field is populated.

test_beets_verdict.py drives build_record with SimpleNamespace fakes, and the
path-collision suite imports ASIS, which fires no `import_task_choice` -- so
until this file nothing ever ran the plugin against a real beets task. That is
the gap a beets bump falls through: build_record reads every field with
getattr() and a default, so a renamed task or match attribute does not fail
the import, it quietly records null, and the telemetry goes blind with no
error anywhere. These tests turn that silence into a failure.

A fake metadata source (written into a temp pluginpath, as beets loads the
real ones) answers every album with one candidate, so the import is offline
and deterministic. Two albums: one it matches exactly (strong -> apply), one
where the candidate has the wrong album name and an extra track (not strong ->
quiet_fallback skip), which must record non-empty penalties.

Like test_beets_path_collision.py, these are acceptance criteria for bumping
the beets pin in requirements.txt.
"""
import json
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
    wrong album title and one track too many."""

    def candidates(self, items, artist, album, va_likely):
        weak = album == "Weak Album"
        tracks = [
            TrackInfo(title=i.title, track_id=f"t{n}", index=n, length=i.length)
            for n, i in enumerate(items, 1)
        ]
        if weak:
            tracks.append(TrackInfo(title="Bonus", track_id="tx",
                                    index=len(tracks) + 1, length=1.0))
        yield AlbumInfo(
            tracks=tracks,
            album="Something Else Entirely" if weak else album,
            album_id="fake-weak" if weak else "fake-strong",
            artist=artist, artist_id="fake-artist",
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
plugins: fakesrc soularr_verdict
soularr_verdict:
  path: {verdicts}
fakesrc:
  data_source_mismatch_penalty: 0.0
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
    f.albumartist = f.artist = "Verdict Artist"
    f.album = album
    f.title = f"Song {n}"
    f.track = n
    f.save()


@pytest.fixture(scope="module")
def verdicts(tmp_path_factory):
    """Import one strong and one weak album; return {folder: record}."""
    root = tmp_path_factory.mktemp("verdict")
    beetsdir = root / "beetsdir"
    fakedir = root / "fakeplugs"
    for d in (beetsdir, fakedir, root / "processed"):
        d.mkdir()
    (fakedir / "fakesrc.py").write_text(_FAKESRC, encoding="utf-8")
    verdict_path = root / "verdicts.jsonl"
    (beetsdir / "config.yaml").write_text(
        _CONFIG.format(
            directory=_posix(root / "processed"),
            library=_posix(root / "lib.db"),
            plugins=_posix(_PLUGINPATH),
            fakedir=_posix(fakedir),
            verdicts=_posix(verdict_path),
        ),
        encoding="utf-8",
    )
    # Soularr's staging layout: <download_dir>/.staging/<seekr album id>/<folder>.
    folders = []
    for album_id, folder, album in (("101", "Strong Folder", "Strong Album"),
                                    ("102", "Weak Folder", "Weak Album")):
        d = root / "downloads" / ".staging" / album_id / folder
        d.mkdir(parents=True)
        for n in (1, 2):
            _write_track(str(d / f"0{n}.wav"), n, album)
        folders.append(str(d))
    result = subprocess.run(
        [sys.executable, "-m", "beets", "import"] + folders,
        env={**os.environ, "BEETSDIR": str(beetsdir), "PYTHONUTF8": "1"},
        capture_output=True, text=True, timeout=180,
    )
    assert result.returncode == 0, result.stderr
    assert verdict_path.exists(), (
        "soularr_verdict recorded nothing -- did the plugin load?\n" + result.stderr
    )
    records = [json.loads(line) for line in
               verdict_path.read_text(encoding="utf-8").splitlines()]
    return {r["folder"]: r for r in records}


def test_one_record_per_album(verdicts):
    assert set(verdicts) == {"Strong Folder", "Weak Folder"}


def test_task_fields_are_populated(verdicts):
    for folder, album_id in (("Strong Folder", "101"), ("Weak Folder", "102")):
        r = verdicts[folder]
        assert r["album_id"] == album_id
        assert r["read_artist"] == "Verdict Artist"
        assert r["read_album"] in ("Strong Album", "Weak Album")
        assert r["n_items"] == 2
        assert r["n_candidates"] == 1
        assert r["action"] is not None
        assert r["rec"] is not None


def test_strong_match_records_apply(verdicts):
    r = verdicts["Strong Folder"]
    assert (r["action"], r["rec"]) == ("apply", "strong")
    (c,) = r["candidates"]
    assert c["data_source"] == "FakeSrc"
    assert c["album_id"] == "fake-strong"
    assert c["album"] == "Strong Album"
    assert c["artist"] == "Verdict Artist"
    assert c["distance"] is not None and c["distance"] < 0.05
    assert (c["missing_tracks"], c["unmatched_tracks"]) == (0, 0)


def test_weak_match_records_skip_with_penalties(verdicts):
    r = verdicts["Weak Folder"]
    assert r["action"] == "skip"
    assert r["rec"] != "strong"
    (c,) = r["candidates"]
    assert c["album_id"] == "fake-weak"
    assert c["distance"] is not None and c["distance"] > 0.18
    keys = {k for k, _ in c["penalties"]}
    assert {"album", "missing_tracks"} <= keys, c["penalties"]
    assert c["missing_tracks"] == 1
