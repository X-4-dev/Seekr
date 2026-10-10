"""The peer's own cover image, downloaded beside an album (download_artwork).

download_filter keeps only the audio format, so a peer's cover.jpg never reached
beets. It is fetched now, best-effort and outside the album's completion set: a
separate enqueue after the audio's (slskd_do_enqueue admits a grab only when
slskd registers the WHOLE requested set, so one refused image must not sink the
album), tracked as the grab entry's "extras" so the untracked-transfer sweep
leaves it alone, staged as cover.<ext> at import only once the audio has staged
and passed every check, and cleared or cancelled with the album.
"""
import os

import pytest

import soularr


def _f(name, size=50_000):
    return {"filename": name, "size": size}


# --- which image is the cover -----------------------------------------------------

@pytest.mark.parametrize("files,title,artist,want", [
    ([_f("01.flac"), _f("cover.jpg"), _f("back.jpg")], "", "", "cover.jpg"),
    ([_f("Folder.jpg", 9_000), _f("Front.png", 90_000)], "", "", "Front.png"),
    ([_f("00 - Artist - Album - Cover.JPEG")], "", "", "00 - Artist - Album - Cover.JPEG"),
    # The only image, named after the album.
    ([_f("01.flac"), _f("Rumours.jpg")], "Rumours", "Fleetwood Mac", "Rumours.jpg"),
    # The album's own words are no evidence either way.
    ([_f("Back to Black.jpg")], "Back to Black", "Amy Winehouse", "Back to Black.jpg"),
    ([_f("Daft Punk - Discovery - Cover.jpg"), _f("CD.jpg")], "Discovery", "Daft Punk",
     "Daft Punk - Discovery - Cover.jpg"),
])
def test_the_front_cover_is_picked(files, title, artist, want):
    assert soularr.pick_cover(files, title, artist)["filename"] == want


@pytest.mark.parametrize("files", [
    [_f("scan1.jpg"), _f("scan2.jpg")],          # several unnamed: a guess
    [_f("CD1.jpg")],                             # the only image, but a disc label
    [_f("back cover.jpg")],                      # cover AND back: not the front
    [_f("._cover.jpg")],                         # a resource fork
    [_f("cover.jpg", 0)],                        # empty
    [_f("cover.jpg", 50 * 1024 * 1024)],         # absurdly big
    [_f("cover.gif"), _f("01.flac")],            # not a format beets embeds
    [_f("01.flac")],
])
def test_nothing_is_picked_when_the_cover_cannot_be_told(files):
    assert soularr.pick_cover(files) is None


def test_download_filter_keeps_the_whole_listing_aside(monkeypatch):
    monkeypatch.setattr(soularr, "download_filtering", True)
    monkeypatch.setattr(soularr, "use_extension_whitelist", False)
    listing = {"files": [_f("01.flac"), _f("cover.jpg"), _f("._x.flac")]}
    out = soularr.download_filter("flac", listing)
    assert [f["filename"] for f in out["files"]] == ["01.flac"]
    assert [f["filename"] for f in out["all_files"]] == ["01.flac", "cover.jpg"]


# --- the enqueue ------------------------------------------------------------------

ALBUM = {"id": 7, "title": "Album", "artistName": "Artist"}
AUDIO = [{"filename": "peer\\Dir\\01.flac", "id": "a1", "username": "u",
          "file_dir": "peer\\Dir", "size": 10}]


@pytest.fixture
def artwork_on(monkeypatch):
    monkeypatch.setattr(soularr, "download_artwork", True)
    calls = []

    def fake_enqueue(username, files, file_dir, keep_filenames=None, album_id=None):
        calls.append({"username": username, "files": files, "file_dir": file_dir,
                      "keep": keep_filenames, "album_id": album_id})
        return [{"filename": f["filename"], "id": "c1", "username": username,
                 "file_dir": file_dir, "size": f["size"]} for f in files]

    monkeypatch.setattr(soularr, "slskd_do_enqueue", fake_enqueue)
    return calls


def test_the_cover_is_its_own_enqueue_after_the_audio(artwork_on):
    match_info = {}
    listing = {"files": [_f("01.flac")], "all_files": [_f("01.flac"), _f("cover.jpg", 77)]}
    soularr.enqueue_artwork(ALBUM, "u", listing, "peer\\Dir", AUDIO, match_info)
    (call,) = artwork_on
    assert call["files"][0]["filename"] == "peer\\Dir\\cover.jpg"
    # The audio is kept out of the sibling sweep; no album id, so a refused
    # image never charges the peer.
    assert call["keep"] == {"peer\\Dir\\01.flac"} and call["album_id"] is None
    assert match_info["extras"] == [{"filename": "peer\\Dir\\cover.jpg", "id": "c1",
                                     "username": "u", "file_dir": "peer\\Dir",
                                     "size": 77, "artwork": True}]


