"""Tests for matching, ratio checking, track counting and filetype verification."""
import difflib

import pytest


def _matcher(slskd_filename):
    m = difflib.SequenceMatcher()
    m.set_seq2(slskd_filename)
    return m


# --------------------------------------------------------------------------- #
# _match_ratio
# --------------------------------------------------------------------------- #
class TestMatchRatio:
    def test_exact_name_matches(self, s):
        s.minimum_match_ratio = 0.9
        name = "Song.flac"
        ratio = s._match_ratio(name, "Album " + name, name, _matcher(name))
        assert ratio == pytest.approx(1.0)

    def test_junk_prefix_recovered_with_space_separator(self, s):
        s.minimum_match_ratio = 0.9
        # Leading track-number junk drags the raw ratio down; truncating the
        # candidate on spaces recovers a perfect match.
        candidate = "01 - Song.flac"
        ratio = s._match_ratio("Song.flac", "Album Song.flac", candidate, _matcher(candidate))
        assert ratio >= 0.9

    def test_junk_prefix_recovered_with_underscore_separator(self, s):
        s.minimum_match_ratio = 0.9
        candidate = "01_Song.flac"
        ratio = s._match_ratio("Song.flac", "Album Song.flac", candidate, _matcher(candidate))
        assert ratio >= 0.9

    def test_unrelated_name_stays_below_minimum(self, s):
        s.minimum_match_ratio = 0.8
        candidate = "Completely Unrelated Recording.mp3"
        ratio = s._match_ratio("Song.flac", "Album Song.flac", candidate, _matcher(candidate))
        assert ratio < 0.8


