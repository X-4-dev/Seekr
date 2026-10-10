"""The peer's own cover image, downloaded beside an album (download_artwork).

download_filter keeps only the audio format, so a peer's cover.jpg never reached
beets. It is fetched now, best-effort and outside the album's completion set: an
optional file in the audio's own enqueue POST (never required for the grab to be
admitted, never charged to the peer), tracked as the grab entry's "extras" so the
untracked-transfer sweep leaves it alone (parked albums' too), staged as
cover.<ext> at import only once the audio has staged and passed every check, and
cleared or cancelled with the album.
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


# --- the enqueue: the cover rides the audio's own POST ------------------------------

ALBUM = {"id": 7, "title": "Album", "artistName": "Artist"}
AUDIO_REQ = [{"filename": "peer\\Dir\\01.flac", "size": 10}]
AUDIO = [{"filename": "peer\\Dir\\01.flac", "id": "a1", "username": "u",
          "file_dir": "peer\\Dir", "size": 10}]


def test_artwork_files_picks_from_the_raw_listing(monkeypatch):
    monkeypatch.setattr(soularr, "download_artwork", True)
    listing = {"files": [_f("01.flac"), _f("cover.jpg", 77), _f("back.jpg")]}
    assert soularr.artwork_files(ALBUM, listing, "peer\\Dir", AUDIO_REQ) == [
        {"filename": "peer\\Dir\\cover.jpg", "size": 77}]
    assert listing["files"][1] == _f("cover.jpg", 77)  # the cached listing is not touched


def test_artwork_files_off_by_setting(monkeypatch):
    monkeypatch.setattr(soularr, "download_artwork", False)
    assert soularr.artwork_files(ALBUM, {"files": [_f("cover.jpg")]}, "p\\D", []) == []


def test_a_cover_already_among_the_files_is_not_asked_twice(monkeypatch):
    monkeypatch.setattr(soularr, "download_artwork", True)
    files = [{"filename": "p\\D\\cover.jpg", "size": 50_000}]
    assert soularr.artwork_files(ALBUM, {"files": [_f("cover.jpg")]}, "p\\D", files) == []


def test_a_listing_that_cannot_be_read_means_no_cover(monkeypatch):
    monkeypatch.setattr(soularr, "download_artwork", True)
    assert soularr.artwork_files(ALBUM, {"files": [None]}, "p\\D", []) == []


def _registered(*names):
    return {"directories": [{"directory": "dir", "files": [
        {"filename": f"dir\\{n}", "id": n, "size": 7} for n in names]}]}


def test_one_post_and_a_registered_cover_is_an_extra(s, mock_slskd, monkeypatch):
    prepared = []
    monkeypatch.setattr(s, "prepare_download_folder",
                        lambda d, names: prepared.append(list(names)) or True)
    mock_slskd.transfers.enqueue.return_value = True
    mock_slskd.transfers.get_downloads.return_value = _registered("01.flac", "cover.jpg")
    extras = []
    out = s.slskd_do_enqueue("u", [{"filename": "dir\\01.flac", "size": 7}], "dir",
                             optional_files=[{"filename": "dir\\cover.jpg", "size": 7}],
                             extras_out=extras)
    (call,) = mock_slskd.transfers.enqueue.call_args_list
    assert [f["filename"] for f in call.kwargs["files"]] == ["dir\\01.flac", "dir\\cover.jpg"]
    # The folder is prepared once, for the audio only: a leftover image never
    # turns the album away.
    assert prepared == [["dir\\01.flac"]]
    assert [d["filename"] for d in out] == ["dir\\01.flac"]
    assert [e["filename"] for e in extras] == ["dir\\cover.jpg"]
    mock_slskd.transfers.cancel_download.assert_not_called()


def test_a_cover_slskd_never_registers_never_holds_up_the_album(s, mock_slskd):
    mock_slskd.transfers.enqueue.return_value = True
    mock_slskd.transfers.get_downloads.return_value = _registered("01.flac")
    extras = []
    out = s.slskd_do_enqueue("u", [{"filename": "dir\\01.flac", "size": 7}], "dir",
                             album_id=7,
                             optional_files=[{"filename": "dir\\cover.jpg", "size": 7}],
                             extras_out=extras)
    assert [d["filename"] for d in out] == ["dir\\01.flac"]
    # One grace poll for the late cover, then admitted.
    assert mock_slskd.transfers.get_downloads.call_count == 1 + s.OPTIONAL_GRACE_POLLS
    # Tracked by NAME all the same, so a cover slskd lists a moment later is
    # never an untracked transfer for the sweep to cancel.
    assert extras == [{"filename": "dir\\cover.jpg", "id": None, "file_dir": "dir",
                       "username": "u", "size": 7}]


def test_a_cover_another_album_tracks_is_never_asked_for(s, mock_slskd, monkeypatch):
    # slskd would skip it as "already in progress" and registration would adopt
    # the other album's record by name: two owners of one transfer.
    monkeypatch.setattr(s, "tracked_keys", lambda: {("u", "dir\\cover.jpg")})
    mock_slskd.transfers.enqueue.return_value = True
    mock_slskd.transfers.get_downloads.return_value = _registered("01.flac", "cover.jpg")
    extras = []
    out = s.slskd_do_enqueue("u", [{"filename": "dir\\01.flac", "size": 7}], "dir",
                             optional_files=[{"filename": "dir\\cover.jpg", "size": 7}],
                             extras_out=extras)
    (call,) = mock_slskd.transfers.enqueue.call_args_list
    assert [f["filename"] for f in call.kwargs["files"]] == ["dir\\01.flac"]
    assert [d["filename"] for d in out] == ["dir\\01.flac"] and extras == []
    # Not ours, not requested -- but tracked elsewhere: the sibling sweep must not
    # cancel it either.
    mock_slskd.transfers.cancel_download.assert_not_called()


def test_an_abandoned_grab_spares_another_albums_transfers(s, mock_slskd, monkeypatch):
    # The audio never registers, so the grab is abandoned; the parked album's
    # cover in the same folder is not this grab's to cancel. Its own requested
    # file (in flight, so "tracked" too) still goes.
    monkeypatch.setattr(s, "tracked_keys",
                        lambda: {("u", "dir\\cover.jpg"), ("u", "dir\\02.flac")})
    monkeypatch.setattr(s, "wait_out_mid_enqueue", lambda files: None)
    mock_slskd.transfers.enqueue.return_value = True
    mock_slskd.transfers.get_downloads.return_value = _registered("02.flac", "cover.jpg")
    out = s.slskd_do_enqueue("u", [{"filename": "dir\\01.flac", "size": 7},
                                   {"filename": "dir\\02.flac", "size": 7}], "dir")
    assert out is None
    mock_slskd.transfers.cancel_download.assert_called_once_with(
        username="u", id="02.flac", remove=True)


def test_a_late_cover_is_owned_by_name(monkeypatch):
    grab_list = {7: {"files": AUDIO, "extras": [
        {"username": "u", "filename": "peer\\Dir\\cover.jpg", "id": None}]}}
    monkeypatch.setattr(soularr.untracked, "_parked_files", lambda: [])
    keys, _paths = soularr.untracked._owned(grab_list)
    assert ("u", "peer\\Dir\\cover.jpg") in keys


def test_resolve_transfer_ids_fills_in_the_id_in_place(s, mock_slskd):
    mock_slskd.transfers.get_downloads.return_value = _registered("cover.jpg")
    late = {"username": "u", "filename": "dir\\cover.jpg", "id": None}
    gone = {"username": "u", "filename": "dir\\other.jpg", "id": None}
    assert s.resolve_transfer_ids([late, gone]) == set()
    assert late["id"] == "cover.jpg" and gone["id"] is None


def test_cancelling_a_late_cover_uses_its_resolved_id(s, mock_slskd, monkeypatch):
    mock_slskd.transfers.get_downloads.return_value = _registered("cover.jpg")
    removed = []
    monkeypatch.setattr(s, "remove_local_file_and_orphans",
                        lambda path, name: removed.append(name))
    s.cancel_and_delete([{"username": "u", "filename": "dir\\cover.jpg", "id": None,
                          "file_dir": "dir"}])
    mock_slskd.transfers.cancel_download.assert_called_once_with(
        username="u", id="cover.jpg", remove=True)
    assert removed == ["cover.jpg"]


def test_a_cover_slskd_never_listed_has_nothing_to_cancel(s, mock_slskd, monkeypatch):
    mock_slskd.transfers.get_downloads.return_value = {"directories": []}
    removed = []
    monkeypatch.setattr(s, "remove_local_file_and_orphans",
                        lambda path, name: removed.append(name))
    s.cancel_and_delete([{"username": "u", "filename": "dir\\cover.jpg", "id": None,
                          "file_dir": "dir"}])
    mock_slskd.transfers.cancel_download.assert_not_called()
    assert removed == ["cover.jpg"]


def test_an_unreadable_slskd_keeps_a_late_covers_bytes(s, mock_slskd, monkeypatch):
    # Could not tell whether slskd is writing it: as unconfirmed as a failed cancel.
    mock_slskd.transfers.get_downloads.side_effect = RuntimeError("slskd down")
    removed = []
    monkeypatch.setattr(s, "remove_local_file_and_orphans",
                        lambda path, name: removed.append(name))
    s.cancel_and_delete([{"username": "u", "filename": "dir\\cover.jpg", "id": None,
                          "file_dir": "dir"}])
    mock_slskd.transfers.cancel_download.assert_not_called()
    assert removed == []


def test_removing_a_staged_late_cover_resolves_or_skips_it(s, mock_slskd):
    mock_slskd.transfers.get_downloads.return_value = _registered("cover.jpg")
    s._remove_album_downloads([{"username": "u", "filename": "dir\\cover.jpg", "id": None},
                               {"username": "u", "filename": "dir\\x.jpg", "id": None}])
    mock_slskd.transfers.cancel_download.assert_called_once_with(
        username="u", id="cover.jpg", remove=True)


def test_a_failed_grab_cancels_its_cover_too(s, mock_slskd, monkeypatch):
    mock_slskd.transfers.enqueue.return_value = True
    # Only the cover registers; the audio never does: the grab is abandoned.
    mock_slskd.transfers.get_downloads.return_value = _registered("cover.jpg")
    monkeypatch.setattr(s, "wait_out_mid_enqueue", lambda files: None)
    extras = []
    out = s.slskd_do_enqueue("u", [{"filename": "dir\\01.flac", "size": 7}], "dir",
                             optional_files=[{"filename": "dir\\cover.jpg", "size": 7}],
                             extras_out=extras)
    assert out is None and extras == []
    mock_slskd.transfers.cancel_download.assert_called_once_with(
        username="u", id="cover.jpg", remove=True)


def test_try_enqueue_puts_the_cover_on_the_grab_entry(monkeypatch):
    monkeypatch.setattr(soularr, "download_artwork", True)
    monkeypatch.setattr(soularr, "download_filtering", True)
    monkeypatch.setattr(soularr, "use_extension_whitelist", False)
    calls = []

    def fake_enqueue(username, files, file_dir, keep_filenames=None, album_id=None,
                     optional_files=None, extras_out=None):
        calls.append({"files": files, "optional": optional_files})
        extras_out.extend({"filename": f["filename"], "id": "c1", "username": username,
                           "file_dir": file_dir, "size": f["size"]}
                          for f in optional_files or [])
        return [{"filename": f["filename"], "id": "a1", "username": username,
                 "file_dir": file_dir, "size": f["size"]} for f in files]

    monkeypatch.setattr(soularr, "slskd_do_enqueue", fake_enqueue)
    listing = {"files": [_f("01.flac"), _f("cover.jpg", 77)]}
    soularr.user_load = {}
    results = {"u": {"flac": ["peer\\Dir"], "hasFreeUploadSlot": True, "uploadSpeed": 1}}
    monkeypatch.setattr(soularr, "_collect_candidates",
                        lambda *a, **k: [("u", listing, "peer\\Dir", 1.0)])
    match_info = {}
    ok, downloads = soularr.try_enqueue(ALBUM, [{"title": "t"}], results, "flac",
                                        match_info=match_info)
    assert ok
    # ONE enqueue: the audio required, the cover optional beside it.
    (call,) = calls
    assert [f["filename"] for f in call["files"]] == ["peer\\Dir\\01.flac"]
    assert [f["filename"] for f in call["optional"]] == ["peer\\Dir\\cover.jpg"]
    assert [d["filename"] for d in downloads] == ["peer\\Dir\\01.flac"]
    assert match_info["extras"] == [{"filename": "peer\\Dir\\cover.jpg", "id": "c1",
                                     "username": "u", "file_dir": "peer\\Dir",
                                     "size": 77, "artwork": True}]


def test_multi_disc_cover_rides_disc_one_and_dies_with_a_later_disc(monkeypatch):
    monkeypatch.setattr(soularr, "download_artwork", True)
    monkeypatch.setattr(soularr, "download_filtering", True)
    monkeypatch.setattr(soularr, "use_extension_whitelist", False)
    calls, cancelled = [], []

    def fake_enqueue(username, files, file_dir, keep_filenames=None, album_id=None,
                     optional_files=None, extras_out=None):
        calls.append(optional_files)
        if file_dir == "p\\CD2":
            return None
        extras_out.extend(dict(f, id="c", username=username, file_dir=file_dir)
                          for f in optional_files or [])
        return [dict(f, id="a", username=username, file_dir=file_dir) for f in files]

    monkeypatch.setattr(soularr, "slskd_do_enqueue", fake_enqueue)
    monkeypatch.setattr(soularr, "cancel_and_delete", lambda fs, **k: cancelled.extend(fs))
    monkeypatch.setattr(soularr, "_release_reservations", lambda users: None)
    soularr.user_load = {}
    disks = [
        {"disk_no": 1, "disk_count": 2, "tracks": [1],
         "candidates": [("u", {"files": [_f("01.flac"), _f("cover.jpg")]}, "p\\CD1",
                         1.0, 1, True)]},
        {"disk_no": 2, "disk_count": 2, "tracks": [1],
         "candidates": [("v", {"files": [_f("01.flac"), _f("cover.jpg")]}, "p\\CD2",
                         1.0, 1, True)]},
    ]
    match_info = {}
    ok, _downloads, _users = soularr._enqueue_multi(ALBUM, disks, "flac", match_info)
    assert not ok and "extras" not in match_info
    assert [f["filename"] for f in calls[0]] == ["p\\CD1\\cover.jpg"] and calls[1] is None
    assert {f["filename"] for f in cancelled} == {"p\\CD1\\01.flac", "p\\CD1\\cover.jpg"}


# --- tracked, so the untracked sweep leaves it alone --------------------------------

def test_the_cover_counts_as_tracked(monkeypatch):
    grab_list = {7: {"files": AUDIO, "extras": [{"username": "u",
                                                  "filename": "peer\\Dir\\cover.jpg"}]}}
    monkeypatch.setattr(soularr.untracked, "_parked_files", lambda: [])
    keys, _paths = soularr.untracked._owned(grab_list)
    assert ("u", "peer\\Dir\\cover.jpg") in keys and ("u", "peer\\Dir\\01.flac") in keys


def test_a_parked_albums_cover_counts_as_tracked(monkeypatch, tmp_path):
    import json

    store = tmp_path / "parked.json"
    store.write_text(json.dumps({"7": {
        "files": [{"username": "u", "filename": "peer\\Dir\\01.flac"}],
        "extras": [{"username": "u", "filename": "peer\\Dir\\cover.jpg"}]}}))
    monkeypatch.setattr(soularr, "parked_imports_file_path", str(store))
    keys, _paths = soularr.untracked._owned({})
    assert ("u", "peer\\Dir\\cover.jpg") in keys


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
