"""Per-album lyrics report for stack 1's beets library (run inside soularr).

    docker exec -i soularr python - [album substring ...] < e2e-harness/lyrics_report.py

For each track: which backend supplied the lyrics, how long they are (or
[Instrumental]), and whether the lyrics are ALSO in the audio file's tags --
the point of fetching at Soularr import is that they travel in the file.
"""
import os
import sys
from collections import Counter

import mediafile
from beets import config
from beets.library import Library

config.read()
lib = Library(config["library"].as_filename(), config["directory"].as_filename())
wanted = [a.lower() for a in sys.argv[1:]]

for album in lib.albums():
    name = f"{album.albumartist} - {album.album}"
    if wanted and not any(w in name.lower() for w in wanted):
        continue
    items = list(album.items())
    backends = Counter()
    rows = []
    for it in items:
        text = it.lyrics or ""
        backend = it.get("lyrics_backend", with_album=False) or "-"
        backends[backend] += 1
        try:
            tag = mediafile.MediaFile(it.path).lyrics or ""
            in_file = "same" if tag == text else ("DIFF" if tag else "none")
        except Exception as exc:  # file moved on (published) or unreadable
            in_file = f"n/a ({type(exc).__name__})"
        shown = "[Instrumental]" if text == "[Instrumental]" else (
            f"{len(text)} chars" if text else "(none)")
        rows.append(f"    {it.track:>2} {it.title[:38]:<38} {backend:<7} {shown:<16} file:{in_file}")
    with_lyrics = sum(1 for it in items if it.lyrics)
    print(f"{name}  [{with_lyrics}/{len(items)} with lyrics; sources {dict(backends)}]")
    print("\n".join(rows))