# --------------------------------------------------------------------------- #
# album_match
# --------------------------------------------------------------------------- #
class TestAlbumMatch:
    def test_full_match_returns_true(self, s):
        s.minimum_match_ratio = 0.5
        wanted = [{"title": "Track One"}, {"title": "Track Two"}]
        slskd = [
            {"filename": "Track One.flac"},
            {"filename": "Track Two.flac"},
        ]
        assert s.album_match(wanted, slskd, "user", "flac", "Album") is True

    def test_match_out_receives_ratio_on_success(self, s):
        wanted = [{"title": "Track One"}, {"title": "Track Two"}]
        slskd = [{"filename": "Track One.flac"}, {"filename": "Track Two.flac"}]
        match_out = {}
        assert s.album_match(wanted, slskd, "user", "flac", "Album", match_out=match_out) is True
        # Exact filenames -> perfect average ratio.
        assert match_out["ratio"] == 1.0

    def test_match_out_untouched_on_miss(self, s):
        wanted = [{"title": "Track One"}, {"title": "Completely Different Name"}]
        slskd = [{"filename": "Track One.flac"}]
        match_out = {}
        assert s.album_match(wanted, slskd, "user", "flac", "Album", match_out=match_out) is False
        assert "ratio" not in match_out

    def test_partial_match_returns_false(self, s):
        s.minimum_match_ratio = 0.5
        wanted = [{"title": "Track One"}, {"title": "Completely Different Name"}]
        slskd = [{"filename": "Track One.flac"}]
        assert s.album_match(wanted, slskd, "user", "flac", "Album") is False

    def test_shared_file_cannot_cover_two_tracks(self, s):
        # A short folder must not pass just because its file count equals the
        # track count. Here "Song A.flac" matches BOTH wanted titles, while the
        # second file is unrelated junk that matches neither -- so the release is
        # genuinely missing "Song A Live", padded to the right count by a wrong
        # file. Existence-matching (every wanted has SOME file >= threshold) wrongly
        # accepts it because both wanted titles find "Song A.flac". A real check
        # requires a DISTINCT file per wanted track, which this folder cannot supply.
        s.minimum_match_ratio = 0.5
        wanted = [{"title": "Song A"}, {"title": "Song A Live"}]
        slskd = [
            {"filename": "Song A.flac"},                   # matches both wanted
            {"filename": "Zzzz Unrelated Recording.flac"},  # matches neither
        ]
        assert s.album_match(wanted, slskd, "user", "flac", "Album") is False

    def test_distinct_assignment_needs_augmenting(self, s):
        # A legitimate complete album must still match even when the greedy
        # first-choice assignment collides and only a re-assignment (augmenting
        # path) yields a full one-to-one cover. "Alpha" matches only its own file;
        # "Alpha Two" matches both files. If "Alpha Two" greedily claims
        # "Alpha.flac" first, a naive matcher would fail "Alpha"; proper maximum
        # matching reassigns and still covers every track.
        s.minimum_match_ratio = 0.5
        wanted = [{"title": "Alpha Two"}, {"title": "Alpha"}]
        slskd = [
            {"filename": "Alpha.flac"},
            {"filename": "Alpha Two.flac"},
        ]
        assert s.album_match(wanted, slskd, "user", "flac", "Album") is True

    def test_empty_wanted_returns_false(self, s):
        # len(counted) == 0 path -> never a successful match
        assert s.album_match([], [{"filename": "x.flac"}], "u", "flac", "A") is False

    def test_album_title_prepend_helps_match(self, s):
        s.minimum_match_ratio = 0.6
        wanted = [{"title": "1"}]
        # Bare "1.flac" vs a long filename matches poorly; prepending the album
        # title to the wanted name is one of the strategies album_match tries.
        slskd = [{"filename": "Greatest Hits 1.flac"}]
        result = s.album_match(wanted, slskd, "user", "flac", "Greatest Hits")
        assert result is True

    def test_filetype_with_attributes_uses_first_token(self, s):
        s.minimum_match_ratio = 0.5
        wanted = [{"title": "Song"}]
        slskd = [{"filename": "Song.flac"}]
        # "flac 24/192" -> extension is "flac"
        assert s.album_match(wanted, slskd, "user", "flac 24/192", "Album") is True

    def test_case_insensitive_match(self, s):
        # Casing differences between wanted titles and peer filenames carry no
        # signal; matching must be case-insensitive. At a strict ratio this only
        # passes if case is normalized on both sides.
        s.minimum_match_ratio = 0.99
        wanted = [{"title": "Track One"}, {"title": "Track Two"}]
        slskd = [
            {"filename": "TRACK ONE.FLAC"},
            {"filename": "track two.flac"},
        ]
        assert s.album_match(wanted, slskd, "user", "flac", "Album") is True

    def test_case_insensitive_prepend_variant(self, s):
        # The album-title-prepended variant must also match case-insensitively.
        s.minimum_match_ratio = 0.95
        wanted = [{"title": "1"}]
        slskd = [{"filename": "GREATEST HITS 1.FLAC"}]
        assert s.album_match(wanted, slskd, "user", "flac", "Greatest Hits") is True


