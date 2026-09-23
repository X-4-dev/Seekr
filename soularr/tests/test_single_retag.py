"""
A single taken from an album folder is retagged as the single before beets sees it;
and the release-group id reaches the importer so tier A can pin beets at all.

MEASURED 2026-09-23 on the test stack, on copies of seven singles taken from album
folders (all correct recordings, lengths within 1.2s): as downloaded, beets
imported 0 of 7 -- each file still said "The Next Day, track 3 of 17". Rewriting
album / albumartist / track+disc 1-of-1 alone imported 3 of 7 ("Lazarus" scored
0.24 against the 0.18 strong threshold on the album's leftover label, catalogue
number, year). Also clearing the album-level facts and setting the single's year
imported 7 of 7, each into EXACTLY the release Seekr wanted (four MusicBrainz
release groups, three Discogs release ids).

Tier A (beet --search-id from the release group) had never fired anywhere: Seekr
sends mb_release_group_id on every claimed album, but no grab entry carried it,
so importer.py's album_data.get("mb_release_group_id") was always None.
"""
import os
import wave

import pytest

mediafile = pytest.importorskip("mediafile")


def _wav(path, **tags):
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(44100)
        w.writeframes(b"\x00\x00" * 4410)
    f = mediafile.MediaFile(str(path))
    for k, v in tags.items():
        setattr(f, k, v)
    f.save()


_ALBUM_TAGS = dict(
    title="Don't Tread on Me", artist="Metallica", albumartist="Metallica",
    album="Metallica", track=6, tracktotal=12, disc=1, disctotal=1, year=1991,
    label="Elektra", catalognum="7559-61113-2", country="US", media="CD",
    mb_albumid="4b0d4dd9-a2c8-3a1d-9a7c-a2e0f2d5d3a1",
    mb_releasegroupid="e8f70201-8899-3f0c-9e07-5d6495bc8046",
    mb_trackid="0d2c93f6-6c62-4f4f-8b22-0f2c4bd1b3f0",
    albumtype="album",
)


def _single(**extra):
    return {"album_id": 9857499, "title": "Don't Tread On Me", "artist": "Metallica",
            "year": "1993", "filetype": "flac", "track_count": 1,
            "files": [{"filename": "x", "single_from_album": True}], **extra}


class TestRetag:
    def test_the_file_is_retagged_as_the_single(self, s, tmp_path):
        track = tmp_path / "06 - Don't Tread on Me.wav"
        _wav(track, **_ALBUM_TAGS)
        s.retag_single_from_album(str(tmp_path), _single())
        f = mediafile.MediaFile(str(track))
        assert f.album == "Don't Tread On Me"
        assert f.albumartist == "Metallica"
        assert (f.track, f.tracktotal, f.disc, f.disctotal) == (1, 1, 1, 1)
        assert f.albumtype == "single"
        assert f.year == 1993

    def test_the_albums_facts_are_cleared(self, s, tmp_path):
        track = tmp_path / "t.wav"
        _wav(track, **_ALBUM_TAGS)
        s.retag_single_from_album(str(tmp_path), _single())
        f = mediafile.MediaFile(str(track))
        assert not f.mb_albumid and not f.mb_releasegroupid
        assert not f.label and not f.catalognum and not f.country and not f.media

    def test_the_recording_is_left_alone(self, s, tmp_path):
        # Title, artist and the RECORDING id describe the audio, which is the same
        # recording on the single -- they are evidence for beets, not against it.
        track = tmp_path / "t.wav"
        _wav(track, **_ALBUM_TAGS)
        s.retag_single_from_album(str(tmp_path), _single())
        f = mediafile.MediaFile(str(track))
        assert (f.title, f.artist) == ("Don't Tread on Me", "Metallica")
        assert f.mb_trackid == _ALBUM_TAGS["mb_trackid"]

    def test_no_year_leaves_the_year_alone(self, s, tmp_path):
        track = tmp_path / "t.wav"
        _wav(track, **_ALBUM_TAGS)
        s.retag_single_from_album(str(tmp_path), _single(year=""))
        assert mediafile.MediaFile(str(track)).year == 1991

    def test_an_unreadable_file_is_skipped_not_raised(self, s, tmp_path):
        (tmp_path / "broken.flac").write_bytes(b"not audio")
        (tmp_path / "cover.jpg").write_bytes(b"jpeg")
        assert s.retag_single_from_album(str(tmp_path), _single()) == 0


