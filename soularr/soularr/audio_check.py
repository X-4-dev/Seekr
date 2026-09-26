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
import re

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


def parse_mp3val(output, leading_end):
    """(verdict, detail) from mp3val's stdout.

    mp3val's exit code carries nothing, so the text is the verdict. Allowlisted:
    only two message shapes mean damage -- a Xing/Info frame count that
    disagrees with the frames found, and a stream error past the leading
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
            return "corrupt", line
        if _STREAM_ERROR in line:
            match = _OFFSET.search(line)
            if match and int(match.group(1), 16) > leading_end + MP3VAL_LEADING_REGION:
                return "corrupt", line
    return "warning", warnings[0]
