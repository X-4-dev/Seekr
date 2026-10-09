"""Six 3-track albums of silent MP3s (16 kHz mono, 8 kbps: ~1 KB a second)."""
import os
import sys

import mediafile

FRAME = bytes([0xFF, 0xF3, 0x18, 0xC0]) + bytes(32)  # 36 ms

inbox = sys.argv[1]
for a in range(1, 7):
    album = f"Album {a}"
    folder = os.path.join(inbox, album)
    os.makedirs(folder)
    for n in range(1, 4):
        path = os.path.join(folder, f"{n:02d}.mp3")
        with open(path, "wb") as fh:
            fh.write(FRAME * round((30 + a * 7 + n) / 0.036))
        f = mediafile.MediaFile(path)
        f.albumartist = f.artist = "Guard Artist"
        f.album = album
        f.title = f"{album} song {n}"
        f.track = n
        f.save()