class TestImporterRetagsBeforeBeets:
    def _wire(self, s, monkeypatch):
        calls = []
        monkeypatch.setattr(s, "retag_single_from_album",
                            lambda folder, ad: calls.append(("retag", folder)) or 1)
        monkeypatch.setattr(s, "resolve_release_ids",
                            lambda rgid: calls.append(("resolve", rgid)) or [])
        monkeypatch.setattr(s, "beets_import_album",
                            lambda folder, search_ids=None: calls.append(("beets", folder)) or "imported")
        monkeypatch.setattr(s.importer, "_drop_from_wanted", lambda ad, why: None)
        monkeypatch.setattr(s, "stats_record_grab", lambda *a, **k: None)
        monkeypatch.setattr(s, "clear_search_denylist_entry", lambda aid: None)
        monkeypatch.setattr(s.importer, "record_import_success", lambda: None)
        monkeypatch.setattr(s, "publish_staged_albums", lambda *a, **k: None, raising=False)
        return calls

    def test_a_flagged_single_is_retagged_before_beets(self, s, monkeypatch, tmp_path):
        calls = self._wire(s, monkeypatch)
        s._import_with_beets(_single(), str(tmp_path), "single")
        kinds = [c[0] for c in calls]
        assert kinds.index("retag") < kinds.index("beets")
        assert ("retag", str(tmp_path)) in calls

    def test_an_ordinary_album_is_not_retagged(self, s, monkeypatch, tmp_path):
        calls = self._wire(s, monkeypatch)
        album = _single(files=[{"filename": "x"}])
        s._import_with_beets(album, str(tmp_path), "album")
        assert "retag" not in [c[0] for c in calls]

    def test_a_retag_failure_still_reaches_beets(self, s, monkeypatch, tmp_path):
        calls = self._wire(s, monkeypatch)

        def boom(folder, ad):
            raise RuntimeError("tag write failed")

        monkeypatch.setattr(s, "retag_single_from_album", boom)
        s._import_with_beets(_single(), str(tmp_path), "single")
        assert "beets" in [c[0] for c in calls]

    def test_the_release_group_reaches_tier_a(self, s, monkeypatch, tmp_path):
        calls = self._wire(s, monkeypatch)
        s._import_with_beets(_single(mb_release_group_id="rg-1"), str(tmp_path), "single")
        assert ("resolve", "rg-1") in calls


class TestDownloadsAreFlagged:
    def _setup(self, s, monkeypatch):
        monkeypatch.setattr(s, "download_filter", lambda ft, d: d)
        monkeypatch.setattr(s, "slskd_do_enqueue",
                            lambda username, files, file_dir, album_id=None:
                            [{"filename": f["filename"], "id": str(i)} for i, f in enumerate(files)])
        s.user_load = {}

    def test_try_enqueue_flags_a_single_from_an_album(self, s, monkeypatch):
        self._setup(s, monkeypatch)
        directory = {"name": "d", "files": [{"filename": "06 - x.flac"}], "single_from_album": True}
        monkeypatch.setattr(s, "_collect_candidates", lambda *a, **k: [("u", directory, "d", 1.0)])
        ok, downloads = s.try_enqueue({"id": 1, "title": "x", "artistName": "a"}, [],
                                      {"u": {"hasFreeUploadSlot": True, "uploadSpeed": 1}}, "flac")
        assert ok and all(f.get("single_from_album") for f in downloads)

    def test_enqueue_single_flags_a_single_from_an_album(self, s, monkeypatch):
        self._setup(s, monkeypatch)
        directory = {"name": "d", "files": [{"filename": "06 - x.flac"}], "single_from_album": True}
        ok, downloads, _ = s._enqueue_single({"id": 1, "title": "x", "artistName": "a"},
                                             [("u", directory, "d", 1.0, 1, True)], "flac", {})
        assert ok and all(f.get("single_from_album") for f in downloads)

    def test_an_ordinary_folder_is_not_flagged(self, s, monkeypatch):
        self._setup(s, monkeypatch)
        directory = {"name": "d", "files": [{"filename": "01 - x.flac"}]}
        ok, downloads, _ = s._enqueue_single({"id": 1, "title": "x", "artistName": "a"},
                                             [("u", directory, "d", 1.0, 1, True)], "flac", {})
        assert ok and not any(f.get("single_from_album") for f in downloads)

    def test_check_for_match_marks_the_trimmed_listing(self, s, monkeypatch):
        s.minimum_match_ratio = 0.75
        s.track_duration_tolerance = 10
        s.broken_user = []
        folder = {"name": "d", "files": [{"filename": "01 - A.flac", "length": 100},
                                         {"filename": "06 - Song.flac", "length": 239}]}
        monkeypatch.setattr(s, "get_or_fetch_directory", lambda u, d: ("cached", folder))
        found, got, _ = s.check_for_match([{"title": "Song", "durationSeconds": 239}], "flac",
                                          ("d",), "u", "Song", match_out={})
        assert found and got.get("single_from_album") is True
        assert "single_from_album" not in folder


class TestGrabEntryCarriesTheReleaseGroup:
    def test_find_download(self, s, monkeypatch):
        monkeypatch.setattr(s, "allowed_filetypes", ["flac"])
        monkeypatch.setattr(s, "try_enqueue", lambda *a, **k: (True, [{"filename": "f"}]))
        s.search_cache[5] = {}
        grab = {}
        album = {"id": 5, "title": "T", "artistName": "A", "mb_release_group_id": "rg-5",
                 "media": [{"mediumNumber": 1, "tracks": [{"title": "x"}]}]}
        assert s.find_download(album, grab) is True
        assert grab[5]["mb_release_group_id"] == "rg-5"

    def test_enqueue_plan(self, s, monkeypatch):
        monkeypatch.setattr(s, "_enqueue_single",
                            lambda *a, **k: (True, [{"filename": "f"}], ["u"]))
        album = {"id": 6, "title": "T", "artistName": "A", "mb_release_group_id": "rg-6"}
        plan = {"album": album, "album_id": 6, "track_count": 1,
                "filetypes": [{"filetype": "flac", "single": [("u", {}, "d", 1.0, 1, True)],
                               "multi": None}]}
        grab = {}
        assert s.enqueue_plan(plan, grab, []) is True
        assert grab[6]["mb_release_group_id"] == "rg-6"
