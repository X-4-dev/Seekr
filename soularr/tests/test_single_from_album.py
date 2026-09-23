"""
A single can be taken from inside an ALBUM folder -- one file, never the album.

MEASURED on the test stack 2026-09-23: most singles exist on Soulseek only inside
the album they come from. "Don't Tread On Me" had 88 candidate folders, every one
a copy of "Metallica"; the count gate (a folder must hold exactly as many audio
files as the release has tracks) refused all 88, so the single could never be
downloaded.

The user's rule for taking one track out of an album folder: the duration must
match EXACTLY -- not the track_duration_tolerance drift allowed elsewhere. Exact
is read as within SINGLE_FROM_ALBUM_TOLERANCE_S (1s): Seekr's MusicBrainz lengths
are rounded to the nearest second and peers commonly truncate, so the same
recording can read 248 on one side and 247 on the other. A radio edit or a live
take is off by many seconds, not one.

On top of the duration: a STRONG title match, the different-recording veto, only
files of the filetype being matched, and both durations KNOWN -- an unknown is no
evidence at all here.
"""
import pytest


@pytest.fixture(autouse=True)
def _config(s):
    s.minimum_match_ratio = 0.75
    s.track_duration_tolerance = 10
    s.broken_user = []


def _album_folder(*files):
    """A Metallica-style album folder: `files` are (name, length) pairs."""
    listing = [{"filename": n, "size": 1000 + i} if length is None
               else {"filename": n, "size": 1000 + i, "length": length}
               for i, (n, length) in enumerate(files)]
    return {"name": "Music\\Metallica\\Metallica (1991)", "files": listing}


_ALBUM = [("01 - Enter Sandman.flac", 331), ("02 - Sad but True.flac", 324),
          ("03 - Holier Than Thou.flac", 227), ("06 - Don't Tread on Me.flac", 239),
          ("07 - Through the Never.flac", 244)]


def _check(s, monkeypatch, directory, duration=239, title="Don't Tread On Me",
           known_lengths=None):
    monkeypatch.setattr(s, "get_or_fetch_directory", lambda u, d: ("cached", directory))
    out = {}
    found, got, file_dir = s.check_for_match(
        [{"title": title, "durationSeconds": duration}], "flac",
        ("Music\\Metallica\\Metallica (1991)",), "u", title,
        match_out=out, known_lengths=known_lengths)
    return found, got, out


class TestTakingOneTrack:
    def test_the_single_is_taken_from_the_album_folder(self, s, monkeypatch):
        found, got, out = _check(s, monkeypatch, _album_folder(*_ALBUM))
        assert found is True
        assert [f["filename"] for f in got["files"]] == ["06 - Don't Tread on Me.flac"]
        assert out["ratio"] >= s.STRONG_MATCH_RATIO

    def test_one_second_of_rounding_is_allowed(self, s, monkeypatch):
        found, _, _ = _check(s, monkeypatch, _album_folder(*_ALBUM), duration=240)
        assert found is True

    def test_two_seconds_is_refused(self, s, monkeypatch):
        # Would pass the ordinary 10s gate; the single-from-album rule is exact.
        found, _, _ = _check(s, monkeypatch, _album_folder(*_ALBUM), duration=241)
        assert found is False

    def test_the_cached_listing_is_not_trimmed(self, s, monkeypatch):
        folder = _album_folder(*_ALBUM)
        _check(s, monkeypatch, folder)
        assert len(folder["files"]) == len(_ALBUM)


class TestEvidenceIsRequired:
    def test_an_unknown_file_length_is_refused(self, s, monkeypatch):
        rows = [(n, None) for n, _ in _ALBUM]
        found, _, _ = _check(s, monkeypatch, _album_folder(*rows))
        assert found is False

    def test_an_unknown_wanted_duration_is_refused(self, s, monkeypatch):
        found, _, _ = _check(s, monkeypatch, _album_folder(*_ALBUM), duration=None)
        assert found is False

    def test_a_search_result_length_counts(self, s, monkeypatch):
        rows = [(n, None) for n, _ in _ALBUM]
        known = {"Music\\Metallica\\Metallica (1991)\\06 - Don't Tread on Me.flac": 239}
        found, got, _ = _check(s, monkeypatch, _album_folder(*rows), known_lengths=known)
        assert found is True
        assert [f["filename"] for f in got["files"]] == ["06 - Don't Tread on Me.flac"]

    def test_a_weak_title_is_refused_even_at_the_exact_duration(self, s, monkeypatch):
        rows = _ALBUM + [("08 - My Love Story.flac", 200)]
        found, _, _ = _check(s, monkeypatch, _album_folder(*rows),
                             duration=200, title="Love Story")
        assert found is False

    def test_a_different_recording_is_refused(self, s, monkeypatch):
        rows = [("01 - Enter Sandman.flac", 331), ("06 - Don't Tread on Me (Live).flac", 239),
                ("07 - Through the Never.flac", 244)]
        found, _, _ = _check(s, monkeypatch, _album_folder(*rows))
        assert found is False

    def test_a_sidecar_is_never_the_file_taken(self, s, monkeypatch):
        rows = [("01 - Enter Sandman.flac", 331), ("06 - Don't Tread on Me.lrc", 239),
                ("07 - Through the Never.flac", 244)]
        found, _, _ = _check(s, monkeypatch, _album_folder(*rows))
        assert found is False


class TestOtherReleasesAreUntouched:
    def test_a_one_file_single_folder_still_matches(self, s, monkeypatch):
        folder = {"name": "d", "files": [{"filename": "01 - Don't Tread On Me.flac", "size": 1}]}
        found, got, _ = _check(s, monkeypatch, folder, duration=None)
        assert found is True and len(got["files"]) == 1

    def test_an_album_is_never_taken_track_by_track(self, s, monkeypatch):
        # A two-track release against a five-file folder: still the count gate.
        monkeypatch.setattr(s, "get_or_fetch_directory",
                            lambda u, d: ("cached", _album_folder(*_ALBUM)))
        found, _, _ = s.check_for_match(
            [{"title": "Enter Sandman", "durationSeconds": 331},
             {"title": "Sad but True", "durationSeconds": 324}],
            "flac", ("x",), "u", "Metallica", match_out={})
        assert found is False


class TestOnlyTheOneFileIsDownloaded:
    def test_try_enqueue_sends_slskd_the_single_file(self, s, monkeypatch):
        folder = _album_folder(*_ALBUM)
        monkeypatch.setattr(s, "get_or_fetch_directory", lambda u, d: ("cached", folder))
        monkeypatch.setattr(s, "allowed_filetypes", ["flac"])
        s.ignored_users = []
        s.user_load = {}
        sent = []

        def fake_enqueue(username, files, file_dir, album_id=None):
            sent.extend(f["filename"] for f in files)
            return [{"filename": "x", "id": "1"}]

        monkeypatch.setattr(s, "slskd_do_enqueue", fake_enqueue)
        album = {"id": 3, "title": "Don't Tread On Me", "artistName": "Metallica"}
        results = {"u": {"flac": ("Music\\Metallica\\Metallica (1991)",),
                         "uploadSpeed": 1, "hasFreeUploadSlot": True}}
        ok, _ = s.try_enqueue(album, [{"title": "Don't Tread On Me", "durationSeconds": 239}],
                              results, "flac")
        assert ok is True
        assert sent == ["Music\\Metallica\\Metallica (1991)\\06 - Don't Tread on Me.flac"]
