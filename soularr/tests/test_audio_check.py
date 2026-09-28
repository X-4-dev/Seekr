"""Tests for soularr.audio_check -- validating downloaded audio before import.

The mp3val fixtures below are REAL mp3val output captured on 2026-09-26 in
python:3.14-slim (Debian) against a 45-minute 320k CBR file and damaged copies
of it. mp3val always exits 0, so these strings are the whole verdict.
"""
import os
import shutil
import struct
import subprocess
import sys
import threading
import wave

import mutagen
import pytest

from soularr import audio_check

FIXTURE_MP3 = os.path.join(os.path.dirname(__file__), "fixtures", "sine_10s_128k.mp3")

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


def _flac_file(tmp_path, name="t.flac"):
    """A real FLAC (3 s, 16/44.1 stereo, noise-like) encoded by the flac binary."""
    wav = tmp_path / "src.wav"
    with wave.open(str(wav), "wb") as w:
        w.setnchannels(2)
        w.setsampwidth(2)
        w.setframerate(44100)
        frames = bytearray()
        x = 12345
        for _ in range(44100 * 3):
            x = (1103515245 * x + 12345) & 0x7FFFFFFF
            sample = (x >> 16) - 16384
            frames += struct.pack("<hh", sample, sample // 2)
        w.writeframes(bytes(frames))
    out = tmp_path / name
    subprocess.run(["flac", "-s", "-f", "-o", str(out), str(wav)], check=True)
    return out


def _parsed(cls, length):
    """An instance of mutagen type `cls` (isinstance holds) with info.length set.

    FLAC.info is a read-only property in mutagen 1.48, so the fake is a
    subclass that shadows it with a plain attribute."""
    class Info:
        pass

    info = Info()
    info.length = length
    fake = type(f"Fake{cls.__name__}", (cls,), {"info": None})
    obj = fake.__new__(fake)
    obj.info = info
    return obj


def _zero_middle(path, count=65536):
    data = bytearray(path.read_bytes())
    mid = len(data) // 2
    data[mid:mid + count] = b"\x00" * count
    path.write_bytes(bytes(data))


class TestCheckFileHeader:
    def test_missing_file_is_unknown_not_corrupt(self, tmp_path):
        # Review Focus 2: mutagen.File(path) wraps FileNotFoundError in
        # MutagenError; check_file must open the file itself.
        result = audio_check.check_file(str(tmp_path / "gone.flac"), 10)
        assert result.verdict == "unknown"
        assert result.stage == "header"

    def test_garbage_flac_is_corrupt(self, tmp_path):
        path = tmp_path / "x.flac"
        path.write_bytes(b"x" * 5000)
        result = audio_check.check_file(str(path), 10)
        assert (result.verdict, result.stage) == ("corrupt", "header")

    def test_garbage_mp3_is_corrupt(self, tmp_path):
        path = tmp_path / "x.mp3"
        path.write_bytes(b"x" * 5000)
        assert audio_check.check_file(str(path), 10).verdict == "corrupt"

    def test_unrecognised_format_is_corrupt(self, tmp_path):
        # Whether mutagen returns None or picks a parser that raises depends on
        # its format scoring; either way the header stage must call it corrupt.
        path = tmp_path / "x.ogg"
        path.write_bytes(b"x" * 5000)
        result = audio_check.check_file(str(path), 10)
        assert (result.verdict, result.stage) == ("corrupt", "header")

    def test_none_from_mutagen_is_corrupt(self, tmp_path, monkeypatch):
        path = tmp_path / "x.ogg"
        path.write_bytes(b"x" * 100)
        monkeypatch.setattr(audio_check.mutagen, "File", lambda f: None)
        result = audio_check.check_file(str(path), 10)
        assert result.verdict == "corrupt"
        assert "not a recognised audio format" in result.detail

    def test_mp3_content_in_flac_extension_is_corrupt(self, tmp_path):
        # mutagen scores .flac by extension, so it may raise FLACNoHeaderError
        # ("header unreadable") rather than return an MP3 ("extension .flac,
        # content MP3"). Both are the header stage calling it corrupt.
        path = tmp_path / "lies.flac"
        shutil.copy(FIXTURE_MP3, path)
        result = audio_check.check_file(str(path), 10)
        assert (result.verdict, result.stage) == ("corrupt", "header")

    def test_content_type_mismatch_is_corrupt(self, tmp_path, monkeypatch):
        path = tmp_path / "lies.flac"
        path.write_bytes(b"x" * 100)
        mp3 = audio_check.mutagen.mp3.MP3.__new__(audio_check.mutagen.mp3.MP3)
        monkeypatch.setattr(audio_check.mutagen, "File", lambda f: mp3)
        result = audio_check.check_file(str(path), 10)
        assert result.verdict == "corrupt"
        assert "extension .flac, content MP3" in result.detail

    def test_mutagen_error_caused_by_oserror_is_unknown(self, tmp_path, monkeypatch):
        path = tmp_path / "x.flac"
        path.write_bytes(b"x" * 100)

        def boom(fileobj):
            try:
                raise OSError(5, "Input/output error")
            except OSError as exc:
                raise mutagen.MutagenError(exc) from exc

        monkeypatch.setattr(audio_check.mutagen, "File", boom)
        assert audio_check.check_file(str(path), 10).verdict == "unknown"

    def test_zero_length_is_corrupt_for_header_only_formats(self, tmp_path, monkeypatch):
        # No decoder checks an .m4a, so the header's length is all we have.
        path = tmp_path / "x.m4a"
        path.write_bytes(b"x" * 100)

        class Info:
            length = 0

        class Obj:
            info = Info()

        monkeypatch.setattr(audio_check.mutagen, "File", lambda f: Obj())
        result = audio_check.check_file(str(path), 10)
        assert result.verdict == "corrupt"
        assert "zero length" in result.detail

    def test_zero_length_flac_is_left_to_the_decoder(self, tmp_path, monkeypatch):
        # Final review #4: STREAMINFO total_samples = 0 means "unknown length"
        # (streamed/piped encodes). Valid FLAC; flac -t decides, not the header.
        path = tmp_path / "x.flac"
        path.write_bytes(b"x" * 100)
        monkeypatch.setattr(audio_check.mutagen, "File",
                            lambda f: _parsed(audio_check.mutagen.flac.FLAC, 0))
        monkeypatch.setattr(audio_check, "_tool_path", lambda tool: "/usr/bin/flac")
        monkeypatch.setattr(audio_check, "_run", lambda argv, timeout: (0, "", ""))
        assert audio_check.check_file(str(path), 10).verdict == "ok"

    def _short_read(self, monkeypatch):
        # mutagen's read_full raises a bare IOError() (no errno) when a tag's
        # declared size runs past EOF: a content defect, not an I/O failure.
        def short(fileobj):
            try:
                raise IOError()
            except OSError as exc:
                raise mutagen.MutagenError(exc) from exc
        monkeypatch.setattr(audio_check.mutagen, "File", short)

    def test_short_read_goes_on_to_the_decoder(self, tmp_path, monkeypatch):
        # Final review #5: must not stop at "unknown" and skip the decode.
        path = tmp_path / "x.mp3"
        path.write_bytes(b"x" * 100)
        self._short_read(monkeypatch)
        monkeypatch.setattr(audio_check, "_tool_path", lambda tool: "/usr/bin/mp3val")
        monkeypatch.setattr(audio_check, "_run", lambda argv, timeout: (0, OVERWRITTEN, ""))
        result = audio_check.check_file(str(path), 10)
        assert (result.verdict, result.stage) == ("corrupt", "mp3val")

    def test_short_read_is_corrupt_for_header_only_formats(self, tmp_path, monkeypatch):
        path = tmp_path / "x.m4a"
        path.write_bytes(b"x" * 100)
        self._short_read(monkeypatch)
        result = audio_check.check_file(str(path), 10)
        assert (result.verdict, result.stage) == ("corrupt", "header")
        assert "short read" in result.detail

    def test_unexpected_checker_exception_is_unknown(self, tmp_path, monkeypatch):
        # Final review #3: a checker bug must never escape or become a verdict.
        path = tmp_path / "x.flac"
        path.write_bytes(b"x" * 100)

        def bug(fileobj):
            raise ValueError("mutagen bug")

        monkeypatch.setattr(audio_check.mutagen, "File", bug)
        result = audio_check.check_file(str(path), 10)
        assert result.verdict == "unknown"
        assert "mutagen bug" in result.detail


class TestCheckFileDecoders:
    """_tool_path and _run are patched: no binaries needed."""

    @pytest.fixture
    def header_ok(self, monkeypatch):
        def fake_file(fileobj):
            cls = (audio_check.mutagen.mp3.MP3 if fileobj.name.endswith(".mp3")
                   else audio_check.mutagen.flac.FLAC)
            return _parsed(cls, 200.0)

        monkeypatch.setattr(audio_check.mutagen, "File", fake_file)

    def _file(self, tmp_path, name):
        path = tmp_path / name
        path.write_bytes(b"x" * 100)
        return str(path)

    def test_missing_decoder_is_unknown(self, tmp_path, monkeypatch, header_ok):
        # Review Focus 1: never spawn `nice flac` for a flac that isn't there --
        # nice would exit 127 and that would read as corrupt.
        monkeypatch.setattr(audio_check, "_tool_path", lambda tool: None)
        calls = []
        monkeypatch.setattr(audio_check, "_run", lambda argv, timeout: calls.append(argv))
        result = audio_check.check_file(self._file(tmp_path, "a.flac"), 10)
        assert (result.verdict, result.stage) == ("unknown", "flac")
        assert "not installed" in result.detail
        assert calls == []

    def test_flac_rc_nonzero_is_corrupt(self, tmp_path, monkeypatch, header_ok):
        monkeypatch.setattr(audio_check, "_tool_path", lambda tool: "/usr/bin/flac")
        monkeypatch.setattr(
            audio_check, "_run",
            lambda argv, timeout: (1, "", "a.flac: ERROR while decoding\n  state = ABORTED\n"))
        result = audio_check.check_file(self._file(tmp_path, "a.flac"), 10)
        assert (result.verdict, result.stage) == ("corrupt", "flac")
        assert "ABORTED" in result.detail

    def test_flac_rc_zero_is_ok_and_uses_resolved_path(self, tmp_path, monkeypatch, header_ok):
        monkeypatch.setattr(audio_check, "_tool_path", lambda tool: "/usr/bin/flac")
        seen = []
        monkeypatch.setattr(audio_check, "_run",
                            lambda argv, timeout: seen.append(argv) or (0, "", ""))
        path = self._file(tmp_path, "a.flac")
        assert audio_check.check_file(path, 10).verdict == "ok"
        assert seen == [["/usr/bin/flac", "-t", "-s", os.path.abspath(path)]]

    @pytest.mark.parametrize("rc", [-15, -10, -9])
    def test_flac_killed_by_signal_is_unknown(self, tmp_path, monkeypatch, header_ok, rc):
        # Final review #1: tini -g signals the whole group, so every docker stop
        # or USR1 wake kills an in-flight flac -t. That is not a finding.
        monkeypatch.setattr(audio_check, "_tool_path", lambda tool: "/usr/bin/flac")
        monkeypatch.setattr(audio_check, "_run", lambda argv, timeout: (rc, "", ""))
        result = audio_check.check_file(self._file(tmp_path, "a.flac"), 10)
        assert result.verdict == "unknown"
        assert f"signal {-rc}" in result.detail

    @pytest.mark.parametrize("rc", [2, 126, 127])
    def test_flac_exit_other_than_one_is_unknown(self, tmp_path, monkeypatch, header_ok, rc):
        # 126/127: nice could not exec the tool. Only 1 is flac's failure code.
        monkeypatch.setattr(audio_check, "_tool_path", lambda tool: "/usr/bin/flac")
        monkeypatch.setattr(audio_check, "_run", lambda argv, timeout: (rc, "", "nice: boom"))
        assert audio_check.check_file(self._file(tmp_path, "a.flac"), 10).verdict == "unknown"

    def test_file_vanishing_before_the_decoder_is_unknown(self, tmp_path, monkeypatch, header_ok):
        # Final review #2: the file can go while the thread waits on the
        # decoder semaphore; flac then exits 1 with "can't open input file".
        path = self._file(tmp_path, "a.flac")
        monkeypatch.setattr(audio_check, "_tool_path", lambda tool: "/usr/bin/flac")

        def gone(argv, timeout):
            os.remove(path)
            return 1, "", "ERROR: can't open input file a.flac"

        monkeypatch.setattr(audio_check, "_run", gone)
        result = audio_check.check_file(path, 10)
        assert result.verdict == "unknown"
        assert "vanished" in result.detail

    def test_flac_detail_is_the_error_not_the_footer(self, tmp_path, monkeypatch, header_ok):
        # Final review #7: some flac error types end with a generic help footer.
        stderr = (
            "a.flac: *** Got error code 0:FLAC__STREAM_DECODER_ERROR_STATUS_LOST_SYNC after processing 4067328 samples\n"
            "a.flac: *** Got error code 0:FLAC__STREAM_DECODER_ERROR_STATUS_LOST_SYNC after processing 4067328 samples\n"
            "\n"
            "a.flac: ERROR while decoding data\n"
            "       state = FLAC__STREAM_DECODER_ABORTED\n"
            "If you think this is a bug, please report it at\n"
            "https://github.com/xiph/flac/issues\n"
            'Make sure to use the "Monitor" feature to monitor the bug status.\n'
        )
        monkeypatch.setattr(audio_check, "_tool_path", lambda tool: "/usr/bin/flac")
        monkeypatch.setattr(audio_check, "_run", lambda argv, timeout: (1, "", stderr))
        result = audio_check.check_file(self._file(tmp_path, "a.flac"), 10)
        assert result.verdict == "corrupt"
        assert "LOST_SYNC" in result.detail
        assert "ABORTED" in result.detail
        assert "github" not in result.detail and "Monitor" not in result.detail

    def test_timeout_is_unknown(self, tmp_path, monkeypatch, header_ok):
        monkeypatch.setattr(audio_check, "_tool_path", lambda tool: "/usr/bin/flac")

        def slow(argv, timeout):
            raise subprocess.TimeoutExpired(argv, timeout)

        monkeypatch.setattr(audio_check, "_run", slow)
        result = audio_check.check_file(self._file(tmp_path, "a.flac"), 10)
        assert result.verdict == "unknown"
        assert "timed out" in result.detail

    def test_spawn_oserror_is_unknown(self, tmp_path, monkeypatch, header_ok):
        monkeypatch.setattr(audio_check, "_tool_path", lambda tool: "/usr/bin/flac")

        def denied(argv, timeout):
            raise PermissionError(13, "Permission denied")

        monkeypatch.setattr(audio_check, "_run", denied)
        assert audio_check.check_file(self._file(tmp_path, "a.flac"), 10).verdict == "unknown"

    def test_mp3val_nonzero_rc_is_unknown(self, tmp_path, monkeypatch, header_ok):
        monkeypatch.setattr(audio_check, "_tool_path", lambda tool: "/usr/bin/mp3val")
        monkeypatch.setattr(audio_check, "_run", lambda argv, timeout: (2, "", "boom"))
        result = audio_check.check_file(self._file(tmp_path, "a.mp3"), 10)
        assert (result.verdict, result.stage) == ("unknown", "mp3val")

    def test_mp3val_output_is_parsed(self, tmp_path, monkeypatch, header_ok):
        monkeypatch.setattr(audio_check, "_tool_path", lambda tool: "/usr/bin/mp3val")
        monkeypatch.setattr(audio_check, "_run", lambda argv, timeout: (0, OVERWRITTEN, ""))
        result = audio_check.check_file(self._file(tmp_path, "a.mp3"), 10)
        assert (result.verdict, result.stage) == ("corrupt", "mp3val")

    def test_other_formats_stop_after_header(self, tmp_path, monkeypatch):
        class Info:
            length = 200.0

        class Obj:
            info = Info()

        monkeypatch.setattr(audio_check.mutagen, "File", lambda f: Obj())
        monkeypatch.setattr(audio_check, "_run",
                            lambda argv, timeout: pytest.fail("no decoder for .m4a"))
        result = audio_check.check_file(self._file(tmp_path, "a.m4a"), 10)
        assert (result.verdict, result.stage) == ("ok", "header")


class TestRunAndConcurrency:
    def test_run_survives_undecodable_output(self):
        # Tool output and filenames are not guaranteed UTF-8.
        rc, out, _err = audio_check._run(
            [sys.executable, "-c", "import sys; sys.stdout.buffer.write(b'\\xff\\xfe ok')"], 30)
        assert rc == 0
        assert "ok" in out

    def test_semaphore_bounds_concurrent_decoders(self, monkeypatch):
        # Drive the REAL _run from six threads; only the process spawn is faked.
        audio_check.configure(2)
        inside, peak, lock = [0], [0], threading.Lock()

        class Done:
            returncode, stdout, stderr = 0, "", ""

        def fake_subprocess_run(argv, **kwargs):
            with lock:
                inside[0] += 1
                peak[0] = max(peak[0], inside[0])
            # Not time.sleep: conftest stubs it to a no-op suite-wide.
            threading.Event().wait(0.05)
            with lock:
                inside[0] -= 1
            return Done()

        monkeypatch.setattr(audio_check.subprocess, "run", fake_subprocess_run)
        threads = [threading.Thread(target=audio_check._run, args=(["x"], 1)) for _ in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        audio_check.configure(1)
        assert peak[0] == 2

    def test_configure_clamps(self):
        audio_check.configure(0)
        assert audio_check._slots._value == 1
        audio_check.configure(99)
        assert audio_check._slots._value == 8
        audio_check.configure(1)

    def test_check_files_preserves_order(self, monkeypatch):
        monkeypatch.setattr(audio_check, "check_file",
                            lambda p, t: audio_check.FileResult(p, "ok", "header"))
        paths = ["/b.flac", "/a.flac", "/c.mp3"]
        assert [r.path for r in audio_check.check_files(paths, 10)] == paths

    def test_preflight_reports_each_tool(self, monkeypatch):
        monkeypatch.setattr(audio_check, "_tool_path",
                            lambda tool: "/usr/bin/flac" if tool == "flac" else None)
        assert audio_check.preflight() == {"flac": True, "mp3val": False}


needs_flac = pytest.mark.skipif(shutil.which("flac") is None, reason="flac not installed")
needs_mp3val = pytest.mark.skipif(shutil.which("mp3val") is None, reason="mp3val not installed")


@needs_flac
class TestRealFlac:
    def test_clean_flac_is_ok(self, tmp_path):
        result = audio_check.check_file(str(_flac_file(tmp_path)), 60)
        assert (result.verdict, result.stage) == ("ok", "flac")

    def test_zeroed_block_is_corrupt(self, tmp_path):
        path = _flac_file(tmp_path)
        _zero_middle(path)
        result = audio_check.check_file(str(path), 60)
        assert (result.verdict, result.stage) == ("corrupt", "flac")

    def test_id3_prefixed_flac_is_ok(self, tmp_path):
        # Review Focus 3: header type check AND flac -t must both accept it.
        import mutagen.id3 as id3
        path = _flac_file(tmp_path)
        tag = id3.ID3()
        tag.add(id3.TIT2(encoding=3, text="x"))
        tag_file = tmp_path / "tag.bin"
        tag.save(str(tag_file))
        prefixed = tmp_path / "prefixed.flac"
        prefixed.write_bytes(tag_file.read_bytes() + path.read_bytes())
        assert audio_check.check_file(str(prefixed), 60).verdict == "ok"


@needs_mp3val
class TestRealMp3val:
    def test_clean_fixture_is_ok(self):
        # Also pins that real mp3val output carries the INFO summary line the
        # parser requires.
        result = audio_check.check_file(FIXTURE_MP3, 60)
        assert (result.verdict, result.stage) == ("ok", "mp3val")

    def test_zeroed_block_is_corrupt(self, tmp_path):
        # Pins the two mp3val message strings against the installed binary.
        path = tmp_path / "z.mp3"
        shutil.copy(FIXTURE_MP3, path)
        _zero_middle(path)
        result = audio_check.check_file(str(path), 60)
        assert (result.verdict, result.stage) == ("corrupt", "mp3val")

    def test_junk_before_first_frame_is_not_corrupt(self, tmp_path):
        data = open(FIXTURE_MP3, "rb").read()
        end = audio_check.id3v2_end(data[:10])
        path = tmp_path / "junk.mp3"
        path.write_bytes(data[:end] + b"\x00" * 1500 + b"JUNKJUNK" * 50 + data[end:])
        assert audio_check.check_file(str(path), 60).verdict != "corrupt"
