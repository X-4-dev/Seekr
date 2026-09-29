"""
Validate downloaded audio before it is imported.

A file slskd delivered at the right byte size can still be damaged -- corrupt at
the peer, or mislabelled -- and nothing downstream decodes it: beets reads tags
through mutagen, which parses headers only. This module decodes: `flac -t` for
FLAC (every frame's CRC plus the STREAMINFO MD5 when set), `mp3val` for MP3
(a frame walk; no decode), mutagen for every file's header.

Pure checking. It knows nothing about grab entries, peers or rollback; the caller
(importer._validation_ok) decides what a verdict means. Verdicts:

  ok       -- the file checked out
  corrupt  -- a check ran and found damage
  warning  -- a check ran and said something we do not treat as damage
  unknown  -- a check could not run. NEVER a finding about the music: a missing
              binary, a timeout or an unreadable file must not become "corrupt"
              (docs/superpowers/specs/2026-09-26-soularr-audio-validation-design.md
              D5).

Measured basis and traps: the spec, section 2.
"""
import logging
import os
import re
import shutil
import subprocess
import threading
from dataclasses import dataclass

import mutagen
import mutagen.flac
import mutagen.mp3

logger = logging.getLogger("soularr")

# mp3val reports junk between the ID3v2 tag and the first frame as a "stream
# error" on files that play perfectly well; errors this close to the start of
# the audio are therefore not evidence of damage.
MP3VAL_LEADING_REGION = 64 * 1024

_OFFSET = re.compile(r"\(offset 0x([0-9a-fA-F]+)\)")
_XING_FRAMES = "Wrong number of MPEG frames specified in Xing header"
_STREAM_ERROR = "MPEG stream error"


def id3v2_end(header):
    """Byte offset where a leading ID3v2 tag ends, or 0 when there is none.

    `header` is the file's first 10 bytes. The size is a 28-bit syncsafe
    integer; a byte with its high bit set means this is not a real tag.
    """
    if len(header) < 10 or header[:3] != b"ID3":
        return 0
    size_bytes = header[6:10]
    if any(b & 0x80 for b in size_bytes):
        return 0
    size = (size_bytes[0] << 21) | (size_bytes[1] << 14) | (size_bytes[2] << 7) | size_bytes[3]
    footer = 10 if header[5] & 0x10 else 0
    return 10 + size + footer


# mp3val prints "(<declared> instead of <found>)". Found BELOW declared is audio
# missing from the end; found above it is extra frames under a stale header,
# with nothing missing. Measured on relay 2026-09-29: 64 of 71 Xing hits were
# whole albums, every track short by the SAME 3-9 frames (0.1-0.2 s) from one
# uploader -- a tool's accounting, not damage (Soularr's byte-size check rules
# out a short transfer, so the shortfall was in the peer's file already). The
# real truncations were 479+ frames. 16 frames is ~0.4 s, inaudible at the
# end of a track, and sits well clear of both.
XING_SHORTFALL_TOLERANCE = 16
_XING_COUNTS = re.compile(r"\((\d+) instead of (\d+)\)")


def _xing_shortfall(line):
    """Frames the file holds fewer than its Xing header declares (<= 0 when it
    holds as many or more). An unparseable line is treated as unbounded, so it
    stays corrupt as it was before the tolerance existed."""
    match = _XING_COUNTS.search(line)
    if not match:
        return float("inf")
    declared, found = map(int, match.groups())
    return declared - found


def parse_mp3val(output, leading_end):
    """(verdict, detail) from mp3val's stdout.

    mp3val's exit code carries nothing, so the text is the verdict. Allowlisted:
    only two message shapes mean damage -- a Xing/Info frame count more than
    XING_SHORTFALL_TOLERANCE above the frames found, and a stream error past the leading
    region. Any other WARNING is recorded as a warning and passes. Output with
    no INFO summary means mp3val analysed nothing: unknown.
    """
    lines = [line.strip() for line in output.splitlines()]
    if not any(line.startswith("INFO:") for line in lines):
        return "unknown", "mp3val produced no analysis"
    warnings = [line for line in lines if line.startswith("WARNING:")]
    if not warnings:
        return "ok", ""
    for line in warnings:
        if _XING_FRAMES in line:
            if _xing_shortfall(line) <= XING_SHORTFALL_TOLERANCE:
                continue
            return "corrupt", line
        if _STREAM_ERROR in line:
            match = _OFFSET.search(line)
            if match and int(match.group(1), 16) > leading_end + MP3VAL_LEADING_REGION:
                return "corrupt", line
    return "warning", warnings[0]


@dataclass(frozen=True)
class FileResult:
    path: str
    verdict: str   # "ok" | "corrupt" | "warning" | "unknown"
    stage: str     # "header" | "flac" | "mp3val" | "internal" (checker bug)
    detail: str = ""


