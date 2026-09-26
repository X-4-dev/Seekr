"""Tests for soularr.audio_check -- validating downloaded audio before import.

The mp3val fixtures below are REAL mp3val output captured on 2026-09-26 in
python:3.14-slim (Debian) against a 45-minute 320k CBR file and damaged copies
of it. mp3val always exits 0, so these strings are the whole verdict.
"""
import pytest

from soularr import audio_check

CLEAN = (
    'Analyzing file "a.mp3"...\n'
    'INFO: "/tmp/a.mp3": 103362 MPEG frames (MPEG 1 Layer III), +ID3v2, CBR\n'
    "Done!\n"
)
OVERWRITTEN = (
    'Analyzing file "bad.mp3"...\n'
    'WARNING: "/tmp/bad.mp3" (offset 0x2faf274): MPEG stream error, resynchronized successfully\n'
    'WARNING: "/tmp/bad.mp3": Wrong number of MPEG frames specified in Xing header (103361 instead of 103358)\n'
    'WARNING: "/tmp/bad.mp3": Wrong number of MPEG data bytes specified in Xing header (108002742 instead of 107998563)\n'
    'INFO: "/tmp/bad.mp3": 103358 MPEG frames (MPEG 1 Layer III), +ID3v2, CBR\n'
    "Done!\n"
)
# Junk bytes between the ID3v2 tag and the first frame. Plays fine; ffmpeg
# decodes it cleanly. Must NOT be corrupt.
LEADING_JUNK = (
    'Analyzing file "junk.mp3"...\n'
    'WARNING: "/tmp/junk.mp3" (offset 0x2c): MPEG stream error, resynchronized successfully\n'
    'INFO: "/tmp/junk.mp3": 103362 MPEG frames (MPEG 1 Layer III), +ID3v2, CBR\n'
    "Done!\n"
)


def _syncsafe(n):
    return bytes([(n >> 21) & 0x7F, (n >> 14) & 0x7F, (n >> 7) & 0x7F, n & 0x7F])


class TestId3v2End:
    def test_no_tag(self):
        assert audio_check.id3v2_end(b"\xff\xfb\x90\x00" + b"\x00" * 6) == 0

    def test_short_header(self):
        assert audio_check.id3v2_end(b"ID3") == 0

    def test_tag_without_footer(self):
        header = b"ID3\x04\x00\x00" + _syncsafe(1000)
        assert audio_check.id3v2_end(header) == 1010

    def test_tag_with_footer_flag(self):
        header = b"ID3\x04\x00\x10" + _syncsafe(1000)
        assert audio_check.id3v2_end(header) == 1020

    def test_invalid_syncsafe_is_no_tag(self):
        # A size byte with the high bit set is not a valid ID3v2 size; treat the
        # file as having no tag rather than trusting a garbage length.
        header = b"ID3\x04\x00\x00\x80\x00\x00\x00"
        assert audio_check.id3v2_end(header) == 0


class TestParseMp3val:
    def test_clean_is_ok(self):
        assert audio_check.parse_mp3val(CLEAN, 0) == ("ok", "")

    def test_xing_frame_mismatch_is_corrupt(self):
        verdict, detail = audio_check.parse_mp3val(OVERWRITTEN, 0)
        assert verdict == "corrupt"
        assert "Wrong number of MPEG frames" in detail or "stream error" in detail

    def test_leading_junk_is_not_corrupt(self):
        verdict, _ = audio_check.parse_mp3val(LEADING_JUNK, 45)
        assert verdict == "warning"

    def test_mid_file_stream_error_without_xing_is_corrupt(self):
        # A CBR file with no Xing/Info header gets no frame-count check, so the
        # stream error's position is the only signal.
        out = ('WARNING: "/x.mp3" (offset 0x200000): MPEG stream error, '
               'resynchronized successfully\nINFO: "/x.mp3": 400 MPEG frames\n')
        assert audio_check.parse_mp3val(out, 1000)[0] == "corrupt"

    def test_stream_error_inside_leading_region_is_warning(self):
        out = ('WARNING: "/x.mp3" (offset 0x1000): MPEG stream error, '
               'resynchronized successfully\nINFO: "/x.mp3": 400 MPEG frames\n')
        assert audio_check.parse_mp3val(out, 0)[0] == "warning"

    def test_unrecognised_warning_is_warning(self):
        out = ('WARNING: "/x.mp3": Garbage at the end of the file\n'
               'INFO: "/x.mp3": 400 MPEG frames\n')
        verdict, detail = audio_check.parse_mp3val(out, 0)
        assert verdict == "warning"
        assert "Garbage" in detail

    def test_stream_error_with_unparseable_offset_is_warning(self):
        out = ('WARNING: "/x.mp3": MPEG stream error, resynchronized successfully\n'
               'INFO: "/x.mp3": 400 MPEG frames\n')
        assert audio_check.parse_mp3val(out, 0)[0] == "warning"

    @pytest.mark.parametrize("out", ["", "Error: cannot open file\n", "Done!\n"])
    def test_no_analysis_summary_is_unknown(self, out):
        # Review Focus 4: mp3val exits 0 even when it analysed nothing. No INFO
        # summary means we learned nothing about the music.
        assert audio_check.parse_mp3val(out, 0)[0] == "unknown"