# --------------------------------------------------------------------------- #
# album_track_num
# --------------------------------------------------------------------------- #
class TestAlbumTrackNum:
    def test_counts_single_filetype(self, s):
        s.allowed_filetypes = ["flac", "mp3"]
        directory = {"files": [
            {"filename": "a.flac"},
            {"filename": "b.flac"},
            {"filename": "cover.jpg"},
        ]}
        result = s.album_track_num(directory)
        assert result == {"count": 2, "filetype": "flac"}

    def test_mixed_filetypes_clears_filetype(self, s):
        s.allowed_filetypes = ["flac", "mp3"]
        directory = {"files": [
            {"filename": "a.flac"},
            {"filename": "b.mp3"},
        ]}
        result = s.album_track_num(directory)
        # Mixed allowed types -> filetype reset to "" and loop breaks
        assert result["filetype"] == ""

    def test_no_audio_files(self, s):
        s.allowed_filetypes = ["flac"]
        directory = {"files": [{"filename": "notes.txt"}]}
        assert s.album_track_num(directory) == {"count": 0, "filetype": ""}

    def test_strips_attribute_suffix_from_allowed(self, s):
        s.allowed_filetypes = ["flac 24/192"]
        directory = {"files": [{"filename": "song.flac"}]}
        result = s.album_track_num(directory)
        assert result == {"count": 1, "filetype": "flac"}

    def test_uppercase_extension_counted(self, s):
        # Peers commonly use uppercase extensions; they must still be counted.
        s.allowed_filetypes = ["flac"]
        directory = {"files": [
            {"filename": "a.FLAC"},
            {"filename": "b.Flac"},
        ]}
        result = s.album_track_num(directory)
        assert result == {"count": 2, "filetype": "flac"}

    def test_resource_forks_not_counted(self, s):
        # Regression: forks carry the audio extension of the file they shadow, so
        # counting them let a 3-track release clear check_for_match's
        # `count == len(tracks)` gate against a folder holding only 2 real tracks --
        # download_filter then stripped them and the album was grabbed short, to be
        # parked for "missing tracks" at the tagger.
        s.allowed_filetypes = ["flac"]
        directory = {"files": [
            {"filename": "a.flac"},
            {"filename": "b.flac"},
            {"filename": "._a.flac"},
            {"filename": "@eaDir"},
        ]}
        result = s.album_track_num(directory)
        assert result == {"count": 2, "filetype": "flac"}

    def test_fork_only_folder_does_not_set_filetype(self, s):
        # A folder of nothing but forks must look empty, not like a one-track album.
        s.allowed_filetypes = ["flac"]
        directory = {"files": [{"filename": "._ghost.flac"}]}
        assert s.album_track_num(directory) == {"count": 0, "filetype": ""}


# --------------------------------------------------------------------------- #
# verify_filetype
# --------------------------------------------------------------------------- #
class TestVerifyFiletype:
    def test_plain_extension_match(self, s):
        assert s.verify_filetype({"filename": "x.flac"}, "flac") is True

    def test_extension_mismatch(self, s):
        assert s.verify_filetype({"filename": "x.mp3"}, "flac") is False

    def test_uppercase_extension_matches(self, s):
        # Uppercase peer extensions must verify against lowercase config types.
        assert s.verify_filetype({"filename": "x.FLAC"}, "flac") is True
        assert s.verify_filetype({"filename": "x.MP3", "bitRate": 320}, "mp3 320") is True

    def test_bitrate_match(self, s):
        f = {"filename": "x.mp3", "bitRate": 320}
        assert s.verify_filetype(f, "mp3 320") is True

    def test_bitrate_mismatch(self, s):
        f = {"filename": "x.mp3", "bitRate": 128}
        assert s.verify_filetype(f, "mp3 320") is False

    def test_bitrate_required_but_missing(self, s):
        f = {"filename": "x.mp3"}
        assert s.verify_filetype(f, "mp3 320") is False

    def test_bitdepth_samplerate_match(self, s):
        f = {"filename": "x.flac", "bitDepth": 24, "sampleRate": 192000}
        assert s.verify_filetype(f, "flac 24/192") is True

    def test_bitdepth_samplerate_fractional(self, s):
        # 44.1 * 1000 == 44100 via round(); guards against float truncation
        f = {"filename": "x.flac", "bitDepth": 16, "sampleRate": 44100}
        assert s.verify_filetype(f, "flac 16/44.1") is True

    def test_bitdepth_samplerate_mismatch(self, s):
        f = {"filename": "x.flac", "bitDepth": 16, "sampleRate": 44100}
        assert s.verify_filetype(f, "flac 24/192") is False

    def test_bitdepth_samplerate_missing(self, s):
        f = {"filename": "x.flac"}
        assert s.verify_filetype(f, "flac 24/192") is False

    def test_invalid_samplerate_returns_false(self, s):
        f = {"filename": "x.flac", "bitDepth": 24, "sampleRate": 192000}
        # "abc" can't be parsed as a float samplerate -> False, no crash
        assert s.verify_filetype(f, "flac 24/abc") is False