_TOOLS = ("flac", "mp3val")
# Container type mutagen must report for these extensions. Only enforced for
# FLAC and MP3: other extensions have legitimate container aliases
# (.m4a/.alac, .ogg/.oga/.opus).
_HEADER_TYPES = {".flac": mutagen.flac.FLAC, ".mp3": mutagen.mp3.MP3}
_DECODERS = {".flac": "flac", ".mp3": "mp3val"}

# Bounds decoder subprocesses across ALL import threads: several albums
# finishing together must not run a decoder each. Held around the subprocess
# only; the mutagen stage is milliseconds.
_slots = threading.BoundedSemaphore(1)


def configure(workers):
    """(Re)build the decoder semaphore. Clamped to 1..8."""
    global _slots
    _slots = threading.BoundedSemaphore(min(8, max(1, int(workers))))


def _tool_path(tool):
    return shutil.which(tool)


def preflight():
    """{tool: installed?} for every decoder this module uses."""
    return {tool: _tool_path(tool) is not None for tool in _TOOLS}


def _nice_prefix():
    # `nice` via argv, not preexec_fn (unsafe in a threaded process). POSIX only.
    if os.name == "posix" and shutil.which("nice"):
        return ["nice", "-n", "10"]
    return []


def _run(argv, timeout):
    """(returncode, stdout, stderr). Raises OSError / TimeoutExpired, which
    check_file turns into `unknown`. subprocess.run kills the child on timeout."""
    with _slots:
        proc = subprocess.run(
            _nice_prefix() + argv, capture_output=True, text=True,
            errors="replace", timeout=timeout)
    return proc.returncode, proc.stdout, proc.stderr


def _chained_oserror(exc):
    for inner in (exc.__cause__, exc.__context__):
        if isinstance(inner, OSError):
            return inner
    return None


def _header(path, ext):
    """(FileResult or None, first 10 bytes, FLAC total_samples or None).
    None = go on to the decoder.

    Opens the file itself rather than handing mutagen the path: mutagen wraps a
    FileNotFoundError in MutagenError (measured, 1.48.1), which would read as
    corrupt. The file object's .name keeps mutagen's extension-based scoring.
    """
    decodable = ext in _DECODERS
    try:
        fh = open(path, "rb")
    except OSError as exc:
        return FileResult(path, "unknown", "header", f"could not open: {exc}"), b"", None
    with fh:
        try:
            head = fh.read(10)
            fh.seek(0)
            audio = mutagen.File(fh)
        except OSError as exc:
            return FileResult(path, "unknown", "header", f"could not read: {exc}"), b"", None
        except mutagen.MutagenError as exc:
            inner = _chained_oserror(exc)
            if inner is not None and inner.errno is not None:
                # A real I/O failure, wrapped: not a finding about the contents.
                return FileResult(path, "unknown", "header", f"could not read: {exc}"), b"", None
            if inner is not None:
                # mutagen's read_full raises a bare IOError() -- no errno -- on a
                # short read: a tag whose declared size runs past the end of the
                # file. A content problem. Let the decoder judge the audio; with
                # no decoder, the header is all the evidence there is.
                if decodable:
                    return None, head, None
                return FileResult(
                    path, "corrupt", "header",
                    "header unreadable: short read (a declared size runs past the end of the file)"), head, None
            return FileResult(path, "corrupt", "header", f"header unreadable: {exc}"), head, None
    if audio is None:
        return FileResult(path, "corrupt", "header", "not a recognised audio format"), head, None
    expected = _HEADER_TYPES.get(ext)
    if expected is not None and not isinstance(audio, expected):
        return FileResult(path, "corrupt", "header",
                          f"extension {ext}, content {type(audio).__name__}"), head, None
    # Only where no decoder will look: a FLAC's STREAMINFO total_samples = 0
    # means "length unknown" (streamed/piped encodes), and those files are valid.
    if not decodable:
        length = getattr(getattr(audio, "info", None), "length", None)
        if not length or length <= 0:
            return FileResult(path, "corrupt", "header", "zero length"), head, None
    total = None
    if isinstance(audio, mutagen.flac.FLAC):
        total = getattr(getattr(audio, "info", None), "total_samples", None)
    return None, head, total


# flac -t's stderr can end with a generic "please report it at <url>" footer;
# the lines worth keeping name the error and the decoder state.
_FLAC_ERROR_LINE = re.compile(r"\*\*\* Got error code|ERROR|state =")