def test_off_by_setting(artwork_on, monkeypatch):
    monkeypatch.setattr(soularr, "download_artwork", False)
    match_info = {}
    soularr.enqueue_artwork(ALBUM, "u", {"files": [_f("cover.jpg")]}, "peer\\Dir", AUDIO,
                            match_info)
    assert artwork_on == [] and match_info == {}


def test_a_cover_already_among_the_files_is_not_queued_twice(artwork_on):
    audio = AUDIO + [{"filename": "peer\\Dir\\cover.jpg", "id": "x"}]
    soularr.enqueue_artwork(ALBUM, "u", {"files": [_f("cover.jpg")]}, "peer\\Dir", audio, {})
    assert artwork_on == []


def test_a_refused_or_failing_cover_enqueue_changes_nothing(monkeypatch):
    monkeypatch.setattr(soularr, "download_artwork", True)
    monkeypatch.setattr(soularr, "slskd_do_enqueue", lambda *a, **k: None)
    match_info = {"ratio": 1.0}
    soularr.enqueue_artwork(ALBUM, "u", {"files": [_f("cover.jpg")]}, "p\\D", AUDIO, match_info)
    assert match_info == {"ratio": 1.0}

    def boom(*a, **k):
        raise RuntimeError("slskd down")

    monkeypatch.setattr(soularr, "slskd_do_enqueue", boom)
    soularr.enqueue_artwork(ALBUM, "u", {"files": [_f("cover.jpg")]}, "p\\D", AUDIO, match_info)
    assert match_info == {"ratio": 1.0}


def test_try_enqueue_puts_the_cover_on_the_grab_entry(artwork_on, monkeypatch):
    listing = {"files": [_f("01.flac"), _f("cover.jpg", 77)]}
    monkeypatch.setattr(soularr, "download_filtering", True)
    monkeypatch.setattr(soularr, "use_extension_whitelist", False)
    soularr.user_load = {}
    results = {"u": {"flac": ["peer\\Dir"], "hasFreeUploadSlot": True, "uploadSpeed": 1}}
    monkeypatch.setattr(soularr, "_collect_candidates",
                        lambda *a, **k: [("u", listing, "peer\\Dir", 1.0)])
    match_info = {}
    ok, downloads = soularr.try_enqueue(
        {"id": 7, "title": "Album", "artistName": "Artist"}, [{"title": "t"}],
        results, "flac", match_info=match_info)
    assert ok
    # The audio enqueue first, the cover second; only the audio is a "file".
    assert [c["files"][0]["filename"] for c in artwork_on] == [
        "peer\\Dir\\01.flac", "peer\\Dir\\cover.jpg"]
    assert [d["filename"] for d in downloads] == ["peer\\Dir\\01.flac"]
    assert [e["filename"] for e in match_info["extras"]] == ["peer\\Dir\\cover.jpg"]


# --- tracked, so the untracked sweep leaves it alone --------------------------------

def test_the_cover_counts_as_tracked(monkeypatch):
    grab_list = {7: {"files": AUDIO, "extras": [{"username": "u",
                                                  "filename": "peer\\Dir\\cover.jpg"}]}}
    monkeypatch.setattr(soularr.untracked, "_parked_files", lambda: [])
    keys, _paths = soularr.untracked._owned(grab_list)
    assert ("u", "peer\\Dir\\cover.jpg") in keys and ("u", "peer\\Dir\\01.flac") in keys


# --- staging ----------------------------------------------------------------------

def _album_data(tmp_path, cover_bytes=b"x" * 77, size=77):
    soularr.slskd_download_dir = str(tmp_path)
    src = tmp_path / "Dir"
    src.mkdir()
    (src / "01.flac").write_text("d")
    if cover_bytes is not None:
        (src / "cover.jpg").write_bytes(cover_bytes)
    staging = tmp_path / "stage"
    staging.mkdir()
    return {
        "album_id": 7, "title": "Album", "artist": "Artist", "year": "2020",
        "filetype": "flac",
        "files": [{"file_dir": "peer\\Dir", "filename": "peer\\Dir\\01.flac",
                   "username": "u"}],
        "extras": [{"file_dir": "peer\\Dir", "filename": "peer\\Dir\\cover.jpg",
                    "username": "u", "id": "c1", "size": size, "artwork": True}],
    }, staging


def test_an_arrived_cover_is_staged_with_the_album(tmp_path, monkeypatch):
    monkeypatch.setattr(soularr, "_coverage_ok", lambda a: True)
    monkeypatch.setattr(soularr, "_validation_ok", lambda a: True)
    album_data, staging = _album_data(tmp_path)
    _rm, ok = soularr.move_files_to_import_folder(album_data, str(staging), [])
    assert ok
    assert sorted(os.listdir(staging)) == ["01.flac", "cover.jpg"]
    assert album_data["extras"][0]["staged"] == str(staging / "cover.jpg")