def _flac_detail(err):
    lines = [line.strip() for line in err.splitlines() if line.strip()]
    useful = [line for line in lines if _FLAC_ERROR_LINE.search(line) and "http" not in line]
    if not useful:
        return " / ".join(line for line in lines[-2:] if "http" not in line) or "flac -t failed"
    parts = [useful[0]]
    state = next((line for line in useful if "state =" in line), None)
    if state and state not in parts:
        parts.append(state)
    return " / ".join(parts)


_FLAC_GOT_ERROR = re.compile(
    r"\*\*\* Got error code \d+:(\w+) after processing (\d+) samples")


def flac_trailing_data_only(err, total_samples):
    """True when flac -t's only complaint is data AFTER the last audio frame.

    Measured 2026-09-29 against the image's flac: an ID3v1/APEv2 tag, zeros or
    junk appended to a clean FLAC make `flac -t` exit 1 with LOST_SYNC "after
    processing <every sample>" and state END_OF_STREAM. A zeroed or truncated
    TAIL prints the very same text, but after FEWER samples than STREAMINFO
    declares. So the sample count is the whole distinction: every error must
    be LOST_SYNC at exactly `total_samples`, and nothing else may be reported
    (no MD5 mismatch, no short-decode line). An unknown or zero total
    ("length unknown" encodes) can prove nothing and answers False.
    """
    if not isinstance(total_samples, int) or total_samples <= 0:
        return False
    errors = _FLAC_GOT_ERROR.findall(err)
    if not errors:
        return False
    if any(kind != "FLAC__STREAM_DECODER_ERROR_STATUS_LOST_SYNC"
           or int(done) != total_samples for kind, done in errors):
        return False
    for line in err.splitlines():
        if "ERROR" in line and "*** Got error code" not in line \
                and "ERROR during decoding" not in line:
            return False
    return True


def check_file(path, timeout):
    """Check one AUDIO file (the caller filters non-audio). Stops at the first
    corrupt or unknown stage. Never raises: a checker bug is `unknown` (D5)."""
    try:
        return _check_file(path, timeout)
    except Exception as exc:  # noqa: BLE001 -- see docstring
        logger.exception(f"Audio check of {path} failed unexpectedly")
        return FileResult(path, "unknown", "internal", f"checker error: {exc!r}")


def _decoder_gave_up(path, tool, rc):
    """The `unknown` result for a decoder that did not finish its judgement, or
    None when a non-zero rc may be read as a finding. Only flac's own failure
    code (1) on a file that still exists is one: a negative rc is a signal
    (tini -g signals the whole group on every docker stop), 126/127 is nice
    failing to exec, and a vanished file is not the music's fault."""
    if rc < 0:
        return FileResult(path, "unknown", tool, f"{tool} killed by signal {-rc}")
    if rc != 1:
        return FileResult(path, "unknown", tool, f"{tool} exited {rc}")
    if not os.path.isfile(path):
        return FileResult(path, "unknown", tool, "file vanished before the check finished")
    return None


def _check_file(path, timeout):
    ext = os.path.splitext(path)[1].lower()
    failed, head, total_samples = _header(path, ext)
    if failed is not None:
        return failed
    tool = _DECODERS.get(ext)
    if tool is None:
        return FileResult(path, "ok", "header")
    # Resolved BEFORE spawning: `nice <missing tool>` exits 127, which a
    # return-code check would read as corrupt.
    exe = _tool_path(tool)
    if exe is None:
        return FileResult(path, "unknown", tool, f"{tool} not installed")
    target = os.path.abspath(path)  # absolute, so it can never parse as an option
    argv = [exe, "-t", "-s", target] if tool == "flac" else [exe, target]
    try:
        rc, out, err = _run(argv, timeout)
    except subprocess.TimeoutExpired:
        return FileResult(path, "unknown", tool, f"timed out after {timeout}s")
    except OSError as exc:
        return FileResult(path, "unknown", tool, f"could not run {tool}: {exc}")
    if tool == "flac":
        if rc == 0:
            return FileResult(path, "ok", "flac")
        gave_up = _decoder_gave_up(path, "flac", rc)
        if gave_up is not None:
            return gave_up
        if flac_trailing_data_only(err, total_samples):
            return FileResult(path, "warning", "flac",
                              "data after the last audio frame (every sample decoded): "
                              + _flac_detail(err))
        return FileResult(path, "corrupt", "flac", _flac_detail(err))
    if rc < 0:
        return FileResult(path, "unknown", "mp3val", f"mp3val killed by signal {-rc}")
    if rc != 0:
        return FileResult(path, "unknown", "mp3val", f"mp3val exited {rc}")
    verdict, detail = parse_mp3val(out, id3v2_end(head))
    return FileResult(path, verdict, "mp3val", detail)


def check_files(paths, timeout):
    """check_file for each path, in order."""
    return [check_file(path, timeout) for path in paths]