def test_a_cover_still_downloading_is_left_out(tmp_path, monkeypatch):
    monkeypatch.setattr(soularr, "_coverage_ok", lambda a: True)
    monkeypatch.setattr(soularr, "_validation_ok", lambda a: True)
    album_data, staging = _album_data(tmp_path, cover_bytes=b"x" * 10, size=77)
    _rm, ok = soularr.move_files_to_import_folder(album_data, str(staging), [])
    assert ok and os.listdir(staging) == ["01.flac"]
    assert "staged" not in album_data["extras"][0]


def test_a_missing_cover_never_fails_the_album(tmp_path, monkeypatch):
    monkeypatch.setattr(soularr, "_coverage_ok", lambda a: True)
    monkeypatch.setattr(soularr, "_validation_ok", lambda a: True)
    album_data, staging = _album_data(tmp_path, cover_bytes=None)
    _rm, ok = soularr.move_files_to_import_folder(album_data, str(staging), [])
    assert ok and os.listdir(staging) == ["01.flac"]


def test_an_album_that_fails_its_checks_stages_no_cover(tmp_path, monkeypatch):
    monkeypatch.setattr(soularr, "_coverage_ok", lambda a: True)
    monkeypatch.setattr(soularr, "_validation_ok", lambda a: False)
    monkeypatch.setattr(soularr, "_discard_downloaded_sources", lambda a: None)
    album_data, staging = _album_data(tmp_path)
    _rm, ok = soularr.move_files_to_import_folder(album_data, str(staging), [])
    assert not ok
    assert (tmp_path / "Dir" / "cover.jpg").exists()  # untouched, for the sweep


def test_a_cover_already_in_the_staging_folder_is_kept(tmp_path):
    album_data, staging = _album_data(tmp_path)
    (staging / "cover.jpg").write_bytes(b"theirs")
    soularr.stage_artwork(album_data, str(staging))
    assert (staging / "cover.jpg").read_bytes() == b"theirs"
    assert "staged" not in album_data["extras"][0]


# --- the end of the album ----------------------------------------------------------

def test_after_import_a_staged_cover_is_cleared_and_an_unfinished_one_cancelled(
        monkeypatch):
    removed, cancelled = [], []
    monkeypatch.setattr(soularr, "_remove_album_downloads", lambda fs: removed.extend(fs))
    monkeypatch.setattr(soularr, "cancel_and_delete", lambda fs, **k: cancelled.extend(fs))
    staged = {"filename": "a", "staged": "/s/cover.jpg"}
    unfinished = {"filename": "b"}
    soularr.clear_artwork_transfers({"extras": [staged, unfinished]})
    assert removed == [staged] and cancelled == [unfinished]


def test_clearing_never_raises(monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("slskd down")

    monkeypatch.setattr(soularr, "_remove_album_downloads", boom)
    soularr.clear_artwork_transfers({"extras": [{"filename": "a", "staged": "x"}]})
    soularr.clear_artwork_transfers({})


# --- beets embeds it, with the settings Soularr ships --------------------------------

def _wav(path, album):
    import wave

    mediafile = pytest.importorskip("mediafile")
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(44100)
        w.writeframes(b"\x00\x00" * 4410)
    f = mediafile.MediaFile(str(path))
    f.albumartist = f.artist = "Artist"
    f.album = album
    f.title = "Song"
    f.track = 1
    f.save()


@pytest.mark.parametrize("size,embedded", [((600, 600), True), ((120, 120), False)])
def test_shipped_beets_config_embeds_a_staged_cover(tmp_path, size, embedded):
    import io
    import subprocess
    import sys

    yaml = pytest.importorskip("yaml")
    mediafile = pytest.importorskip("mediafile")
    Image = pytest.importorskip("PIL.Image")
    shipped = yaml.safe_load(open(os.path.join(os.path.dirname(__file__), "..", "beets",
                                               "config.yaml"), encoding="utf-8"))
    beetsdir = tmp_path / "beetsdir"
    beetsdir.mkdir()
    config = {
        "directory": str(tmp_path / "processed"), "library": str(tmp_path / "lib.db"),
        "plugins": "fetchart embedart",
        "fetchart": shipped["fetchart"], "embedart": shipped["embedart"],
        "import": {"move": True, "write": True, "quiet": True, "autotag": False,
                   "resume": False, "incremental": False},
    }
    (beetsdir / "config.yaml").write_text(yaml.safe_dump(config), encoding="utf-8")
    staging = tmp_path / "stage" / "Artist - Album"
    _wav(staging / "01.wav", "Album")
    buf = io.BytesIO()
    Image.new("RGB", size, (10, 200, 10)).save(buf, "JPEG")
    (staging / "cover.jpg").write_bytes(buf.getvalue())
    result = subprocess.run([sys.executable, "-m", "beets", "import", str(staging)],
                            env={**os.environ, "BEETSDIR": str(beetsdir), "PYTHONUTF8": "1"},
                            capture_output=True, text=True, timeout=180)
    assert result.returncode == 0, result.stderr
    (track,) = list((tmp_path / "processed").rglob("*.wav"))
    assert bool(mediafile.MediaFile(str(track)).art) is embedded
